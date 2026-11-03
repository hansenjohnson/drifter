"""Small on-disk cache for per-file results that are slow to compute (e.g. PPS-channel clocks).

Entries are JSON files keyed by the source file's absolute path, size and modification
time, so they go stale automatically when a file changes (or is still being written).
The directory is $TDOA_CACHE_DIR if set (an empty value disables caching), otherwise
$XDG_CACHE_HOME/tdoa or ~/.cache/tdoa. Writes are atomic, so worker processes can share it.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path


def cache_dir() -> Path | None:
    d = os.environ.get("TDOA_CACHE_DIR")
    if d is not None:
        return Path(d) if d else None
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(base) / "tdoa"


def _entry(kind: str, version: int, path: str | os.PathLike) -> Path | None:
    d = cache_dir()
    if d is None:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = f"{kind}|{version}|{os.path.abspath(path)}|{st.st_size}|{st.st_mtime_ns}"
    return d / kind / (hashlib.sha1(key.encode()).hexdigest() + ".json")


def load(kind: str, version: int, path: str | os.PathLike) -> dict | None:
    """Cached value for this version of `path`, or None if absent or unreadable."""
    p = _entry(kind, version, path)
    if p is None:
        return None
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def store(kind: str, version: int, path: str | os.PathLike, value: dict) -> None:
    p = _entry(kind, version, path)
    if p is None:
        return
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(value, f)
        os.replace(tmp, p)
    except OSError:
        pass  # a read-only or full cache only costs speed
