"""lmb — shared constants, validation, and file plumbing for the local-model bridge.

Used by the sandbox-side client and test tooling. The host runner
(host/host_runner.py) is deliberately standalone and carries its own copy of
these rules; PROTOCOL.md is the contract between them. Stdlib only.
"""
import json
import os
import re
import time
from pathlib import Path

ROOT = Path(os.environ.get("LMB_ROOT") or Path(__file__).resolve().parent)
PENDING = ROOT / "pending"
INFLIGHT = ROOT / "inflight"
DONE = ROOT / "done"
QUARANTINE = ROOT / "quarantine"
RESULTS = ROOT / "results"
RUNNER_LOG = ROOT / "runner.log"

DIRS = [PENDING, INFLIGHT, DONE, QUARANTINE, RESULTS]
for _d in DIRS:
    _d.mkdir(parents=True, exist_ok=True)

PROTOCOL_VERSION = 1  # stays 1; PROTOCOL v2 (2026-11-09) adds the optional backend field

ALLOWED = {
    "ollama": ("qwen3:8b", "qwen2.5:3b"),
    # LIVE-VERIFIED 2026-11-09: llama-server /v1/models reports the full model
    # path as the id (user-confirmed; fleet answered real inference through it).
    # Exact pins only — no wildcards, ever. Keep mirrored in host_runner.py.
    "ps5lm": ("/srv/models/Qwen2.5-14B-Instruct-abliterated.Q4_K_M.gguf",),
    # 2026-12-11 PS5 STANDALONE serve (http://192.168.1.50:8081, endpoint fixed in
    # host_runner.py, never selectable by a request). Id read from /v1/models.
    "ps5lm_standalone": ("/srv/models/Huihui-Qwen3.8-27B-abliterated.IQ3_S.gguf",),
}
ALLOWED_BACKENDS = ("ollama", "ps5lm", "ps5lm_standalone")
ALLOWED_MODELS = ALLOWED["ollama"]  # v1-era alias; use ALLOWED[backend]
DEFAULT_BACKEND = "ollama"

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
TOP_FIELDS = {"v", "id", "model", "prompt", "options", "deadline_s", "meta", "suite", "note",
              "backend"}
OPTION_FIELDS = {"temperature", "top_p", "num_predict", "format", "seed", "think", "system"}

MAX_REQUEST_BYTES = 196608
MAX_PROMPT_CHARS = 16000  # default; per-backend overrides in LIMITS
# per-backend (max prompt chars, max num_predict). 16384-token window at ~3 chars/token
# => ~40k chars is the most a standalone prompt can ever usefully carry.
LIMITS = {"ollama": (16000, 2048), "ps5lm": (16000, 2048), "ps5lm_standalone": (40000, 4096)}
MAX_SYSTEM_CHARS = 8000  # `system` option: ps5lm_standalone only
MAX_NOTE_CHARS = 200
MAX_META_BYTES = 2048
MIN_DEADLINE_S = 5
MAX_DEADLINE_S = 300


def validate_request(req):
    """Return (ok, error_code, detail). Mirrors the host runner exactly."""
    if not isinstance(req, dict):
        return False, "bad_request", "request must be a JSON object"
    missing = TOP_FIELDS - {"note", "backend"} - req.keys()
    if missing:
        return False, "bad_request", "missing fields: " + ",".join(sorted(missing))
    unknown = sorted(set(req) - TOP_FIELDS)
    if unknown:
        return False, "bad_request", "unknown fields: " + ",".join(unknown)
    if req["v"] != PROTOCOL_VERSION or not isinstance(req["v"], int):
        return False, "bad_request", f"v must be {PROTOCOL_VERSION}"
    if not isinstance(req["id"], str) or not ID_RE.match(req["id"]):
        return False, "bad_request", "id must match ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
    # PROTOCOL v2: backend is OPTIONAL; absent == "ollama". Present must be an
    # EXACT, case-sensitive member of ALLOWED_BACKENDS; nothing else is code.
    backend = req.get("backend", DEFAULT_BACKEND)
    if "backend" in req:
        if not isinstance(backend, str) or backend not in ALLOWED_BACKENDS:
            return False, "bad_request", "backend must be exactly one of " + str(list(ALLOWED_BACKENDS))
    if req["model"] not in ALLOWED[backend]:
        return False, "model_not_allowed", f"model must be one of {list(ALLOWED[backend])} for backend '{backend}'"
    max_prompt, max_predict = LIMITS[backend]
    if not isinstance(req["prompt"], str) or not (1 <= len(req["prompt"]) <= max_prompt):
        return False, "bad_request", f"prompt must be a string of 1..{max_prompt} chars"
    dl = req["deadline_s"]
    if not isinstance(dl, (int, float)) or isinstance(dl, bool) or not (MIN_DEADLINE_S <= dl <= MAX_DEADLINE_S):
        return False, "bad_request", f"deadline_s must be a number in {MIN_DEADLINE_S}..{MAX_DEADLINE_S}"
    if not isinstance(req["meta"], dict):
        return False, "bad_request", "meta must be an object"
    if len(json.dumps(req["meta"])) > MAX_META_BYTES:
        return False, "bad_request", "meta too large"
    if not isinstance(req["suite"], str) or not (1 <= len(req["suite"]) <= 32):
        return False, "bad_request", "suite must be a string of 1..32 chars"
    if "note" in req and (not isinstance(req["note"], str) or len(req["note"]) > MAX_NOTE_CHARS):
        return False, "bad_request", f"note must be a string <= {MAX_NOTE_CHARS} chars"
    opts = req["options"]
    if not isinstance(opts, dict):
        return False, "bad_request", "options must be an object"
    unknown = sorted(set(opts) - OPTION_FIELDS)
    if unknown:
        return False, "bad_request", "unknown option keys: " + ",".join(unknown)
    t = opts.get("temperature", 0.0)
    if not isinstance(t, (int, float)) or isinstance(t, bool) or not (0.0 <= t <= 2.0):
        return False, "bad_request", "temperature must be a number in 0..2"
    p = opts.get("top_p", 1.0)
    if not isinstance(p, (int, float)) or isinstance(p, bool) or not (0.0 < p <= 1.0):
        return False, "bad_request", "top_p must be a number in (0..1]"
    n = opts.get("num_predict", 512)
    if not isinstance(n, int) or isinstance(n, bool) or not (1 <= n <= max_predict):
        return False, "bad_request", f"num_predict must be an int in 1..{max_predict}"
    f = opts.get("format")
    if f is not None and f != "json":
        return False, "bad_request", "format must be null or 'json'"
    s = opts.get("seed")
    if s is not None and (not isinstance(s, int) or isinstance(s, bool) or s < 0):
        return False, "bad_request", "seed must be a non-negative int or null"
    th = opts.get("think", False)
    if not isinstance(th, bool):
        return False, "bad_request", "think must be a boolean"
    if "system" in opts:
        sy = opts["system"]
        if backend != "ps5lm_standalone":
            return False, "bad_request", "options.system is only valid for backend ps5lm_standalone"
        if not isinstance(sy, str) or not (1 <= len(sy) <= MAX_SYSTEM_CHARS):
            return False, "bad_request", f"system must be a string of 1..{MAX_SYSTEM_CHARS} chars"
    return True, None, None


def new_id(prefix="req"):
    return f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(3).hex()}"


def build_request(model, prompt, *, rid=None, options=None, deadline_s=120,
                  meta=None, suite="adhoc", note=None, backend=None):
    req = {
        "v": PROTOCOL_VERSION,
        "id": rid or new_id(suite),
        "model": model,
        "prompt": prompt,
        "options": options or {},
        "deadline_s": deadline_s,
        "meta": meta or {},
        "suite": suite,
    }
    if backend is not None:
        req["backend"] = backend
    if note:
        req["note"] = note
    ok, code, detail = validate_request(req)
    if not ok:
        raise ValueError(f"invalid request: {code}: {detail}")
    return req


def atomic_write_json(path: Path, obj):
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def default_poll():
    return float(os.environ.get("LMB_POLL", "1.0"))
