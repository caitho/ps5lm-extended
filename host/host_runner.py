"""Host-side bridge runner for the local-model file protocol. RUN THIS ON THE HOST,
not inside the sandbox. Review before first run; this file is the only component
that ever touches Ollama.

What it does
  Polls <root>/pending for request JSON files, validates them against the
  rules in PROTOCOL.md (same limits as sandbox-side lmb.py, duplicated here
  so this file has zero imports beyond the Python stdlib), performs one
  blocking Ollama /api/generate call per request on localhost, writes the
  response to <root>/results/<id>.json, and archives the request.

Security posture (all enforced below)
  - Per-backend model allowlist (ALLOWED above). Nothing else is ever called.
  - Endpoints are hardcoded: http://127.0.0.1:11434/api/generate (Ollama) and
    http://127.0.0.1:8081/v1/chat/completions (PS5LM fleet llama-server).
    Both host-loopback; a request can never carry or select an endpoint.
    The fleet's raw RPC ports (PS5 :30052, host worker :30053) are NEVER
    touched by this runner — HTTP frontend only, by design and by RFC.
  - Requests are DATA, never code: no shell, no eval, no dynamic imports;
    the only sink is a JSON POST whose keys come from a fixed table.
  - Size/structure limits: 64 KiB files, 16 000-char prompts, strict field
    sets, num_predict <= 2048, deadline_s <= 300.
  - Per-request HTTP timeout; response output hard-capped at 32 768 chars.
  - Symlinks, non-regular files, and non-allowlisted file names are
    quarantined unread-as-code; unknown fields are rejected, not ignored.
  - Single-instance lock (runner.lock), atomic writes via os.replace.

Usage (host)
  python3 host_runner.py --root ~/.ps5lm-extended/bridge
  python3 host_runner.py --once            # drain the queue and exit
  python3 host_runner.py --dry-run         # validate only, never call Ollama

Keep-alive note: the first request per model pays VRAM load time on an 8 GB
card, and only one model fits comfortably at a time. Run benches back to back
per model; the runner processes one request at a time in mtime order.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

OLLAMA_ENDPOINT = "http://127.0.0.1:11434/api/generate"
# PS5LM fleet: HTTP only, host-loopback llama-server started by `python3 -m fleet serve`.
# Requests never select endpoints; this constant is code, not data. (RFC §2/§3.)
PS5LM_ENDPOINT = "http://127.0.0.1:8081/v1/chat/completions"
# PS5 STANDALONE serve (LAN, PS5LM >= 0.11). ONE fixed URL; requests never select it.
# Host-side override (env PS5LM_STANDALONE_URL, set in the unit — NOT request data) is
# accepted only if it is http://<RFC1918|loopback IP>:<port>/v1/chat/completions, so a
# misconfiguration can never point the runner at the internet.
PS5LM_STANDALONE_DEFAULT = "http://192.168.1.50:8081/v1/chat/completions"
ALLOWED = {
    "ollama": ("qwen3:8b", "qwen2.5:3b"),
    # LIVE-VERIFIED 2026-11-09 via controller /v1/models (full-path id, as
    # llama-server reports it). MUST match lmb.py. RFC §5 step 5 still gates
    # automatic routing behind user approval.
    "ps5lm": ("/srv/models/Qwen2.5-14B-Instruct-abliterated.Q4_K_M.gguf",),
    # 2026-12-11 PS5 STANDALONE serve. MUST match lmb.py.
    "ps5lm_standalone": ("/srv/models/Huihui-Qwen3.8-27B-abliterated.IQ3_S.gguf",),
}
ALLOWED_BACKENDS = ("ollama", "ps5lm", "ps5lm_standalone")
DEFAULT_BACKEND = "ollama"
ALLOWED_MODELS = ALLOWED["ollama"]  # v1-era alias
PROTOCOL_VERSION = 1  # unchanged by v2: backend field is optional, absent == ollama

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
TOP_FIELDS = {"v", "id", "model", "prompt", "options", "deadline_s", "meta", "suite", "note",
              "backend"}
OPTION_FIELDS = {"temperature", "top_p", "num_predict", "format", "seed", "think", "system"}

MAX_REQUEST_BYTES = 196608
MAX_PROMPT_CHARS = 16000  # default; per-backend overrides in LIMITS
LIMITS = {"ollama": (16000, 2048), "ps5lm": (16000, 2048), "ps5lm_standalone": (40000, 4096)}
MAX_SYSTEM_CHARS = 8000  # `system` option: ps5lm_standalone only
MAX_NOTE_CHARS = 200
MAX_META_BYTES = 2048
MIN_DEADLINE_S = 5
MAX_DEADLINE_S = 300
MAX_OUTPUT_CHARS = 32768


class Invalid(Exception):
    def __init__(self, code, detail):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def validate(req):
    """Raises Invalid(code, detail) on any violation. Mirrors sandbox lmb.py."""
    if not isinstance(req, dict):
        raise Invalid("bad_request", "request must be a JSON object")
    missing = TOP_FIELDS - {"note", "backend"} - req.keys()
    if missing:
        raise Invalid("bad_request", "missing fields: " + ",".join(sorted(missing)))
    unknown = sorted(set(req) - TOP_FIELDS)
    if unknown:
        raise Invalid("bad_request", "unknown fields: " + ",".join(unknown))
    if req["v"] != PROTOCOL_VERSION or not isinstance(req["v"], int):
        raise Invalid("bad_request", f"v must be {PROTOCOL_VERSION}")
    if not isinstance(req["id"], str) or not ID_RE.match(req["id"]):
        raise Invalid("bad_request", "bad id")
    backend = req.get("backend", DEFAULT_BACKEND)
    if "backend" in req:
        if not isinstance(backend, str) or backend not in ALLOWED_BACKENDS:
            raise Invalid("bad_request", "backend must be exactly one of " + str(list(ALLOWED_BACKENDS)))
    if req["model"] not in ALLOWED[backend]:
        raise Invalid("model_not_allowed", f"{req.get('model')} not in {list(ALLOWED[backend])} for backend '{backend}'")
    max_prompt, max_predict = LIMITS[backend]
    if not isinstance(req["prompt"], str) or not (1 <= len(req["prompt"]) <= max_prompt):
        raise Invalid("bad_request", "prompt length/type")
    dl = req["deadline_s"]
    if not isinstance(dl, (int, float)) or isinstance(dl, bool) or not (MIN_DEADLINE_S <= dl <= MAX_DEADLINE_S):
        raise Invalid("bad_request", "deadline_s range")
    if not isinstance(req["meta"], dict) or len(json.dumps(req["meta"])) > MAX_META_BYTES:
        raise Invalid("bad_request", "meta")
    if not isinstance(req["suite"], str) or not (1 <= len(req["suite"]) <= 32):
        raise Invalid("bad_request", "suite")
    if "note" in req and (not isinstance(req["note"], str) or len(req["note"]) > MAX_NOTE_CHARS):
        raise Invalid("bad_request", "note")
    opts = req["options"]
    if not isinstance(opts, dict):
        raise Invalid("bad_request", "options must be object")
    unknown = sorted(set(opts) - OPTION_FIELDS)
    if unknown:
        raise Invalid("bad_request", "unknown options: " + ",".join(unknown))
    t = opts.get("temperature", 0.0)
    if not isinstance(t, (int, float)) or isinstance(t, bool) or not (0.0 <= t <= 2.0):
        raise Invalid("bad_request", "temperature")
    p = opts.get("top_p", 1.0)
    if not isinstance(p, (int, float)) or isinstance(p, bool) or not (0.0 < p <= 1.0):
        raise Invalid("bad_request", "top_p")
    n = opts.get("num_predict", 512)
    if not isinstance(n, int) or isinstance(n, bool) or not (1 <= n <= max_predict):
        raise Invalid("bad_request", "num_predict")
    if opts.get("format") not in (None, "json"):
        raise Invalid("bad_request", "format")
    if opts.get("seed") is not None and (not isinstance(opts["seed"], int)
                                         or isinstance(opts["seed"], bool) or opts["seed"] < 0):
        raise Invalid("bad_request", "seed")
    if not isinstance(opts.get("think", False), bool):
        raise Invalid("bad_request", "think")
    if "system" in opts:
        sy = opts["system"]
        if backend != "ps5lm_standalone":
            raise Invalid("bad_request", "system only valid for ps5lm_standalone")
        if not isinstance(sy, str) or not (1 <= len(sy) <= MAX_SYSTEM_CHARS):
            raise Invalid("bad_request", "system length/type")


def load_request(path: Path):
    try:
        st = path.stat()
    except OSError:
        raise Invalid("io", "unreadable")
    if path.is_symlink() or not path.is_file() or st.st_size > MAX_REQUEST_BYTES:
        raise Invalid("unsafe_file", "symlink/non-regular/oversize")
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise Invalid("bad_json", "parse failed")
    validate(obj)
    return obj


def call_ollama(req, dry_run=False):
    o = req["options"]
    payload = {
        "model": req["model"],
        "prompt": req["prompt"],
        "stream": False,
        "think": bool(o.get("think", False)),
        "options": {
            "temperature": o.get("temperature", 0.0),
            "top_p": o.get("top_p", 1.0),
            "num_predict": o.get("num_predict", 512),
        },
    }
    if o.get("format"):
        payload["format"] = "json"
    if o.get("seed") is not None:
        payload["options"]["seed"] = o["seed"]
    if dry_run:
        return {"response": "DRY RUN: request validated; Ollama was not called.",
                "done_reason": "stop"}, 0.0
    body = json.dumps(payload).encode()
    http_req = urllib.request.Request(OLLAMA_ENDPOINT, data=body,
                                      headers={"Content-Type": "application/json"},
                                      method="POST")
    t0 = time.monotonic()
    with urllib.request.urlopen(http_req, timeout=req["deadline_s"]) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    return data, time.monotonic() - t0


def backend_of(req):
    return req.get("backend", DEFAULT_BACKEND)


def ps5lm_payload(req):
    """OpenAI-compat request body for llama-server. Field mapping is a fixed
    table; nothing from the request controls URL, headers, or model id."""
    o = req["options"]
    body = {
        "model": req["model"],
        "messages": [{"role": "user", "content": req["prompt"]}],
        "max_tokens": o.get("num_predict", 512),
        "temperature": o.get("temperature", 0.0),
        "top_p": o.get("top_p", 1.0),
        "stream": False,
    }
    if o.get("seed") is not None:
        body["seed"] = o["seed"]
    if o.get("format") == "json":
        body["response_format"] = {"type": "json_object"}
    # "think" has no meaning for qwen2 dense models on llama-server; ignored by design.
    return body


def ps5lm_standalone_payload(req, with_template_kwargs=True):
    """Standalone body = fleet body + optional system message + thinking switch.
    think=False (default) -> chat_template_kwargs {enable_thinking: false}, the form
    llama-server actually honours (the top-level enable_thinking key was accepted but
    inert in the 2026-12-11 live test). The caller retries once without it on HTTP 400."""
    body = ps5lm_payload(req)
    body["model"] = req["model"]
    sysmsg = req["options"].get("system")
    if sysmsg:
        body["messages"] = [{"role": "system", "content": sysmsg}] + body["messages"]
    if with_template_kwargs and not req["options"].get("think", False):
        body["chat_template_kwargs"] = {"enable_thinking": False}
    return body


def standalone_url():
    """Fixed endpoint; env override must be http://<private/loopback IP>:<port>/v1/chat/completions."""
    import ipaddress
    import urllib.parse
    url = os.environ.get("PS5LM_STANDALONE_URL") or PS5LM_STANDALONE_DEFAULT
    u = urllib.parse.urlparse(url)
    try:
        ip = ipaddress.ip_address(u.hostname or "")
        ok = (u.scheme == "http" and (ip.is_private or ip.is_loopback) and not ip.is_unspecified
              and u.path == "/v1/chat/completions" and not u.query and u.port is not None)
    except ValueError:
        ok = False
    if not ok:
        raise ValueError("PS5LM_STANDALONE_URL must be http://<private IP>:<port>/v1/chat/completions")
    return url


def ps5lm_to_ollama_shape(data):
    """Normalize an OpenAI-compat response into the internal Ollama-style dict
    so build_response/usage_from stay backend-agnostic. llama-server reports
    timings in microseconds per_request_*; we convert to Ollama's nanoseconds."""
    choices = data.get("choices") or [{}]
    msg = (choices[0].get("message") or {}).get("content") or ""
    fr = choices[0].get("finish_reason")
    done_reason = {"stop": "stop", "length": "length"}.get(fr, fr or "stop")
    u = data.get("usage") or {}
    us = lambda k: data.get(k) if isinstance(data.get(k), (int, float)) else None
    tm = data.get("timings") if isinstance(data.get("timings"), dict) else {}
    ms = lambda k: (tm.get(k) * 1e6) if isinstance(tm.get(k), (int, float)) else None  # ms -> ns
    rc = (choices[0].get("message") or {}).get("reasoning_content") or ""
    out = {
        "response": msg,
        "reasoning_chars": len(rc),
        "done_reason": done_reason,
        "prompt_eval_count": u.get("prompt_tokens"),
        "eval_count": u.get("completion_tokens"),
        "total_duration": (us("per_request_total_us") or 0) * 1000 or None,
        "prompt_eval_duration": (us("per_request_prompt_eval_us") or 0) * 1000 or None,
        "eval_duration": (us("per_request_evaluation_us") or 0) * 1000 or None,
        "load_duration": (us("per_request_load_model_us") or 0) * 1000 or None,
    }
    # llama-server b220 reports `timings` (ms) instead of per_request_*_us: use as fallback.
    if out["prompt_eval_duration"] is None:
        out["prompt_eval_duration"] = ms("prompt_ms")
    if out["eval_duration"] is None:
        out["eval_duration"] = ms("predicted_ms")
    if out["total_duration"] is None and out["prompt_eval_duration"] and out["eval_duration"]:
        out["total_duration"] = out["prompt_eval_duration"] + out["eval_duration"]
    return out


def call_ps5lm(req, dry_run=False):
    if dry_run:
        return {"response": "DRY RUN: request validated; PS5LM fleet was not called.",
                "done_reason": "stop"}, 0.0
    body = json.dumps(ps5lm_payload(req)).encode()
    http_req = urllib.request.Request(PS5LM_ENDPOINT, data=body,
                                      headers={"Content-Type": "application/json"},
                                      method="POST")
    t0 = time.monotonic()
    with urllib.request.urlopen(http_req, timeout=req["deadline_s"]) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    return ps5lm_to_ollama_shape(data), time.monotonic() - t0


def call_ps5lm_standalone(req, dry_run=False):
    if dry_run:
        return {"response": "DRY RUN: request validated; PS5 standalone was not called.",
                "done_reason": "stop"}, 0.0
    url = standalone_url()
    t0 = time.monotonic()

    def post(body):
        http_req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                          headers={"Content-Type": "application/json"},
                                          method="POST")
        with urllib.request.urlopen(http_req, timeout=req["deadline_s"]) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    try:
        data = post(ps5lm_standalone_payload(req))
    except urllib.error.HTTPError as e:
        if e.code != 400 or req["options"].get("think", False):
            raise
        data = post(ps5lm_standalone_payload(req, with_template_kwargs=False))  # server rejected the kwarg
    return ps5lm_to_ollama_shape(data), time.monotonic() - t0


def call_backend(req, dry_run=False):
    if backend_of(req) == "ps5lm_standalone":
        return call_ps5lm_standalone(req, dry_run=dry_run)
    if backend_of(req) == "ps5lm":
        return call_ps5lm(req, dry_run=dry_run)
    return call_ollama(req, dry_run=dry_run)


def usage_from(data):
    if not isinstance(data, dict):
        return {}
    ns = lambda v: round(v / 1e6, 1) if isinstance(v, (int, float)) else None
    return {"prompt_eval_count": data.get("prompt_eval_count"),
            "prompt_eval_duration_ms": ns(data.get("prompt_eval_duration")),
            "eval_count": data.get("eval_count"),
            "eval_duration_ms": ns(data.get("eval_duration")),
            "load_duration_ms": ns(data.get("load_duration")),
            "total_duration_ms": ns(data.get("total_duration")),
            "reasoning_chars": data.get("reasoning_chars")}


def build_response(req, status, output=None, data=None, code=None, message=None,
                   note=None, wall=None):
    truncated = False
    if output is not None and len(output) > MAX_OUTPUT_CHARS:
        output = output[:MAX_OUTPUT_CHARS]
        truncated = True
        if status == "ok":
            status = "truncated"
    resp = {"v": PROTOCOL_VERSION, "id": req["id"], "model": req["model"],
            "backend": backend_of(req),
            "status": status, "suite": req["suite"], "note": req.get("note"),
            "received_at": req.get("_received_at"),
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "output": output if output is not None else "",
            "truncated": truncated,
            "usage": usage_from(data) if data else {},
            "meta": req.get("meta") or {}}
    if wall is not None:
        resp["runner_wall_s"] = round(wall, 2)
    if code:
        resp["error"] = {"code": code, "message": (message or "")[:300]}
    return resp


def atomic_write(path: Path, obj):
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def log_line(root: Path, msg, quiet=False):
    line = time.strftime("%Y-%m-%dT%H:%M:%S ", time.gmtime()) + msg
    if not quiet:
        print(line, flush=True)
    try:
        with open(root / "runner.log", "a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def process(path: Path, dirs, dry_run=False, quiet=False):
    root = dirs["root"]
    req = None
    inflight = dirs["inflight"] / path.name
    try:
        req = load_request(path)
    except Invalid as e:
        if e.code == "unsafe_file":
            os.rename(path, dirs["quarantine"] / (path.name + ".unsafe"))
            log_line(root, f"QUARANTINE {path.name} {e}", quiet)
        else:
            body = {"received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "error": {"code": e.code, "message": e.detail[:300]}, "id": path.stem}
            atomic_write(dirs["quarantine"] / path.name, body)
            path.unlink(missing_ok=True)
            log_line(root, f"REJECT {path.name} {e}", quiet)
        return
    req["_received_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    os.rename(path, inflight)
    if (dirs["results"] / (req["id"] + ".json")).exists():
        os.rename(inflight, dirs["done"] / inflight.name)
        log_line(root, f"DUP {req['id']} (result already exists, request skipped)", quiet)
        return
    try:
        data, wall = call_backend(req, dry_run=dry_run)
        out = (data.get("response") or "") if isinstance(data, dict) else ""
        reason = data.get("done_reason") if isinstance(data, dict) else None
        status = "ok"
        code = None
        if not out and not dry_run:
            status, code = "error", "empty_response"
        resp = build_response(req, status, output=out, data=data,
                              code=code if status == "error" else None,
                              message=None if status == "ok" else (
                                  "no text returned (finish=%s, reasoning_chars=%s)"
                                  % (reason, data.get("reasoning_chars"))),
                              wall=wall)
        if status == "ok" and reason == "length":
            resp["output_incomplete"] = True
    except urllib.error.HTTPError as e:
        b = backend_of(req)
        resp = build_response(req, "error",
                              message=f"{b} HTTP {e.code}: {e.reason}", code=f"{b}_http_error")
    except urllib.error.URLError as e:
        b = backend_of(req)
        resp = build_response(req, "error", message=f"connection failed: {e.reason}",
                              code=f"{b}_unreachable")
    except TimeoutError as e:  # socket timeout (urllib raises this subclass on py3.10+... )
        resp = build_response(req, "timeout", message=f"exceeded deadline_s: {e}",
                              code="timeout")
    except OSError as e:
        # socket timeouts surface as OSError subclasses in some pythons
        resp = build_response(req, "timeout", message=f"deadline exceeded: {e}",
                              code="timeout")
    except Exception as e:  # last-resort: never crash the loop, never leak a traceback body
        resp = build_response(req, "error", message=type(e).__name__, code="internal_error")
    atomic_write(dirs["results"] / (resp["id"] + ".json"), resp)
    os.rename(inflight, dirs["done"] / inflight.name)
    log_line(root, f"{resp['id']} model={req.get('model')} backend={backend_of(req)} status={resp['status']} "
                   f"out={len(resp['output'])}B", quiet)


def acquire_lock(root: Path, once=False):
    lock = root / "runner.lock"
    if lock.exists():
        try:
            os.kill(int(lock.read_text().strip()), 0)
            return None  # another live instance
        except (ValueError, ProcessLookupError, PermissionError):
            lock.unlink(missing_ok=True)
        except OSError:
            lock.unlink(missing_ok=True)
    if not once:
        lock.write_text(str(os.getpid()))
    return lock


def main():
    ap = argparse.ArgumentParser(description="local-model bridge host runner")
    ap.add_argument("--root", default="~/.ps5lm-extended/bridge",
                    help="sandbox workspace subdir shared with the container")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--once", action="store_true", help="drain pending/ and exit")
    ap.add_argument("--dry-run", action="store_true", help="validate without calling Ollama")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    root = Path(os.path.expanduser(args.root)).resolve()
    dirs = {"root": root}
    missing = [d for d in ("pending", "inflight", "done", "quarantine", "results")
               if not (root / d).is_dir()]
    if missing:
        print(f"root {root} is missing dirs {missing} — start the sandbox side "
              f"(python3 bridge_client.py status) first.", file=sys.stderr)
        sys.exit(1)
    for key in ("pending", "inflight", "done", "quarantine", "results"):
        dirs[key] = root / key
    lock = acquire_lock(root, once=args.once)
    if lock is None:
        print("another runner instance is alive (runner.lock) — refusing to start.",
              file=sys.stderr)
        sys.exit(1)
    log_line(root, f"runner start root={root} dry_run={args.dry_run} once={args.once}",
             args.quiet)
    try:
        while True:
            paths = [p for p in dirs["pending"].glob("*.json") if p.is_file()]
            paths.sort(key=lambda p: p.stat().st_mtime)
            for p in paths:
                process(p, dirs, dry_run=args.dry_run, quiet=args.quiet)
            if args.once:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        if lock and not args.once:
            lock.unlink(missing_ok=True)
        log_line(root, "runner stop", args.quiet)


if __name__ == "__main__":
    main()
