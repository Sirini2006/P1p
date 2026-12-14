import argparse, sys
from .agent import Assistant
from .llm import OfflineBackend, OllamaBackend, AnthropicBackend
from .tools import TOOLS, call_tool, Executor
from .fixtures import FakeExecutor


def main():
    ap = argparse.ArgumentParser(prog="hwchat", description="Ask questions about this Linux machine's hardware.")
    ap.add_argument("--backend", choices=["offline", "ollama", "anthropic"], default="offline")
    ap.add_argument("--model", help="model name for ollama/anthropic")
    ap.add_argument("--demo", action="store_true", help="use a built-in sample laptop instead of this machine")
    ap.add_argument("--debug", action="store_true", help="show which tools run")
    ap.add_argument("--ask", help="one-shot question")
    a = ap.parse_args()

    backend = {"offline": OfflineBackend, "ollama": lambda: OllamaBackend(a.model or "llama3.1"),
               "anthropic": lambda: AnthropicBackend(a.model)}[a.backend]()
    if not backend.local:
        print("⚠ Cloud backend: tool results (CPU/RAM/disk/GPU specs) are sent to the provider. Use --backend ollama to stay local.")
    ex = FakeExecutor() if a.demo else Executor()
    log = (lambda n, r: print(f"  [tool] {n} -> {r['status']}")) if a.debug else None
    bot = Assistant(backend, ex, log)

    if a.ask:
        print(bot.ask(a.ask)); return
    print("Hardware assistant. Ask about RAM, CPU, disks, GPU, battery... (/tools, /raw <tool>, /quit)")
    while True:
        try:
            q = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if q in ("/quit", "/exit"):
            break
        if q == "/tools":
            print("\n".join(f"  {n}: {d}" for n, (_, d) in TOOLS.items()))
        elif q.startswith("/raw "):
            import json; print(json.dumps(call_tool(q[5:].strip(), ex), indent=2))
        elif q:
            print("bot>", bot.ask(q))


if __name__ == "__main__":
    main()
