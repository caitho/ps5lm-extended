"""Terminal dashboard (stdlib ANSI, no curses): agents, task, pending ops,
approvals, results, usage, pause/resume/cancel controls.

Read-only refresh loop over the state dir + an input line for control commands.
Never mutates anything except through the same gated code paths as the CLI.
"""
import json
import os
import sys
import time

from . import protocol


def _dashboard(store, mode):
    lines = []
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    lines.append("── hermes-relay v0.1 ── %s ── mode: %s ──" % (now, mode))
    tasks = [store.load("tasks", k) for k in store.list_keys("tasks")]
    tasks = [t for t in tasks if t]
    active = [t for t in tasks if t["status"] not in protocol.__dict__.get("_TERMINAL", ("complete", "cancelled"))]
    lines.append("tasks: %d total | active: %s" % (
        len(tasks), ", ".join("%s:%s" % (t["id"], t["status"]) for t in active) or "none"))
    ops = [store.load("ops", k) for k in store.list_keys("ops")]
    ops = [o for o in ops if o]
    pend = [o for o in ops if o["status"] in ("proposed", "awaiting_approval")]
    lines.append("pending host operations: %d" % len(pend))
    for o in pend:
        flag = "" if o["valid"] else ("  [INVALID: %s]" % o["invalid_reason"])
        esc = "  [ESCALATE]" if o["escalate"] else ""
        lines.append("  op %s  %s  task=%s%s%s" % (
            o["id"], json.dumps(o["command"]),
            o["task_id"], flag, esc))
        lines.append("      why: %s" % json.dumps(o["rationale"]))
    done = [o for o in ops if o["status"] == "executed"]
    if done:
        lines.append("recent executed:")
        for o in done[-5:]:
            lines.append("  op %s rc=%s  %s" % (o["id"], o.get("rc"), json.dumps(o["command"])))
    # usage from reviews
    tot_in = tot_out = 0
    for t in tasks:
        u = ((t.get("review") or {}).get("usage")) or {}
        tot_in += u.get("input_tokens", 0) or 0
        tot_out += u.get("output_tokens", 0) or 0
    lines.append("codex usage this project: in=%d out=%d (ChatGPT-plan meter)" % (tot_in, tot_out))
    tail = store.journal_load()[-6:]
    lines.append("journal tail:")
    for e in tail:
        lines.append("  %s %-8s %-6s->%-6s %s" % (
            time.strftime("%H:%M:%S", time.localtime(e["ts"])), e["verb"],
            e["from"], e["to"], json.dumps(e["payload"], ensure_ascii=True)[:70]))
    lines.append("host execution disabled | reject <op> [why] | pause <task> | resume <task> |")
    lines.append("          cancel <task> | quit")
    return "\n".join("".join(c if c.isprintable() else ascii(c)[1:-1] for c in line)
                     for line in lines)


def loop(store, mode, interval=3.0):
    if not sys.stdin or not sys.stdin.isatty():
        print(_dashboard(store, mode))
        return
    try:
        cmd = ""
        while True:
            sys.stdout.write("\x1b[2J\x1b[H")
            print(_dashboard(store, mode))
            try:
                cmd = input("relay> ").strip()
            except EOFError:
                return
            if not cmd:
                time.sleep(interval)
                continue
            if cmd == "quit":
                return
            _control(store, cmd, mode)
    except KeyboardInterrupt:
        print("\n(ui closed)")


def _control(store, cmd, mode):
    from .cli import _do  # late import to avoid cycle
    parts = cmd.split()
    _do(store, parts[0], parts[1:], mode=mode)
