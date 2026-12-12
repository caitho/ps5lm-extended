"""SQLite persistence: sessions, messages (+FTS5 index), and a call log holding every
ORIGINAL model response verbatim, separately from synthesized answers.

Tables
  sessions(id, name, created, mode)
  messages(id, session_id, ts, role, content, mode, synthesized, call_ids, tokens_est)
      role user|assistant|system ; synthesized=1 only when an orchestrator composed the text
  calls(id, session_id, ts, msg_id, purpose, subtask, prompt_tokens, completion_tokens,
        reasoning_tokens, finish, wall_s, tok_s, content, reasoning, raw_json)
      purpose: direct | single | plan | subtask | chunk | continue | synth | compress
  msgs_fts(content)  FTS5 external-content index (falls back to LIKE scoring if FTS5 missing)
"""
import json
import re
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(id INTEGER PRIMARY KEY, name TEXT UNIQUE, created TEXT, mode TEXT);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, session_id INTEGER, ts TEXT, role TEXT,
  content TEXT, mode TEXT, synthesized INTEGER DEFAULT 0, call_ids TEXT DEFAULT '[]', tokens_est INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_msg_sess ON messages(session_id, id);
CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY, session_id INTEGER, ts TEXT, msg_id INTEGER,
  purpose TEXT, subtask TEXT, prompt_tokens INTEGER, completion_tokens INTEGER, reasoning_tokens INTEGER,
  finish TEXT, wall_s REAL, tok_s REAL, content TEXT, reasoning TEXT, raw_json TEXT);
CREATE INDEX IF NOT EXISTS ix_call_sess ON calls(session_id, id);
"""

_WORD = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_\-.]{2,}")
STOP = set("the and for are but not you your with that this have from they what when where which who whom "
           "was were will would could should about into than then them these those there their been being "
           "can does did how why its our out has had also just like more some any all one two".split())


def keywords(text: str, limit=12):
    seen, out = set(), []
    for w in _WORD.findall(text.lower()):
        w = w.strip(".-_")
        if len(w) < 3 or w in STOP or w in seen:
            continue
        seen.add(w)
        out.append(w)
    # longer/rarer-looking tokens first (identifiers, numbers, names carry the signal)
    out.sort(key=lambda w: (-len(w), w))
    return out[:limit]


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the web server (host/webapp) shares one
        # Store across request threads; sqlite serializes with timeout.
        self.db = sqlite3.connect(str(path), timeout=10, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        try:  # additive migration: pin-to-top (2026-12-12 QoL sprint)
            self.db.execute("ALTER TABLE sessions ADD COLUMN pinned INTEGER DEFAULT 0")
            self.db.commit()
        except sqlite3.OperationalError:
            pass  # column already present
        self.fts = True
        try:
            self.db.executescript("""
            CREATE VIRTUAL TABLE IF NOT EXISTS msgs_fts USING fts5(content, content='messages', content_rowid='id');
            CREATE TRIGGER IF NOT EXISTS msgs_ai AFTER INSERT ON messages BEGIN
              INSERT INTO msgs_fts(rowid, content) VALUES(new.id, new.content); END;
            CREATE TRIGGER IF NOT EXISTS msgs_ad AFTER DELETE ON messages BEGIN
              INSERT INTO msgs_fts(msgs_fts, rowid, content) VALUES('delete', old.id, old.content); END;
            """)
        except sqlite3.OperationalError:
            self.fts = False
        self.db.commit()

    # ------------------------------------------------------------- sessions
    def session(self, name: str, mode="direct") -> int:
        row = self.db.execute("SELECT id FROM sessions WHERE name=?", (name,)).fetchone()
        if row:
            return row["id"]
        cur = self.db.execute("INSERT INTO sessions(name, created, mode) VALUES (?,?,?)",
                              (name, _now(), mode))
        self.db.commit()
        return cur.lastrowid

    def sessions(self):
        return [dict(r) for r in self.db.execute(
            "SELECT s.id, s.name, s.created, s.pinned, COUNT(m.id) AS messages FROM sessions s "
            "LEFT JOIN messages m ON m.session_id=s.id GROUP BY s.id "
            "ORDER BY s.pinned DESC, s.id DESC")]

    def set_pinned(self, sid, pinned):
        """-> 'ok' | 'missing'."""
        cur = self.db.execute("UPDATE sessions SET pinned=? WHERE id=?",
                              (1 if pinned else 0, sid))
        self.db.commit()
        return "ok" if cur.rowcount else "missing"

    def clear_session(self, sid):
        """Delete a session's messages + calls, keep the session row. -> count."""
        self.db.execute("DELETE FROM calls WHERE session_id=?", (sid,))
        cur = self.db.execute("DELETE FROM messages WHERE session_id=?", (sid,))
        self.db.commit()
        return cur.rowcount if self.db.execute(
            "SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone() else -1

    def delete_all_sessions(self):
        n = self.db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        self.db.execute("DELETE FROM calls")
        self.db.execute("DELETE FROM messages")
        self.db.execute("DELETE FROM sessions")
        self.db.commit()
        return n

    def stats(self):
        row = self.db.execute(
            "SELECT (SELECT COUNT(*) FROM sessions) s, (SELECT COUNT(*) FROM messages) m, "
            "(SELECT COUNT(*) FROM calls) c, "
            "(SELECT COALESCE(SUM(prompt_tokens),0) FROM calls) p, "
            "(SELECT COALESCE(SUM(completion_tokens),0) FROM calls) o, "
            "(SELECT COALESCE(SUM(reasoning_tokens),0) FROM calls) r, "
            "(SELECT AVG(tok_s) FROM calls WHERE tok_s IS NOT NULL) t").fetchone()
        return {"sessions": row["s"], "messages": row["m"], "calls": row["c"],
                "prompt_tokens": row["p"], "completion_tokens": row["o"],
                "reasoning_tokens": row["r"],
                "avg_tok_s": round(row["t"], 1) if row["t"] is not None else None}

    def import_session(self, name, msgs):
        """Create a session with messages inserted verbatim (ts preserved).
        Name is uniquified on collision. -> (sid, final_name, inserted_count)."""
        base = (str(name).strip() or "imported")[:80]
        final, i = base, 2
        while self.db.execute("SELECT 1 FROM sessions WHERE name=?", (final,)).fetchone():
            final = "%s (%d)" % (base[:76], i)
            i += 1
        cur = self.db.execute(
            "INSERT INTO sessions(name, created, mode, pinned) VALUES (?,?,?,0)",
            (final, _now(), "imported"))
        sid = cur.lastrowid
        n = 0
        for m in msgs:
            if not isinstance(m, dict) or m.get("role") not in ("user", "assistant", "system"):
                continue
            self.db.execute(
                "INSERT INTO messages(session_id, ts, role, content, mode, synthesized, call_ids, tokens_est) "
                "VALUES (?,?,?,?,?,?,?,0)",
                (sid, str(m.get("ts") or _now())[:32], m["role"], str(m.get("content") or ""),
                 str(m.get("mode") or "import")[:24], int(bool(m.get("synthesized"))), "[]"))
            n += 1
        self.db.commit()
        return sid, final, n

    def export_all(self):
        out = []
        for s in self.sessions():
            out.append({
                "name": s["name"], "created": s["created"], "pinned": s["pinned"],
                "messages": [{"role": m["role"], "ts": m["ts"], "content": m["content"],
                              "mode": m["mode"], "synthesized": m["synthesized"]}
                             for m in self.recent(s["id"], limit=100000)],
            })
        return out

    # ------------------------------------------------------------- messages
    def add_message(self, sid, role, content, mode, synthesized=False, call_ids=(), tokens_est=0,
                    require_session=False):
        """require_session=True: skip the write (return None) if the session row is
        gone — lets the webapp delete stay instant without a generation lock."""
        args = (sid, _now(), role, content, mode, int(synthesized), json.dumps(list(call_ids)), tokens_est)
        if require_session:
            cur = self.db.execute(
                "INSERT INTO messages(session_id, ts, role, content, mode, synthesized, call_ids, tokens_est) "
                "SELECT ?,?,?,?,?,?,?,? WHERE EXISTS(SELECT 1 FROM sessions WHERE id=?)", (*args, sid))
            self.db.commit()
            return cur.lastrowid if cur.rowcount else None
        cur = self.db.execute(
            "INSERT INTO messages(session_id, ts, role, content, mode, synthesized, call_ids, tokens_est) "
            "VALUES (?,?,?,?,?,?,?,?)", args)
        self.db.commit()
        return cur.lastrowid

    def session_exists(self, sid) -> bool:
        return self.db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone() is not None

    def link_calls(self, msg_id, call_ids):
        self.db.execute("UPDATE messages SET call_ids=? WHERE id=?", (json.dumps(list(call_ids)), msg_id))
        self.db.execute(f"UPDATE calls SET msg_id=? WHERE id IN ({','.join('?' * len(call_ids)) or 'NULL'})",
                        (msg_id, *call_ids))
        self.db.commit()

    def recent(self, sid, limit=20):
        rows = self.db.execute("SELECT * FROM messages WHERE session_id=? ORDER BY id DESC LIMIT ?",
                               (sid, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def count(self, sid):
        return self.db.execute("SELECT COUNT(*) FROM messages WHERE session_id=?", (sid,)).fetchone()[0]

    def rename_session(self, sid, new_name):
        """Rename a session. -> 'ok' | 'missing' | 'collision' | 'bad_name'."""
        new_name = (new_name or "").strip()
        if not new_name or len(new_name) > 80:
            return "bad_name"
        if not self.db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
            return "missing"
        if self.db.execute("SELECT 1 FROM sessions WHERE name=? AND id<>?",
                           (new_name, sid)).fetchone():
            return "collision"
        self.db.execute("UPDATE sessions SET name=? WHERE id=?", (new_name, sid))
        self.db.commit()
        return "ok"

    def delete_session(self, sid) -> bool:
        """Delete a session with its messages and calls. True if it existed.
        msgs_ad trigger keeps the FTS index in sync (prevents ghost matches
        when sqlite reuses a freed rowid). The sweep also reaps rows an
        in-flight generation may have raced in for already-missing sessions."""
        self.db.execute("DELETE FROM calls WHERE session_id=?", (sid,))
        self.db.execute("DELETE FROM messages WHERE session_id=?", (sid,))
        cur = self.db.execute("DELETE FROM sessions WHERE id=?", (sid,))
        self.db.execute("DELETE FROM messages WHERE session_id NOT IN (SELECT id FROM sessions)")
        self.db.execute("DELETE FROM calls WHERE session_id NOT IN (SELECT id FROM sessions)")
        self.db.commit()
        return cur.rowcount > 0

    # ---------------------------------------------------------------- calls
    def add_call(self, sid, purpose, subtask, reply, reasoning_tokens=None) -> int:
        raw = json.dumps(reply.raw, ensure_ascii=False)[:200000]
        cur = self.db.execute(
            "INSERT INTO calls(session_id, ts, purpose, subtask, prompt_tokens, completion_tokens, "
            "reasoning_tokens, finish, wall_s, tok_s, content, reasoning, raw_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, _now(), purpose, subtask, reply.prompt_tokens, reply.completion_tokens, reasoning_tokens,
             reply.finish, reply.wall_s, reply.tok_s, reply.content, reply.reasoning, raw))
        self.db.commit()
        return cur.lastrowid

    def calls_for(self, call_ids):
        if not call_ids:
            return []
        q = f"SELECT * FROM calls WHERE id IN ({','.join('?' * len(call_ids))}) ORDER BY id"
        return [dict(r) for r in self.db.execute(q, list(call_ids))]

    def call(self, cid):
        r = self.db.execute("SELECT * FROM calls WHERE id=?", (cid,)).fetchone()
        return dict(r) if r else None

    def reasoning_history(self, limit=30):
        return [r[0] for r in self.db.execute(
            "SELECT reasoning_tokens FROM calls WHERE reasoning_tokens IS NOT NULL ORDER BY id DESC LIMIT ?",
            (limit,))][::-1]

    # ------------------------------------------------------------- retrieval
    def search(self, query: str, sid=None, exclude_ids=(), limit=6):
        """Ranked lexical retrieval (BM25 via FTS5; LIKE-hit-count fallback). Returns message dicts
        with a 'score' (lower=better for bm25, normalized so higher=better here)."""
        words = keywords(query)
        if not words:
            return []
        excl = list(exclude_ids)
        scope, params = ("AND m.session_id=?", [sid]) if sid is not None else ("", [])
        notin = f"AND m.id NOT IN ({','.join('?' * len(excl))})" if excl else ""
        if self.fts:
            match = " OR ".join('"' + w.replace('"', "") + '"' for w in words)
            try:
                rows = self.db.execute(
                    f"SELECT m.*, bm25(msgs_fts) AS bm FROM msgs_fts JOIN messages m ON m.id=msgs_fts.rowid "
                    f"WHERE msgs_fts MATCH ? {scope} {notin} ORDER BY bm LIMIT ?",
                    [match, *params, *excl, limit]).fetchall()
                return [dict(r, score=-r["bm"]) for r in rows]
            except sqlite3.OperationalError:
                pass
        rows = self.db.execute(
            f"SELECT m.* FROM messages m WHERE 1=1 {scope.replace('AND', 'AND', 1)} {notin}",
            [*params, *excl]).fetchall()
        scored = []
        for r in rows:
            low = r["content"].lower()
            hit = sum(1 for w in words if w in low)
            if hit:
                scored.append(dict(r, score=float(hit)))
        scored.sort(key=lambda d: -d["score"])
        return scored[:limit]

    def close(self):
        self.db.close()


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")
