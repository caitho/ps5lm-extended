#!/usr/bin/env python3
"""WEBAPP SMOKE — host/webapp/server.py routes, run INSIDE the sandbox.

Pattern (see local-model-bridge skill): bind the real server on sandbox loopback
against a seeded PS5CHAT_HOME; PS5CHAT_URL points at a DEAD loopback port so
transport touches no LAN and errors are instant (connection refused). Covers:
static serving, sessions list/create/detail, DELETE + rename routes (all
verdicts incl. 404/409/400), SSE error termination on /api/chat, and the
generation-lock interplay (delete returns after acquiring the lock).

  python3 tests/test_webapp.py   -> "WEBAPP: N passed, 0 failed"
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

P, F = [0], [0]


class FlakyBackend(BaseHTTPRequestHandler):
    """POST /v1/chat/completions: sleep N sec (simulated generation) then 500.
    HTTP 500 -> TransportError kind='http' which is NOT retryable, so the
    webapp fails fast and deterministically after the sleep window.
    mode='stream': answers with real SSE deltas every 0.4 s for up to 20 s so
    mid-generation cancellation can be tested end-to-end."""
    sleep_s = 0.0
    mode = "fail500"

    def do_POST(self):
        cls = type(self)
        if cls.mode == "stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                for _ in range(50):
                    self.wfile.write(b'data: {"choices":[{"delta":{"content":"tok "}}]}\n\n')
                    self.wfile.flush()
                    time.sleep(0.4)
                self.wfile.write(b'data: [DONE]\n\n')
            except Exception:
                pass
            return
        time.sleep(cls.sleep_s)
        body = b'{"error":"boom"}'
        self.send_response(500)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # /v1/models health -> 501 -> 'down'
        self.send_error(501)

    def log_message(self, *a):
        pass


def start_backend(sleep_s):
    type_s = type("H", (FlakyBackend,), {"sleep_s": sleep_s})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), type_s)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1], type_s


def check(label, cond):
    P[0] += bool(cond)
    F[0] += not cond
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")


def req(base, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, method=method)
    if data:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def jreq(base, method, path, body=None):
    code, raw = req(base, method, path, body)
    try:
        return code, json.loads(raw)
    except Exception:
        return code, {"_raw": raw}


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    tmp = Path(tempfile.mkdtemp(prefix="webapp-smoke-"))
    web_port = free_port()
    _be_srv, be_port, be_type = start_backend(0.0)
    env = dict(os.environ, PS5CHAT_HOME=str(tmp), PS5CHAT_URL=f"http://127.0.0.1:{be_port}")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "host" / "webapp" / "server.py"), "--port", str(web_port)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, cwd=str(ROOT))
    # wait for the bind line (stdout is line-buffered via pipe -> read with timeout)
    import threading
    ready = [False]

    def reader():
        for _ in range(40):
            if proc.poll() is not None:
                return
            time.sleep(0.25)
            try:
                code, _ = req(f"http://127.0.0.1:{web_port}", "GET", "/api/sessions")
                if code == 200:
                    ready[0] = True
                    return
            except Exception:
                pass

    threading.Thread(target=reader, daemon=True).start()
    deadline = time.time() + 15
    while time.time() < deadline and not ready[0]:
        time.sleep(0.2)
    if not ready[0]:
        proc.kill()
        print("WEBAPP: server did not come up")
        sys.exit(1)
    base = f"http://127.0.0.1:{web_port}"
    try:
        # ---- static ----
        code, raw = req(base, "GET", "/")
        check("GET / serves index (200 + sessions nav)", code == 200 and 'id="sessions"' in raw)
        code, raw = req(base, "GET", "/app.js")
        check("GET /app.js 200 js", code == 200 and "function" in raw)
        code, raw = req(base, "GET", "/style.css")
        check("GET /style.css 200 css", code == 200 and "{" in raw)

        # ---- UI logic harness (node + fake DOM) when node is available ----
        import shutil as _sh
        import subprocess as _sp
        node = _sh.which("node")
        if node:
            r = _sp.run([node, str(ROOT / "tests" / "webapp_dom_harness.js"),
                         str(ROOT / "host" / "webapp" / "static" / "app.js")],
                        capture_output=True, text=True, timeout=60)
            check("UI logic harness (dom_harness) passes", r.returncode == 0)
            if r.returncode:
                print(r.stdout[-1500:], r.stderr[-500:])
        else:
            print("  [skip] node not on PATH — UI logic harness not run")

        # ---- sessions create/list ----
        code, j = jreq(base, "POST", "/api/sessions", {"name": "s-one"})
        sid1 = j.get("id")
        check("create named session -> id", code == 200 and isinstance(sid1, int))
        code, j = jreq(base, "POST", "/api/sessions", {})
        sid2 = j.get("id")
        code, j = jreq(base, "GET", "/api/sessions")
        names = {s["name"] for s in j.get("sessions", [])}
        check("list shows both + auto web- name", code == 200 and "s-one" in names
              and any(n.startswith("web-") for n in names))

        # ---- seed a message directly in the shared store, then detail ----
        from ps5chat.store import Store
        st = Store(tmp / "ps5chat.db")
        st.add_message(sid1, "user", "hello there", "web-direct")
        st.add_message(sid1, "assistant", "general program", "web-direct")
        st.close()
        code, j = jreq(base, "GET", f"/api/sessions/{sid1}")
        check("detail returns 2 messages w/ roles",
              code == 200 and [m["role"] for m in j.get("messages", [])] == ["user", "assistant"])
        code, j = jreq(base, "GET", "/api/sessions/abc")
        check("detail bad id -> 400", code == 400)
        code, j = jreq(base, "GET", "/api/sessions/424242")
        check("detail missing -> 404", code == 404)

        # ---- rename verdicts ----
        code, j = jreq(base, "POST", f"/api/sessions/{sid1}/rename", {"name": "Renamed"})
        check("rename ok echoes name", code == 200 and j.get("name") == "Renamed")
        code, j = jreq(base, "POST", f"/api/sessions/{sid2}/rename", {"name": "Renamed"})
        check("rename collision -> 409", code == 409)
        code, j = jreq(base, "POST", f"/api/sessions/{sid1}/rename", {"name": "  "})
        check("rename empty -> 400", code == 400)
        code, j = jreq(base, "POST", f"/api/sessions/{sid1}/rename", {"name": "x" * 81})
        check("rename >80 -> 400", code == 400)
        code, j = jreq(base, "POST", "/api/sessions/424242/rename", {"name": "nope"})
        check("rename missing -> 404", code == 404)
        code, j = jreq(base, "POST", f"/api/sessions/{sid1}/rename", {"note": 1})
        check("rename without name -> 400", code == 400)

        # ---- delete ----
        code, j = jreq(base, "DELETE", f"/api/sessions/{sid1}")
        check("delete ok echoes id", code == 200 and j.get("deleted") == sid1)
        code, j = jreq(base, "DELETE", f"/api/sessions/{sid1}")
        check("delete again -> 404", code == 404)
        code, j = jreq(base, "GET", f"/api/sessions/{sid1}")
        check("detail after delete -> 404", code == 404)
        code, j = jreq(base, "DELETE", "/api/sessions/zzz")
        check("delete bad id -> 400", code == 400)
        st = Store(tmp / "ps5chat.db")
        check("messages cascade-gone", st.recent(sid1, 10) == [])
        st.close()

        # ---- /api/status: fast 'down' on a broken backend, no crash ----
        t0 = time.time()
        code, j = jreq(base, "GET", "/api/status")
        check("status down + model field (backend 501)",
              code == 200 and j.get("ps5") == "down" and "model" in j
              and time.time() - t0 < 10)

        # ---- /api/chat: SSE opens then carries an error event (backend 500) ----
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(base + "/api/chat",
                                           data=json.dumps({"session": sid2, "text": "hi",
                                                            "mode": "direct"}).encode(),
                                           method="POST"), timeout=20) as resp:
                raw = resp.read().decode("utf-8", "replace")
            events = [l[6:] for l in raw.splitlines() if l.startswith("data: ")]
            kinds = [json.loads(e) for e in events]
            check("chat SSE terminates with error event",
                  any("error" in k for k in kinds) and not any(k.get("done") for k in kinds))
        except Exception as e:
            check(f"chat SSE terminates with error event (exc {type(e).__name__})", False)
        code, j = jreq(base, "POST", "/api/chat", {"session": sid2, "text": "  ", "mode": "direct"})
        check("chat empty text -> 400", code == 400)
        code, j = jreq(base, "POST", "/api/chat", {"session": "x", "text": "hi"})
        check("chat bad session -> 400", code == 400)
        code, j = jreq(base, "POST", "/api/chat", {"session": sid2, "text": "hi", "mode": "nope"})
        check("chat bad mode -> 400", code == 400)

        # ---- delete DURING a live generation: must be instant + not resurrect ----
        code, j = jreq(base, "POST", "/api/sessions", {"name": "busychat"})
        sidb = j.get("id")
        be_type.sleep_s = 3.0  # backend now stalls 3s before failing the chat
        chat_out = {}

        def slow_chat():
            try:
                with urllib.request.urlopen(
                        urllib.request.Request(base + "/api/chat",
                                               data=json.dumps({"session": sidb, "text": "hi",
                                                               "mode": "direct"}).encode(),
                                               method="POST"), timeout=25) as r:
                    chat_out["raw"] = r.read().decode("utf-8", "replace")
            except Exception as e:
                chat_out["exc"] = repr(e)

        th = threading.Thread(target=slow_chat)
        th.start()
        time.sleep(0.7)  # generation is in flight (worker inside STATE.lock)
        t0 = time.time()
        code, j = jreq(base, "GET", f"/api/sessions/{sidb}")  # warm-up: exists
        check("busy session visible before delete", code == 200)
        code, j = jreq(base, "DELETE", f"/api/sessions/{sidb}")
        dt = time.time() - t0
        check("delete during generation: instant 200", code == 200 and dt < 1.0)
        th.join(30)
        be_type.sleep_s = 0.0
        raw = chat_out.get("raw", "")
        check("busy chat ends with SSE error, never a done event",
              "error" in raw and '"done": true' not in raw)
        code, j = jreq(base, "GET", "/api/sessions")
        check("deleted-busy session not resurrected by late writer",
              all(s["id"] != sidb for s in j.get("sessions", [])))

        # ---- unknown paths + method ----
        code, j = jreq(base, "GET", "/api/nope")
        check("unknown api -> 404", code == 404)
        code, j = jreq(base, "DELETE", "/api/status")
        check("DELETE on non-session -> 404", code == 404)

        # ---- 409 race rail: rename to existing via direct store while server up ----
        code, j = jreq(base, "POST", f"/api/sessions/{sid2}/rename", {"name": "Second"})
        check("final delete of survivor",
              jreq(base, "DELETE", f"/api/sessions/{sid2}")[0] == 200 and code == 200)
        code, j = jreq(base, "GET", "/api/sessions")
        check("all smoke sessions gone", all(s["name"] not in ("Renamed", "Second")
                                             for s in j.get("sessions", [])))

        # ---- stop mid-generation: server-side abort + nothing persisted ----
        code, j = jreq(base, "POST", "/api/sessions", {"name": "stopchat"})
        sids = j.get("id")
        be_type.mode = "stream"
        sout = {}

        def chat_for_stop():
            try:
                with urllib.request.urlopen(
                        urllib.request.Request(base + "/api/chat",
                                               data=json.dumps({"session": sids, "text": "hi",
                                                               "mode": "direct"}).encode(),
                                               method="POST"), timeout=30) as r:
                    sout["raw"] = r.read().decode("utf-8", "replace")
            except Exception as e:
                sout["exc"] = repr(e)

        th = threading.Thread(target=chat_for_stop)
        th.start()
        time.sleep(1.2)  # ~2 deltas delivered, still generating
        code, j = jreq(base, "POST", "/api/chat/stop")
        check("stop while busy -> stopping:true", code == 200 and j.get("stopping") is True)
        th.join(30)
        be_type.mode = "fail500"
        check("stopped stream ends with 'stopped by user' and deltas preceded it",
              "stopped by user" in sout.get("raw", "") and '"delta"' in sout.get("raw", ""))
        code, j = jreq(base, "GET", f"/api/sessions/{sids}")
        check("nothing persisted after stop", code == 200 and j.get("messages") == [])
        code, j = jreq(base, "POST", "/api/chat/stop")
        check("stop while idle -> stopping:false", code == 200 and j.get("stopping") is False)
        code, j = jreq(base, "POST", "/api/sessions", {"name": "poststop"})
        sidp = j.get("id")
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(base + "/api/chat",
                                           data=json.dumps({"session": sidp, "text": "hi",
                                                           "mode": "direct"}).encode(),
                                           method="POST"), timeout=20) as r:
                raw2 = r.read().decode("utf-8", "replace")
            check("stale stop flag does not poison the next chat",
                  "error" in raw2 and "stopped by user" not in raw2)
        except Exception:
            check("stale stop flag does not poison the next chat", False)
        jreq(base, "DELETE", f"/api/sessions/{sids}")
        jreq(base, "DELETE", f"/api/sessions/{sidp}")

        # ---- QoL sprint 2: search / pin / clear / stats / export / delete-all ----
        code, j = jreq(base, "POST", "/api/sessions", {"name": "qsearch"})
        sidq = j.get("id")
        st = Store(tmp / "ps5chat.db")
        midq = st.add_message(sidq, "user", "quokka facts zebraism 42", "web-direct")
        st.close()
        code, j = jreq(base, "GET", f"/api/sessions/{sidq}")
        check("detail entries carry message id",
              code == 200 and j.get("messages", [{}])[0].get("id") == midq)
        code, j = jreq(base, "GET", "/api/search?q=zebraism")
        hit = [r for r in j.get("results", []) if r["session_id"] == sidq]
        check("search finds seeded text",
              code == 200 and hit and hit[0]["session_name"] == "qsearch"
              and hit[0]["msg_id"] == midq and "zebraism" in hit[0]["snippet"])
        check("search without q -> 400", jreq(base, "GET", "/api/search")[0] == 400)
        check("search unrelated -> empty",
              jreq(base, "GET", "/api/search?q=zzzqqqnever")[1].get("results") == [])
        code, j = jreq(base, "POST", f"/api/sessions/{sidq}/pin", {"pinned": True})
        check("pin ok echoes pinned=1", code == 200 and j.get("pinned") == 1)
        code, j = jreq(base, "GET", "/api/sessions")
        check("pinned sorts first + flag in payload",
              code == 200 and j["sessions"][0]["id"] == sidq and j["sessions"][0]["pinned"] == 1)
        check("pin missing -> 404",
              jreq(base, "POST", "/api/sessions/424242/pin", {"pinned": True})[0] == 404)
        code, j = jreq(base, "POST", f"/api/sessions/{sidq}/clear")
        check("clear returns count", code == 200 and j.get("cleared", 0) >= 1)
        code, j = jreq(base, "GET", f"/api/sessions/{sidq}")
        check("cleared chat survives, messages gone", code == 200 and j.get("messages") == [])
        check("clear missing -> 404", jreq(base, "POST", "/api/sessions/424242/clear")[0] == 404)
        check("search after clear -> empty (FTS synced)",
              jreq(base, "GET", "/api/search?q=zebraism")[1].get("results") == [])
        code, j = jreq(base, "GET", "/api/stats")
        check("stats shape", code == 200 and
              all(k in j for k in ("sessions", "messages", "calls", "avg_tok_s")))
        code, j = jreq(base, "GET", "/api/export")
        check("export dumps sessions with messages",
              code == 200 and isinstance(j.get("sessions"), list)
              and any(s["name"] == "qsearch" for s in j["sessions"]))
        code, j = jreq(base, "POST", "/api/sessions/delete-all")
        check("delete-all removes all", code == 200 and j.get("deleted", 0) >= 1)
        code, j = jreq(base, "GET", "/api/sessions")
        check("list empty after delete-all", j.get("sessions") == [])
        code, j = jreq(base, "POST", "/api/sessions/delete-all")
        check("delete-all on empty is fine", code == 200 and j.get("deleted") == 0)

        # ---- import round-trip (restore from export JSON) ----
        code, j = jreq(base, "POST", "/api/sessions", {"name": "keepme"})
        sidk = j.get("id")
        st = Store(tmp / "ps5chat.db")
        st.add_message(sidk, "user", "durable question zebra", "web-direct")
        st.add_message(sidk, "assistant", "durable answer", "web-direct")
        st.close()
        code, exp = jreq(base, "GET", "/api/export")
        check("export pre-import has keepme",
              code == 200 and any(x["name"] == "keepme" for x in exp.get("sessions", [])))
        jreq(base, "POST", "/api/sessions/delete-all")
        check("empty before import",
              jreq(base, "GET", "/api/sessions")[1].get("sessions") == [])
        code, j = jreq(base, "POST", "/api/import", exp)
        sess0 = (j.get("sessions") or [{}])[0]
        check("import restores chats + counts",
              code == 200 and j.get("imported") >= 1 and sess0.get("messages") == 2)
        code, j = jreq(base, "GET", "/api/sessions/%s" % sess0.get("id"))
        imp = j.get("messages", [])
        check("imported content + ts preserved",
              len(imp) == 2 and imp[0]["content"] == "durable question zebra" and imp[0]["ts"])
        code, j = jreq(base, "POST", "/api/import", exp)
        nm2 = (j.get("sessions") or [{}])[0].get("name", "")
        check("import name collision -> suffix", code == 200 and nm2.endswith("(2)"))
        check("imported text is searchable (FTS insert trigger)",
              bool(jreq(base, "GET", "/api/search?q=zebra")[1].get("results")))
        check("import garbage -> 400", jreq(base, "POST", "/api/import", {"nope": 1})[0] == 400)
        jreq(base, "POST", "/api/sessions/delete-all")

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    print(f"WEBAPP: {P[0]} passed, {F[0]} failed")
    sys.exit(1 if F[0] else 0)


if __name__ == "__main__":
    main()
