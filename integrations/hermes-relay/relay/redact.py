"""Scrub sensitive values before ANY text crosses an agent boundary
(Hermes report -> journal/Codex, review summaries -> journal/Hermes).

Two layers:
 1. Known secret shapes (api keys, tokens, JWTs, PEM blocks, k=v secrets).
 2. Live process-environment sweep: any env value that looks like a credential
    (or belongs to a secret-named variable) is replaced wherever it appears.
The relay itself may run under a shell holding OPENROUTER/hermes keys; reports
derived from that host must never echo them onward.
"""
import os
import re

PATTERNS = [
    (re.compile(r"\bsk-[A-Za-z0-9._\-]{8,}"), "[REDACTED:key]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"), "[REDACTED:gh]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "[REDACTED:slack]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED:aws]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
     "[REDACTED:pem]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
     "[REDACTED:jwt]"),
    (re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization|cookie)\b(\s*[:=]\s*)[^\s,;]+"),
     r"\1\2[REDACTED]"),
]
_SENS_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|SESSION|DSN|WEBHOOK", re.I)
_VALUE_SHAPE = re.compile(r"[A-Za-z0-9+/_.:=\-]{16,}")


def env_secret_values():
    vals = set()
    for name, val in os.environ.items():
        if not val:
            continue
        if name in ("HOME", "PATH", "PWD", "TMPDIR", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
            continue
        if _SENS_NAME.search(name):
            if len(val) >= 8:
                vals.add(val)
        elif len(val) >= 16 and _VALUE_SHAPE.fullmatch(val):
            vals.add(val)
    return sorted(vals, key=len, reverse=True)


def text(body, extra_values=()):
    if not body:
        return body
    out = str(body)
    for pat, rep in PATTERNS:
        out = pat.sub(rep, out)
    for v in tuple(extra_values) + tuple(env_secret_values()):
        if v and v in out:
            out = out.replace(v, "[REDACTED:env]")
    return out
