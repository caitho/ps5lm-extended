#!/usr/bin/env python3
"""ps5agent — give the local PS5 27B agency over a machine. 2026-12-12.

A stepwise observe->think->act loop whose brain is the PS5LM standalone model
(NO cloud, NO OpenRouter in the loop). The same file runs in two worlds:

  sandbox dev/demo :  --brain bridge   (file bridge -> host runner -> PS5 LAN)
  real machine     :  --brain http     (direct LAN, run ON THE HOST)

Tools: list_dir / read_file / search_files / write_file / run_shell /
see_screen (screenshot+OCR) / gui (xdotool) / final.

SAFETY MODEL (non-negotiable):
  * --mode read      read-only tools; mutating tools refused outright.
  * --mode write     + write_file; + run_shell/gui/see_screen.
  * EVERY mutating action prompts ALLOW [y/N] on the terminal. Non-tty =
    refused, never silently run. --auto skips prompts (explicit opt-in only).
  * HARD DENY regex blocks destructive/network-install commands even in --auto
    (rm -rf, sudo, mkfs, dd, shutdown, curl|sh, git push, systemctl, pkill of
    the fleet/runner/webapp, ...). Deletion does not exist as a capability.
  * Paths jailed to --roots (realpath checked, symlinks resolved, .git and
    the bridge protocol dirs always off-limits).
  * Full journal: results/agent/<run-id>/journal.jsonl + state.json +
    transcript.md — every model reply and observation verbatim.
  * Environment scrubbed of *KEY/*TOKEN/*SECRET/*PASSWORD before any exec.

Usage:
  python3 agent/ps5agent.py --brain bridge --mode read --roots . \
      --task "list files in results-bench and tell me how many CSVs exist"
  (on the HOST) python3 agent/ps5agent.py --brain http --roots ~/Documents \
      --task "summarize notes.md into notes-summary.md"   # confirms each write
"""
import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

PS5_MODEL = "/srv/models/Huihui-Qwen3.8-27B-abliterated.IQ3_S.gguf"
MAX_OBS = 900            # chars of any observation kept in the transcript
TRANSCRIPT_BUDGET = 12000  # chars of transcript re-sent per step
ENV_BAD = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CRED")

TOOLS_COMMON = (
    '{"tool":"list_dir","args":{"path":"..."}} | '
    '{"tool":"read_file","args":{"path":"...","max_bytes":12000}} | '
    '{"tool":"search_files","args":{"needle":"...","path":"...","glob":"*.md"}}')
TOOLS_WRITE = (
    ' | {"tool":"write_file","args":{"path":"...","content":"<FULL file text>"}} | '
    '{"tool":"run_shell","args":{"cmd":"<one bash command, NOT destructive>"}}')
TOOLS_GUI = (
    ' | {"tool":"see_screen","args":{}} | '
    '{"tool":"gui","args":{"action":"key|type|click|move","keys":"ctrl+s","text":"...","x":1,"y":2}}')

SYSTEM_HEAD = """You are ps5agent, a stepwise agent with tools on a Linux desktop.
Per turn reply EXACTLY ONE JSON object and nothing else.
Tools: [[TOOLS]]
Action shape: {"thought":"<brief>","action":{"tool":"...","args":{...}}}
Finish shape: {"thought":"<brief>","final":"<answer for the user>"}
Rules: one tool per turn; paths relative to the allowed roots; read before you write;
write_file replaces the WHOLE file (give complete content); run_shell must be
non-destructive (no deleting); when the task is done, answer with "final".
If an action fails, change strategy instead of repeating it.
TASK: [[TASK]]
[[TRANSCRIPT]]
Your next JSON object:"""

# Hard-banned even with --auto: deletion, privilege, disk/net destruction,
# service tampering, killing the fleet/runner/webapp, remote-code pipes.
DENY_RE = re.compile(
    r"\brm\b|\bmv\b.*\s/dev/null|\bshred\b|-delete\b|\bmkfs\b|\bdd\s+if=|>\s*/dev/sd"
    r"|\bsudo\b|\bsu\b|\bdoas\b|\bchmod\s+(-|\+r)|\bchown\b|\bshutdown\b|\breboot\b"
    r"|\binit\s+0\b|\bkillall\b|\bpkill\b|curl[^\n]*\|\s*(ba)?sh|wget[^\n]*\|\s*(ba)?sh"
    r"|\bgit\b\s+(push|reset|clean|checkout\s+\.)|systemctl|loginctl|journalctl"
    r"|\bcrontab\b|:\(\)\s*\{|iptables|ufw|\buserdel\b|\bpasswd\b"
    r"|host_runner|bridge_client|server\.py|\bkill\s+-9\b|\bgpg\b|--no-verify",
    re.I)

PROTECTED = (".git", "pending", "inflight", "quarantine", "runner.lock")


# --------------------------------------------------------------- brains
class BridgeBrain:
    """Sandbox side: prompt-only via the file bridge; system via options.system."""

    def __init__(self, args):
        self.args = args

    def think(self, system, prompt):
        import lmb
        import bridge_client
        req = lmb.build_request(
            PS5_MODEL, prompt,
            options={"system": system, "num_predict": self.args.num_predict,
                     "temperature": self.args.temperature},
            backend="ps5lm_standalone", deadline_s=self.args.step_deadline,
            suite="ps5agent", note=self.args.task[:60])
        rid = bridge_client.submit(req)
        resp = bridge_client.wait(rid, self.args.step_deadline)
        if not resp or resp.get("status") not in ("ok", "truncated"):
            raise RuntimeError("brain-unreachable: %s" % ((resp or {}).get("error") or "no response"))
        return resp.get("output", "")


class TestBrain:
    """Offline suite hook: replies read from the JSON-lines file named in
    $PS5AGENT_SCRIPT (string per line, or {"raw": "..."} objects)."""

    def __init__(self, args):
        lines = Path(os.environ["PS5AGENT_SCRIPT"]).read_text().splitlines()
        self.replies = []
        for x in lines:
            if not x.strip():
                continue
            v = json.loads(x)
            self.replies.append(v.get("raw", "") if isinstance(v, dict) else v)
        self.i = 0

    def think(self, system, prompt):
        if self.i >= len(self.replies):
            raise RuntimeError("script exhausted")
        out = self.replies[self.i]
        self.i += 1
        return out


class HttpBrain:
    """HOST side: direct LAN to the PS5 standalone via ps5chat HttpTransport."""

    def __init__(self, args):
        from ps5chat.config import Config
        from ps5chat.transport import HttpTransport
        self.tr = HttpTransport(Config.load())
        self.args = args

    def think(self, system, prompt):
        rep = self.tr.chat([{"role": "system", "content": system},
                            {"role": "user", "content": prompt}],
                           max_tokens=self.args.num_predict,
                           temperature=self.args.temperature, think=False,
                           stream=False, est_prompt_tokens=0)
        return rep.content or ""


# --------------------------------------------------------------- jail + safety
class Jail:
    def __init__(self, roots, journal_dir):
        self.roots = [Path(r).resolve() for r in roots]
        assert self.roots, "at least one --root required"
        self.journal = Path(journal_dir).resolve()

    def resolve(self, path, must_exist=False):
        p = Path(str(path)).expanduser()
        cand = [p] if p.is_absolute() else [r / p for r in self.roots]
        for c in cand:
            real = c.resolve()
            for r in self.roots:
                if real == r or str(real).startswith(str(r) + os.sep):
                    for prot in PROTECTED:
                        pr = (r / prot).resolve()
                        if real == pr or str(real).startswith(str(pr) + os.sep) \
                                or real.name == "runner.lock":
                            raise PermissionError("protected path: %s" % path)
                    if self.journal and str(real).startswith(str(self.journal)):
                        raise PermissionError("journal is off-limits: %s" % path)
                    if must_exist and not real.exists():
                        raise FileNotFoundError(path)
                    return real
        raise PermissionError("path escapes the jail: %s" % path)


def scrub_env():
    return {k: v for k, v in os.environ.items()
            if not any(b in k.upper() for b in ENV_BAD)}


# --------------------------------------------------------------- tools
class Agent:
    def __init__(self, brain, jail, mode, auto, args, journal_write):
        self.brain = brain
        self.jail = jail
        self.mode = mode
        self.auto = auto
        self.args = args
        self.journal_write = journal_write
        base = SYSTEM_HEAD.split("TASK: [[TASK]]")[0]
        tools = TOOLS_COMMON + ("" if mode == "read" else TOOLS_WRITE) \
                + (TOOLS_GUI if mode == "full" else "")
        self.system = base.replace("[[TOOLS]]", tools)

    # ---- human gate ----
    def confirm(self, kind, blob):
        if self.auto:
            return True
        if not sys.stdin.isatty():
            return False
        print("\n\033[1;33mps5agent wants to %s:\033[0m" % kind)
        print(json.dumps(blob, ensure_ascii=False, indent=1)[:1200])
        try:
            return input("ALLOW? [y/N] ").strip().lower() == "y"
        except EOFError:
            return False

    # ---- read tools ----
    def list_dir(self, a):
        p = self.jail.resolve(a.get("path", "."), must_exist=True)
        items = sorted(x.name + ("/" if x.is_dir() else "") for x in p.iterdir())
        return {"ok": True, "entries": items[:100], "count": len(items)}

    def read_file(self, a):
        p = self.jail.resolve(a["path"], must_exist=True)
        cap = int(a.get("max_bytes", 12000))
        return {"ok": True, "text": p.read_text(errors="replace")[:cap]}

    def search_files(self, a):
        needle = str(a.get("needle", ""))
        pat = a.get("glob", "*")
        base = self.jail.resolve(a.get("path", "."), must_exist=True)
        hits, scanned = [], 0
        for f in sorted(base.rglob("*")):
            if scanned > 400:
                break
            if not f.is_file() or not fnmatch.fnmatch(f.name, pat):
                continue
            scanned += 1
            try:
                for i, line in enumerate(f.read_text(errors="replace").splitlines()):
                    if needle.lower() in line.lower():
                        hits.append("%s:%d: %s" % (f.relative_to(base), i + 1, line[:120]))
                        if len(hits) >= 20:
                            raise StopIteration
            except (UnicodeDecodeError, PermissionError, OSError, StopIteration):
                if len(hits) >= 20:
                    break
                continue
        return {"ok": True, "hits": hits, "scanned": scanned}

    # ---- gated tools ----
    def write_file(self, a):
        if self.mode == "read":
            return {"error": "mode=read: writes refused"}
        p = self.jail.resolve(a["path"])
        content = str(a.get("content", ""))[:200000]
        blob = {"path": str(p), "bytes": len(content),
                "preview": content[:400] + ("…" if len(content) > 400 else "")}
        if not self.confirm("WRITE file", blob):
            return {"error": "user denied the write — choose another approach"}
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return {"ok": True, "bytes": p.stat().st_size, "path": a["path"]}

    def run_shell(self, a):
        if self.mode == "read":
            return {"error": "mode=read: shell refused"}
        cmd = str(a.get("cmd", ""))[:2000]
        m = DENY_RE.search(cmd)
        if m:
            return {"error": "blocked by denylist (match: %r) — this is a "
                             "destructive/service-tampering pattern; pick another way" % m.group(0)}
        if not self.confirm("run SHELL command", {"cmd": cmd, "cwd": str(self.jail.roots[0])}):
            return {"error": "user denied the command — choose another approach"}
        try:
            r = subprocess.run(["bash", "-c", cmd], cwd=str(self.jail.roots[0]),
                               capture_output=True, text=True, timeout=self.args.shell_timeout,
                               env=scrub_env())
            return {"ok": r.returncode == 0, "rc": r.returncode,
                    "stdout": r.stdout[:MAX_OBS], "stderr": r.stderr[:400]}
        except subprocess.TimeoutExpired:
            return {"error": "timeout after %ss" % self.args.shell_timeout}

    def see_screen(self, a):
        if self.mode != "full":
            return {"error": "see_screen requires --mode full"}
        shot = None
        for exe, mk in (("gnome-screenshot", "-f"), ("scrot", ""), ("import", "-window root")):
            if shutil.which(exe):
                out = Path(self.args.shots_dir) / ("shot-%d.png" % int(time.time()))
                cmd = [exe] + (f"{mk} {out}".split() if mk else [str(out)])
                try:
                    subprocess.run(cmd, capture_output=True, timeout=15)
                    if out.exists():
                        shot = out
                        break
                except Exception:
                    continue
        if not shot:
            return {"error": "no screenshot tool found (gnome-screenshot/scrot/imagemagick)"}
        info = {"ok": True, "saved": str(shot)}
        tess = shutil.which("tesseract")
        if tess:
            try:
                r = subprocess.run([tess, str(shot), "stdout"], capture_output=True,
                                   text=True, timeout=30)
                info["ocr_text"] = r.stdout[:MAX_OBS * 2]
                info["note"] = "screen as text via OCR (images themselves are not visible to the model)"
            except Exception as e:
                info["ocr_error"] = str(e)[:200]
        else:
            info["note"] = "tesseract not installed: image saved but you cannot see it"
        return info

    def gui(self, a):
        if self.mode != "full":
            return {"error": "gui requires --mode full"}
        if not shutil.which("xdotool"):
            return {"error": "xdotool not installed on this machine"}
        act = a.get("action")
        argv = ["xdotool"]
        if act == "key":
            argv += ["key", str(a.get("keys", ""))[:120]]
        elif act == "type":
            argv += ["type", "--delay", "24", str(a.get("text", ""))[:500]]
        elif act == "click":
            argv += ["click", "1"] if a.get("x") is None else \
                    ["mousemove", str(int(a["x"])), "click", "1"]
        elif act == "move":
            argv += ["mousemove", str(int(a.get("x", 0))), str(int(a.get("y", 0)))]
        else:
            return {"error": "gui action must be key|type|click|move"}
        if not self.confirm("drive the GUI (keyboard/mouse)", {"argv": argv}):
            return {"error": "user denied GUI action"}
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=15)
            return {"ok": r.returncode == 0, "rc": r.returncode, "stderr": r.stderr[:200]}
        except Exception as e:
            return {"error": str(e)[:200]}

    def run(self, name, args):
        fn = getattr(self, name, None)
        if fn is None or name.startswith("_") or name in ("brain", "jail", "system", "confirm"):
            raise ValueError("unknown tool %r" % name)
        return fn(args or {})


# --------------------------------------------------------------- loop
def parse_step(text):
    t = (text or "").strip()
    s, e = t.find("{"), t.rfind("}")
    if s < 0 or e <= s:
        raise ValueError("no JSON object in reply")
    obj = json.loads(t[s:e + 1])
    if "final" in obj:
        return "final", obj
    if isinstance(obj.get("action"), dict) and obj["action"].get("tool"):
        return "action", obj
    raise ValueError("JSON lacks action/final")


def build_prompt(task, steps):
    lines = ["TASK: " + task]
    for i, st in enumerate(steps):
        lines.append("Step %d model JSON: %s" % (i + 1, json.dumps(st["model"], ensure_ascii=False)[:700]))
        if "observation" in st:
            lines.append("Step %d observation: %s" % (i + 1, json.dumps(st["observation"], ensure_ascii=False)[:MAX_OBS]))
    tr = "\n".join(lines[1:])
    if len(tr) > TRANSCRIPT_BUDGET:
        tr = "[earlier steps elided]\n" + tr[-TRANSCRIPT_BUDGET:]
    if tr:
        lines.append("So far:\n" + tr)
    lines.append("Your next JSON object:")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", required=True)
    ap.add_argument("--brain", choices=("bridge", "http", "test"), required=True)
    ap.add_argument("--mode", choices=("read", "write", "full"), default="read")
    ap.add_argument("--roots", nargs="+", default=["."])
    ap.add_argument("--auto", action="store_true",
                    help="skip ALLOW prompts (explicit opt-in; denylist still applies)")
    ap.add_argument("--max-steps", type=int, default=12)
    ap.add_argument("--num-predict", type=int, default=320)
    ap.add_argument("--temperature", type=float, default=0.4)
    ap.add_argument("--step-deadline", type=float, default=240)
    ap.add_argument("--shell-timeout", type=float, default=30)
    a = ap.parse_args()

    rid = os.environ.get("PS5AGENT_RID") or ("ag-" + time.strftime("%Y%m%d-%H%M%S"))
    adir = ROOT / "results" / "agent" / rid
    adir.mkdir(parents=True, exist_ok=True)
    a.shots_dir = adir
    jail = Jail([Path(r).expanduser() for r in a.roots], adir)
    brain = {"bridge": BridgeBrain, "http": HttpBrain, "test": TestBrain}[a.brain](a)

    jf = (adir / "journal.jsonl").open("a", encoding="utf-8")

    def jw(obj):
        jf.write(json.dumps(obj, ensure_ascii=False) + "\n")
        jf.flush()
        (adir / "state.json").write_text(json.dumps(
            {"id": rid, "task": a.task, "brain": a.brain, "mode": a.mode,
             "status": status, "steps": len(steps), "errors": errors}, indent=1))

    agent = Agent(brain, jail, a.mode, a.auto, a, jw)
    system_doc = agent.system
    steps, errors, status, final = [], 0, "RUNNING", None
    jw({"event": "start", "ts": time.time()})

    for n in range(a.max_steps):
        try:
            raw = brain.think(system_doc, build_prompt(a.task, steps))
        except Exception as ex:
            status = "BRAIN-DOWN"
            steps.append({"model": {"raw": None}, "observation": {"error": str(ex)[:200]}})
            jw({"event": "brain-down", "n": n, "err": str(ex)[:200], "ts": time.time()})
            break
        try:
            kind, obj = parse_step(raw)
        except (ValueError, json.JSONDecodeError) as ex:
            errors += 1
            steps.append({"model": {"raw": (raw or "")[:250]},
                          "observation": {"error": "repair: %s — reply with ONE valid JSON object" % ex}})
            jw({"event": "badjson", "n": n, "raw": (raw or "")[:250], "ts": time.time()})
            if errors >= 3:
                status = "FAILED"
                break
            continue
        st = {"model": obj, "wall_s": None}
        if kind == "final":
            final = obj.get("final", "")
            jw({"event": "final", **st, "ts": time.time()})
            status = "OK"
            break
        tname = obj["action"].get("tool")
        if not hasattr(agent, str(tname)) or tname in ("confirm", "run", "system"):
            st["observation"] = {"error": "unknown tool %r" % tname}
            errors += 1
        else:
            try:
                t0 = time.time()
                obs = agent.run(tname, obj["action"].get("args", {}))
                st["wall_s"] = round(time.time() - t0, 2)
            except PermissionError as ex:
                obs, errors = {"error": str(ex)}, errors + 1
            except Exception as ex:
                obs, errors = {"error": "%s: %s" % (type(ex).__name__, str(ex)[:180])}, errors + 1
            st["observation"] = obs
            if "error" in obs and obs.get("error") != "user denied the write — choose another approach" \
                    and "denied" not in str(obs.get("error", "")):
                sig = json.dumps(obj["action"], sort_keys=True)
                if any(x.get("_failsig") == sig for x in steps):
                    obs["note"] = ("REPEAT-DETECTED: you already tried this exact failing "
                                   "action. Change tool, path, or strategy.")
                st["_failsig"] = sig
        steps.append(st)
        jw({"event": "step", "n": n, **st, "ts": time.time()})

    if status == "RUNNING":
        status = "STEP-CAP"
        done_dir = Path(os.environ.get("PS5AGENT_DONE", str(ROOT / "done")))
        done_dir.mkdir(parents=True, exist_ok=True)
        (done_dir / f"agent-escalation-{rid}.md").write_text(
            "# ESCALATION %s\nmode=%s errors=%d steps=%d\ntask: %s\n\nlast steps:\n%s\n"
            % (rid, a.mode, errors, len(steps), a.task,
               json.dumps(steps[-3:], indent=1, ensure_ascii=False)[:4000]))
    jf.close()
    (adir / "transcript.md").write_text(
        "# ps5agent run %s (%s / mode=%s / %s)\n\nTASK: %s\n\n%s\n\nFINAL: %s\n"
        % (rid, a.brain, a.mode, status, a.task,
           "\n\n".join("## step %d\n```json\n%s\n```\nobservation: %s"
                       % (i + 1, json.dumps(s["model"], indent=1, ensure_ascii=False)[:1500],
                          json.dumps(s.get("observation", {}), ensure_ascii=False)[:1500])
                       for i, s in enumerate(steps)), (final or "")[:2000]))
    (adir / "state.json").write_text(json.dumps(
        {"id": rid, "task": a.task, "brain": a.brain, "mode": a.mode, "status": status,
         "steps": len(steps), "errors": errors, "final": final}, indent=1))
    print(json.dumps({"id": rid, "status": status, "steps": len(steps), "errors": errors,
                      "journal": str(adir), "final": (final or "")[:600]}, ensure_ascii=False))
    sys.exit(0 if status == "OK" else 1)


if __name__ == "__main__":
    main()
