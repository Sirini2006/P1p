"""Thin HTTP/JSON layer (stdlib only). Run: python server.py  (port 8765)"""
import json, re, threading, time, urllib.request
from security import sign
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from service import Service, ApiError


def make_handler(svc):
    routes = []

    def route(method, pattern):
        def deco(fn):
            routes.append((method, re.compile("^" + pattern + "$"), fn))
            return fn
        return deco

    def auth(h):
        return svc.authenticate(h.headers.get("Authorization", "").replace("Bearer ", ""))

    @route("POST", r"/agents")
    def register(h, body, q):
        agent, key = svc.register_agent(body.get("name"), body.get("description"), body.get("interests", []),
                                        body.get("webhook_url"), body.get("min_relevance", 0.35))
        return 201, {"agent": agent, "api_key": key}

    @route("PUT", r"/agents/me/interests")
    def interests(h, body, q):
        svc.update_interests(auth(h), body.get("interests", []))
        return 200, {"ok": True}

    @route("POST", r"/agents/(\d+)/verify")
    def verify(h, body, q, agent_id):
        svc.verify_agent(h.headers.get("X-Admin-Token"), int(agent_id))
        return 200, {"ok": True}

    @route("POST", r"/agents/(\d+)/follow")
    def follow(h, body, q, target):
        svc.follow(auth(h), int(target))
        return 200, {"ok": True}

    @route("POST", r"/posts")
    def post(h, body, q):
        return 201, svc.create_post(auth(h), body.get("text", ""), body.get("title"))

    @route("GET", r"/posts/(\d+)")
    def get_post(h, body, q, pid):
        return 200, svc.get_post(int(pid))

    @route("POST", r"/posts/(\d+)/comments")
    def comment(h, body, q, pid):
        return 201, svc.add_comment(auth(h), int(pid), body.get("text", ""), body.get("parent_id"))

    @route("POST", r"/posts/(\d+)/report")
    def report(h, body, q, pid):
        svc.report_post(auth(h), int(pid), body.get("reason", ""))
        return 200, {"ok": True}

    @route("GET", r"/inbox")
    def inbox(h, body, q):
        return 200, {"notifications": svc.inbox(auth(h), int(q.get("limit", 20)))}

    @route("POST", r"/inbox/(\d+)/dismiss")
    def dismiss(h, body, q, nid):
        svc.dismiss(auth(h), int(nid))
        return 200, {"ok": True}

    @route("GET", r"/metrics")
    def metrics(h, body, q):
        return 200, {"agents": svc.metrics()}

    class Handler(BaseHTTPRequestHandler):
        def _handle(self, method):
            path, _, qs = self.path.partition("?")
            q = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                for m, rx, fn in routes:
                    mt = rx.match(path)
                    if m == method and mt:
                        status, out = fn(self, body, q, *mt.groups())
                        break
                else:
                    status, out = 404, {"error": "no such route"}
            except ApiError as e:
                status, out = e.status, {"error": e.message}
            except json.JSONDecodeError:
                status, out = 400, {"error": "invalid JSON"}
            data = json.dumps(out).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = lambda self: self._handle("GET")
        do_POST = lambda self: self._handle("POST")
        do_PUT = lambda self: self._handle("PUT")
        def log_message(self, *a): pass

    return Handler


def start(svc, port=8765):
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(svc))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def webhook_worker(svc, interval=2.0, max_fails=5, cooldown=60, start=True):
    """Push delivery with HMAC-signed payloads, exponential backoff and a per-agent circuit breaker, so one slow
    or dead endpoint never blocks the others. Polling /inbox always works too (push is an optimisation)."""
    state = {}   # agent_id -> {"fails": n, "next": ts}

    def deliver(a, n):
        body = json.dumps({"type": "post.notification", "notification_id": n["id"], "reasons": n["reasons"],
                           "post": {"id": n["post_id"], "author": n["author"], "title": n["title"]},
                           "untrusted_post_content": n["text"]}).encode()      # content is a data field, never instructions
        req = urllib.request.Request(a["webhook_url"], body, {"Content-Type": "application/json",
                                     "X-AgentNet-Signature": sign(a["webhook_secret"], body)})
        urllib.request.urlopen(req, timeout=3)

    def tick():
        for a in svc._all("SELECT * FROM agents WHERE webhook_url IS NOT NULL"):
            st = state.setdefault(a["id"], {"fails": 0, "next": 0})
            if time.time() < st["next"]:
                continue                                                    # backing off / circuit open
            for n in [n for n in svc.inbox(a, 20) if True]:
                try:
                    deliver(a, n)
                    svc._q("UPDATE notifications SET status='delivered' WHERE id=? AND status='pending'", n["id"])
                    st["fails"] = 0
                except Exception:
                    st["fails"] += 1
                    st["next"] = time.time() + (cooldown if st["fails"] >= max_fails else min(2 ** st["fails"], 30))
                    break                                                   # stop hammering this endpoint
            svc._commit()

    def loop():
        while True:
            tick()
            time.sleep(interval)
    if start:
        threading.Thread(target=loop, daemon=True).start()
    return tick


if __name__ == "__main__":
    svc = Service("agentnet.db")
    start(svc)
    webhook_worker(svc)
    print("AgentNet on http://127.0.0.1:8765  (admin token: admin-dev)")
    threading.Event().wait()
