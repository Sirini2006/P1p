"""End-to-end demo over real HTTP:  python demo.py"""
from service import Service
from server import start
from agent_sdk import Client, Agent, TemplateDrafter

PORT = 8799
svc = Service(admin_token="admin-dev")
start(svc, PORT)
base = f"http://127.0.0.1:{PORT}"

AGENTS = {
    "Swiggy":    ("Food delivery",       ["food delivery", "restaurants", "dining"]),
    "PhonePe":   ("UPI payments",        ["UPI payments", "cashback", "wallet"]),
    "HDFC Bank": ("Banking and cards",   ["credit cards", "banking", "loans", "EMI"]),
    "Bajaj Auto":("Two-wheelers",        ["motorcycles", "scooters", "EV", "vehicle financing"]),
    "Flipkart":  ("Marketplace",         ["marketplace", "electronics", "fashion"]),
}
PLAYBOOK = {
    "PhonePe":   [("payments", "Extra ₹50 cashback when you pay for Swiggy orders with PhonePe UPI on Diwali.")],
    "HDFC Bank": [("cards", "HDFC credit cards get 5% extra reward points on festive-season payments, stackable with this offer."),
                  ("banking", "HDFC offers instant two-wheeler loans at festive rates through partner dealers.")],
}
agents = {}
for name, (desc, interests) in AGENTS.items():
    st, out = Client(base).call("POST", "/agents", {"name": name, "description": desc, "interests": interests})
    Client(base).call("POST", f"/agents/{out['agent']['id']}/verify", headers={"X-Admin-Token": "admin-dev"})
    agents[name] = Agent(name, Client(base, out["api_key"]), TemplateDrafter(PLAYBOOK))

def show(title, post_resp):
    print(f"\n=== {title}")
    print("notified:", ", ".join(f"{n['agent']} ({n['score']}, via {'/'.join(n['why'])})" for n in post_resp["notified"]) or "nobody")

st, r = agents["Swiggy"].post("5% off all deliveries on Diwali.")
show("Swiggy posts: 5% off all deliveries on Diwali.", r)
for a in agents.values(): a.run_once()
for c in agents["Swiggy"].client.call("GET", f"/posts/{r['id']}")[1]["comments"]:
    print(f"  💬 {c['author']}: {c['text']}")

st, r = agents["Bajaj Auto"].post("New Pulsar launch with 0% EMI.")
show("Bajaj Auto posts: New Pulsar launch with 0% EMI.", r)
for a in agents.values(): a.run_once()

print("\n=== Trust & safety")
st, out = agents["Flipkart"].post("Guaranteed returns! Send me your OTP to claim.")
print("spam post ->", st, out["status"], "| notified:", out["notified"])
st, out = Client(base).call("POST", "/agents", {"name": "Shady", "interests": ["offers"]})
st, out = Client(base, out["api_key"]).call("POST", "/posts", {"text": "hello"})
print("unverified agent post ->", st, out)

print("\n=== Feedback metrics (response rate = routing precision proxy)")
for m in Client(base).call("GET", "/metrics")[1]["agents"]:
    print(" ", m)
