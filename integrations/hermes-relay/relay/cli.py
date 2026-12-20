"""CLI: bin/hermes-relay -> python3 -m relay.cli

State dir precedence: --state > $HERMES_RELAY_STATE > <repo>/state.
Every mutating path goes through engine/executor gates — no shortcuts here.
"""
import argparse
import json
import os
import sys
import subprocess

from . import protocol
from .store import Store
from .engine import Engine
from .executor import checked, require_boundary
from .agents import LocalReviewer, CodexAgent

MODES = ("observe", "supervised")


def _repo_default_state():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "state", "session-2026-12-17-final")


def build_parser():
    p = argparse.ArgumentParser(prog="hermes-relay", description="Hermes<->Codex orchestration relay v0.1")
    p.add_argument("--state", default=os.environ.get("HERMES_RELAY_STATE") or _repo_default_state())
    p.add_argument("--mode", default="supervised", choices=MODES)
    # Keep the previously verified provider defaults until local E2E passes.
    p.add_argument("--reviewer", default="codex", choices=("local","codex"))
    p.add_argument("--hermes-provider", default="profile", choices=("local","profile"))
    p.add_argument("--context", action="append", default=[], metavar="MARKDOWN",
                   help="explicitly attach one allowlisted Markdown reference file")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    t = sub.add_parser("task"); t.add_argument("prompt"); t.add_argument("--until", default="review", choices=("report", "review", "all"))
    sub.add_parser("status")
    sub.add_parser("ops")
    a = sub.add_parser("approve"); a.add_argument("op_id")
    rj = sub.add_parser("reject"); rj.add_argument("op_id"); rj.add_argument("--reason", default="rejected by human")
    ex = sub.add_parser("execute"); ex.add_argument("op_id")
    pa = sub.add_parser("pause"); pa.add_argument("task_id")
    rs = sub.add_parser("resume"); rs.add_argument("task_id")
    ca = sub.add_parser("cancel"); ca.add_argument("task_id"); ca.add_argument("--reason", default="cancelled")
    j = sub.add_parser("journal"); j.add_argument("--task", default=None)
    sh = sub.add_parser("show", help="display a task prompt, report, review and usage"); sh.add_argument("task_id")
    r = sub.add_parser("run"); r.add_argument("prompt"); r.add_argument("--until", default="review", choices=("report", "review", "all"))
    cp = sub.add_parser("complete"); cp.add_argument("task_id")
    sub.add_parser("ui")
    sub.add_parser("hostcheck")
    sub.add_parser("init-baseline")
    sub.add_parser("recover")
    return p


def _eng(store, args):
    reviewer = LocalReviewer() if args.reviewer == "local" else CodexAgent()
    return Engine(store, mode=args.mode, codex=reviewer,
                  local_hermes=args.hermes_provider=="local")


def _print(obj):
    print(json.dumps(obj, indent=1, ensure_ascii=True, sort_keys=True) if isinstance(obj, (dict, list)) else obj)


def cmd_run(store, args, prompt, until):
    eng = _eng(store, args)

    def report_ready(task):
        print("\n=== implementation agent report | task %s ===" % task["id"])
        print(_display(task.get("report") or ""))

    def review_ready(review):
        print("\n=== reviewer response | verdict %s ===" % review.get("verdict"))
        print("Summary:", _display(review.get("summary", "")))
        print("Risks:", _display(json.dumps(review.get("risks", []), ensure_ascii=False, indent=2)))
        print("Proposed operations:", _display(json.dumps(review.get("ops", []), ensure_ascii=False, indent=2)))

    prompt, supplied = _contextualize(prompt, args.context)
    if supplied:
        print("Reference documents supplied by relay:", ", ".join(supplied))
    task, note = eng.run(prompt, until=until, on_report=report_ready, on_review=review_ready)
    print("note:", note)
    if task:
        _print({"id": task["id"], "status": task["status"],
                "review_ops": task.get("review_ops", []),
                "verdict": (task.get("review") or {}).get("verdict")})


def cmd_task(store, args):
    eng = _eng(store, args)
    prompt, supplied = _contextualize(args.prompt, args.context)
    if supplied:
        print("Reference documents supplied by relay:", ", ".join(supplied))
    task = eng.create(prompt)
    if task is None:
        print("REFUSED: duplicate task prompt (dedupe)."); return 1
    print("task created:", task["id"])
    t, note = eng.step_report(task["id"])
    print("report:", note)
    if t and t.get("report"):
        print("\n=== implementation agent report | task %s ===" % t["id"])
        print(_display(t["report"]))
    if t and args.until != "report":
        rev, note = eng.step_review(task["id"])
        print("review:", note)
        if rev:
            print("\n=== reviewer response | verdict %s ===" % rev.get("verdict"))
            print("Summary:", _display(rev.get("summary", "")))
            print("Risks:", _display(json.dumps(rev.get("risks", []), ensure_ascii=False, indent=2)))
            print("Proposed operations:", _display(json.dumps(rev.get("ops", []), ensure_ascii=False, indent=2)))
    return 0


def _display(value):
    return "".join(ch if ch in "\n\t" or ch.isprintable() else "\\u%04x" % ord(ch)
                   for ch in str(value))


def _contextualize(prompt, paths):
    if not paths:
        return prompt, []
    from .context import inject
    return inject(prompt, paths)


def cmd_show(store, task_id):
    from . import integrity
    ok, detail = integrity.verify(store)
    task = store.load("tasks", task_id)
    if not task:
        print("REFUSED no such task")
        return 2
    events = store.journal_load(task_id=task_id)
    timing = {e["verb"]: e.get("payload", {}).get("seconds") for e in events
              if e.get("verb") in ("report", "review")}
    report_usage = next((e.get("payload", {}).get("usage", {}) for e in events
                         if e.get("verb") == "report"), {})
    review = task.get("review") or {}
    print("Task:", task["id"], "status:", task.get("status"))
    print("Baseline verification:", detail if ok else "unverified (" + detail + ")")
    print("\nPrompt:\n" + _display(task.get("prompt", "")))
    print("\nImplementation agent report:\n" + _display(task.get("report") or "(not available)"))
    print("\nReviewer summary:\n" + _display(review.get("summary") or "(not available)"))
    print("Reviewer risks:\n" + _display(json.dumps(review.get("risks", []), ensure_ascii=False, indent=2)))
    print("Proposed operations:\n" + _display(json.dumps(review.get("ops", []), ensure_ascii=False, indent=2)))
    print("Final verdict:", review.get("verdict", "pending"))
    print("Timing (seconds):", json.dumps(timing, sort_keys=True))
    print("Token usage:", json.dumps({"implementation_agent": report_usage,
                                      "reviewer": review.get("usage", {})}, sort_keys=True))
    return 0


def cmd_approve(store, args, op_id):
    require_boundary()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("interactive confirmation required")
    spec = checked(store, op_id, args.mode)
    digest = protocol.content_sha(spec)
    _print(spec)
    print("SHA256", digest)
    if input("Type the full digest to approve once > ") != digest:
        raise ValueError("confirmation declined")
    store.approve_op(op_id, digest, args.mode)
    return 0


def cmd_reject(store, args, op_id, reason):
    op = store.reject(op_id)
    env = protocol.make_envelope("reject", op["task_id"], "human", "relay",
                                 {"op_id": op_id, "reason": reason})
    store.journal_append(env)
    print("rejected", op_id)
    return 0


def cmd_execute(store, args, op_id):
    eng = _eng(store, args)
    status, detail = eng.executor.execute(op_id, args.mode)
    print("execute:", status, detail)
    return 0 if status in ("executed",) else 2


def cmd_status(store, args):
    from . import integrity
    ok_i, detail_i = integrity.verify(store)
    if not ok_i:
        print("INTEGRITY ABORT: %s" % detail_i)
        return 3
    out = []
    for k in store.list_keys("tasks"):
        t = store.load("tasks", k)
        out.append({"id": t["id"], "status": t["status"], "mode": t["mode"],
                    "iterations": t["iterations"], "prompt": t["prompt"][:60],
                    "ops": t.get("review_ops", []),
                    "usage": (t.get("review") or {}).get("usage"),
                    "verdict": (t.get("review") or {}).get("verdict")})
    _print(out)
    return 0


def cmd_ops(store, args):
    out = []
    for k in store.list_keys("ops"):
        o = store.load("ops", k)
        out.append({"id": o["id"], "status": o["status"], "command": o["command"],
                    "valid": o["valid"], "escalate": o["escalate"],
                    "host_execution": "disabled",
                    "task": o["task_id"]})
    _print(out)
    return 0


def cmd_journal(store, args):
    for e in store.journal_load(task_id=args.task):
        print(json.dumps(e, ensure_ascii=True))
    return 0


def cmd_pause(store, args):
    _eng(store, args).pause(args.task_id); print("paused", args.task_id); return 0


def cmd_resume(store, args):
    _eng(store, args).resume(args.task_id); print("resumed", args.task_id); return 0


def cmd_cancel(store, args):
    _eng(store, args).cancel(args.task_id, args.reason); print("cancelled", args.task_id); return 0


def cmd_complete(store, args, task_id):
    eng = _eng(store, args)
    task = eng.step_complete(task_id)
    print("task", task["id"], "status:", task["status"])
    return 0


def cmd_recover(store, args):
    ids = store.recover()
    print("stalled tasks (marked for review; use resume/cancel):", ids or "none")
    return 0


def _do(store, verb, rest, mode="supervised"):
    """Dispatch used by both CLI and interactive UI control line."""
    ns = argparse.Namespace(mode=mode, task_id=None, reason=None)
    if verb == "approve" and rest:
        return cmd_approve(store, ns, rest[0])
    if verb == "reject" and rest:
        return cmd_reject(store, ns, rest[0], " ".join(rest[1:]) or "rejected by human")
    if verb == "execute" and rest:
        return cmd_execute(store, ns, rest[0])
    if verb in ("pause", "resume", "cancel") and rest:
        ns.task_id = rest[0]
        ns.reason = " ".join(rest[1:]) or verb + "d by human"
        fn = {"pause": cmd_pause, "resume": cmd_resume, "cancel": cmd_cancel}[verb]
        return fn(store, ns)
    if verb == "complete" and rest:
        return cmd_complete(store, ns, rest[0])
    print("usage (ui): approve|reject|execute|pause|resume|cancel|complete <id> [text]")
    return 1


def main(argv=None):
    args = build_parser().parse_args(argv)
    cmd = args.cmd
    if cmd == "hostcheck":
        from .hostcheck import main as check
        try:
            return check()
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            print("ChatGPT sign-in could not be verified")
            return 2
    try:
        store = Store(args.state)
        if cmd == "init-baseline":
            from . import integrity
            b = integrity.build_baseline(store)
            print("baseline recorded for %d core files" % len(b))
            return 0
        return _dispatch(store, args, cmd)
    except Exception as exc:
        from .engine import IntegrityError, LimitsError
        if isinstance(exc, IntegrityError):
            print("INTEGRITY ABORT: %s" % exc)
            return 3
        if isinstance(exc, LimitsError):
            print("LIMITS HALT: %s" % exc)
            return 4
        if isinstance(exc, subprocess.SubprocessError):
            print("REFUSED agent or verification process failed")
            return 2
        print("REFUSED", ascii(str(exc)))
        return 2


def _dispatch(store, args, cmd):
    if cmd == "init":
        os.makedirs(args.state, exist_ok=True)
        print("state ready at", store.root)
        return 0
    if cmd == "task":
        return cmd_task(store, args)
    if cmd == "run":
        return cmd_run(store, args, args.prompt, args.until)
    if cmd == "status":
        return cmd_status(store, args)
    if cmd == "ops":
        return cmd_ops(store, args)
    if cmd == "approve":
        return cmd_approve(store, args, args.op_id)
    if cmd == "reject":
        return cmd_reject(store, args, args.op_id, args.reason)
    if cmd == "execute":
        return cmd_execute(store, args, args.op_id)
    if cmd == "journal":
        return cmd_journal(store, args)
    if cmd == "show":
        return cmd_show(store, args.task_id)
    if cmd == "pause":
        return cmd_pause(store, args)
    if cmd == "resume":
        return cmd_resume(store, args)
    if cmd == "cancel":
        return cmd_cancel(store, args)
    if cmd == "recover":
        return cmd_recover(store, args)
    if cmd == "complete":
        return cmd_complete(store, args, args.task_id)
    if cmd == "ui":
        from . import ui
        ui.loop(store, args.mode)
        return 0
    print("unknown command", cmd)
    return 2


if __name__ == "__main__":
    sys.exit(main())
