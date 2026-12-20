"""Supervised diagnostic policy. No host launcher exists in this shared build."""
import hashlib
import os
import time
import uuid

from . import integrity, protocol, redact


class GateError(ValueError):
    pass


def require_boundary():
    # No environment, CLI, token file, baseline or same-UID check can enable this.
    raise GateError("host authorization and execution disabled in shared workspace")


def plan(command):
    # Exhaustive policy. Never accept script operands, wrappers or interpreters.
    if command not in ("df -h", "/usr/bin/df -h") or redact.text(command) != command:
        raise GateError("only the fixed disk diagnostic is eligible")
    path = "/usr/bin/df"
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        binary = f.read()
    if not binary.startswith(b"\x7fELF"):
        raise GateError("scripts are prohibited")
    return {"command": command, "argv": [path, "-h"], "cwd": "/",
            "executable_sha256": hashlib.sha256(binary).hexdigest(),
            "env": {"LANG": "C", "PATH": "/usr/bin:/bin"}, "scripts": []}


def binding(op, task):
    spec = plan(op["command"])
    if spec != op["plan"]:
        raise GateError("execution plan changed")
    return {"op_id": op["id"], "task_id": task["id"], "mode": task["mode"],
            "prompt_sha": task["prompt_sha"], "plan": spec}


def checked(store, op_id, mode):
    ok, reason = integrity.verify(store)
    if not ok:
        raise GateError(reason)
    op = store.load("ops", op_id)
    if (not op or op["id"] != op_id or not op["valid"] or op["status"] != "proposed"
            or store.load("spent", op_id) is not None):
        raise GateError("operation unavailable")
    task = store.load("tasks", op["task_id"])
    if (not task or task["id"] != op["task_id"] or mode != "supervised"
            or task["mode"] != mode or task.get("paused") or task.get("cancelled")
            or task["status"] not in ("awaiting_approval", "awaiting_execution")
            or op_id not in task["review_ops"]
            or protocol.text_sha(task["prompt"]) != task["prompt_sha"]):
        raise GateError("task unavailable or mode mismatch")
    content = binding(op, task)
    if protocol.content_sha(content) != op["op_sha"]:
        raise GateError("operation digest mismatch")
    return content


class Executor:
    def __init__(self, store):
        self.store = store

    def queue_ops(self, task_id, ops, source="codex"):
        ids = []
        task = self.store.load("tasks", task_id)
        for item in ops:
            command = item["command"]
            if redact.text(command) != command:
                raise GateError("sensitive proposal refused")
            try:
                spec = plan(command)
            except GateError:
                spec = None
            op_id = uuid.uuid4().hex
            op = dict(id=op_id, task_id=task_id, command=command, plan=spec,
                      rationale=redact.text(item["rationale"]), source=source,
                      valid=bool(spec), invalid_reason=None if spec else "outside diagnostic policy",
                      escalate=True, status="proposed", proposed=time.time())
            op["op_sha"] = protocol.content_sha(binding(op, task)) if spec else None
            self.store.save("ops", op_id, op)
            ids.append(op_id)
        return ids

    def execute(self, op_id, mode):
        try:
            require_boundary()
            with self.store.lock():
                try:
                    spec = checked(self.store, op_id, mode)
                except GateError:
                    self.store.delete("approvals", op_id)
                    raise
                if self.store.get_meter()["execs"] >= self.store.limits()["max_exec_per_day"]:
                    raise GateError("daily execution cap")
                self.store.claim(spec)
                self.store.bump_meter("execs")
                # No fallback subprocess. A future isolated launcher must execute
                # the same verified open file, never reopen a mutable pathname.
                return self._launch(spec)
        except GateError as exc:
            return "blocked", str(exc)

    def _launch(self, spec):
        raise GateError("no isolated host launcher installed")
