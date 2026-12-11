"""Sandbox-side client for the local-model bridge.

Submits request JSON into pending/ and polls results/ for the matching
response. The host runner (host/host_runner.py, run by the user) does the
actual Ollama call. Stdlib only.

CLI examples (run from this directory):
  python3 bridge_client.py ask qwen2.5:3b "Explain TCP in two sentences."
  python3 bridge_client.py ask qwen3:8b --format json "Emit {\"ok\": true}" -n 64
  python3 bridge_client.py send request.json
  python3 bridge_client.py status
"""
import argparse
import json
import os
import sys
import time

import lmb
import router


class BridgeTimeout(Exception):
    pass


def submit(req):
    path = lmb.PENDING / (req["id"] + ".json")
    if path.exists() or (lmb.RESULTS / (req["id"] + ".json")).exists():
        raise FileExistsError(f"request id already present: {req['id']}")
    lmb.atomic_write_json(path, req)
    return req["id"]


def wait(rid, deadline_s, poll=None, grace=15.0):
    """Wait for the runner to deliver results/<rid>.json.

    Returns the response dict, or None if the runner rejected the request
    (quarantined; check with status()). Raises BridgeTimeout if nothing
    arrives before deadline_s + grace seconds.
    """
    poll = poll if poll is not None else lmb.default_poll()
    timeout = deadline_s + grace
    if timeout > 900:
        timeout = 900
    t0 = time.monotonic()
    while True:
        rpath = lmb.RESULTS / (rid + ".json")
        if rpath.exists():
            try:
                return lmb.read_json(rpath)
            except json.JSONDecodeError:
                pass  # atomic writes mean this should be momentary at worst
        if (lmb.QUARANTINE / (rid + ".json")).exists():
            return None
        if time.monotonic() - t0 > timeout:
            raise BridgeTimeout(
                f"no response for {rid} after {timeout:.0f}s — is the host runner running?")
        time.sleep(poll)


def ask(model, prompt, **kw):
    req = lmb.build_request(model, prompt, **kw)
    rid = submit(req)
    return req["id"], wait(rid, req["deadline_s"])


def resolve_for_send(spec, backend=None):
    """Alias/direct-id resolution shared by ask CLI and ask_routed.
    Raises router.BackendDisabled / router.UnknownModel (caller exits 3)."""
    model, b = spec, backend
    if spec not in lmb.ALLOWED["ollama"] + lmb.ALLOWED["ps5lm"] + lmb.ALLOWED["ps5lm_standalone"]:
        model, backend_id, _, _ = router.resolve(spec)
        if backend_id != "ollama-bridge":
            b = backend_id
    if b is None:
        for name in ("ps5lm", "ps5lm_standalone"):
            if model in lmb.ALLOWED[name]:
                b = name
    return model, b


def _err(resp):
    return (resp or {}).get("error") or {}


def _is_loading(resp):
    e = _err(resp)
    return e.get("code", "").endswith("_http_error") and "503" in e.get("message", "")


def _is_unreachable(resp):
    return _err(resp).get("code") in router.FALLBACK_TRIGGER_CODES


def ask_routed(spec, prompt, *, options=None, backend=None, deadline_s=120,
               suite="adhoc", fallback=True, quiet=False):
    """Health-aware routed ask: resolve -> send -> classify failure -> LOCAL fallback.

    Failure policy (routing policy v1, docs/ROUTER.md):
      * 503 on ps5lm = transient cold-load signature: wait LMB_RETRY_LOADING_S
        (default 35 s, the measured model-load time) and retry once IN PLACE.
      * *_unreachable = backend down: walk router.FALLBACK_CHAINS, which are
        local-only by construction (router.fallback_for asserts this). The
        fallback prompt is re-sent as a fresh request to the next hop.
      * anything else (rejection, timeout, model error) surfaces unchanged —
        never silently rerouted.
    Returns (rid, resp, trail) where trail records each attempted hop.
    """
    model, b = resolve_for_send(spec, backend)
    b = b or "ollama"
    trail = []

    def attempt(model, b):
        req = lmb.build_request(model, prompt, options=options,
                                backend=(b if b != "ollama" else None),
                                deadline_s=deadline_s, suite=suite)
        rid = submit(req)
        return rid, wait(rid, deadline_s)

    rid, resp = attempt(model, b)
    if _is_loading(resp) and b in ("ps5lm", "ps5lm_standalone"):
        wait_s = float(os.environ.get("LMB_RETRY_LOADING_S", "35" if b == "ps5lm" else "10"))
        if not quiet:
            print(f"# LOADING (503): controller up, model still loading — retry in {wait_s:.0f}s",
                  file=sys.stderr)
        time.sleep(wait_s)
        rid, resp = attempt(model, b)
        if _is_loading(resp) and not quiet:
            print(f"# STILL LOADING after retry: treating {b} as unavailable for this call",
                  file=sys.stderr)
    # Down (refused) OR persistently loading (503 survived one in-place retry)
    # both walk the local-only chain; nothing else reroutes.
    while fallback and (_is_unreachable(resp) or _is_loading(resp)):
        # protocol backend name -> registry key (protocol "ollama" == registry
        # "ollama-bridge"; ps5lm is the same in both)
        fb = router.fallback_for("ollama-bridge" if b == "ollama" else b)
        if not fb:
            break  # no local chain left: surface the error (never cloud)
        trail.append({"model": model, "backend": b,
                      "state": "LOADING" if _is_loading(resp) else "DOWN"})
        if not quiet:
            print(f"# FALLBACK: {b} unavailable -> {fb['model']} "
                  f"({fb['reason']}) [local-only chain]", file=sys.stderr)
        model, b = fb["model"], "ollama"
        rid, resp = attempt(model, b)
    trail.append({"model": model, "backend": b,
                  "state": (resp or {}).get("status") or "rejected"})
    return rid, resp, trail


def log_route(spec, model, backend, resp, trail=None):
    """Append one routing-decision telemetry line (ROUTER.md upgrade path 4).
    Never raises: telemetry must not break an inference call."""
    try:
        u = (resp or {}).get("usage") or {}
        tps = round(u["eval_count"] * 1000.0 / u["eval_duration_ms"], 1) \
            if u.get("eval_count") and u.get("eval_duration_ms") else None
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "spec": spec, "model": model, "backend": backend or "ollama",
               "status": (resp or {}).get("status"), "tok_s": tps}
        if trail and len(trail) > 1:
            rec["fallback"] = True
            rec["chain"] = trail
        with open(lmb.RESULTS / "routing_log.jsonl", "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def status():
    return {
        "pending": sorted(p.name for p in lmb.PENDING.glob("*.json")),
        "inflight": sorted(p.name for p in lmb.INFLIGHT.glob("*.json")),
        "results": len(list(lmb.RESULTS.glob("*.json"))),
        "done": len(list(lmb.DONE.glob("*.json"))),
        "quarantine": len(list(lmb.QUARANTINE.glob("*.json"))),
    }


def main():
    ap = argparse.ArgumentParser(description="local-model bridge client")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ask", help="one-shot prompt (model id or alias: fast|smart|tooluse|reason|large)")
    a.add_argument("model")
    a.add_argument("prompt")
    a.add_argument("-n", "--num-predict", type=int, default=512)
    a.add_argument("--format", choices=["json"], default=None)
    a.add_argument("--temperature", type=float, default=0.0)
    a.add_argument("--seed", type=int, default=None)
    a.add_argument("--think", action="store_true", help="enable qwen3 thinking mode")
    a.add_argument("--backend", choices=list(lmb.ALLOWED_BACKENDS), default=None,
                   help="PROTOCOL v2 backend (auto-detected from the model id)")
    a.add_argument("--deadline", type=float, default=120)
    a.add_argument("--no-fallback", action="store_true",
                   help="surface backend-down errors instead of walking the local fallback chain")
    s = sub.add_parser("send", help="submit a request JSON file and wait")
    s.add_argument("file")
    sub.add_parser("status", help="queue overview")
    args = ap.parse_args()

    if args.cmd == "ask":
        opts = {"temperature": args.temperature, "num_predict": args.num_predict,
                "think": bool(args.think)}
        if args.format:
            opts["format"] = args.format
        if args.seed is not None:
            opts["seed"] = args.seed
        # Alias resolution (ROUTER.md upgrade path 1) + health-aware fallback
        # (v1): router.resolve is pure; disabled/unknown specs refuse loudly
        # (exit 3). Transport-down errors walk the LOCAL-only chain in
        # ask_routed; --no-fallback surfaces them unchanged.
        try:
            model, backend = resolve_for_send(args.model, args.backend)
        except (router.BackendDisabled, router.UnknownModel) as e:
            print(f"ROUTE-REFUSED: {e}", file=sys.stderr)
            sys.exit(3)
        rid, resp, trail = ask_routed(args.model, args.prompt, options=opts,
                                      backend=args.backend, deadline_s=args.deadline,
                                      suite="adhoc", fallback=not args.no_fallback)
        log_route(args.model, model, backend, resp, trail)
        if resp is None:
            print(f"{rid}: REJECTED by runner (see quarantine/)", file=sys.stderr)
            sys.exit(2)
        print(f"# id={rid} status={resp['status']} model={resp['model']}", file=sys.stderr)
        if resp.get("error"):  # surface the failure signature (code decides retry/fallback)
            e = resp["error"]
            print(f"# error={e.get('code')}: {e.get('message')}", file=sys.stderr)
        u = resp.get("usage") or {}
        if u.get("eval_count") and u.get("eval_duration_ms"):
            tps = u["eval_count"] * 1000.0 / u["eval_duration_ms"]
            print(f"# gen={u['eval_count']} tokens tok/s={tps:.1f} "
                  f"server_total_s={u['total_duration_ms']/1000:.2f}", file=sys.stderr)
        print(resp.get("output", ""))
        sys.exit(0 if resp["status"] in ("ok", "truncated") else 1)
    elif args.cmd == "send":
        req = lmb.read_json(lmb.Path(args.file))
        ok, code, detail = lmb.validate_request(req)
        if not ok:
            print(f"invalid request ({code}): {detail}", file=sys.stderr)
            sys.exit(2)
        submit(req)
        resp = wait(req["id"], req["deadline_s"])
        print(json.dumps(resp, indent=2) if resp else "REJECTED (quarantined)")
    else:
        print(json.dumps(status(), indent=2))


if __name__ == "__main__":
    main()
