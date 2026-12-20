"""Hermes Relay v0.1 — protocol envelope.

A small, auditable message contract between Hermes (implementation/investigation
agent), Codex (supervising architect/reviewer), the relay engine, and the human.

Verbs: task report review execute approve reject pause resume cancel complete

Security invariants baked into the format:
- every payload is content-hashed (sha256) at creation; approvals bind to a hash,
  not a filename or mutable state;
- envelopes are append-only journal records; state is always re-derivable;
- 'approve'/'reject' may only come from sender 'human' — model-side approval is
  carried inside a 'review' payload as ADVISORY text and never satisfies gates.
"""
import hashlib
import json
import time
import uuid

VERBS = {
    "task", "report", "review", "execute", "approve", "reject",
    "pause", "resume", "cancel", "complete",
}
HUMAN_ONLY = {"approve", "reject"}
SCHEMA_VERSION = 1


def content_sha(obj) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def text_sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def make_envelope(verb, task_id, sender, recipient, payload, in_reply_to=None):
    if verb not in VERBS:
        raise ValueError("unknown verb: %r" % verb)
    env = {
        "v": SCHEMA_VERSION,
        "id": uuid.uuid4().hex[:12],
        "ts": time.time(),
        "verb": verb,
        "task_id": task_id,
        "from": sender,
        "to": recipient,
        "payload": payload,
        "sha": content_sha(payload),
    }
    if in_reply_to:
        env["in_reply_to"] = in_reply_to
    return env


def validate(env):
    """Return list of problems; empty list means the envelope is well-formed."""
    problems = []
    for field in ("v", "id", "ts", "verb", "task_id", "from", "to", "payload", "sha"):
        if field not in env:
            problems.append("missing field: %s" % field)
    if problems:
        return problems
    if env["verb"] not in VERBS:
        problems.append("bad verb: %s" % env["verb"])
    if env["verb"] in HUMAN_ONLY and env["from"] != "human":
        problems.append("verb %s requires sender 'human' (got %s)" % (env["verb"], env["from"]))
    if env["sha"] != content_sha(env["payload"]):
        problems.append("payload sha mismatch (tampered?)")
    return problems


def as_json_line(env):
    return json.dumps(env, ensure_ascii=False, sort_keys=True)
