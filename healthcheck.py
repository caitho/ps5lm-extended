"""healthcheck.py — sandbox-side backend health probes via the bridge.

The exec sandbox has zero network egress, so "health check" here means: fire
ONE tiny real request per backend through the file bridge and classify the
runner's answer. That is strictly end-to-end truth (queue + runner + backend
+ model all had to work) — no host-side bind or extra protocol needed.

Statuses (per backend):
  READY     a probe answered status=ok
  LOADING   ps5lm HTTP 503 instantly = controller up, model still loading
            (known cold-boot signature; retry in ~35 s, do NOT fall back)
  DOWN      *_unreachable (connection refused / no listener)
  DEGRADED  probe timed out or runner rejected/other error
  UNKNOWN   no probe yet and no fresh cache

results/health.json is written atomically after every check so other tools
(ai-status, the fallback logic in bridge_client) can read the last known
state without paying for probes.

CLI:
  python3 healthcheck.py check                  # probe all three backends (10-60 s)
  python3 healthcheck.py check ps5lm_standalone # single backend, one tiny request
  python3 healthcheck.py show                   # cached state only, no traffic
"""
import json
import sys
import time

import lmb
import router

PROBE_PROMPT = "Reply with exactly: PONG"
PROBE_TOKENS = 8
HEALTH_FILE = lmb.RESULTS / "health.json"

# transient-loading signature: runner reports ps5lm HTTP 503
def _classify(resp):
    if resp is None:
        return "DEGRADED"            # quarantined/rejected — queue alive, request bad
    if resp.get("status") == "ok":
        return "READY"
    err = resp.get("error") or {}
    code = err.get("code", "")
    msg = err.get("message", "")
    if code.endswith("_unreachable"):
        return "DOWN"
    if code.endswith("_http_error") and "503" in msg:
        return "LOADING"
    if resp.get("status") == "timeout":
        return "DEGRADED"
    return "DEGRADED"


def probe_backend(backend, deadline_s=60):
    """One tiny real request against `backend` ('ollama', 'ps5lm' or 'ps5lm_standalone')."""
    import bridge_client
    if backend == "ps5lm":
        model, b = router.PS5LM_MODEL, "ps5lm"
    elif backend == "ps5lm_standalone":
        model, b = router.PS5_STANDALONE_MODEL, "ps5lm_standalone"
    else:
        model, b = "qwen2.5:3b", "ollama"
    req = lmb.build_request(model, PROBE_PROMPT, options={"num_predict": PROBE_TOKENS},
                            backend=b, deadline_s=deadline_s, suite="health")
    rid = bridge_client.submit(req)
    try:
        resp = bridge_client.wait(rid, deadline_s)
    except bridge_client.BridgeTimeout:
        return "DEGRADED", {"id": rid, "note": "bridge timeout — runner down?"}
    return _classify(resp), {"id": rid,
                             "error": (resp or {}).get("error"),
                             "status": (resp or {}).get("status")}


def check_all(backends=("ollama", "ps5lm", "ps5lm_standalone")):
    out = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "backends": {}}
    for b in backends:
        state, detail = probe_backend(b)
        out["backends"][b] = {"state": state, **detail}
        print(f"{b}: {state}  ({detail.get('error') or detail.get('status') or 'ok'})")
    tmp = HEALTH_FILE.with_name("health.json.tmp")
    tmp.write_text(json.dumps(out, indent=1))
    tmp.replace(HEALTH_FILE)
    return out


def load_cached(max_age_s=900):
    """Last known health, or None if missing/stale."""
    try:
        h = json.loads(HEALTH_FILE.read_text())
        age = time.time() - time.mktime(time.strptime(h["ts"], "%Y-%m-%dT%H:%M:%SZ"))
        if age > max_age_s:
            return None
        return h
    except (OSError, ValueError, KeyError):
        return None


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "show":
        h = load_cached()
        print(json.dumps(h or {"backends": "UNKNOWN (no fresh cache — run check)"}, indent=2))
        sys.exit(0 if h else 1)
    else:
        only = sys.argv[2] if len(sys.argv) > 2 else None
        check_all((only,) if only else ("ollama", "ps5lm", "ps5lm_standalone"))


if __name__ == "__main__":
    main()
