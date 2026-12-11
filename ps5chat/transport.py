"""Transports. A Reply is the normalized result of ONE inference call.

HttpTransport   host-side, direct to the PS5 (http://<LAN-IP>:8081/v1/chat/completions),
                streaming SSE or plain, with retry/backoff and exact failure classes.
BridgeTransport sandbox-side, goes through the file bridge (host_runner, backend
                ps5lm_standalone). Used to test the orchestrator live from the Hermes
                sandbox; it has no streaming and flattens (system,user) only.

Both enforce: one request in flight (the PS5 serves 1 slot), no cloud endpoints.
"""
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .netguard import check_url


class TransportError(Exception):
    """kind: refused | timeout | http | reset | overflow | protocol | busy"""

    def __init__(self, kind, msg, status=None, detail=None):
        super().__init__(f"{kind}: {msg}")
        self.kind, self.status, self.detail = kind, status, detail or {}


@dataclass
class Reply:
    content: str = ""
    reasoning: str = ""
    finish: str = "stop"           # stop | length | interrupted
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_chars: int | None = None
    wall_s: float = 0.0
    tok_s: float | None = None     # server-measured when available, else lower bound
    tok_s_source: str = ""
    cached_tokens: int | None = None
    raw: dict = field(default_factory=dict)   # original response (or reconstructed stream)
    attempts: int = 1
    error: str | None = None       # set when interrupted mid-stream


def _tok_s(timings, completion, wall):
    if isinstance(timings, dict) and timings.get("predicted_per_second"):
        return round(float(timings["predicted_per_second"]), 1), "server"
    if completion and wall:
        return round(completion / wall, 1), "lower-bound"
    return None, ""


class HttpTransport:
    def __init__(self, cfg, log=None):
        self.cfg = cfg
        self.base = check_url(cfg.base_url, cfg.allow_external)
        self.url = self.base + "/v1/chat/completions"
        self.lock = threading.Lock()
        self.log = log or (lambda *_: None)
        self._kwargs_ok = True      # chat_template_kwargs accepted? (learned on 400)

    # ---------------------------------------------------------------- health
    def health(self, timeout=5.0):
        try:
            with urllib.request.urlopen(self.base + "/health", timeout=timeout) as r:
                body = r.read().decode("utf-8", "replace")
                return {"ok": r.status == 200, "status": r.status, "body": body[:200]}
        except urllib.error.HTTPError as e:
            return {"ok": False, "status": e.code, "body": e.read().decode("utf-8", "replace")[:200]}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "status": None, "body": f"{type(e).__name__}: {e}"}

    def models(self, timeout=8.0):
        with urllib.request.urlopen(self.base + "/v1/models", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    # ------------------------------------------------------------------ chat
    def chat(self, messages, *, max_tokens, temperature=None, think=None, stream=False,
             on_content=None, on_reasoning=None, est_prompt_tokens=0, retries=None):
        """One generation, serialized. Retries refused/reset/503 with backoff; a mid-stream
        drop returns the partial text with finish='interrupted' (caller decides to continue)."""
        cfg = self.cfg
        retries = cfg.max_retries if retries is None else retries
        think = cfg.think if think is None else think
        with self.lock:
            attempt = 0
            while True:
                attempt += 1
                try:
                    rep = self._once(messages, max_tokens, temperature, think, stream,
                                     on_content, on_reasoning, est_prompt_tokens)
                    rep.attempts = attempt
                    return rep
                except TransportError as e:
                    retryable = e.kind in ("refused", "reset", "busy", "timeout_connect")
                    if not retryable or attempt > retries:
                        raise
                    wait = min(cfg.retry_max_wait_s, cfg.retry_base_s * (2 ** (attempt - 1)))
                    self.log(f"transport {e.kind} (attempt {attempt}/{retries + 1}); retry in {wait:.1f}s")
                    time.sleep(wait)

    def _body(self, messages, max_tokens, temperature, think, stream):
        body = {"model": self.cfg.model, "messages": messages, "max_tokens": int(max_tokens),
                "temperature": self.cfg.temperature if temperature is None else temperature,
                "stream": bool(stream)}
        if stream:
            body["stream_options"] = {"include_usage": True}
        if not think and self._kwargs_ok:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        return body

    def _once(self, messages, max_tokens, temperature, think, stream, on_content, on_reasoning,
              est_prompt_tokens):
        import http.client
        import urllib.parse
        body = self._body(messages, max_tokens, temperature, think, stream)
        u = urllib.parse.urlparse(self.url)
        # Silence before the first byte = prompt processing (~65 tok/s on this PS5) — scale it.
        read_to = max(self.cfg.min_read_timeout_s, est_prompt_tokens / 35.0 + 90.0)
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = cls(u.hostname, u.port or (443 if u.scheme == "https" else 80),
                   timeout=self.cfg.connect_timeout_s)
        t0 = time.monotonic()
        try:
            try:
                conn.connect()
            except ConnectionRefusedError:
                raise TransportError("refused", "connection refused (PS5LM server not listening)")
            except (socket.timeout, TimeoutError):
                raise TransportError("timeout_connect", f"no connection in {self.cfg.connect_timeout_s}s")
            except OSError as e:
                raise TransportError("refused", f"cannot connect: {e}")
            conn.sock.settimeout(read_to)
            try:
                conn.request("POST", u.path, body=json.dumps(body).encode(),
                             headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
            except (socket.timeout, TimeoutError):
                raise TransportError("timeout", f"no response within {read_to:.0f}s")
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError,
                    http.client.RemoteDisconnected) as e:
                raise TransportError("reset", f"{type(e).__name__}: {e}")
            if resp.status != 200:
                return self._http_error(resp.status, resp.read().decode("utf-8", "replace"),
                                        messages, max_tokens, temperature, think, stream,
                                        on_content, on_reasoning, est_prompt_tokens)
            if stream:
                return self._read_stream(resp, t0, on_content, on_reasoning)
            try:
                raw = resp.read().decode("utf-8", "replace")
            except (socket.timeout, TimeoutError):
                raise TransportError("timeout", f"no complete response within {read_to:.0f}s")
            except (ConnectionResetError, http.client.IncompleteRead) as e:
                raise TransportError("reset", f"{type(e).__name__}")
            try:
                return self._parse_full(json.loads(raw), time.monotonic() - t0)
            except json.JSONDecodeError:
                raise TransportError("protocol", "response was not JSON", detail={"body": raw[:300]})
        finally:
            conn.close()

    def _http_error(self, code, text, messages, max_tokens, temperature, think, stream, on_c, on_r, est):
        class e:  # noqa: N801 - tiny shim keeps the branches below readable
            pass
        e.code = code
        if e.code == 400 and self._kwargs_ok and not think and "context" not in text.lower():
            # server rejected chat_template_kwargs: remember, retry once without
            self._kwargs_ok = False
            self.log("server rejected chat_template_kwargs -> continuing without it")
            return self._once(messages, max_tokens, temperature, think, stream, on_c, on_r, est)
        if e.code == 400 and ("exceed" in text.lower() or "context" in text.lower()):
            det = {}
            try:
                err = json.loads(text).get("error", {})
                det = {"n_prompt_tokens": err.get("n_prompt_tokens"), "n_ctx": err.get("n_ctx")}
            except Exception:  # noqa: BLE001
                pass
            raise TransportError("overflow", "prompt exceeds context window", 400, det)
        if e.code in (503, 429):
            raise TransportError("busy", f"HTTP {e.code} (model loading or slot busy)", e.code)
        raise TransportError("http", f"HTTP {e.code}: {text[:200]}", e.code)

    def _parse_full(self, j, wall):
        ch = (j.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        u = j.get("usage") or {}
        ct = u.get("completion_tokens")
        ts, src = _tok_s(j.get("timings"), ct, wall)
        rc = msg.get("reasoning_content") or ""
        return Reply(content=msg.get("content") or "", reasoning=rc,
                     finish=ch.get("finish_reason") or "stop",
                     prompt_tokens=u.get("prompt_tokens"), completion_tokens=ct,
                     reasoning_chars=len(rc), wall_s=round(wall, 2), tok_s=ts, tok_s_source=src,
                     cached_tokens=(u.get("prompt_tokens_details") or {}).get("cached_tokens"),
                     raw=j)

    def _read_stream(self, resp, t0, on_content, on_reasoning):
        import http.client
        content, reasoning, finish, usage, timings = [], [], None, {}, None
        err = None
        try:
            for line in resp:
                line = line.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    j = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if j.get("usage"):
                    usage = j["usage"]
                if j.get("timings"):
                    timings = j["timings"]
                for ch in j.get("choices") or []:
                    d = ch.get("delta") or {}
                    if d.get("reasoning_content"):
                        reasoning.append(d["reasoning_content"])
                        if on_reasoning:
                            on_reasoning(d["reasoning_content"])
                    if d.get("content"):
                        content.append(d["content"])
                        if on_content:
                            on_content(d["content"])
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
        except (socket.timeout, TimeoutError):
            err = "read timeout"
        except (ConnectionResetError, ConnectionAbortedError, OSError, EOFError,
                http.client.HTTPException) as e:
            err = f"{type(e).__name__}: {e}"
        wall = time.monotonic() - t0
        if finish is None:     # stream ended without a finish chunk = interrupted
            finish, err = "interrupted", err or "stream ended before finish_reason"
        ct = usage.get("completion_tokens")
        ts, src = _tok_s(timings, ct, wall)
        c, r = "".join(content), "".join(reasoning)
        raw = {"reconstructed_from_stream": True, "content": c, "reasoning_content": r,
               "finish_reason": finish, "usage": usage, "timings": timings}
        return Reply(content=c, reasoning=r, finish=finish, prompt_tokens=usage.get("prompt_tokens"),
                     completion_tokens=ct, reasoning_chars=len(r), wall_s=round(wall, 2),
                     tok_s=ts, tok_s_source=src, raw=raw, error=err,
                     cached_tokens=(usage.get("prompt_tokens_details") or {}).get("cached_tokens"))


# --------------------------------------------------------------------------- bridge
class BridgeTransport:
    """File-bridge transport (sandbox). Needs host_runner restarted with ps5lm_standalone."""

    def __init__(self, cfg, log=None, deadline_s=290):
        import lmb  # project root on sys.path
        import bridge_client
        self.lmb, self.bc = lmb, bridge_client
        self.cfg, self.deadline_s = cfg, deadline_s
        self.base = "file-bridge"
        self.log = log or (lambda *_: None)
        self.lock = threading.Lock()

    def health(self, timeout=5.0):
        st = self.bc.status()
        return {"ok": True, "status": None, "body": json.dumps(st)}

    def chat(self, messages, *, max_tokens, temperature=None, think=None, stream=False,
             on_content=None, on_reasoning=None, est_prompt_tokens=0, retries=None):
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        user = "\n\n".join(m["content"] for m in messages if m["role"] != "system")
        opts = {"num_predict": int(max_tokens),
                "temperature": self.cfg.temperature if temperature is None else temperature,
                "think": bool(self.cfg.think if think is None else think)}
        if system:
            opts["system"] = system
        retries = 2 if retries is None else retries
        with self.lock:
            for attempt in range(1, retries + 2):
                req = self.lmb.build_request(self.cfg.model, user, options=opts, backend="ps5lm_standalone",
                                             deadline_s=self.deadline_s, suite="ps5chat")
                rid = self.bc.submit(req)
                try:
                    resp = self.bc.wait(rid, self.deadline_s)
                except self.bc.BridgeTimeout as e:
                    raise TransportError("timeout", str(e))
                if resp is None:
                    raise TransportError("protocol", f"runner rejected request {rid} (see quarantine/)")
                err = resp.get("error") or {}
                code, emsg = err.get("code", ""), err.get("message", "")
                u = resp.get("usage") or {}
                if resp["status"] in ("ok", "truncated"):
                    ec, ed = u.get("eval_count"), u.get("eval_duration_ms")
                    ts = round(ec * 1000.0 / ed, 1) if ec and ed else None
                    return Reply(content=resp.get("output", ""), reasoning="",
                                 finish="length" if resp.get("output_incomplete") else "stop",
                                 prompt_tokens=u.get("prompt_eval_count"), completion_tokens=ec,
                                 reasoning_chars=u.get("reasoning_chars"),
                                 wall_s=resp.get("runner_wall_s") or 0.0, tok_s=ts,
                                 tok_s_source="server" if ts else "", raw=resp, attempts=attempt)
                if code == "empty_response":   # reasoning ate the whole budget (finish=length)
                    return Reply(content="", finish="length", prompt_tokens=u.get("prompt_eval_count"),
                                 completion_tokens=u.get("eval_count"),
                                 reasoning_chars=u.get("reasoning_chars"),
                                 wall_s=resp.get("runner_wall_s") or 0.0, raw=resp, attempts=attempt)
                if code.endswith("_unreachable"):
                    if attempt <= retries:
                        time.sleep(self.cfg.retry_base_s * 2 ** (attempt - 1))
                        continue
                    raise TransportError("refused", emsg or code)
                if code.endswith("_http_error") and ("503" in emsg or "429" in emsg):
                    if attempt <= retries:
                        time.sleep(10)
                        continue
                    raise TransportError("busy", emsg)
                if code.endswith("_http_error") and "400" in emsg:
                    raise TransportError("overflow", emsg, 400, {})
                raise TransportError("http", f"{code}: {emsg}")
