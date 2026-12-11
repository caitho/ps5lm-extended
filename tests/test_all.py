"""Self-test for the sandbox side, run against tools/stub_responder.py.

No network, no models, no host runner. The v2 backend tests import
host_runner.py ONLY for its pure functions (validate, ps5lm_payload,
ps5lm_to_ollama_shape) — the runner is never executed and no socket opens.
Verifies:
  1. field/limit validation (accepts a good request, rejects 10 crafted bad ones)
  2. grader logic across all check kinds (incl. a deliberate FAIL)
  3. protocol plumbing end to end in a throwaway LMB_ROOT: run_bench and
     run_evals driven against the stub responder, plus quarantine behaviour
     for malformed / oversize / symlinked files.
  4. (2026-11-09, PROTOCOL v2) the RFC §4 backend parity matrix: lmb.validate_
     request verdict must EQUAL host_runner.validate verdict for every case,
     incl. cross-backend model rejections; ps5lm wire mapping; router gate.
  5. (2026-11-12, routing policy v1) health-aware fallback: local-only chains,
     DOWN/LOADING classification, retry-then-fallback, --no-fallback rail,
     never any cloud reroute.
  6. (2026-12-11, PROTOCOL v2.1) ps5lm_standalone backend: parity rows incl.
     the system option rails, per-backend LIMITS, standalone payload mapping,
     the pinned private-LAN endpoint guards, router + fallback-stub coverage.
  7. (2026-12-11) ps5chat offline suite (extended-context orchestrator):
     pure helpers, netguard, store, scripted transports, all gate paths —
     zero sockets, zero bridge traffic (tests/test_ps5chat.py).

Usage: python3 tests/test_all.py   (exit 0 = all green)
"""
import csv
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import lmb  # noqa: E402
import run_evals  # noqa: E402

PASS = 0
FAIL = 0


def check(label, cond):
    global PASS, FAIL
    PASS += bool(cond)
    FAIL += not cond
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")


def test_validation():
    print("1. validation")
    good = lmb.build_request("qwen2.5:3b", "hello", options={"format": "json", "seed": 7})
    check("well-formed request validates", lmb.validate_request(good)[0])

    def mutate(fn):
        r = json.loads(json.dumps(good))
        fn(r)
        return r

    cases = [
        ("model not in allowlist", mutate(lambda r: r.update(model="llama3:70b"))),
        ("unknown top-level field", mutate(lambda r: r.update(shell="echo pwned"))),
        ("options carries unknown key", mutate(lambda r: r["options"].update(api_key="x"))),
        ("oversized num_predict", mutate(lambda r: r["options"].update(num_predict=999999))),
        ("deadline out of range", mutate(lambda r: r.update(deadline_s=9999))),
        ("prompt too long", mutate(lambda r: r.update(prompt="x" * 20000))),
        ("path traversal in id", mutate(lambda r: r.update(id="../../etc/passwd"))),
        ("missing field", mutate(lambda r: r.pop("meta"))),
        ("think not boolean", mutate(lambda r: r["options"].update(think="yes"))),
        ("v mismatch", mutate(lambda r: r.update(v=2))),
    ]
    for label, req in cases:
        ok, code, _ = lmb.validate_request(req)
        check(f"rejects {label} ({code})", not ok and bool(code))


def test_graders():
    print("2. graders")
    def case(chk):
        return {"id": "x", "check": chk, "category": "x", "prompt": ""}
    check("final_number ok", run_evals.grade(
        case({"kind": "final_number", "answer": 42, "tol": 0}),
        "Let me think... the answer is 42.")[0])
    check("final_number wrong value detected", not run_evals.grade(
        case({"kind": "final_number", "answer": 42, "tol": 0}), "7")[0])
    check("final_number comma format", run_evals.grade(
        case({"kind": "final_number", "answer": 1234, "tol": 0.01}), "1,234")[0])
    check("word ok", run_evals.grade(case({"kind": "word", "answer": "no"}), "No.")[0])
    check("regex ok", run_evals.grade(
        case({"kind": "regex", "pattern": r"\bBolt\b"}), "the bolt is tight")[0])
    fields = {"kind": "json_fields", "match": {"tool": "copy", "args.dst": "/b"}}
    check("json_fields ok through code fence", run_evals.grade(
        case(fields), '```json\n{"tool": "copy", "args": {"dst": "/b"}}\n```')[0])
    check("json_fields missing path detected", not run_evals.grade(case(fields), '{"tool": "copy"}')[0])
    check("json_fields garbage detected", not run_evals.grade(case(fields), "not json at all")[0])
    check("json_array_len ok", run_evals.grade(
        case({"kind": "json_array_len", "path": "steps", "equals": 3}), '{"steps": [{}, {}, {}]}')[0])
    check("json_array_len wrong length detected", not run_evals.grade(
        case({"kind": "json_array_len", "path": "steps", "equals": 3}), '{"steps": [{}, {}]}')[0])


# Child entry: runs the e2e test with LMB_ROOT pointing at a fresh temp dir,
# so the lmb module resolves every path under that dir.
_CHILD = f"""
import sys, os
from pathlib import Path
sys.path.insert(0, {str(ROOT / 'tests')!r})
import test_all
test_all.test_protocol_e2e(Path(os.environ['LMB_ROOT']))
print(f"PROTOCOL_RESULT {{test_all.PASS}} {{test_all.FAIL}}")
"""


def test_protocol_e2e(tmp):
    print("3. protocol e2e (stub responder)")
    env = dict(os.environ, LMB_ROOT=str(tmp), LMB_POLL="0.1", PYTHONPATH=str(ROOT))
    stop = threading.Event()

    def stub():
        while not stop.is_set():
            try:
                subprocess.run([sys.executable, str(ROOT / "tools" / "stub_responder.py"),
                                "--once"], env=env, timeout=5, capture_output=True)
            except subprocess.TimeoutExpired:
                pass
            time.sleep(0.1)

    t = threading.Thread(target=stub, daemon=True)
    t.start()
    try:
        # evals: stub answers everything right except r3 (deliberately wrong)
        r = subprocess.run([sys.executable, str(ROOT / "run_evals.py"),
                            "--models", "qwen2.5:3b", "--ids", "r1", "r2", "r3", "t1", "t3"],
                           env=env, capture_output=True, text=True, timeout=120)
        for ln in r.stdout.strip().splitlines():
            print("      " + ln)
        check("run_evals exits 0", r.returncode == 0)
        check("score is 4/5 (r3 must FAIL, proving the grader bites)", "score: 4/5" in r.stdout)

        # truncation-retry regression (added 2026-11-06): stub serves r1
        # truncated+output_incomplete on attempt 1; run_evals must escalate the
        # budget, and the JSONL row must record both the retry and the pass.
        jls = sorted((tmp / "results").glob("evals_*.jsonl"))
        rows = {x["case"]: x for x in (json.loads(l) for l in open(jls[-1]))} if jls else {}
        check("r1 budget artifact retried and graded PASS",
              rows.get("r1", {}).get("retried") is True and rows.get("r1", {}).get("passed") is True)
        check("genuine wrong answer (r3) is never retried",
              rows.get("r3", {}).get("retried") is None and rows.get("r3", {}).get("passed") is False)

        # bench plumbing + CSV
        r = subprocess.run([sys.executable, str(ROOT / "run_bench.py"),
                            "--models", "qwen2.5:3b", "--runs", "1"],
                           env=env, capture_output=True, text=True, timeout=120)
        check("run_bench exits 0", r.returncode == 0)
        csvs = sorted((tmp / "results").glob("bench_*.csv"))
        check("bench CSV written", bool(csvs))
        rows = list(csv.DictReader(open(csvs[-1]))) if csvs else []
        check("bench rows carry server timings", len(rows) == 3
              and all(x["status"] == "ok" for x in rows)
              and float(rows[0]["tokens_s"]) > 0)

        # unsafe / malformed inputs must be quarantined, never answered
        (tmp / "pending" / "garbage.json").write_text("{not json")
        # "oversize" must track the protocol constant (raised to 192 KiB in v2
        # for ps5lm_standalone prompts), not a stale hardcoded 70 KB.
        (tmp / "pending" / "big.json").write_text(
            '{"x":"' + "y" * (lmb.MAX_REQUEST_BYTES - 8 + 100) + '"}')  # 8-char JSON wrapper + 100 margin
        assert (tmp / "pending" / "big.json").stat().st_size > lmb.MAX_REQUEST_BYTES
        os.symlink("/etc/hostname", tmp / "pending" / "link.json")
        subprocess.run([sys.executable, str(ROOT / "tools" / "stub_responder.py"), "--once"],
                       env=env, timeout=15, capture_output=True)
        q = {p.name for p in (tmp / "quarantine").iterdir()}
        check("bad json quarantined", "garbage.json" in q)
        check("oversize quarantined as unsafe", "big.json.unsafe" in q)
        check("symlink quarantined as unsafe", "link.json.unsafe" in q)
        check("nothing unsafe leaked into results",
              not any(("garbage" in p.name or "big" in p.name or "link" in p.name)
                      for p in (tmp / "results").iterdir()))
    finally:
        stop.set()
        t.join(timeout=6)


def _runner_verdict(hr, req):
    """Map host_runner.validate onto the lmb verdict triple (ok, code)."""
    import copy
    try:
        hr.validate(copy.deepcopy(req))
        return True, None
    except hr.Invalid as e:
        return False, e.code


def test_backends_v2():
    print("5. PROTOCOL v2 backend parity (RFC §4 matrix)")
    sys.path.insert(0, str(ROOT / "host"))
    import host_runner as hr  # pure import; nothing runs
    sys.path.pop(0)
    PS = "/srv/models/Qwen2.5-14B-Instruct-abliterated.Q4_K_M.gguf"  # live-verified id
    SS = "/srv/models/Huihui-Qwen3.8-27B-abliterated.IQ3_S.gguf"  # live-verified id (standalone)

    def base(**kw):
        r = {"v": 1, "id": "test-1", "prompt": "hi", "options": {}, "deadline_s": 60,
             "meta": {}, "suite": "test"}
        r.update(kw)
        return r

    cases = [
        ("backend absent (v1 form)", base(model="qwen2.5:3b")),
        ("backend 'ollama' explicit", base(model="qwen2.5:3b", backend="ollama")),
        ("backend 'ps5lm' + fleet model", base(model=PS, backend="ps5lm")),
        ("backend 'PS5LM' wrong case", base(model="qwen2.5:3b", backend="PS5LM")),
        ("backend '' empty", base(model="qwen2.5:3b", backend="")),
        ("backend 'ps5'", base(model="qwen2.5:3b", backend="ps5")),
        ("backend null", base(model="qwen2.5:3b", backend=None)),
        ("backend 123", base(model="qwen2.5:3b", backend=123)),
        ("backend {obj}", base(model="qwen2.5:3b", backend={"x": 1})),
        ("cross: ollama model on ps5lm", base(model="qwen3:8b", backend="ps5lm")),
        ("cross: fleet model on ollama", base(model=PS, backend="ollama")),
        ("unknown field still rejected", base(model="qwen2.5:3b", endpoint="http://evil")),
        ("v=2 rejected (v stays 1)", base(model="qwen2.5:3b", v=2)),
        # --- PROTOCOL v2.1 (ps5lm_standalone, 2026-12-11) ---
        ("backend 'ps5lm_standalone' + pinned model", base(model=SS, backend="ps5lm_standalone")),
        ("backend 'PS5LM_STANDALONE' wrong case", base(model=SS, backend="PS5LM_STANDALONE")),
        ("cross: standalone model on ps5lm", base(model=SS, backend="ps5lm")),
        ("cross: ollama model on standalone", base(model="qwen3:8b", backend="ps5lm_standalone")),
        ("system option valid on standalone",
         base(model=SS, backend="ps5lm_standalone", options={"system": "be terse"})),
        ("system option rejected on ollama",
         base(model="qwen2.5:3b", options={"system": "x"})),
        ("system option rejected on fleet",
         base(model=PS, backend="ps5lm", options={"system": "x"})),
        ("system empty string rejected",
         base(model=SS, backend="ps5lm_standalone", options={"system": ""})),
        ("system 8001 chars rejected",
         base(model=SS, backend="ps5lm_standalone", options={"system": "s" * 8001})),
        ("standalone prompt 40000 accepted",
         base(model=SS, backend="ps5lm_standalone", prompt="p" * 40000)),
        ("standalone prompt 40001 rejected",
         base(model=SS, backend="ps5lm_standalone", prompt="p" * 40001)),
        ("ollama prompt 16001 still rejected", base(model="qwen2.5:3b", prompt="p" * 16001)),
        ("standalone num_predict 4096 accepted",
         base(model=SS, backend="ps5lm_standalone", options={"num_predict": 4096})),
        ("standalone num_predict 4097 rejected",
         base(model=SS, backend="ps5lm_standalone", options={"num_predict": 4097})),
        ("fleet num_predict 2049 rejected (per-backend limit)",
         base(model=PS, backend="ps5lm", options={"num_predict": 2049})),
    ]
    for label, req in cases:
        ok_l, code_l, _ = lmb.validate_request(req)
        ok_r, code_r = _runner_verdict(hr, req)
        check(f"parity: {label} ({'ok' if ok_l else code_l}) "
              f"== lmb({ok_l},{code_l}) runner({ok_r},{code_r})",
              (ok_l, code_l or None) == (ok_r, code_r or None))

    # v2.1 verdict-correctness rails (parity alone cannot catch both-sides-wrong)
    ok, code, _ = lmb.validate_request(base(model=SS, backend="ps5lm_standalone",
                                            options={"system": "persona"}))
    check("standalone + system is VALID (not just mirrored)", ok, )
    for bad_model, bad_b in (("qwen2.5:3b", "ollama"), (PS, "ps5lm"), ("qwen3:8b", None)):
        ok, code, _ = lmb.validate_request(base(model=bad_model, **({"backend": bad_b} if bad_b else {}),
                                                options={"system": "x"}))
        check(f"system on {bad_b or 'default'} backend rejected as bad_request",
              not ok and code == "bad_request")
    ok, code, _ = lmb.validate_request(base(model=SS, backend="ollama"))
    check("standalone model on ollama backend -> model_not_allowed",
          not ok and code == "model_not_allowed")

    # wire mapping (pure functions; synthetic fixture, NOT a captured live reply)
    req = base(model=PS, backend="ps5lm",
               options={"num_predict": 64, "temperature": 0.2, "top_p": 0.9,
                        "seed": 5, "format": "json", "think": True})
    body = hr.ps5lm_payload(req)
    check("ps5lm payload: messages/max_tokens/response_format/seed",
          body["messages"] == [{"role": "user", "content": "hi"}]
          and body["max_tokens"] == 64 and body["temperature"] == 0.2
          and body["top_p"] == 0.9 and body["seed"] == 5
          and body["response_format"] == {"type": "json_object"}
          and body["stream"] is False and "think" not in body and "endpoint" not in body)
    fake = {"choices": [{"message": {"content": "answer"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
            "per_request_total_us": 2000000, "per_request_evaluation_us": 1500000,
            "per_request_prompt_eval_us": 300000}
    norm = hr.ps5lm_to_ollama_shape(fake)
    check("ps5lm response: -> canonical usage + length maps to done_reason",
          norm["response"] == "answer" and norm["done_reason"] == "length"
          and norm["prompt_eval_count"] == 3 and norm["eval_count"] == 4
          and norm["total_duration"] == 2_000_000_000
          and norm["eval_duration"] == 1_500_000_000)
    check("ps5lm response: absent timings normalize to None (no division traps)",
          hr.ps5lm_to_ollama_shape({"choices": [{"message": {"content": "x"},
                                                 "finish_reason": "stop"}]})["total_duration"] is None)

    # --- v2.1 standalone payload + pinned endpoint guards ---
    req = base(model=SS, backend="ps5lm_standalone",
               options={"system": "STAY FAITHFUL", "num_predict": 300, "temperature": 0.3})
    body = hr.ps5lm_standalone_payload(req)
    check("standalone payload: system message first, user second, kwargs thinking-off",
          body["messages"][0] == {"role": "system", "content": "STAY FAITHFUL"}
          and body["messages"][1] == {"role": "user", "content": "hi"}
          and body["chat_template_kwargs"] == {"enable_thinking": False}
          and body["max_tokens"] == 300 and body["temperature"] == 0.3
          and body["stream"] is False and "endpoint" not in body and "url" not in body)
    check("standalone payload: no system -> single user message",
          hr.ps5lm_standalone_payload(base(model=SS, backend="ps5lm_standalone"))["messages"]
          == [{"role": "user", "content": "hi"}])
    check("standalone payload: think=true omits chat_template_kwargs",
          "chat_template_kwargs" not in hr.ps5lm_standalone_payload(
              base(model=SS, backend="ps5lm_standalone", options={"think": True})))

    def _url_verdict(val):
        old = os.environ.get("PS5LM_STANDALONE_URL")
        (os.environ.__setitem__("PS5LM_STANDALONE_URL", val) if val is not None
         else os.environ.pop("PS5LM_STANDALONE_URL", None))
        try:
            return hr.standalone_url()
        except ValueError:
            return "REJECT"
        finally:
            (os.environ.pop("PS5LM_STANDALONE_URL", None) if old is None
             else os.environ.__setitem__("PS5LM_STANDALONE_URL", old))

    check("standalone_url: default = pinned PS5 LAN endpoint",
          _url_verdict(None) == "http://192.168.1.50:8081/v1/chat/completions")
    check("standalone_url: private/loopback overrides accepted",
          _url_verdict("http://127.0.0.1:8081/v1/chat/completions").startswith("http://127.0.0.1")
          and _url_verdict("http://10.1.2.3:9090/v1/chat/completions").startswith("http://10."))
    check("standalone_url: public IP rejected",
          _url_verdict("http://8.8.8.8/v1/chat/completions") == "REJECT")
    check("standalone_url: hostname rejected (no DNS, no rebinding)",
          _url_verdict("http://evil.example.com/v1/chat/completions") == "REJECT")
    check("standalone_url: wrong path / query / https rejected",
          _url_verdict("http://127.0.0.1:8081/completions") == "REJECT"
          and _url_verdict("http://127.0.0.1:8081/v1/chat/completions?model=x") == "REJECT"
          and _url_verdict("https://192.168.1.50:8081/v1/chat/completions") == "REJECT")


def test_router():
    print("4. router (design-stage routing)")
    import router
    check("bridge models route to ollama-bridge",
          router.resolve("qwen3:8b")[:2] == ("qwen3:8b", "ollama-bridge")
          and router.resolve("qwen2.5:3b")[:2] == ("qwen2.5:3b", "ollama-bridge"))
    check("alias 'smart' -> qwen3:8b", router.resolve("smart")[0] == "qwen3:8b")
    check("task hint arithmetic -> qwen3:8b (3b fails arithmetic)",
          router.plan("arithmetic")[0] == "qwen3:8b")
    check("unknown model refused, never silently cloud-routed",
          isinstance(_raises(router.resolve, "llama3:70b"), router.UnknownModel))
    check("ps5lm ENABLED (user approval 2026-11-09): alias 'large' -> fleet model",
          router.resolve("large")[:2] == (router.PS5LM_MODEL, "ps5lm"))
    check("ps5lm family spec routes to sole pinned model",
          router.resolve("ps5lm")[:2] == (router.PS5LM_MODEL, "ps5lm"))
    check("exact fleet model id routable",
          router.resolve(router.PS5LM_MODEL)[1] == "ps5lm")
    check("BackendDisabled rail still enforced (simulated disable)",
          isinstance(_raises(_temp_disable_and_resolve), router.BackendDisabled))
    check("standalone alias + family spec + exact id -> ps5lm_standalone",
          router.resolve("standalone")[:2] == (router.PS5_STANDALONE_MODEL, "ps5lm_standalone")
          and router.resolve("ps5lm_standalone")[:2] == (router.PS5_STANDALONE_MODEL, "ps5lm_standalone")
          and router.resolve(router.PS5_STANDALONE_MODEL)[1] == "ps5lm_standalone")
    check("standalone BackendDisabled rail (simulated disable -> resolve refuses)",
          isinstance(_raises(_temp_disable_standalone), router.BackendDisabled))
    check("standalone has NO fallback chain (surfaces errors; never silent reroute)",
          router.fallback_for("ps5lm_standalone") is None)
    check("no task hint selects standalone (explicit alias/id only, per enablement note)",
          all(v != router.PS5_STANDALONE_MODEL for v in router.TASK_HINTS.values())
          and router.PS5_STANDALONE_MODEL not in [router.plan(h)[0] for h in list(router.TASK_HINTS) + [None]])
    check("fleet spec 'ps5' still resolves to FLEET model (not standalone)",
          router.resolve("ps5")[:2] == (router.PS5LM_MODEL, "ps5lm"))
    check("fast/smart/tooluse/reason UNCHANGED -> ollama-bridge (user directive)",
          router.resolve("fast")[:2] == ("qwen2.5:3b", "ollama-bridge")
          and router.resolve("smart")[:2] == ("qwen3:8b", "ollama-bridge")
          and router.resolve("tooluse")[1] == "ollama-bridge"
          and router.resolve("reason")[1] == "ollama-bridge")
    check("plan(default) unchanged: never auto-escalates to fleet",
          router.plan()[0] == "qwen2.5:3b")
    check("all backends declare transport + reachability (no implicit network)",
          all(isinstance(b.get("transport"), str) and isinstance(b.get("sandbox_reachable"), bool)
              for b in router.BACKENDS.values()))


def test_fallback():
    print("5. health-aware routing: fallback chains + loading retry (stub e2e)")
    import router
    import healthcheck
    fb = router.fallback_for("ps5lm")
    check("fallback chain ps5lm -> ollama qwen3:8b (local)",
          fb and fb["model"] == "qwen3:8b" and fb["backend"] == "ollama-bridge")
    check("ollama-bridge has NO fallback (no cloud, never silent reroute)",
          router.fallback_for("ollama-bridge") is None)
    check("chains are local-only by construction",
          all(router.BACKENDS[c["backend"]]["kind"] == "local"
              for c in router.FALLBACK_CHAINS.values() if c))
    check("trigger codes are transport-level only",
          set(router.FALLBACK_TRIGGER_CODES) <= {"ps5lm_unreachable", "ollama_unreachable",
                                                 "ps5lm_standalone_unreachable"})
    check("standalone unreachable is a transport trigger (classified, yet no chain exists)",
          "ps5lm_standalone_unreachable" in router.FALLBACK_TRIGGER_CODES
          and router.fallback_for("ps5lm_standalone") is None)
    ok = {"status": "ok"}
    refused = {"status": "error", "error": {"code": "ps5lm_unreachable",
                                            "message": "connection failed: [Errno 111]"}}
    loading = {"status": "error", "error": {"code": "ps5lm_http_error",
                                            "message": "ps5lm HTTP 503: Service Unavailable"}}
    check("classify: ok->READY, refused->DOWN, 503->LOADING, rejected->DEGRADED",
          healthcheck._classify(ok) == "READY" and healthcheck._classify(refused) == "DOWN"
          and healthcheck._classify(loading) == "LOADING"
          and healthcheck._classify(None) == "DEGRADED")
    sa_down = {"status": "error", "error": {"code": "ps5lm_standalone_unreachable",
                                            "message": "connection failed: [Errno 111]"}}
    sa_load = {"status": "error", "error": {"code": "ps5lm_standalone_http_error",
                                            "message": "ps5lm_standalone HTTP 503: Service Unavailable"}}
    check("classify: standalone refused->DOWN, 503->LOADING (generic suffix rules)",
          healthcheck._classify(sa_down) == "DOWN" and healthcheck._classify(sa_load) == "LOADING")

    tmp = Path(tempfile.mkdtemp(prefix="lmb-fb-"))
    env = dict(os.environ, LMB_ROOT=str(tmp), LMB_POLL="0.1", LMB_RETRY_LOADING_S="0.2")

    def run_stub(se):
        return subprocess.Popen([sys.executable, str(ROOT / "tools" / "stub_responder.py"),
                                 "--interval", "0.1"], env=se)

    def ask(args, se, timeout=60):
        p = run_stub(se)
        try:
            return subprocess.run([sys.executable, "bridge_client.py", "ask"] + args,
                                  env=env, capture_output=True, text=True,
                                  timeout=timeout, cwd=str(ROOT))
        finally:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()

    try:
        r = ask(["large", "fallback test", "-n", "8", "--deadline", "10"],
                dict(env, LMB_STUB_PS5LM="down"))
        check("fleet DOWN -> ask large exits 0 via fallback", r.returncode == 0)
        check("FALLBACK announced loudly on stderr", "FALLBACK" in r.stderr)
        check("answer came from the fallback hop", r.stdout.strip() == "OK")
        log = (tmp / "results" / "routing_log.jsonl").read_text().splitlines()
        rec = json.loads(log[-1])
        check("routing_log records fallback=true + 2-hop chain",
              rec.get("fallback") is True and len(rec.get("chain", [])) == 2)
        check("chain hop1 ps5lm DOWN, hop2 ollama ok",
              rec["chain"][0]["backend"] == "ps5lm" and rec["chain"][0]["state"] == "DOWN"
              and rec["chain"][1]["backend"] == "ollama" and rec["chain"][1]["state"] == "ok")

        r = ask(["large", "no-fb test", "-n", "8", "--deadline", "10", "--no-fallback"],
                dict(env, LMB_STUB_PS5LM="down"))
        check("--no-fallback: error surfaces (exit 1), no reroute",
              r.returncode == 1 and "FALLBACK" not in r.stderr)

        r = ask(["large", "loading test", "-n", "8", "--deadline", "10"],
                dict(env, LMB_STUB_PS5LM="503"))
        check("503 -> in-place retry, then fallback if still loading",
              r.returncode == 0 and "LOADING" in r.stderr and "FALLBACK" in r.stderr)

        r = ask(["fast", "down test", "-n", "8", "--deadline", "10"],
                dict(env, LMB_STUB_OLLAMA="down"))
        check("ollama DOWN -> no chain exists -> error surfaces (never cloud)",
              r.returncode == 1 and "FALLBACK" not in r.stderr)

        r = ask(["standalone", "healthy path", "-n", "8", "--deadline", "10"], env)
        check("standalone healthy -> stub answers via bridge (exit 0)",
              r.returncode == 0 and r.stdout.strip() == "OK")
        log = (tmp / "results" / "routing_log.jsonl").read_text().splitlines()
        rec = json.loads(log[-1])
        check("routing_log: standalone row carries ps5lm_standalone backend + pinned id",
              rec.get("backend") == "ps5lm_standalone"
              and rec.get("model") == "/srv/models/Huihui-Qwen3.8-27B-abliterated.IQ3_S.gguf")

        r = ask(["standalone", "down test", "-n", "8", "--deadline", "10"],
                dict(env, LMB_STUB_PS5LM_STANDALONE="down"))
        check("standalone DOWN -> exit 1, error surfaces, NO reroute (no chain)",
              r.returncode == 1 and "FALLBACK" not in r.stderr
              and "ps5lm_standalone_unreachable" in r.stdout + r.stderr)

        r = ask(["standalone", "loading test", "-n", "8", "--deadline", "10"],
                dict(env, LMB_STUB_PS5LM_STANDALONE="503"))
        check("standalone 503 -> in-place LOADING retry then surfaces (no chain)",
              r.returncode == 1 and "LOADING" in r.stderr and "FALLBACK" not in r.stderr)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def _temp_disable_and_resolve():
    import router as _r
    _bak = _r.BACKENDS["ps5lm"]["enabled"]
    _r.BACKENDS["ps5lm"]["enabled"] = False
    try:
        _r.resolve("large")          # must raise while disabled
    finally:
        _r.BACKENDS["ps5lm"]["enabled"] = _bak

def _temp_disable_standalone():
    import router as _r
    _bak = _r.BACKENDS["ps5lm_standalone"]["enabled"]
    _r.BACKENDS["ps5lm_standalone"]["enabled"] = False
    try:
        _r.resolve("standalone")     # must raise while disabled
    finally:
        _r.BACKENDS["ps5lm_standalone"]["enabled"] = _bak

def _raises(fn, *a):
    try:
        fn(*a)
        return None
    except Exception as e:
        return e


def main():
    global PASS, FAIL
    t0 = time.monotonic()
    test_validation()
    test_graders()
    test_router()
    test_backends_v2()
    test_fallback()
    from test_ps5chat import run as run_ps5chat_offline
    run_ps5chat_offline(check)
    tmp = Path(tempfile.mkdtemp(prefix="lmb-e2e-"))
    env = dict(os.environ, LMB_ROOT=str(tmp))
    r = subprocess.run([sys.executable, "-c", _CHILD], env=env,
                       capture_output=True, text=True, timeout=300)
    print(r.stdout)
    if r.returncode != 0:
        print("child stderr (tail):\n" + r.stderr[-3000:])
        FAIL += 1
    for line in r.stdout.splitlines():
        if line.startswith("PROTOCOL_RESULT"):
            _, p, f = line.split()
            PASS += int(p)
            FAIL += int(f)
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"TOTAL: {PASS} passed, {FAIL} failed ({time.monotonic() - t0:.1f}s)")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
