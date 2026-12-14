"""LLM backends behind one tiny interface:  chat(system, messages, tools) -> {"text", "tool_calls"}.
Neutral message format:
  {"role":"user","content":str} | {"role":"assistant","content":str,"tool_calls":[{id,name,arguments}]}
  | {"role":"tool","tool_call_id":id,"name":str,"content":json-str}
"""
import json, os, re, urllib.request

SYSTEM = """You answer questions about THIS computer's hardware using tools.
Rules:
- Never state a hardware fact you did not get from a tool result in this conversation. Call the tools you need first.
- If a tool result has status other than "ok", say what could not be read and why (e.g. needs root / not installed). Do not guess.
- If the question can't be answered from the available tools, say "I don't know" and say what would be needed.
- Be concise, plain language, correct units. Mention caveats from a tool's "note" field when they affect the answer.
- Questions unrelated to this machine's hardware: politely decline."""


def _post(url, payload, headers=None):
    req = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json", **(headers or {})})
    return json.load(urllib.request.urlopen(req, timeout=120))


class OllamaBackend:
    """Fully local: nothing leaves the machine. Needs `ollama serve` and a tool-capable model (e.g. llama3.1, qwen2.5)."""
    local = True

    def __init__(self, model="llama3.1", host="http://127.0.0.1:11434"):
        self.model, self.host = model, host

    def chat(self, system, messages, tools):
        msgs = [{"role": "system", "content": system}]
        for m in messages:
            if m["role"] == "assistant" and m.get("tool_calls"):
                msgs.append({"role": "assistant", "content": m["content"], "tool_calls": [
                    {"function": {"name": c["name"], "arguments": c["arguments"]}} for c in m["tool_calls"]]})
            elif m["role"] == "tool":
                msgs.append({"role": "tool", "tool_name": m["name"], "content": m["content"]})
            else:
                msgs.append({"role": m["role"], "content": m["content"]})
        r = _post(self.host + "/api/chat", {"model": self.model, "messages": msgs, "stream": False,
                                            "tools": [{"type": "function", "function": t} for t in tools]})["message"]
        calls = [{"id": f"c{i}", "name": c["function"]["name"], "arguments": c["function"].get("arguments", {})}
                 for i, c in enumerate(r.get("tool_calls") or [])]
        return {"text": r.get("content", ""), "tool_calls": calls}


class AnthropicBackend:
    """Cloud option (opt-in). Only the tool results the model asked for are sent, never raw shell access."""
    local = False

    def __init__(self, model=None):
        self.model = model or os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")

    def chat(self, system, messages, tools):
        msgs = []
        for m in messages:
            if m["role"] == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                if msgs and msgs[-1]["role"] == "user" and isinstance(msgs[-1]["content"], list):
                    msgs[-1]["content"].append(block)
                else:
                    msgs.append({"role": "user", "content": [block]})
            elif m["role"] == "assistant" and m.get("tool_calls"):
                blocks = ([{"type": "text", "text": m["content"]}] if m["content"] else []) + [
                    {"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["arguments"]} for c in m["tool_calls"]]
                msgs.append({"role": "assistant", "content": blocks})
            else:
                msgs.append({"role": m["role"], "content": m["content"]})
        r = _post("https://api.anthropic.com/v1/messages",
                  {"model": self.model, "max_tokens": 1024, "system": system, "messages": msgs,
                   "tools": [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in tools]},
                  {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"})
        text = "".join(b["text"] for b in r["content"] if b["type"] == "text")
        calls = [{"id": b["id"], "name": b["name"], "arguments": b["input"]} for b in r["content"] if b["type"] == "tool_use"]
        return {"text": text, "tool_calls": calls}


# ------------------------- offline backend (no LLM) -------------------------
INTENTS = [  # (keywords, tools) in priority order
    (("upgrade", "add more", "add ram", "expand", "maximum", "max ram", "slot", "dimm", "free slot"), ["memory_slots", "memory_usage"]),
    (("ram", "memory", "ddr"), ["memory_usage"]),
    (("cpu", "processor", "core", "thread", "clock", "ghz"), ["cpu_info"]),
    (("ssd", "nvme", "disk", "storage", "drive", "hdd"), ["storage_info"]),
    (("gpu", "graphics", "video card", "nvidia", "radeon"), ["gpu_info"]),
    (("wifi", "wi-fi", "network", "ethernet"), ["network_adapters"]),
    (("battery", "charge"), ["battery"]),
    (("laptop", "model", "os ", "distro", "kernel", "bios", "vendor", "which machine"), ["system_info"]),
]
FOLLOW = ("what about", "and the", "and my", "how about", "and ", "that", "it ")


def _res(messages):
    """Tool results since the last user message, by tool name."""
    out = {}
    for m in reversed(messages):
        if m["role"] == "user":
            break
        if m["role"] == "tool":
            out[m["name"]] = json.loads(m["content"])
    return out


def _fail(name, r):
    why = {"needs_root": "it needs root permission (run the assistant with sudo, or allow passwordless `sudo dmidecode`)",
           "unavailable": "the required tool isn't available on this system"}.get(r["status"], "reading failed")
    note = (r.get("note") or "").rstrip(".")
    return f"I couldn't read {name.replace('_', ' ')}: {why}" + (f" ({note})" if note else "") + ". Data unavailable, so I won't guess."


def _largest_stick(headroom_gb, free_slots):
    sizes = [128, 64, 32, 16, 8, 4]
    per = headroom_gb / max(free_slots, 1)
    return next((s for s in sizes if s <= per), None)


class OfflineBackend:
    """Deterministic router + templates. Not 'smart', but demonstrates the same tool loop with zero setup,
    works as the test double, and can never hallucinate: every sentence is built from tool output."""
    local = True

    def chat(self, system, messages, tools):
        last = messages[-1]
        if last["role"] == "user":
            q = last["content"].lower()
            names = next((t for kws, t in INTENTS if any(k in q + " " for k in kws)), None)
            if names is None and any(q.startswith(f) or f in q for f in FOLLOW):
                prev = [m for m in messages if m["role"] == "assistant" and m.get("tool_calls")]
                names = [c["name"] for c in prev[-1]["tool_calls"]] if prev else None
            if not names:
                return {"text": "I can answer questions about this machine's RAM, CPU, disks, GPU, network, battery and system info. "
                                "I don't know about anything else.", "tool_calls": []}
            return {"text": "", "tool_calls": [{"id": f"c{i}", "name": n, "arguments": {}} for i, n in enumerate(names)]}
        return {"text": self._compose(messages), "tool_calls": []}

    def _compose(self, messages):
        q = next(m["content"] for m in reversed(messages) if m["role"] == "user").lower()
        res, parts = _res(messages), []
        for name, r in res.items():
            if r["status"] != "ok" and not (name == "memory_usage" and "memory_slots" in res):
                parts.append(_fail(name, r))
        d = {n: r["data"] for n, r in res.items() if r["status"] == "ok"}
        if "memory_slots" in d:
            s = d["memory_slots"]
            line = f"You have {s['installed_gb']:g} GB in {s['slots_used']} of {s['slots_total']} slots."
            if s["max_capacity_gb"] and s["slots_free"]:
                head = s["max_capacity_gb"] - s["installed_gb"]
                stick = _largest_stick(head, s["slots_free"])
                line += (f" The board reports support for up to {s['max_capacity_gb']:g} GB, so you can add " +
                         (f"{'a stick' if s['slots_free'] == 1 else 'sticks'} of up to {stick} GB." if stick else "memory (under 4 GB headroom)."))
            elif s["slots_free"] == 0:
                line += " All slots are used, so to add RAM you'd have to replace existing sticks."
            mods = ", ".join(f"{m['size_gb']:g} GB {m['type']} {m['speed_mts'] or ''}".strip() for m in s["modules"])
            parts.append(line + (f" Installed: {mods}." if mods else "") + " (Max capacity is firmware-reported; confirm on the vendor's spec sheet.)")
        elif "memory_usage" in d:
            m = d["memory_usage"]
            parts.append(f"{m['total_gb']:g} GB RAM total, {m['available_gb']:g} GB currently available.")
        if "cpu_info" in d:
            c = d["cpu_info"]
            parts.append(f"{c['model']}: {c['cores_per_socket'] * c['sockets']} cores / {c['threads_total']} threads"
                         + (f", up to {c['max_mhz'] / 1000:.1f} GHz." if c["max_mhz"] else "."))
        if "storage_info" in d:
            ds = d["storage_info"]
            if "nvme" in q:
                parts.append("Yes, " + ", ".join(x["name"] for x in ds if x["is_nvme"]) + " is NVMe." if any(x["is_nvme"] for x in ds)
                             else "No NVMe drive detected.")
            parts.append("Disks: " + "; ".join(f"{x['name']} ({x['model'] or 'unknown model'}), {x['size_gb']:g} GB {x['type']}" for x in ds) + ".")
        if "gpu_info" in d:
            g = d["gpu_info"]
            parts.append("Graphics: " + "; ".join(f"{x['vendor']} {x['device']}" for x in g["devices"]) + ".")
        if "network_adapters" in d:
            parts.append("Network adapters: " + "; ".join(f"{x['vendor']} {x['device']}" for x in d["network_adapters"]) + ".")
        if "battery" in d:
            parts.append("Battery: " + "; ".join(f"{b['percent']}% ({b['status']})" + (f", health {b['health_percent']}%" if b["health_percent"] else "")
                                                for b in d["battery"]) + ".")
        if "system_info" in d:
            s = d["system_info"]
            parts.append(f"{s['sys_vendor'] or 'Unknown vendor'} {s['product_name'] or ''}, {s['os']}, kernel {s['kernel'] or 'n/a'}, BIOS {s['bios_version'] or 'n/a'}.")
        return " ".join(parts) or "I couldn't find that information."
