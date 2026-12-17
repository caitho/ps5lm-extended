"""Persistent stores: journal (append-only JSONL), task state, op state, dedupe.

All state is plain files under the state dir (default <repo>/state), chosen so
both the host user and the sandbox agent can inspect/copy without a database:
  journal/YYYY-MM-DD.jsonl   every envelope, append-only, replayable
  tasks/<task_id>.json       current task record
  ops/<op_id>.json           pending/approved/executed operation records
  approvals/<op_id>.json     single-use human approval tokens (hash-bound)
  dedupe/hashes.txt          sha256(task-verb|prompt) lines, duplicate guard
"""
import fcntl
import re
import tempfile
from contextlib import contextmanager
import json
import os
import time

from . import protocol

DEFAULT_LIMITS = {
    "max_report_chars": 20000,        # per-report cap before journal/forward
    "max_journal_bytes": 5_000_000,   # today's journal; engine halts above (user rotates)
    "max_exec_per_day": 20,           # executed ops per calendar day
    "max_codex_output_tokens_per_day": 120000,  # ChatGPT-plan consideration + runaway guard
}


class Store:
    def __init__(self, root):
        self.root = os.path.abspath(os.path.expanduser(root))
        for sub in ("journal", "tasks", "ops", "approvals", "dedupe"):
            os.makedirs(self._path(sub), mode=0o700, exist_ok=True)

    def _path(self, *parts):
        # Reject static redirection. This cannot protect against concurrent
        # directory replacement by a process with write access to the tree.
        path = os.path.join(self.root, *parts)
        if os.path.realpath(path) != path or os.path.islink(path):
            raise ValueError("symlinked state path")
        if os.path.isfile(path) and os.stat(path).st_nlink != 1:
            raise ValueError("linked state file")
        return path

    # ---------- journal ----------
    def _journal_path(self, ts=None):
        day = time.strftime("%Y-%m-%d", time.gmtime(ts if ts is not None else None))
        return self._path("journal", day + ".jsonl")

    def journal_append(self, env):
        problems = protocol.validate(env)
        if problems:
            raise ValueError("invalid envelope: %s" % "; ".join(problems))
        with open(self._journal_path(env["ts"]), "a", encoding="utf-8") as fh:
            fh.write(protocol.as_json_line(env) + "\n")
        return env

    def journal_load(self, task_id=None):
        envs = []
        jdir = self._path("journal")
        for name in sorted(os.listdir(jdir)):
            if not name.endswith(".jsonl"):
                continue
            with open(self._path("journal", name), encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        env = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if task_id is None or env.get("task_id") == task_id:
                        envs.append(env)
        envs.sort(key=lambda e: e.get("ts", 0))
        return envs

    # ---------- generic json records ----------
    def _record(self, subdir, key):
        if not all(re.fullmatch(r"[a-zA-Z0-9_-]+", x) for x in (subdir, key)):
            raise ValueError("invalid record key")
        return self._path(subdir, key + ".json")

    def save(self, subdir, key, obj):
        path = self._record(subdir, key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=os.path.dirname(path), delete=False, encoding="utf-8") as fh:
            tmp = fh.name
            json.dump(obj, fh, indent=1, sort_keys=True, ensure_ascii=False)
        os.replace(tmp, path)
        return obj

    def load(self, subdir, key):
        path = self._record(subdir, key)
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def list_keys(self, subdir):
        d = self._path(subdir)
        return sorted(f[:-5] for f in os.listdir(d) if f.endswith(".json"))

    def delete(self, subdir, key):
        path = self._record(subdir, key)
        if os.path.exists(path):
            os.remove(path)

    # ---------- limits + meters (bounded operation) ----------
    def limits(self):
        merged = dict(DEFAULT_LIMITS)
        cand = self._path("limits.json")
        if os.path.exists(cand):
            try:
                with open(cand, encoding="utf-8") as fh:
                    custom = json.load(fh)
                if isinstance(custom, dict):
                    merged.update(custom)
            except (json.JSONDecodeError, OSError):
                pass
        return merged

    def get_meter(self):
        m = self.load("meter", "m") or {}
        today = time.strftime("%Y-%m-%d")
        if m.get("day") != today:
            m = {"day": today, "codex_input": 0, "codex_output": 0, "execs": 0}
        return m

    def bump_meter(self, field, amount=1):
        m = self.get_meter()
        m[field] = m.get(field, 0) + int(amount or 0)
        self.save("meter", "m", m)
        return m

    def journal_bytes_today(self):
        p = self._journal_path()
        return os.path.getsize(p) if os.path.exists(p) else 0

    # ---------- task helpers ----------
    def new_task(self, prompt, mode):
        sha = protocol.text_sha(prompt)
        dedupe_path = self._path("dedupe", "hashes.txt")
        seen = set()
        if os.path.exists(dedupe_path):
            with open(dedupe_path, encoding="utf-8") as fh:
                seen = {line.strip() for line in fh if line.strip()}
        if sha in seen:
            return None  # duplicate — caller decides
        task_id = sha[:12]
        task = {
            "id": task_id,
            "prompt": prompt,
            "prompt_sha": sha,
            "mode": mode,
            "status": "new",
            "iterations": 0,
            "max_iterations": 4,
            "created": time.time(),
            "updated": time.time(),
            "history": [],
        }
        with open(dedupe_path, "a", encoding="utf-8") as fh:
            fh.write(sha + "\n")
        self.save("tasks", task_id, task)
        return task

    @contextmanager
    def lock(self):
        # Linux flock on the directory serializes cooperating relay processes.
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def update_task(self, task_id, **fields):
        with self.lock():
            return self._update_task(task_id, **fields)

    def _update_task(self, task_id, **fields):
        task = self.load("tasks", task_id)
        if task is None:
            raise KeyError("no such task: " + task_id)
        if task.get("cancelled") or task["status"] == "complete":
            raise ValueError("terminal task")
        if fields.get("paused") or fields.get("status") in ("cancelled", "complete", "stalled") or "review_ops" in fields:
            for op_id in task.get("review_ops", []):
                self.delete("approvals", op_id)
        task.update(fields)
        task["updated"] = time.time()
        self.save("tasks", task_id, task)
        return task

    def touch_task_history(self, task_id, entry):
        task = self.update_task(task_id)
        hist = task.get("history", [])
        hist.append(entry)
        return self.update_task(task_id, history=hist[-50:])

    # ---------- recovery ----------
    def recover(self):
        """Return task ids left mid-flight by an earlier process, mark them stalled."""
        recovered = []
        terminal = {"complete", "cancelled", "rejected-final"}
        for key in self.list_keys("tasks"):
            task = self.load("tasks", key)
            if task and task["status"] not in terminal:
                if task["status"] != "stalled":
                    self.update_task(key, status="stalled")
                    recovered.append(key)
        return recovered

    def reject(self, op_id):
        with self.lock():
            op = self.load("ops", op_id)
            if not op or op["status"] != "proposed":
                raise ValueError("operation unavailable")
            self.delete("approvals", op_id)
            op["status"] = "rejected"
            return self.save("ops", op_id, op)

    def approve_op(self, op_id, confirmed_sha, mode="supervised"):
        from .executor import checked, require_boundary, GateError
        require_boundary()
        with self.lock():
            spec = checked(self, op_id, mode)
            digest = protocol.content_sha(spec)
            if digest != confirmed_sha:
                raise GateError("confirmation mismatch")
            now = time.time()
            token = dict(op_id=op_id, op_sha=digest, granted=now,
                         expires=now + 900, by="human", consumed=False)
            self._update_task(spec["task_id"], status="awaiting_execution")
            self.journal_append(protocol.make_envelope(
                "approve", spec["task_id"], "human", "relay", token))
            return self.save("approvals", op_id, token)

    def claim(self, spec):
        """Under lock, durably burn this operation before any launch attempt."""
        from .executor import GateError, require_boundary
        require_boundary()
        key = spec["op_id"]
        tok = self.load("approvals", key)
        if not tok:
            raise GateError("human approval required")
        if (type(tok) is not dict or tok.get("op_id") != key or tok.get("op_sha") != protocol.content_sha(spec)
                or tok.get("by") != "human" or tok.get("consumed") is not False
                or any(type(tok.get(k)) not in (int, float) for k in ("granted", "expires"))
                or not tok["granted"] <= time.time() < tok["expires"] <= tok["granted"] + 900):
            self.delete("approvals", key)
            raise GateError("invalid or expired approval")
        path = self._record("spent", key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "x", encoding="ascii") as f:
                json.dump(tok, f)
                f.flush()
                os.fsync(f.fileno())
        except FileExistsError:
            raise GateError("already spent") from None
        for directory in (os.path.dirname(path), self.root):
            fd = os.open(directory, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        self.delete("approvals", key)
        op = self.load("ops", key)
        op["status"] = "claimed"
        self.save("ops", key, op)
