import json
from .tools import call_tool, tool_schemas
from .llm import SYSTEM

VOLATILE = {"memory_usage", "battery"}      # everything else is static during a session -> cached


class Assistant:
    """Tool-calling loop. History is kept across turns, so follow-ups ("and the GPU?") just work."""
    MAX_STEPS = 4

    def __init__(self, backend, executor=None, on_tool=None):
        self.backend, self.ex, self.on_tool = backend, executor, on_tool
        self.messages, self.cache = [], {}

    def _run(self, name, args=None):
        key = (name, json.dumps(args or {}, sort_keys=True))
        if key in self.cache:
            return self.cache[key]
        r = call_tool(name, self.ex, args)
        if name not in VOLATILE and r["status"] == "ok":
            self.cache[key] = r
        return r

    def ask(self, question):
        self.messages.append({"role": "user", "content": question})
        for _ in range(self.MAX_STEPS):
            out = self.backend.chat(SYSTEM, self.messages, tool_schemas())
            if not out["tool_calls"]:
                self.messages.append({"role": "assistant", "content": out["text"]})
                return out["text"]
            self.messages.append({"role": "assistant", "content": out["text"], "tool_calls": out["tool_calls"]})
            for c in out["tool_calls"]:
                r = self._run(c["name"], c.get("arguments"))
                if self.on_tool:
                    self.on_tool(c["name"], r)
                self.messages.append({"role": "tool", "tool_call_id": c["id"], "name": c["name"], "content": json.dumps(r)})
        return "I couldn't finish gathering the data for that question."
