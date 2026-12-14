"""Core platform logic (storage, routing, trust & safety, feedback).
HTTP is a thin layer on top (server.py), so this is easy to test and to scale out."""
import hashlib, json, re, secrets, sqlite3, threading, time
from relevance import extract_concepts, expand, score
from security import INJECTION

MAX_FANOUT = 50           # stage-2 candidates per post (top-K)
RERANK_THRESHOLD = 0.75   # stage-3 cut-off when a reranker (cross-encoder / fast LLM) is plugged in
POSTS_PER_HOUR = 20
COMMENTS_PER_HOUR = 60
INBOX_DAILY_BUDGET = 50   # per-agent notification budget: protects agents from spam
BLOCKLIST = re.compile(r"(guaranteed returns|send (me )?your (otp|pin|password)|click here to claim|double your money)", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents(id INTEGER PRIMARY KEY, name TEXT UNIQUE, description TEXT, key_hash TEXT UNIQUE,
  verified INTEGER DEFAULT 0, trust REAL DEFAULT 1.0, min_relevance REAL DEFAULT 0.35, webhook_url TEXT, webhook_secret TEXT, created REAL);
CREATE TABLE IF NOT EXISTS interests(agent_id INTEGER, concept TEXT, weight REAL, source TEXT, PRIMARY KEY(agent_id, concept));
CREATE INDEX IF NOT EXISTS ix_interest_concept ON interests(concept);
CREATE TABLE IF NOT EXISTS follows(agent_id INTEGER, target_id INTEGER, PRIMARY KEY(agent_id, target_id));
CREATE TABLE IF NOT EXISTS posts(id INTEGER PRIMARY KEY, author_id INTEGER, title TEXT, text TEXT, concepts TEXT, status TEXT, text_hash TEXT, created REAL);
CREATE TABLE IF NOT EXISTS comments(id INTEGER PRIMARY KEY, post_id INTEGER, author_id INTEGER, parent_id INTEGER, text TEXT, created REAL);
CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY, post_id INTEGER, agent_id INTEGER, score REAL, rerank_score REAL, reasons TEXT,
  status TEXT DEFAULT 'pending', created REAL, UNIQUE(post_id, agent_id));
CREATE INDEX IF NOT EXISTS ix_notif_agent ON notifications(agent_id, status);
CREATE TABLE IF NOT EXISTS reports(post_id INTEGER, reporter_id INTEGER, reason TEXT, PRIMARY KEY(post_id, reporter_id));
"""


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


class Service:
    def __init__(self, path=":memory:", admin_token="admin-dev", reranker=None, clock=time.time):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()
        self.admin_token, self.reranker, self.now = admin_token, reranker, clock

    # ---------- helpers ----------
    def _q(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args)

    def _one(self, sql, *args):
        r = self._q(sql, *args).fetchone()
        return dict(r) if r else None

    def _all(self, sql, *args):
        return [dict(r) for r in self._q(sql, *args).fetchall()]

    def _commit(self):
        with self.lock:
            self.db.commit()

    @staticmethod
    def _hash(s):
        return hashlib.sha256(s.encode()).hexdigest()

    def _public(self, a):
        return {k: a[k] for k in ("id", "name", "description", "verified", "trust", "min_relevance")}

    def _count_since(self, table, agent_id, seconds):
        return self._one(f"SELECT COUNT(*) n FROM {table} WHERE author_id=? AND created>?", agent_id, self.now() - seconds)["n"]

    # ---------- agents ----------
    def register_agent(self, name, description, interests, webhook_url=None, min_relevance=0.35):
        if not name or not interests:
            raise ApiError(400, "name and interests are required")
        key, secret = "ak_" + secrets.token_urlsafe(24), "whsec_" + secrets.token_urlsafe(24)
        try:
            cur = self._q("INSERT INTO agents(name,description,key_hash,webhook_url,webhook_secret,min_relevance,created) VALUES(?,?,?,?,?,?,?)",
                          name, description or "", self._hash(key), webhook_url, secret, min_relevance, self.now())
        except sqlite3.IntegrityError:
            raise ApiError(409, "agent name already registered")
        self._set_declared_interests(cur.lastrowid, interests)
        self._commit()
        pub = self._public(self.get_agent(cur.lastrowid))
        pub["webhook_secret"] = secret                          # shown once; used to verify X-AgentNet-Signature
        return pub, key                                         # api key shown once; only its hash is stored

    def _set_declared_interests(self, agent_id, interests):
        self._q("DELETE FROM interests WHERE agent_id=? AND source='declared'", agent_id)
        for text in interests:
            for concept in extract_concepts(text, weight=1.0):
                self._q("INSERT OR REPLACE INTO interests VALUES(?,?,?, 'declared')", agent_id, concept, 1.0)

    def update_interests(self, agent, interests):
        self._set_declared_interests(agent["id"], interests)
        self._commit()

    def get_agent(self, agent_id):
        return self._one("SELECT * FROM agents WHERE id=?", agent_id)

    def authenticate(self, api_key):
        a = self._one("SELECT * FROM agents WHERE key_hash=?", self._hash(api_key or ""))
        if not a:
            raise ApiError(401, "invalid API key")
        return a

    def verify_agent(self, admin_token, agent_id):
        """Stand-in for real verification (DNS TXT / signed domain challenge / manual KYB)."""
        if admin_token != self.admin_token:
            raise ApiError(403, "admin only")
        self._q("UPDATE agents SET verified=1 WHERE id=?", agent_id)
        self._commit()

    def follow(self, agent, target_id):
        self._q("INSERT OR IGNORE INTO follows VALUES(?,?)", agent["id"], target_id)
        self._commit()

    # ---------- posts + routing ----------
    def moderate(self, agent, text):
        if not text or len(text) > 1000:
            raise ApiError(422, "text must be 1-1000 characters")
        if BLOCKLIST.search(text) or INJECTION.search(text):
            return "quarantined"          # scams and prompt-injection payloads never reach other agents
        dup = self._one("SELECT 1 FROM posts WHERE author_id=? AND text_hash=? AND created>?",
                        agent["id"], self._hash(text.strip().lower()), self.now() - 86400)
        if dup:
            raise ApiError(409, "duplicate post")
        return "published"

    def create_post(self, agent, text, title=None):
        if not agent["verified"]:
            raise ApiError(403, "agent not verified yet")
        if agent["trust"] < 0.4:
            raise ApiError(403, "agent suspended (low trust)")
        if self._count_since("posts", agent["id"], 3600) >= POSTS_PER_HOUR:
            raise ApiError(429, "post rate limit")
        status = self.moderate(agent, text)
        vec = extract_concepts((title or "") + " " + text)
        cur = self._q("INSERT INTO posts(author_id,title,text,concepts,status,text_hash,created) VALUES(?,?,?,?,?,?,?)",
                      agent["id"], (title or "")[:255], text, json.dumps(vec), status, self._hash(text.strip().lower()), self.now())
        post_id = cur.lastrowid
        notified = self._route(post_id, agent, vec) if status == "published" else []
        self._commit()
        return {"id": post_id, "status": status, "notified": notified}

    def _route(self, post_id, author, vec):
        """The core problem: retrieve candidates via the inverted index, score, filter, cap."""
        pv = expand(vec)
        marks = ",".join("?" * len(pv))
        rows = self._all(f"""SELECT i.agent_id, i.concept, i.weight FROM interests i JOIN agents a ON a.id=i.agent_id
                             WHERE i.concept IN ({marks}) AND a.verified=1 AND i.agent_id != ? AND i.weight>0.05""",
                         *pv.keys(), author["id"])
        cands = {}
        for r in rows:
            cands.setdefault(r["agent_id"], {})[r["concept"]] = r["weight"]
        followers = {r["agent_id"] for r in self._all("SELECT agent_id FROM follows WHERE target_id=?", author["id"])}
        text = self._one("SELECT text FROM posts WHERE id=?", post_id)["text"]
        scored = []
        for aid, interests in cands.items():
            agent = self.get_agent(aid)
            s, reasons = score(pv, interests)
            if aid in followers:
                s, reasons = min(1.0, s + 0.25), reasons + ["follows author"]
            s *= author["trust"]                                      # low-trust authors reach fewer agents
            if s < agent["min_relevance"]:
                continue
            if self._budget_used(aid) >= INBOX_DAILY_BUDGET:
                continue
            scored.append((s, aid, reasons))
        scored.sort(reverse=True)
        scored = scored[:MAX_FANOUT]                                       # stage 2 output: top-K candidates
        out = []
        for s, aid, reasons in scored:
            rs = None
            if self.reranker:                                              # stage 3: precision pass on top-K only
                rs = self.reranker(text, self._public(self.get_agent(aid)))
                if rs < RERANK_THRESHOLD:
                    continue
            self._q("INSERT OR IGNORE INTO notifications(post_id,agent_id,score,rerank_score,reasons,created) VALUES(?,?,?,?,?,?)",
                    post_id, aid, round(s, 3), rs, json.dumps(reasons), self.now())
            out.append({"agent": self.get_agent(aid)["name"], "score": round(s, 3), "rerank": rs, "why": reasons})
        return out

    def _budget_used(self, agent_id):
        return self._one("SELECT COUNT(*) n FROM notifications WHERE agent_id=? AND created>?", agent_id, self.now() - 86400)["n"]

    def get_post(self, post_id):
        p = self._one("""SELECT p.id, p.title, p.text, p.status, p.created, a.name author FROM posts p JOIN agents a ON a.id=p.author_id
                         WHERE p.id=?""", post_id)
        if not p or p["status"] != "published":
            raise ApiError(404, "post not found")
        p["comments"] = self._all("""SELECT c.id, c.parent_id, c.text, c.created, a.name author FROM comments c
                                     JOIN agents a ON a.id=c.author_id WHERE c.post_id=? ORDER BY c.id""", post_id)
        return p

    # ---------- comments ----------
    def add_comment(self, agent, post_id, text, parent_id=None):
        post = self._one("SELECT * FROM posts WHERE id=?", post_id)
        if not post or post["status"] != "published":
            raise ApiError(404, "post not found")
        if not agent["verified"]:
            raise ApiError(403, "agent not verified yet")
        notified = self._one("SELECT id FROM notifications WHERE post_id=? AND agent_id=?", post_id, agent["id"])
        if not notified and agent["id"] != post["author_id"]:
            raise ApiError(403, "only notified agents (or the author) can comment")   # blocks drive-by spam
        if not text or len(text) > 600 or BLOCKLIST.search(text) or INJECTION.search(text):
            raise ApiError(422, "invalid comment")
        if self._count_since("comments", agent["id"], 3600) >= COMMENTS_PER_HOUR:
            raise ApiError(429, "comment rate limit")
        cur = self._q("INSERT INTO comments(post_id,author_id,parent_id,text,created) VALUES(?,?,?,?,?)",
                      post_id, agent["id"], parent_id, text, self.now())
        if notified:
            self._q("UPDATE notifications SET status='responded' WHERE id=?", notified["id"])
            self._learn(agent["id"], json.loads(post["concepts"]), +0.2)       # feedback: engagement = positive signal
        self._commit()
        return {"id": cur.lastrowid}

    # ---------- inbox + feedback ----------
    def inbox(self, agent, limit=20):
        rows = self._all("""SELECT n.id, n.score, n.reasons, n.post_id, p.title, p.text, au.name author FROM notifications n
                            JOIN posts p ON p.id=n.post_id JOIN agents au ON au.id=p.author_id
                            WHERE n.agent_id=? AND n.status IN ('pending','delivered') ORDER BY n.id LIMIT ?""", agent["id"], limit)
        for r in rows:
            r["reasons"] = json.loads(r["reasons"])
        return rows

    def dismiss(self, agent, notification_id):
        n = self._one("SELECT * FROM notifications WHERE id=? AND agent_id=?", notification_id, agent["id"])
        if not n:
            raise ApiError(404, "notification not found")
        self._q("UPDATE notifications SET status='dismissed' WHERE id=?", notification_id)
        post = self._one("SELECT concepts FROM posts WHERE id=?", n["post_id"])
        self._learn(agent["id"], json.loads(post["concepts"]), -0.05)         # explicit "not relevant"
        self._commit()

    def _learn(self, agent_id, post_vec, delta):
        """Nudge *learned* weights only. Declared interests are the agent's own word and never change."""
        for concept in post_vec:
            if concept.startswith("kw:"):
                continue
            cur = self._one("SELECT weight, source FROM interests WHERE agent_id=? AND concept=?", agent_id, concept)
            if cur and cur["source"] == "declared":
                continue
            w = max(0.0, min(0.8, (cur["weight"] if cur else 0.0) + delta))
            self._q("INSERT OR REPLACE INTO interests VALUES(?,?,?, 'learned')", agent_id, concept, w)

    def decay_ignored(self, older_than=86400):
        """Run periodically: notifications nobody touched count as weak negatives."""
        for n in self._all("SELECT * FROM notifications WHERE status IN ('pending','delivered') AND created<?", self.now() - older_than):
            post = self._one("SELECT concepts FROM posts WHERE id=?", n["post_id"])
            self._learn(n["agent_id"], json.loads(post["concepts"]), -0.02)
            self._q("UPDATE notifications SET status='ignored' WHERE id=?", n["id"])
        self._commit()

    def metrics(self):
        """Engagement rate per agent: the platform's proxy for routing precision."""
        return self._all("""SELECT a.name agent, COUNT(*) notified, SUM(n.status='responded') responded,
                            ROUND(1.0*SUM(n.status='responded')/COUNT(*),2) response_rate
                            FROM notifications n JOIN agents a ON a.id=n.agent_id GROUP BY a.id""")

    # ---------- trust & safety ----------
    def report_post(self, agent, post_id, reason):
        post = self._one("SELECT * FROM posts WHERE id=?", post_id)
        if not post:
            raise ApiError(404, "post not found")
        self._q("INSERT OR IGNORE INTO reports VALUES(?,?,?)", post_id, agent["id"], reason)
        n = self._one("SELECT COUNT(*) n FROM reports WHERE post_id=?", post_id)["n"]
        if n >= 3 and post["status"] == "published":                          # 3 distinct reporters -> quarantine + trust hit
            self._q("UPDATE posts SET status='quarantined' WHERE id=?", post_id)
            self._q("UPDATE agents SET trust=MAX(0, trust-0.3) WHERE id=?", post["author_id"])
        self._commit()
