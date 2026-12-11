"""ps5chat terminal client.

  python3 -m ps5chat                     # REPL over the file bridge (sandbox default)
  python3 -m ps5chat --transport http    # direct LAN call to the PS5 (run on the host)
  python3 -m ps5chat -q "question"       # one-shot

Modes: the orchestrator picks simple|multi|long per request; /force switches the
next request. Originals of every model call are in the SQLite store: /parts shows
the raw pieces behind a synthesized answer, /show <call_id> the verbatim reply.
"""
import argparse
import json
import sys

from .config import Config, home_dir
from .orchestrator import Orchestrator
from .store import Store
from .transport import BridgeTransport, HttpTransport, TransportError


def build_parser():
    ap = argparse.ArgumentParser(prog="ps5chat", description=__doc__.splitlines()[0])
    ap.add_argument("--transport", choices=("bridge", "http"),
                    default="bridge",
                    help="bridge = sandbox file queue (needs host runner); "
                         "http = direct to the PS5 (run this ON the host)")
    ap.add_argument("--url", help="override base_url (http transport; private/loopback only "
                                  "unless config allow_external=true)")
    ap.add_argument("--session", default=None, help="session name (default: 'cli')")
    ap.add_argument("--force", choices=("single", "plan"), default=None,
                    help="force simple one-call mode or planning mode for this session")
    ap.add_argument("-q", "--question", help="one-shot mode: ask and exit")
    ap.add_argument("--json", action="store_true", help="one-shot: print full result as JSON")
    ap.add_argument("--stats", action="store_true", help="print per-call stats after each answer")
    ap.add_argument("--thinking", action="store_true", help="stream hidden reasoning too (http)")
    return ap


def make_orch(cfg, args):
    store = Store(home_dir() / "ps5chat.db")
    if args.transport == "http":
        tr = HttpTransport(cfg)
    else:
        tr = BridgeTransport(cfg)
    logf = open(home_dir() / "ps5chat.log", "a", buffering=1)
    orch = Orchestrator(cfg, tr, store,
                        log=lambda *a: print(" ".join(str(x) for x in a), file=logf),
                        progress=lambda m: print(f"  … {m}", file=sys.stderr))
    return orch, store


HELP = """commands:
  /help /exit /sessions /session NAME /force [single|plan|auto] /stats on|off
  /parts            raw original replies behind the last answer
  /show CALLID      verbatim stored reply (content + hidden reasoning)
  /search QUERY     lexical search over the stored conversation
  /resume           continue the last paused job (steps already done are kept)
"""


def main(argv=None):
    args = build_parser().parse_args(argv)
    cfg = Config.load()
    if args.url:
        cfg.base_url = args.url
    orch, store = make_orch(cfg, args)
    session = args.session or "cli"
    sid = store.session(session, mode="bridge" if args.transport == "bridge" else "http")
    force, stats_on, last = args.force, args.stats, None
    paused_job = None

    def emit_stats(ans):
        s = dict(ans.stats)
        s.pop("per_call", None)
        print(f"  [{ans.kind}{'' if ans.complete else ' INCOMPLETE'}] "
              f"calls={s['calls']} prompt={s['prompt_tokens']} completion={s['completion_tokens']} "
              f"reasoning~{s['reasoning_tokens']} wall={s['wall_s']}s", file=sys.stderr)
        if stats_on:
            for c in ans.stats["per_call"]:
                print(f"    call {c['id']} {c['purpose']}/{c['subtask'] or '-'} "
                      f"p={c['prompt']} c={c['completion']} r~={c['reasoning']} "
                      f"{c['finish']} {c['wall']}s tok_s={c['tok_s']}", file=sys.stderr)

    def one_shot(text):
        nonlocal last, paused_job
        store.add_message(sid, "user", text, "ask")
        on_r = (lambda s: sys.stderr.write(s)) if (args.thinking and args.transport == "http") else None
        ans = orch.ask(sid, text, force=force, on_reasoning=on_r)
        last = ans
        paused_job = ans.job if ans.job and ans.job.status == "paused" else None
        mid = store.add_message(sid, "assistant", ans.text, ans.kind,
                                synthesized=ans.synthesized, call_ids=ans.call_ids)
        store.link_calls(mid, ans.call_ids)
        for n in ans.notes:
            print(f"  note: {n}", file=sys.stderr)
        emit_stats(ans)
        if args.json:
            print(json.dumps({"text": ans.text, "kind": ans.kind, "complete": ans.complete,
                              "synthesized": ans.synthesized, "error": ans.error,
                              "call_ids": ans.call_ids, "stats": ans.stats}, ensure_ascii=False))
        else:
            print(ans.text)
        if ans.synthesized or ans.kind != "simple":
            print("  (/parts shows the original replies)", file=sys.stderr)
        return 0 if not ans.error else 1

    if args.question:
        return one_shot(args.question)

    print(f"ps5chat · {args.transport} · {cfg.model.rsplit('/', 1)[-1]} · "
          f"ctx {cfg.n_ctx} · session '{session}'  (/help)", file=sys.stderr)
    while True:
        try:
            line = input("you> ").strip()
        except EOFError:
            return 0
        if not line:
            continue
        if line in ("/exit", "/quit"):
            return 0
        if line == "/help":
            print(HELP, end="", file=sys.stderr)
            continue
        if line.startswith("/force"):
            parts = line.split()
            force = parts[1] if len(parts) > 1 and parts[1] != "auto" else None
            print(f"  force={force or 'auto'}", file=sys.stderr)
            continue
        if line.startswith("/session "):
            session = line.split(None, 1)[1].strip()
            sid = store.session(session)
            print(f"  session='{session}'", file=sys.stderr)
            continue
        if line == "/sessions":
            for s in store.sessions():
                print(f"  #{s['id']} {s['name']} ({s['messages']} messages, {s['created']})",
                      file=sys.stderr)
            continue
        if line.startswith("/stats"):
            stats_on = not stats_on
            print(f"  stats={'on' if stats_on else 'off'}", file=sys.stderr)
            continue
        if line.startswith("/show "):
            c = store.call(int(line.split()[1]))
            if c:
                print(f"--- call {c['id']} · {c['purpose']}/{c['subtask'] or '-'} · {c['ts']} "
                      f"· {c['finish']} ---", file=sys.stderr)
                if c["reasoning"]:
                    print("[hidden reasoning]\n" + c["reasoning"], file=sys.stderr)
                print(c["content"])
            else:
                print("  no such call", file=sys.stderr)
            continue
        if line.startswith("/search "):
            for m in store.search(line.split(None, 1)[1], sid=None, limit=8):
                print(f"  msg #{m['id']} [{m['role']}] ({m['score']:.1f}) "
                      f"{m['content'][:90]}", file=sys.stderr)
            continue
        if line == "/resume":
            if paused_job is None:
                print("  nothing paused", file=sys.stderr)
                continue
            store.add_message(sid, "user", "(resumed) " + paused_job.question, "ask")
            ans = orch.ask(sid, paused_job.question, job=paused_job)
            last = ans
            paused_job = ans.job if ans.job and ans.job.status == "paused" else None
            mid = store.add_message(sid, "assistant", ans.text, ans.kind,
                                    synthesized=ans.synthesized, call_ids=ans.call_ids)
            store.link_calls(mid, ans.call_ids)
            print(ans.text)
            emit_stats(ans)
            continue
        if line == "/parts":
            if last is None:
                print("  nothing yet", file=sys.stderr)
                continue
            for p in last.parts:
                print(f"===== {p['id']}: {p['task'][:100]} =====")
                print(p["text"])
            continue
        try:
            one_shot(line)
        except TransportError as e:
            print(f"transport error: {e}", file=sys.stderr)
    return 0
