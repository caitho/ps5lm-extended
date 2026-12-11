"""Evaluation suite: reasoning + tool-use prompts, graded automatically.

Cases live in evals/prompts.jsonl (JSONL; fields: id, category, prompt,
num_predict, format, check). Grader kinds:
  final_number  last number in the output is within tol of the answer
  word          output's last standalone word equals the answer (case-insens)
  regex         pattern (case-insensitive) matches the output
  json_fields   output parses as JSON (markdown fences tolerated) and every
                dotted path in `match` equals its expected value
  json_array_len  dotted path resolves to a list of exactly `equals` items

Truncation handling (added 2026-11-06): verbose models (notably qwen3:8b
without thinking) can run out of num_predict mid-derivation and end on a
wrong-looking intermediate number even though the answer was heading the
right way. A FAIL whose response carries output_incomplete=true is a budget
artifact, not a wrong answer, so the case is re-run ONCE with a larger budget
(3x, capped at the protocol maximum of 2048) and graded on the retry output.
The JSONL row keeps both verdicts (passed_first / first_detail, retried=true,
budget_retry). Genuine wrong answers (output complete) are never retried.
Use --no-retry to disable.

Usage:
  python3 run_evals.py                          # both models, all cases
  python3 run_evals.py --models qwen3:8b --ids r1 t1
Writes results/evals_<utcstamp>.jsonl + prints per-model scorecard.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

import bridge_client
import lmb

NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?")
# Prompts live beside the code, not under the (possibly relocated) queue root.
CASES_PATH = Path(__file__).resolve().parent / "evals" / "prompts.jsonl"
RETRY_FACTOR = 3
RETRY_CAP = 2048          # protocol max num_predict
RETRY_STEP_MIN = 128      # smallest absolute bump, for tiny budgets

def _set_retry_enabled(flag):
    global RETRY_ENABLED
    RETRY_ENABLED = flag

RETRY_ENABLED = True


def strip_fences(text):
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    return m.group(1).strip() if m else text.strip()


def last_number(text):
    nums = NUM_RE.findall(text)
    if not nums:
        return None
    try:
        return float(nums[-1].replace(",", ""))
    except ValueError:
        return None


def get_path(obj, dotted):
    cur = obj
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None, False
        cur = cur[part]
    return cur, True


def grade(case, output):
    """Return (passed, detail)."""
    chk = case["check"]
    kind = chk["kind"]
    text = (output or "").strip()
    if kind == "final_number":
        got = last_number(text)
        if got is None:
            return False, "no number found"
        ok = abs(got - chk["answer"]) <= chk.get("tol", 0)
        return ok, f"got {got}, want {chk['answer']}"
    if kind == "word":
        words = re.findall(r"[A-Za-z']+", text.lower())
        if not words:
            return False, "no words found"
        return words[-1] == chk["answer"], f"got '{words[-1]}', want '{chk['answer']}'"
    if kind == "regex":
        ok = bool(re.search(chk["pattern"], text, re.IGNORECASE))
        return ok, chk["pattern"]
    if kind in ("json_fields", "json_array_len"):
        try:
            data = json.loads(strip_fences(text))
        except json.JSONDecodeError as e:
            return False, f"invalid JSON: {e}"
        if kind == "json_fields":
            mismatches = []
            for path, want in chk["match"].items():
                got, found = get_path(data, path)
                if not found or got != want:
                    mismatches.append(f"{path}: got {got!r}, want {want!r}")
            return (not mismatches), "; ".join(mismatches) or "all fields ok"
        val, found = get_path(data, chk["path"])
        if not found:
            return False, f"path {chk['path']} missing"
        ok = isinstance(val, list) and len(val) == chk["equals"]
        return ok, f"len={len(val) if isinstance(val, list) else 'n/a'}, want {chk['equals']}"
    return False, f"unknown check kind {kind}"


def load_cases(ids=None):
    cases = []
    with open(CASES_PATH, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            c = json.loads(line)
            if not ids or c["id"] in ids:
                cases.append(c)
    return cases


def _exchange(model, case, budget, attempt):
    opts = {"temperature": 0.0, "num_predict": budget, "think": False}
    if case.get("format"):
        opts["format"] = case["format"]
    req = lmb.build_request(model, case["prompt"], options=opts, deadline_s=180,
                            suite="eval",
                            meta={"case": case["id"], "category": case["category"],
                                  "attempt": attempt},
                            note=f"eval {case['id']}" + ("" if attempt == 1 else f" retry b{budget}"))
    rid = bridge_client.submit(req)
    return rid, bridge_client.wait(rid, req["deadline_s"])


def run_case(model, case):
    budget = case.get("num_predict", 256)
    rid, resp = _exchange(model, case, budget, 1)
    if resp is None:
        return {"model": model, "case": case["id"], "category": case["category"],
                "status": "rejected", "passed": False, "detail": "quarantined", "id": rid}
    passed, detail = grade(case, resp.get("output", ""))
    row = {"model": model, "case": case["id"], "category": case["category"],
           "status": resp["status"], "passed": passed, "detail": detail, "id": rid,
           "output": (resp.get("output") or "")[:500]}
    if (not passed and RETRY_ENABLED and resp.get("output_incomplete")
            and budget < RETRY_CAP):
        # FAIL on a length-capped output: likely a verbose-but-correct answer
        # cut off mid-derivation. Escalate the budget once, then re-grade.
        retry_budget = min(RETRY_CAP, max(budget * RETRY_FACTOR, budget + RETRY_STEP_MIN))
        rid2, resp2 = _exchange(model, case, retry_budget, 2)
        if resp2 is not None:
            passed2, detail2 = grade(case, resp2.get("output", ""))
            row.update({"retried": True, "budget_first": budget,
                        "budget_retry": retry_budget, "first_id": rid,
                        "passed_first": passed, "first_detail": detail,
                        "status": resp2["status"], "passed": passed2,
                        "detail": f"after retry@{retry_budget}: {detail2}",
                        "id": rid2,
                        "output": (resp2.get("output") or "")[:500]})
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", default=list(lmb.ALLOWED_MODELS))
    ap.add_argument("--ids", nargs="*", default=None)
    ap.add_argument("--no-retry", action="store_true",
                    help="disable the truncation-retry escalation (see module docstring)")
    args = ap.parse_args()
    if args.no_retry:
        _set_retry_enabled(False)

    cases = load_cases(args.ids)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    out_path = lmb.ROOT / "results" / f"evals_{stamp}.jsonl"

    results = []
    with open(out_path, "w") as out:
        for model in args.models:
            print(f"\n== {model} ==")
            n_pass = 0
            for case in cases:
                r = run_case(model, case)
                results.append(r)
                out.write(json.dumps(r, ensure_ascii=False) + "\n")
                out.flush()
                mark = "PASS" if r["passed"] else "FAIL"
                n_pass += bool(r["passed"])
                print(f"  [{mark}] {case['id']:<3} ({case['category']:<9}) "
                      f"status={r['status']} {r['detail']}")
            print(f"  score: {n_pass}/{len(cases)}")

    print(f"\nJSONL: {out_path}")
    if any(r["status"] in ("error", "rejected", "timeout") for r in results):
        print("Some runs errored — check bridge status: python3 bridge_client.py status",
              file=sys.stderr)


if __name__ == "__main__":
    main()
