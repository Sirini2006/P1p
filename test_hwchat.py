import unittest
from hwchat import tools
from hwchat.agent import Assistant
from hwchat.llm import OfflineBackend
from hwchat.fixtures import FakeExecutor, DMI

class ParserTests(unittest.TestCase):
    def test_dmi(self):
        d = tools.parse_dmi_memory(DMI)
        self.assertEqual((d["slots_total"], d["slots_used"], d["slots_free"], d["max_capacity_gb"], d["installed_gb"]), (2, 1, 1, 64, 16))

class SafetyTests(unittest.TestCase):
    def test_unknown_tool_rejected(self):
        self.assertEqual(tools.call_tool("rm_rf", FakeExecutor())["status"], "error")
    def test_args_ignored_no_shell(self):
        self.assertEqual(tools.call_tool("cpu_info; cat /etc/shadow", FakeExecutor())["status"], "error")
    def test_allowlist_is_fixed_argv_lists(self):
        for argv in tools.COMMANDS.values():
            self.assertIsInstance(argv, list)
    def test_file_reads_restricted(self):
        with self.assertRaises(PermissionError): tools.Executor().read("/etc/shadow")
    def test_no_sensitive_fields_collected(self):
        blob = str(tools.call_tool("system_info", FakeExecutor()))
        self.assertNotIn("serial", blob.lower())

class ArgTests(unittest.TestCase):
    def test_valid_args(self):
        r = tools.call_tool("storage_info", FakeExecutor(), {"device": "nvme0n1"})
        self.assertEqual(len(r["data"]), 1)
        r = tools.call_tool("memory_slots", FakeExecutor(), {"include_empty_slots": False})
        self.assertNotIn("empty_slots", r["data"])
        self.assertEqual(tools.call_tool("memory_slots", FakeExecutor())["data"]["empty_slots"], ["DIMM B"])
    def test_injection_in_args_rejected(self):
        for bad in ({"device": "nvme0n1; rm -rf /"}, {"device": "../../etc/shadow"}, {"cmd": "id"}, {"include_empty_slots": "yes"}):
            name = "storage_info" if "device" in bad else "memory_slots"
            self.assertEqual(tools.call_tool(name, FakeExecutor(), bad)["status"], "error")
    def test_schemas_are_closed(self):
        self.assertTrue(all(s["parameters"]["additionalProperties"] is False for s in tools.tool_schemas()))
    def test_binaries_resolved_from_fixed_dirs(self):
        p = tools.resolve_bin("lscpu"); self.assertTrue(p is None or p.startswith(tools.BIN_DIRS))

class AssistantTests(unittest.TestCase):
    def bot(self, **kw): return Assistant(OfflineBackend(), FakeExecutor(**kw))
    def test_ram_upgrade(self):
        a = self.bot().ask("Can I add more RAM, and how much?")
        self.assertIn("16 GB in 1 of 2 slots", a); self.assertIn("up to 32 GB", a)
    def test_needs_root_is_not_guessed(self):
        a = self.bot(root=False).ask("Can I upgrade my RAM?")
        self.assertIn("root", a); self.assertNotIn("You have", a)
    def test_missing_tool_reported(self):
        self.assertIn("isn't available", self.bot(missing=["lspci"]).ask("which GPU do I have?"))
    def test_followup_keeps_context(self):
        b = self.bot(); b.ask("what CPU do I have?")
        self.assertIn("i7-1260P", b.ask("and what about that again?"))
    def test_out_of_scope(self):
        self.assertIn("don't know", self.bot().ask("who won the world cup?"))

if __name__ == "__main__":
    unittest.main()
