"""ps5chat local web UI — backend HTTP server (stdlib only)."""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from typing import Any, Callable, Optional
from urllib.parse import parse_qs

# ---------------------------------------------------------------------------
# Path bootstrap
# ---------------------------------------------------------------------------
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from ps5chat.config import Config, home_dir  # noqa: E402
from ps5chat.netguard import check_url  # noqa: E402,F401
from ps5chat.transport import HttpTransport, TransportError  # noqa: E402
from ps5chat.store import Store  # noqa: E402
from ps5chat.orchestrator import Orchestrator  # noqa: E402

# ---------------------------------------------------------------------------
# Module-level state (set in main before serve_forever)
# ---------------------------------------------------------------------------
STATE: Optional["AppState"] = None


class Cancelled(Exception):
    """Raised inside generation callbacks when /api/chat/stop was pressed.
    Deliberately NOT a subclass of TransportError/OSError so it sails through
    the transport retry ladder and the orchestrator's failure handling and
    aborts the whole generation without saving a partial answer."""


class AppState:
    """Holds all shared server state."""

    def __init__(self) -> None:
        self.cfg = Config.load()
        self.store = Store(home_dir() / "ps5chat.db")
        self.transport = HttpTransport(self.cfg)
        self.orchestrator = Orchestrator(self.cfg, self.transport, self.store)
        self.lock = threading.Lock()
        self.cancel = threading.Event()  # set by /api/chat/stop mid-generation
        self.last_tok_s: Optional[float] = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _json(handler: BaseHTTPRequestHandler, code: int, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _error(handler: BaseHTTPRequestHandler, code: int, message: str) -> None:
    _json(handler, code, {"error": message})


def _sse(handler: BaseHTTPRequestHandler, work: Callable[[Queue], None]) -> None:
    """
    SSE plumbing per rule 4.
    - work(q) runs in a worker thread, pushing dicts into q.
    - Handler loop writes "data: <json>\n\n" lines, flushes.
    - Sentinel None ends the stream.
    - Client disconnect ends quietly.
    """
    q: Queue = Queue()

    def worker() -> None:
        try:
            work(q)
        finally:
            q.put(None)

    t = threading.Thread(target=worker, daemon=True)
    t.start()

    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Cache-Control", "no-cache")
    handler.end_headers()

    while True:
        item = q.get()
        if item is None:
            break
        line = "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"
        try:
            handler.wfile.write(line.encode("utf-8"))
            handler.wfile.flush()
        except Exception:
            break  # client disconnected — end quietly


def _read_body(handler: BaseHTTPRequestHandler, max_bytes: int = 65536) -> bytes:
    length = int(handler.headers.get("Content-Length", 0))
    if length > max_bytes:
        return b""
    return handler.rfile.read(length)


def _parse_json(body: bytes) -> Optional[dict]:
    try:
        return json.loads(body.decode("utf-8"))
    except Exception:
        return None


def _model_basename(model: str) -> str:
    """Return the basename of the model identifier."""
    return model.rsplit("/", 1)[-1] if "/" in model else model


def _health_status() -> tuple[str, Optional[int]]:
    """Return (ps5_state, http_status)."""
    try:
        h = STATE.transport.health(timeout=5)
        if h.get("ok"):
            return "up", h.get("status")
        status = h.get("status")
        if status in (503, 429):
            return "loading", status
        return "down", status
    except Exception:
        return "down", None


def _last_tok_s() -> Optional[float]:
    """Return tok_s of most recent call row, or STATE.last_tok_s."""
    try:
        sessions = STATE.store.sessions()
        for s in sessions:
            msgs = STATE.store.recent(s["id"], limit=1)
            if msgs:
                m = msgs[-1]
                if m.get("role") == "assistant":
                    try:
                        ids = json.loads(m.get("call_ids") or "[]")
                    except (TypeError, ValueError):
                        ids = []
                    calls = STATE.store.calls_for(ids)
                    if calls:
                        row = calls[-1]
                        tok_s = row.get("tok_s")
                        if tok_s is not None:
                            return float(tok_s)
    except Exception:
        pass
    return STATE.last_tok_s


# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    _code: Any = "-"  # default before _log() records the status
    # Silence default logging; we log method+path+status only.
    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("%s %s %s\n" % (self.command, self.path, self._code))

    def _log(self, code: int) -> None:
        self._code = code
        sys.stderr.write("%s %s %d\n" % (self.command, self.path, code))

    # ---- GET ----
    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]

        if path == "/":
            self._serve_static("index.html")
            return
        if path == "/app.js":
            self._serve_static("app.js")
            return
        if path == "/style.css":
            self._serve_static("style.css")
            return
        if path == "/api/status":
            self._api_status()
            return
        if path == "/api/sessions":
            self._api_sessions_list()
            return
        if path == "/api/search":
            self._api_search()
            return
        if path == "/api/stats":
            self._log(200)
            _json(self, 200, STATE.store.stats())
            return
        if path == "/api/export":
            self._log(200)
            _json(self, 200, {"app": "ps5chat-web", "sessions": STATE.store.export_all()})
            return
        if path.startswith("/api/sessions/"):
            self._api_session_detail(path)
            return
        self._log(404)
        _error(self, 404, "not found")

    # ---- POST ----
    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]

        if path == "/api/sessions":
            self._api_sessions_create()
            return
        if path == "/api/sessions/delete-all":
            self._api_sessions_delete_all()
            return
        if path == "/api/chat":
            self._api_chat()
            return
        if path == "/api/chat/stop":
            STATE.cancel.set()
            self._log(200)
            _json(self, 200, {"stopping": STATE.lock.locked()})
            return
        if path == "/api/import":
            self._api_import()
            return
        if path.startswith("/api/sessions/") and path.endswith("/rename"):
            self._api_session_rename(path)
            return
        if path.startswith("/api/sessions/") and path.endswith("/pin"):
            self._api_session_pin(path)
            return
        if path.startswith("/api/sessions/") and path.endswith("/clear"):
            self._api_session_clear(path)
            return
        self._log(404)
        _error(self, 404, "not found")

    # ---- DELETE ----
    def do_DELETE(self) -> None:
        path = self.path.split("?", 1)[0]

        if path.startswith("/api/sessions/"):
            self._api_session_delete(path)
            return
        self._log(404)
        _error(self, 404, "not found")

    @staticmethod
    def _session_sid(path: str) -> Optional[int]:
        """/api/sessions/<id>[/<action>] -> int id (action suffixes stripped)."""
        tail = path[len("/api/sessions/"):]
        for suf in ("/rename", "/pin", "/clear"):
            if tail.endswith(suf):
                tail = tail[: -len(suf)]
        try:
            return int(tail)
        except ValueError:
            return None

    # ---- static file serving ----
    def _serve_static(self, filename: str) -> None:
        static_dir = Path(__file__).resolve().parent / "static"
        fpath = static_dir / filename
        if not fpath.is_file():
            self._log(404)
            _error(self, 404, "not found")
            return
        data = fpath.read_bytes()
        ctype = "text/html" if filename.endswith(".html") else (
            "application/javascript" if filename.endswith(".js") else "text/css"
        )
        self.send_response(200)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self._log(200)

    # ---- /api/status ----
    def _api_status(self) -> None:
        ps5, http = _health_status()
        busy = STATE.lock.locked()
        last = _last_tok_s()
        payload = {
            "ps5": ps5,
            "http": http,
            "model": _model_basename(STATE.cfg.model),
            "busy": busy,
            "last_tok_s": last,
        }
        self._log(200)
        _json(self, 200, payload)

    # ---- /api/sessions (list) ----
    def _api_sessions_list(self) -> None:
        sessions = STATE.store.sessions()
        self._log(200)
        _json(self, 200, {"sessions": sessions})

    # ---- /api/sessions/<id> ----
    def _api_session_detail(self, path: str) -> None:
        parts = path.rsplit("/", 1)
        if len(parts) != 2:
            self._log(400)
            _error(self, 400, "bad path")
            return
        try:
            sid = int(parts[1])
        except ValueError:
            self._log(400)
            _error(self, 400, "session id must be an integer")
            return
        try:
            sessions = STATE.store.sessions()
            name = None
            for s in sessions:
                if s["id"] == sid:
                    name = s["name"]
                    break
            if name is None:
                self._log(404)
                _error(self, 404, "session not found")
                return
            msgs = STATE.store.recent(sid, limit=1000)
            out = []
            for m in msgs:
                entry = {
                    "id": m.get("id"),
                    "role": m.get("role", ""),
                    "content": m.get("content", ""),
                    "ts": m.get("ts", ""),
                    "synthesized": bool(m.get("synthesized", False)),
                    "mode": (m.get("mode") or "").replace("web-", "") or None,
                }
                if m.get("role") == "assistant":
                    try:
                        ids = json.loads(m.get("call_ids") or "[]")
                    except (TypeError, ValueError):
                        ids = []
                    calls = STATE.store.calls_for(ids)
                    if calls:
                        entry["usage"] = {
                            "prompt": sum(c.get("prompt_tokens") or 0 for c in calls),
                            "completion": sum(c.get("completion_tokens") or 0 for c in calls),
                            "reasoning": sum(c.get("reasoning_tokens") or 0 for c in calls),
                        }
                        speeds = [c["tok_s"] for c in calls if c.get("tok_s")]
                        entry["tok_s"] = round(sum(speeds) / len(speeds), 1) if speeds else None
                out.append(entry)
            self._log(200)
            _json(self, 200, {"name": name, "messages": out})
        except Exception as exc:
            self._log(500)
            _error(self, 500, "internal: %s" % type(exc).__name__)

    # ---- POST /api/sessions ----
    def _api_sessions_create(self) -> None:
        body = _read_body(self)
        data = _parse_json(body)
        if data is None:
            self._log(400)
            _error(self, 400, "invalid JSON")
            return
        name = data.get("name")
        if name is None or not isinstance(name, str) or not name.strip():
            name = "web-" + datetime.now().strftime("%Y%m%d-%H%M%S")
        else:
            name = name.strip()
        try:
            sid = STATE.store.session(name, mode="direct")
            self._log(200)
            _json(self, 200, {"id": sid})
        except Exception as exc:
            self._log(500)
            _error(self, 500, "internal: %s" % type(exc).__name__)

    # ---- DELETE /api/sessions/<id> ----
    def _api_session_delete(self, path: str) -> None:
        sid = self._session_sid(path)
        if sid is None:
            self._log(400)
            _error(self, 400, "session id must be an integer")
            return
        # No generation lock: mutations stay instant; add_message(require_session)
        # below makes late persistence after a delete a safe no-op.
        try:
            deleted = STATE.store.delete_session(sid)
        except Exception as exc:
            self._log(500)
            _error(self, 500, "internal: %s" % type(exc).__name__)
            return
        if not deleted:
            self._log(404)
            _error(self, 404, "session not found")
            return
        self._log(200)
        _json(self, 200, {"deleted": sid})

    # ---- POST /api/sessions/<id>/rename ----
    def _api_session_rename(self, path: str) -> None:
        sid = self._session_sid(path)
        if sid is None:
            self._log(400)
            _error(self, 400, "session id must be an integer")
            return
        data = _parse_json(_read_body(self))
        if not isinstance(data, dict) or not isinstance(data.get("name"), str):
            self._log(400)
            _error(self, 400, "body needs a string 'name'")
            return
        name = data["name"].strip()
        try:
            verdict = STATE.store.rename_session(sid, name)
        except Exception as exc:
            self._log(500)
            _error(self, 500, "internal: %s" % type(exc).__name__)
            return
        if verdict == "ok":
            self._log(200)
            _json(self, 200, {"id": sid, "name": name})
        elif verdict == "missing":
            self._log(404)
            _error(self, 404, "session not found")
        elif verdict == "collision":
            self._log(409)
            _error(self, 409, "name already exists")
        else:  # bad_name
            self._log(400)
            _error(self, 400, "name must be 1..80 characters")

    # ---- GET /api/search?q= ----
    def _api_search(self) -> None:
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        params = {k: v[0] for k, v in parse_qs(query).items()}
        q = (params.get("q") or "").strip()
        if not q:
            self._log(400)
            _error(self, 400, "missing q")
            return
        try:
            rows = STATE.store.search(q, limit=30)
            names = {s["id"]: s["name"] for s in STATE.store.sessions()}
            out = [{
                "session_id": r["session_id"],
                "session_name": names.get(r["session_id"], "Session %s" % r["session_id"]),
                "msg_id": r["id"], "role": r["role"], "ts": r["ts"],
                "snippet": (r["content"] or "")[:160],
            } for r in rows if r["session_id"] in names]
            self._log(200)
            _json(self, 200, {"query": q, "results": out})
        except Exception as exc:
            self._log(500)
            _error(self, 500, "internal: %s" % type(exc).__name__)

    # ---- POST /api/sessions/<id>/pin ----
    def _api_session_pin(self, path: str) -> None:
        sid = self._session_sid(path)
        if sid is None:
            self._log(400)
            _error(self, 400, "session id must be an integer")
            return
        data = _parse_json(_read_body(self))
        pinned = bool(data.get("pinned")) if isinstance(data, dict) else True
        try:
            verdict = STATE.store.set_pinned(sid, pinned)
        except Exception as exc:
            self._log(500)
            _error(self, 500, "internal: %s" % type(exc).__name__)
            return
        if verdict != "ok":
            self._log(404)
            _error(self, 404, "session not found")
            return
        self._log(200)
        _json(self, 200, {"id": sid, "pinned": int(pinned)})

    # ---- POST /api/sessions/<id>/clear ----
    def _api_session_clear(self, path: str) -> None:
        sid = self._session_sid(path)
        if sid is None:
            self._log(400)
            _error(self, 400, "session id must be an integer")
            return
        try:
            n = STATE.store.clear_session(sid)
        except Exception as exc:
            self._log(500)
            _error(self, 500, "internal: %s" % type(exc).__name__)
            return
        if n < 0:
            self._log(404)
            _error(self, 404, "session not found")
            return
        self._log(200)
        _json(self, 200, {"id": sid, "cleared": n})

    # ---- POST /api/sessions/delete-all ----
    def _api_sessions_delete_all(self) -> None:
        try:
            n = STATE.store.delete_all_sessions()
        except Exception as exc:
            self._log(500)
            _error(self, 500, "internal: %s" % type(exc).__name__)
            return
        self._log(200)
        _json(self, 200, {"deleted": n})

    # ---- POST /api/import (restore an /api/export JSON) ----
    def _api_import(self) -> None:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            self._log(400)
            _error(self, 400, "empty body")
            return
        if length > 16_000_000:
            self._log(413)
            _error(self, 413, "backup too large (max 16 MB)")
            return
        data = _parse_json(self.rfile.read(length))
        if not isinstance(data, dict) or not isinstance(data.get("sessions"), list) \
                or not data["sessions"]:
            self._log(400)
            _error(self, 400, "body must be an /api/export JSON with 'sessions'")
            return
        try:
            results = []
            for sess in data["sessions"][:2000]:
                if not isinstance(sess, dict) or not isinstance(sess.get("messages"), list):
                    continue
                sid, final_name, n = STATE.store.import_session(
                    sess.get("name") or "imported", sess["messages"][:20000])
                results.append({"id": sid, "name": final_name, "messages": n})
        except Exception as exc:
            self._log(500)
            _error(self, 500, "internal: %s" % type(exc).__name__)
            return
        self._log(200)
        _json(self, 200, {"imported": len(results), "sessions": results})

    # ---- POST /api/chat ----
    def _api_chat(self) -> None:
        body = _read_body(self)
        data = _parse_json(body)
        if data is None:
            self._log(400)
            _error(self, 400, "invalid JSON")
            return

        session = data.get("session")
        text = data.get("text")
        mode = data.get("mode", "direct")

        if not isinstance(session, int):
            self._log(400)
            _error(self, 400, "missing or invalid 'session'")
            return
        if not isinstance(text, str) or not text.strip():
            self._log(400)
            _error(self, 400, "missing or invalid 'text'")
            return
        if len(text) > 30000:
            self._log(400)
            _error(self, 400, "text too long (max 30000)")
            return
        if mode not in ("direct", "extended"):
            self._log(400)
            _error(self, 400, "mode must be 'direct' or 'extended'")
            return

        # Acquire the generation lock (FIFO via threading.Lock)
        STATE.lock.acquire()
        STATE.cancel.clear()  # fresh generation: drop any stale stop flag
        try:
            self._run_chat(session, text, mode)
        except TransportError as exc:
            detail = getattr(exc, "detail", str(exc))
            self._log(502)
            _error(self, 502, "PS5 unreachable or busy: %s" % detail)
        except Exception as exc:
            self._log(500)
            _error(self, 500, "internal: %s" % type(exc).__name__)
        finally:
            STATE.lock.release()

    def _run_chat(self, sid: int, text: str, mode: str) -> None:
        """Execute the chat and stream SSE events."""
        q: Queue = Queue()

        def push(event: dict) -> None:
            q.put(event)

        def work(qq: Queue) -> None:
            try:
                if mode == "direct":
                    self._chat_direct(sid, text, qq)
                else:
                    self._chat_extended(sid, text, qq)
            except Cancelled:
                qq.put({"error": "stopped by user"})
            except TransportError as exc:
                detail = getattr(exc, "detail", str(exc))
                qq.put({"error": "PS5 unreachable or busy: %s" % detail})
            except Exception as exc:
                qq.put({"error": "internal: %s" % type(exc).__name__})

        _sse(self, work)
        self._log(200)

    def _chat_direct(self, sid: int, text: str, q: Queue) -> None:
        """DIRECT mode: pack history, stream via tr.chat."""
        msgs, dropped = STATE.orchestrator.direct_messages(sid, text)
        max_tokens = getattr(STATE.cfg, "direct_max_tokens", 1024)

        def on_content(chunk: str) -> None:
            if STATE.cancel.is_set():
                raise Cancelled()
            q.put({"delta": chunk})

        rep = STATE.transport.chat(
            msgs,
            max_tokens=max_tokens,
            temperature=STATE.cfg.temperature,
            think=STATE.cfg.think,
            stream=True,
            on_content=on_content,
            est_prompt_tokens=0,
        )

        # Save user + assistant messages (skipped if the chat was deleted
        # while the PS5 was answering — see require_session in Store)
        if not STATE.store.session_exists(sid):
            q.put({"error": "chat was deleted while the PS5 was answering"})
            return
        STATE.store.add_message(sid, "user", text, "web-direct", require_session=True)
        amid = STATE.store.add_message(
            sid, "assistant", rep.content, "web-direct",
            tokens_est=rep.prompt_tokens or 0, require_session=True)
        if amid is None:
            q.put({"error": "chat was deleted while the PS5 was answering"})
            return

        usage = {
            "prompt": rep.prompt_tokens,
            "completion": rep.completion_tokens,
            "reasoning": None,
        }
        tok_s = rep.tok_s
        if tok_s is not None:
            STATE.last_tok_s = tok_s

        q.put({
            "done": True,
            "mode": "direct",
            "synthesized": False,
            "usage": usage,
            "tok_s": tok_s,
            "wall_s": rep.wall_s,
        })

    def _chat_extended(self, sid: int, text: str, q: Queue) -> None:
        """EXTENDED mode: orch.ask; progress callback -> SSE status events."""

        def on_content(chunk: str) -> None:
            if STATE.cancel.is_set():
                raise Cancelled()
            q.put({"delta": chunk})

        def progress(step: str) -> None:
            if STATE.cancel.is_set():
                raise Cancelled()
            q.put({"status": step})

        # the generation lock guarantees only one ask() runs at a time, so
        # swapping the orchestrator's per-request callbacks here is safe
        STATE.orchestrator.progress = progress
        ans = STATE.orchestrator.ask(sid, text, on_content=on_content)

        # Save messages + link the physical calls (audit trail); skipped if the
        # chat was deleted mid-generation (require_session).
        STATE.store.add_message(sid, "user", text, "web-extended", require_session=True)
        mid = STATE.store.add_message(
            sid, "assistant", ans.text, "web-extended",
            synthesized=ans.synthesized,
            call_ids=ans.call_ids,
            tokens_est=ans.stats.get("completion_tokens") or 0,
            require_session=True,
        )
        if mid is not None:
            STATE.store.link_calls(mid, ans.call_ids)

        stats = ans.stats
        tok_s = stats.get("tok_s")
        if tok_s is not None:
            STATE.last_tok_s = tok_s

        q.put({
            "done": True,
            "mode": "extended",
            "synthesized": ans.synthesized,
            "text": ans.text,  # fallback render if no deltas reached the client
            "usage": {
                "prompt": stats.get("prompt_tokens"),
                "completion": stats.get("completion_tokens"),
                "reasoning": stats.get("reasoning_tokens"),
            },
            "tok_s": tok_s,
            "wall_s": stats.get("wall_s"),
        })


def main() -> None:
    """Entry point: parse args, build state, serve."""
    parser = argparse.ArgumentParser(description="ps5chat local web UI")
    parser.add_argument("--port", type=int, default=8765, help="Port to bind (default 8765)")
    args = parser.parse_args()

    global STATE
    STATE = AppState()

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print("ps5chat web on http://127.0.0.1:%d" % args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
