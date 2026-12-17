"""Detect drift against a reviewed Git tree. Shared files cannot attest identity."""
import hashlib
import os
from pathlib import Path
import subprocess


def repo_root():
    return Path(__file__).resolve().parents[1]


def snapshot():
    root = repo_root()

    def git(*args):
        return subprocess.check_output(
            ["/usr/bin/git", "--no-optional-locks", "-C", str(root), *args],
            env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1"},
            timeout=10, stderr=subprocess.DEVNULL).decode().strip()

    head = git("rev-parse", "--verify", "HEAD")
    prefix = git("rev-parse", "--show-prefix")
    tracked = {}
    for entry in git("ls-tree", "-r", head, "--", prefix + "relay", prefix + "bin").splitlines():
        meta, name = entry.split("\t", 1)
        tracked[name.removeprefix(prefix)] = meta.split()[2]
    files = {}
    for folder in ("relay", "bin"):
        directory = root / folder
        if directory.is_symlink():
            raise ValueError("symlinked core")
        for path in directory.iterdir():
            if path.name == "__pycache__" and not path.is_symlink() and path.is_dir():
                continue
            if path.is_symlink() or not path.is_file():
                raise ValueError("unexpected core entry")
            name = str(path.relative_to(root))
            body = path.read_bytes()
            blob = b"blob %d\0" % len(body) + body
            if hashlib.sha1(blob).hexdigest() != tracked.get(name):
                raise ValueError("uncommitted core change")
            files[name] = hashlib.sha256(body).hexdigest()
    if not files or files.keys() != tracked.keys():
        raise ValueError("incomplete core")
    return {"head": head, "files": files}


def build_baseline(store):
    if store.load("integrity", "baseline") is not None:
        raise ValueError("existing baseline requires independent review")
    current = snapshot()
    store.save("integrity", "baseline", current)
    return current["files"]


def verify(store):
    try:
        baseline = store.load("integrity", "baseline")
        if not baseline or baseline != snapshot():
            return False, "missing baseline or changed HEAD/core"
        return True, "ok"
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, "cannot verify committed relay core"
