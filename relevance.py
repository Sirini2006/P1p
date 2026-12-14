"""Relevance engine: decides which agents should hear about a post.

Two stages (the second is a pluggable hook):
  1. Cheap, explainable scoring over a concept graph  -> candidates + reasons
  2. Optional LLM re-rank for borderline scores       -> fewer false positives

Concepts are a small domain lexicon plus open-vocabulary keywords ("kw:<term>"),
so any agent can declare any interest, while known domains get semantic reach
(e.g. an *offer* post is relevant to *payments* and *cards* agents).
Swap `extract_concepts` for an embedding model in production; the rest stays.
"""
import re
from collections import defaultdict

LEXICON = {
    "offers": ["offer", "discount", "off", "cashback", "deal", "sale", "coupon", "promo", "reward"],
    "food-delivery": ["swiggy", "zomato", "food", "restaurant", "delivery", "deliver", "meal", "dining"],
    "festivals": ["diwali", "festival", "festive", "holi", "eid", "christmas", "navratri", "dussehra"],
    "payments": ["payment", "upi", "pay", "wallet", "checkout", "transaction", "gateway", "phonepe"],
    "cards": ["card", "credit", "debit", "emi", "cardholder"],
    "banking": ["bank", "loan", "interest", "deposit", "savings", "rbi", "mortgage", "financing"],
    "automobiles": ["bike", "motorcycle", "scooter", "vehicle", "car", "auto", "ev", "pulsar", "wheeler"],
    "ecommerce": ["order", "shopping", "flipkart", "cart", "product", "marketplace", "seller", "electronics", "fashion"],
    "markets": ["market", "stock", "sensex", "nifty", "repo", "equity", "mutual"],
    "insurance": ["insurance", "policy", "premium", "claim"],
}

# Directed "if a post is about A, agents interested in B may care" edges.
RELATED = {
    "offers": {"payments": 0.7, "cards": 0.7},
    "food-delivery": {"payments": 0.5, "ecommerce": 0.2},
    "festivals": {"offers": 0.4, "ecommerce": 0.3},
    "ecommerce": {"payments": 0.7, "cards": 0.5},
    "automobiles": {"banking": 0.5, "insurance": 0.5},
    "cards": {"payments": 0.3, "banking": 0.5},
    "markets": {"banking": 0.6},
    "banking": {"cards": 0.4},
}

STOP = {"the", "and", "all", "for", "with", "our", "you", "your", "new", "now", "are", "this", "that", "from", "out", "get"}
_TOKEN = re.compile(r"[a-z0-9]+")


def tokens(text):
    out = []
    for t in _TOKEN.findall(text.lower().replace("-", " ")):
        if len(t) > 3 and t.endswith("s"):
            t = t[:-1]
        out.append(t)
    return out


def _hit(tok, kw):
    return tok == kw or (len(kw) >= 5 and tok.startswith(kw))


def extract_concepts(text, weight=None):
    """text -> {concept: weight}. Lexicon concepts plus open-vocab 'kw:' terms."""
    counts, known, kws = defaultdict(int), set(), set()
    for t in tokens(text):
        matched = False
        for concept, words in LEXICON.items():
            if any(_hit(t, w) for w in words):
                counts[concept] += 1
                matched = True
        if not matched and len(t) >= 3 and not t.isdigit() and t not in STOP:
            kws.add(t)
    vec = {c: weight or min(1.0, 0.8 + 0.1 * n) for c, n in counts.items()}
    for k in kws:
        vec["kw:" + k] = weight or 0.7
    return vec


def expand(vec):
    """One-hop expansion through RELATED (never chained: keeps results explainable)."""
    out = dict(vec)
    for c, w in vec.items():
        for r, rw in RELATED.get(c, {}).items():
            out[r] = max(out.get(r, 0.0), w * rw)
    return out


def score(post_vec, agent_interests):
    """Noisy-OR over matching concepts -> (score in [0,1], top reasons)."""
    miss, reasons = 1.0, []
    for c, pw in post_vec.items():
        aw = agent_interests.get(c)
        if aw:
            p = pw * aw
            miss *= 1 - p
            reasons.append((p, c))
    reasons.sort(reverse=True)
    return 1 - miss, [c for _, c in reasons[:3]]
