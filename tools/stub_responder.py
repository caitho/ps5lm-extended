"""TEST-ONLY stub responder. Never point it at Ollama; it makes no network calls.

Mirrors the host runner's file protocol and directory flow but answers with
canned outputs, so the sandbox-side client, suites, and graders can be
exercised with no model present. Used by tests/test_all.py.

Canned answers are chosen so every grader kind passes, EXCEPT eval case r3,
which the stub deliberately answers wrong (10.0 instead of 9.2) to prove the
grader can detect failures.

Truncation-retry simulation (2026-11-06): for eval case r1, attempt 1
(meta.attempt == 1) the stub returns a verbose derivation cut off mid-way and
flags output_incomplete=true, exactly reproducing the qwen3:8b budget
artifact. run_evals must retry at a larger budget; attempt 2 then gets the
correct canned answer. So the e2e score stays 4/5 but the retry path is
exercised and verifiable in the evals JSONL (r1 row: retried=true,
passed=true).

Usage:
  LMB_ROOT=<dir> python3 tools/stub_responder.py [--once]
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import lmb  # noqa: E402

CANNED = {
    "r1": "84.5", "r2": "No.", "r3": "10.0",  # r3 deliberately wrong
    "r4": "42", "r5": "9",
    "t1": '{"tool": "weather_lookup", "args": {"city": "Berlin", "unit": "celsius"}}',
    "t2": '{"name": "Maria", "action": "print", "item": "labels"}',
    "t3": '{"steps": [{"tool": "copy", "args": {"src": "/workspace", "dst": "/workspace/backup"}},'
          ' {"tool": "verify", "args": {"path": "/workspace/backup"}},'
          ' {"tool": "list_files", "args": {"dir": "/workspace/backup"}}]}',
}
DEFAULT_OUTPUT = "OK"


R1_TRUNCATED = ("To find the average speed, use distance/time.\n"
                "Step 1: From 09:47 to 12:47 is 3 hours; subtract 28 minutes\n"
                "-> 2 hours 32 minutes.\n"
                "Step 2: 32 minutes = 32/60 hours = 0.5333 hours, so total = 2.5333\n"
                "Step 3: Use")  # cut mid-derivation; last number is 2.5333, not 84.5


def _simulated_failure(req):
    """TEST-ONLY transport-failure injection via env:
    LMB_STUB_PS5LM=down|503 and LMB_STUB_OLLAMA=down reproduce the runner's
    error-response shapes (codes/messages identical to host_runner.build_response)
    so fallback + health classification can be exercised offline."""
    b = req.get("backend", "ollama")
    sim = os.environ.get(f"LMB_STUB_{b.upper()}", "ok")
    if sim == "ok":
        return None
    if sim == "down":
        err = {"code": f"{b}_unreachable",
               "message": "connection failed: [Errno 111] Connection refused"}
    elif sim == "503":
        err = {"code": f"{b}_http_error", "message": f"{b} HTTP 503: Service Unavailable"}
    else:
        return None
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return {"v": lmb.PROTOCOL_VERSION, "id": req["id"], "model": req["model"],
            "backend": b, "status": "error", "suite": req["suite"],
            "note": req.get("note"), "received_at": now, "finished_at": now,
            "output": "", "truncated": False, "usage": {},
            "meta": req.get("meta") or {}, "error": err, "stub": True}


def respond(req):
    fail = _simulated_failure(req)
    if fail:
        return fail
    case = (req.get("meta") or {}).get("case", "")
    attempt = (req.get("meta") or {}).get("attempt", 1)
    incomplete = False
    if req.get("suite") == "eval" and case == "r1" and attempt == 1:
        output, incomplete = R1_TRUNCATED, True   # simulate the budget artifact
    elif req.get("suite") == "eval" and case in CANNED:
        output = CANNED[case]
    elif req.get("suite") == "bench" and case == "list64":
        output = "\n".join(f"{i}- plausible{i}" for i in range(1, 65))
    elif req.get("suite") == "bench" and case == "list128":
        output = "\n".join(f"{i}- thing{i}" for i in range(1, 129))
    else:
        output = DEFAULT_OUTPUT
    fake_ms = 40 + 8 * len(output) // 100
    n_tok = max(1, len(output) // 4)
    resp = {
        "v": lmb.PROTOCOL_VERSION, "id": req["id"], "model": req["model"],
        "status": "ok", "suite": req["suite"], "note": req.get("note"),
        "received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "output": output, "truncated": False,
        "usage": {"prompt_eval_count": len(req["prompt"]) // 4,
                  "prompt_eval_duration_ms": 25.0,
                  "eval_count": n_tok, "eval_duration_ms": float(fake_ms),
                  "load_duration_ms": 50.0, "total_duration_ms": float(fake_ms + 75)},
        "meta": req.get("meta") or {},
        "stub": True,
    }
    if incomplete:
        resp["output_incomplete"] = True
    return resp


def sweep_once():
    handled = 0
    for path in sorted(lmb.PENDING.glob("*.json"), key=lambda p: p.stat().st_mtime):
        try:
            st = path.stat()
            if not (path.is_file() and not path.is_symlink()
                    and st.st_size <= lmb.MAX_REQUEST_BYTES):
                os.rename(path, lmb.QUARANTINE / (path.name + ".unsafe"))
                continue
            req = lmb.read_json(path)
        except (json.JSONDecodeError, OSError):
            os.rename(path, lmb.QUARANTINE / path.name)
            continue
        inflight = lmb.INFLIGHT / path.name
        os.rename(path, inflight)
        handled += 1
        if req.get("v") != lmb.PROTOCOL_VERSION:
            lmb.atomic_write_json(lmb.QUARANTINE / path.name, req)
            inflight.unlink()
            continue
        time.sleep(0.05)
        lmb.atomic_write_json(lmb.RESULTS / (req["id"] + ".json"), respond(req))
        os.rename(inflight, lmb.DONE / path.name)
    return handled


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--interval", type=float, default=0.3)
    ap.add_argument("--idle-exit", type=float, default=0.0,
                    help="exit after this many seconds with an empty queue (0 = never)")
    args = ap.parse_args()
    if args.once:
        while sweep_once():
            pass
        return
    idle = 0.0
    while True:
        if sweep_once():
            idle = 0.0
        else:
            idle += args.interval
            if args.idle_exit and idle >= args.idle_exit:
                return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
