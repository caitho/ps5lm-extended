#!/usr/bin/env python3
"""PS5LM-Extended — multi-needle long-context retrieval benchmark.

Compares the two real orchestration modes (Direct vs Extended) of the ps5chat
backend against the local PS5LM model over the HOST HTTP transport (no bridge,
no char cap, zero cloud). Seeded synthetic documents, 4 verifiable needles,
3 trials per length, exact-match scoring, nothing excluded or truncated.

Run on the host (Pop!_OS):
    python3 bench/multi_needle.py            # full benchmark (~1-2 h, PS5-bound)
    python3 bench/multi_needle.py --fake     # plumbing self-test, seconds, no model

Outputs (results-bench/): raw JSON (incremental, resumable), CSV, Markdown
report, PNG accuracy chart (pure stdlib renderer).
"""
import argparse
import csv
import json
import random
import struct
import sys
import time
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ps5chat.config import Config                      # noqa: E402
from ps5chat.orchestrator import Orchestrator          # noqa: E402
from ps5chat.store import Store                        # noqa: E402
from ps5chat.transport import HttpTransport, Reply, TransportError  # noqa: E402

LENS = [4096, 8192, 12288, 16384, 24576, 32768]        # nominal input tokens
TRIALS, NEEDLES, SEED = 3, 4, 20261211
MODES = ["direct", "extended"]
OUT = ROOT / "results-bench"
CHARS_PER_TOKEN = 4.0        # nominal sizing only; ACTUAL tokens come from server usage

FILLER = [
    "The turbine assembly completed its scheduled maintenance cycle without incident.",
    "Quarterly inventory reports were filed with the district logistics office.",
    "Calibration tolerances remained within the standard deviation allowed by protocol.",
    "A routine inspection of the eastern corridor walkway produced no findings.",
    "The night shift handed over control logs to the day operations team at six.",
    "Coolant pressure readings stayed stable across the entire observation window.",
    "Documentation for the conveyor retrofit was archived in section twelve.",
    "The regional coordinator acknowledged receipt of the weekly status bulletin.",
    "Spare bearing stock levels were recorded as adequate for the coming month.",
    "Training drills for evacuation route B were conducted on alternating Thursdays.",
]

QUESTION = ("The document above contains exactly {n} asset records, each written as "
            "\"SERIAL: <id> valued <amount> CR in district <name>\". "
            "List all {n} records verbatim, one per line, preserving every identifier "
            "and number exactly as written. Do not omit any.")


# ------------------------------------------------------------------ documents
def make_doc(length_tok: int, trial: int):
    rng = random.Random(f"{SEED}-{length_tok}-{trial}")
    chars = int(length_tok * CHARS_PER_TOKEN)
    sentences = []
    size = 0
    while size < chars:
        s = rng.choice(FILLER)
        sentences.append(s)
        size += len(s) + 1
    # 4 needles at spread positions (never first/last block)
    needles = []
    for i, frac in enumerate([0.10, 0.36, 0.61, 0.86]):
        sid = f"VX-{rng.randint(1000, 9999)}"
        val = rng.randint(1000, 9999)
        dist = f"Kestrel-{rng.randint(1, 9)}"
        needles.append({"id": sid, "value": f"{val} CR", "district": dist})
        pos = min(len(sentences) - 2, max(1, int(len(sentences) * frac)))
        sentences.insert(pos, f"SERIAL: {sid} valued {val} CR in district {dist}.")
    doc = " ".join(sentences)
    return doc, needles


def score(text: str, needles):
    correct, wrong, missing = [], [], []
    for nd in needles:
        if nd["id"] in text and nd["value"] in text:
            correct.append(nd["id"])
        elif nd["id"] in text:
            wrong.append(nd["id"])
        else:
            missing.append(nd["id"])
    return correct, wrong, missing


# --------------------------------------------------------------------- modes
def new_ctx(cfg, tr, tag):
    st = Store(OUT / "dbs" / f"{tag}.db")
    return Orchestrator(cfg, tr, st, log=lambda *a: None, progress=lambda *a: None), st


def run_direct(cfg, tr, question, tag):
    orch, st = new_ctx(cfg, tr, "d-" + tag)
    sid = st.session("b")
    msgs, _dropped = orch.direct_messages(sid, question)
    est = max(len(m["content"]) for m in msgs) / CHARS_PER_TOKEN
    t0 = time.monotonic()
    try:
        rep = tr.chat(msgs, max_tokens=cfg.direct_max_tokens, stream=False,
                      est_prompt_tokens=int(est))
        return dict(status="ok", answer=rep.content,
                    prompt=rep.prompt_tokens, completion=rep.completion_tokens,
                    calls=rep.attempts or 1, wall=time.monotonic() - t0)
    except TransportError as e:
        return dict(status=e.kind, answer="", prompt=None, completion=None,
                    calls=1, wall=time.monotonic() - t0)


def run_extended(cfg, tr, question, tag):
    orch, st = new_ctx(cfg, tr, "e-" + tag)
    sid = st.session("b")
    t0 = time.monotonic()
    try:
        ans = orch.ask(sid, question)
        stats = ans.stats
        if ans.error:
            status = "error"
        elif not ans.complete:
            status = "truncated"
        else:
            status = "ok"
        return dict(status=status,
                    answer=ans.text, prompt=stats.get("prompt_tokens"),
                    completion=stats.get("completion_tokens"),
                    calls=stats.get("calls"), wall=time.monotonic() - t0,
                    notes=ans.notes[:8], kind=ans.kind)
    except TransportError as e:
        return dict(status=e.kind, answer="", prompt=None, completion=None,
                    calls=1, wall=time.monotonic() - t0)


# ---------------------------------------------------------------- fake mode
class FakeTransport:
    """Simulates a PERFECT model + real llama-server failure signatures, so the
    whole harness (chunking paths included) can be validated without a PS5."""

    def __init__(self, cfg):
        self.cfg, self.base = cfg, "fake"

    def health(self, timeout=5):
        return {"ok": True, "status": 200, "body": ""}

    def chat(self, messages, *, max_tokens, temperature=None, think=None, stream=False,
             on_content=None, on_reasoning=None, est_prompt_tokens=0, retries=None):
        user = messages[-1]["content"]
        if len(user) > self.cfg.n_ctx * 3.8:
            raise TransportError("overflow", "prompt exceeds context window", 400,
                                 {"n_prompt_tokens": len(user) // 4, "n_ctx": self.cfg.n_ctx})
        import re
        found = re.findall(r"SERIAL: (VX-\d+) valued (\d+ CR) in district (\S+?)\.?", user)
        out = "\n".join(f"SERIAL: {a} valued {b} in district {c}" for a, b, c in found)
        p = int(len(user) / CHARS_PER_TOKEN)
        return Reply(content=out, finish="stop", prompt_tokens=p,
                     completion_tokens=max(10, len(out) // 4), wall_s=0.02,
                     tok_s=20.0, tok_s_source="fake")


# ---------------------------------------------------------------- PNG chart
FONT = {  # 3x5 uppercase glyphs as bit rows
    " ": "000 000 000 000 000", "0": "111 101 101 101 111", "1": "010 110 010 010 111",
    "2": "111 001 111 100 111", "3": "111 001 111 001 111", "4": "101 101 111 001 001",
    "5": "111 100 111 001 111", "6": "111 100 111 101 111", "7": "111 001 001 010 010",
    "8": "111 101 111 101 111", "9": "111 101 111 001 111",
    "A": "111 101 111 101 101", "B": "110 101 110 101 110", "C": "111 100 100 100 111",
    "D": "110 101 101 101 110", "E": "111 100 111 100 111", "F": "111 100 111 100 100",
    "G": "111 100 101 101 111", "H": "101 101 111 101 101", "I": "111 010 010 010 111",
    "J": "001 001 001 101 111", "K": "101 101 110 101 101", "L": "100 100 100 100 111",
    "M": "101 111 111 101 101", "N": "101 111 101 101 101", "O": "111 101 101 101 111",
    "P": "111 101 111 100 100", "Q": "111 101 101 111 001", "R": "110 101 110 101 101",
    "S": "111 100 111 001 111", "T": "111 010 010 010 010", "U": "101 101 101 101 111",
    "V": "101 101 101 101 010", "W": "101 101 111 111 101", "X": "101 101 010 101 101",
    "Y": "101 101 010 010 010", "Z": "111 001 010 100 111",
    "-": "000 000 111 000 000", ".": "000 000 000 000 010", "%": "101 001 010 100 101",
    "/": "001 001 010 100 100", "·": "000 010 000 000 000",
    "(": "010 100 100 100 010", ")": "010 001 001 001 010",
}


def png(width, height, px):
    raw = b"".join(b"\x00" + bytes(row) for row in px)

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def chart(rows, path: Path):
    W, H = 960, 600
    BG = (11, 14, 20); GRID = (35, 43, 61); TXT = (220, 227, 240)
    MUT = (139, 150, 173); COL = {"direct": (224, 93, 93), "extended": (77, 163, 255)}
    px = [bytearray(W * 3) for _ in range(H)]

    def put(x, y, rgb):
        if 0 <= x < W and 0 <= y < H:
            px[y][x * 3:x * 3 + 3] = bytes(rgb)

    def rect(x0, y0, w, h, rgb):
        for y in range(y0, y0 + h):
            for x in range(x0, x0 + w):
                put(x, y, rgb)

    def hline(x0, x1, y, rgb):
        for x in range(x0, x1):
            put(x, y, rgb)

    def vline(x, y0, y1, rgb):
        for y in range(y0, y1):
            put(x, y, rgb)

    def text(x, y, s, rgb, sc=2):
        cx = x
        for ch in s.upper():
            g = FONT.get(ch, FONT[" "]).split()
            for r_i, row in enumerate(g):
                for c_i, bit in enumerate(row):
                    if bit == "1":
                        rect(cx + c_i * sc, y + r_i * sc, sc, sc, rgb)
            cx += 4 * sc

    X0, X1, Y0, Y1 = 120, 900, 90, 500          # plot box
    plot_lens = sorted({r["length_tokens"] for r in rows}) or LENS
    acc = {m: {} for m in MODES}
    for r in rows:
        acc[r["mode"]].setdefault(r["length_tokens"], []).append(r["accuracy"])
    means = {m: {L: sum(v) / len(v) for L, v in d.items()} for m, d in acc.items()}

    for i in range(5):                            # grid + y labels
        yy = Y1 - int((Y1 - Y0) * i / 4)
        hline(X0, X1, yy, GRID)
        text(X0 - 60, yy - 5, f"{i * 25}", MUT, 2)
    vline(X0, Y0, Y1 + 1, GRID)
    hline(X0, X1, Y1, GRID)

    for i, L in enumerate(plot_lens):             # x labels
        xx = X0 + int((X1 - X0) * (i + 0.5) / len(plot_lens))
        text(xx - 16, Y1 + 14, f"{L // 1024}K", MUT, 2)

    def xpos(i):
        return X0 + int((X1 - X0) * (i + 0.5) / len(plot_lens))

    for m in MODES:                               # series
        pts = []
        for i, L in enumerate(plot_lens):
            v = 100.0 * means[m].get(L, 0.0)
            pts.append((xpos(i), Y1 - int((Y1 - Y0) * v / 100.0)))
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):   # simple line raster
            n = max(abs(bx - ax), abs(by - ay), 1)
            for k in range(n + 1):
                put(int(ax + (bx - ax) * k / n), int(ay + (by - ay) * k / n), COL[m])
        for (x, y) in pts:
            rect(x - 4, y - 4, 8, 8, COL[m])

    text(X0, 30, "PS5LM-EXTENDED  MULTI-NEEDLE RETRIEVAL", TXT, 3)
    text(X0, 58, "VIBE-CODED ON LINUX. POWERED BY A PLAYSTATION. DRIVEN BY CURIOSITY.", MUT, 2)
    rect(X1 - 220, Y0 - 46, 12, 12, COL["direct"]); text(X1 - 200, Y0 - 44, "DIRECT", TXT, 2)
    rect(X1 - 110, Y0 - 46, 12, 12, COL["extended"]); text(X1 - 90, Y0 - 44, "EXTENDED", TXT, 2)
    text(410, Y1 + 42, "INPUT LENGTH (NOMINAL TOKENS)", MUT, 2)
    text(30, 250, "ACCURACY %", MUT, 2)
    path.write_bytes(png(W, H, px))


# ------------------------------------------------------------------ outputs
def write_outputs(rows, meta):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "multi_needle.json").write_text(json.dumps({"meta": meta, "rows": rows}, indent=1))
    with open(OUT / "multi_needle.csv", "w", newline="") as fh:
        fields = ["mode", "length_tokens", "trial", "status", "needles_correct",
                  "needles_wrong", "needles_missing", "accuracy", "prompt_tokens",
                  "completion_tokens", "calls", "wall_s", "answer_chars", "gate"]
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    # report
    banner = ("> **SIMULATED HARNESS CHECK — FAKE TRANSPORT. NOT MODEL DATA. "
              "DO NOT PUBLISH.**" if meta.get("fake") else
              "> *Vibe-coded on Linux. Powered by a PlayStation. Driven by curiosity.*")
    lines = ["# PS5LM-Extended — Multi-Needle Long-Context Retrieval Benchmark", "",
             banner, "",
             f"Model: `{meta['model']}` · endpoint: `{meta['url']}` · seed: {meta['seed']} · "
             f"{NEEDLES} needles/document · {TRIALS} trials per length · "
             f"transport: host HTTP (no bridge cap) · scoring: exact match", "",
             "## Retrieval accuracy (%)", "",
             "| Input (tokens) | Direct | Extended | Direct calls | Extended calls |",
             "|---|---|---|---|---|"]
    for L in LENS:
        cells = [f"{L}"]
        for m in MODES:
            sel = [r for r in rows if r["mode"] == m and r["length_tokens"] == L]
            cells.append(f"{100 * sum(r['accuracy'] for r in sel) / max(1, len(sel)):.1f}")
        for m in MODES:
            sel = [r for r in rows if r["mode"] == m and r["length_tokens"] == L]
            cells.append(str(sum(r["calls"] for r in sel)))
        lines.append("| " + " | ".join(cells) + " |")
    fails = [r for r in rows if r["status"] != "ok"]
    lines += ["", f"Trials recorded: {len(rows)} (non-OK statuses: {len(fails)} — counted, "
                  "never excluded; failures score 0%).", "",
              "Status legend: ok · overflow (input beyond model window — the expected "
              "Direct-mode cliff) · truncated · error.", "",
              f"Artifacts: `multi_needle.csv` · `multi_needle.json` · `accuracy.png` · "
              f"generated {meta['ts']}"]
    (OUT / "BENCHMARK.md").write_text("\n".join(lines) + "\n")
    chart(rows, OUT / "accuracy.png")


# --------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fake", action="store_true", help="offline plumbing self-test")
    ap.add_argument("--quick", action="store_true", help="only 2 lengths (smoke)")
    args = ap.parse_args()

    cfg = Config.load()
    global OUT
    if args.fake:
        OUT = ROOT / "results-bench-fake"     # simulated data NEVER shares a dir with real results
    tr = FakeTransport(cfg) if args.fake else HttpTransport(cfg)
    lens = [4096, 16384] if args.quick else LENS
    if args.fake:
        cfg.direct_max_tokens = 2048

    done = {}
    if (OUT / "multi_needle.json").exists() and not args.fake:
        prev = json.loads((OUT / "multi_needle.json").read_text())
        if prev.get("meta", {}).get("fake"):
            print("WARN: previous results are FAKE-flagged; ignoring them for resume")
        else:
            done = {(r["mode"], r["length_tokens"], r["trial"]): r for r in prev["rows"]}
    rows = list(done.values())

    for L in lens:
        for t in range(1, TRIALS + 1):
            doc, needles = make_doc(L, t)
            q = doc + "\n\n" + QUESTION.format(n=NEEDLES)
            for m in MODES:
                key = (m, L, t)
                if key in done:
                    continue
                runner = run_direct if m == "direct" else run_extended
                res = runner(cfg, tr, q, f"{L}-{t}")
                c, w0, mi = score(res["answer"], needles)
                row = {"mode": m, "length_tokens": L, "trial": t, "status": res["status"],
                       "needles_correct": len(c), "needles_wrong": w0, "needles_missing": mi,
                       "accuracy": len(c) / NEEDLES, "prompt_tokens": res["prompt"],
                       "completion_tokens": res["completion"], "calls": res["calls"],
                       "wall_s": round(res["wall"], 1),
                       "answer_chars": len(res["answer"])}
                if m == "extended":
                    row["gate"] = res.get("kind", "")
                rows.append(row)
                print(json.dumps(row), flush=True)
                if not args.fake:
                    write_outputs(rows, {"model": cfg.model, "url": cfg.base_url,
                                         "seed": SEED, "fake": args.fake,
                                         "ts": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())})
    write_outputs(rows, {"model": cfg.model if not args.fake else "FAKE",
                         "url": getattr(cfg, "base_url", "fake"), "seed": SEED,
                         "fake": args.fake,
                         "ts": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())})
    print(f"DONE {len(rows)} rows -> {OUT}")


if __name__ == "__main__":
    main()
