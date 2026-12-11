"""Benchmark suite: latency and token throughput per model via the bridge.

Measures are taken host-side by the runner and returned in each response's
usage block (Ollama timings), so they are not distorted by sandbox polling:
  - server_total_s   end-to-end generate time on the host
  - server_load_s    model load time (visible on the first request per model)
  - prompt_tok_s     prompt processing throughput
  - tokens_s         generation throughput

Usage:
  python3 run_bench.py                        # both models, 3 runs per case
  python3 run_bench.py --models qwen2.5:3b --runs 5
Writes results/bench_<utcstamp>.csv and prints a summary table.
"""
import argparse
import csv
import statistics
import sys
import time

import bridge_client
import lmb

CASES = [
    {"name": "tiny16", "num_predict": 16,
     "prompt": "Answer with exactly one word: OK"},
    {"name": "list64", "num_predict": 256,
     "prompt": "Write a numbered list from 1 to 64. Each line: number, hyphen, "
               "one invented lowercase adjective. No other text."},
    {"name": "list128", "num_predict": 512,
     "prompt": "Write a numbered list from 1 to 128. Each line: number, hyphen, "
               "one invented lowercase noun. No other text."},
]


def run_case(model, case, run_no, backend=None):
    req = lmb.build_request(
        model, case["prompt"],
        options={"temperature": 0.0, "num_predict": case["num_predict"], "think": False},
        deadline_s=180, suite="bench", backend=backend,
        meta={"case": case["name"], "run": run_no},
        note=f"bench {model}/{case['name']} run {run_no}")
    t0 = time.monotonic()
    rid = bridge_client.submit(req)
    resp = bridge_client.wait(rid, req["deadline_s"])
    client_wall = time.monotonic() - t0
    if resp is None:
        return {"model": model, "case": case["name"], "run": run_no, "status": "rejected",
                "client_wall_s": round(client_wall, 2)}
    u = resp.get("usage") or {}
    row = {"model": model, "case": case["name"], "run": run_no, "status": resp["status"],
           "client_wall_s": round(client_wall, 2), "id": rid}
    for key, ns_key in (("server_total_s", "total_duration_ms"),
                        ("server_load_s", "load_duration_ms"),
                        ("prompt_tokens", "prompt_eval_count"),
                        ("gen_tokens", "eval_count")):
        row[key] = round(u[ns_key] / 1000.0, 2) if key.endswith("_s") and u.get(ns_key) is not None \
            else u.get(ns_key)
    row["prompt_tok_s"] = round(u["prompt_eval_count"] * 1000.0 / u["prompt_eval_duration_ms"], 1) \
        if u.get("prompt_eval_count") and u.get("prompt_eval_duration_ms") else None
    row["tokens_s"] = round(u["eval_count"] * 1000.0 / u["eval_duration_ms"], 1) \
        if u.get("eval_count") and u.get("eval_duration_ms") else None
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", default=list(lmb.ALLOWED_MODELS))
    ap.add_argument("--backend", default=None, choices=list(lmb.ALLOWED_BACKENDS),
                    help="PROTOCOL v2 backend (absent = ollama, v1 behaviour)")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    out_path = args.out or str(lmb.ROOT / "results" / f"bench_{stamp}.csv")
    rows = []
    for model in args.models:
        for case in CASES:
            for run_no in range(1, args.runs + 1):
                print(f"[bench] {model} / {case['name']} run {run_no} ...", flush=True)
                row = run_case(model, case, run_no, backend=args.backend)
                rows.append(row)
                print(f"        -> {row.get('status')} tokens_s={row.get('tokens_s')} "
                      f"total_s={row.get('server_total_s')}", flush=True)

    fieldnames = ["model", "case", "run", "status", "id", "client_wall_s", "server_total_s",
                  "server_load_s", "prompt_tokens", "prompt_tok_s", "gen_tokens", "tokens_s"]
    with open(out_path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    print(f"\n# summary (mean over runs, server-measured)")
    print(f"{'model':<14} {'case':<9} {'gen tok':>8} {'tok/s':>8} {'total s':>8} {'load s':>7}")
    for model in args.models:
        for case in CASES:
            ok = [r for r in rows if r["model"] == model and r["case"] == case["name"]
                  and r["status"] in ("ok", "truncated")]
            if not ok:
                continue
            def mean(k):
                vals = [r[k] for r in ok if isinstance(r.get(k), (int, float))]
                return statistics.mean(vals) if vals else float("nan")
            print(f"{model:<14} {case['name']:<9} {mean('gen_tokens'):>8.0f} "
                  f"{mean('tokens_s'):>8.1f} {mean('server_total_s'):>8.2f} "
                  f"{(ok[0].get('server_load_s') or float('nan')):>7.2f}")
    print(f"\nCSV: {out_path}")
    bad = [r for r in rows if r["status"] not in ("ok", "truncated")]
    if bad:
        print(f"{len(bad)}/{len(rows)} runs failed — bridge not running or model error.",
              file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
