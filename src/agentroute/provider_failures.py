"""Remember that a provider failed a turn so the next turn can route elsewhere.

Bridges record the outcome of a failed upstream request here. The routing hook
reads it when the user retries after a failed or interrupted turn, so a retry is
not pinned back to the provider that just failed. Only the backend name, HTTP
status, a short machine code and a timestamp are stored; never request or
response text, which may contain prompt data.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from .config import agentroute_home

CODE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
# Error codes that mean the subscription or credit allowance is used up.
EXHAUSTED_CODE = re.compile(r"quota|credit|exhaust|billing|usage_limit|rate_limit", re.I)
MAX_BACKENDS = 32
MAX_AGE_SECONDS = 3600


def _path() -> Path:
    return agentroute_home() / "state" / "provider-failures.json"


def safe_error_code(body: bytes | str | None) -> str | None:
    """Extract a short machine-readable error code from an upstream error body."""
    if not body:
        return None
    try:
        data: Any = json.loads(body)
    except (ValueError, TypeError):
        return None
    error = data.get("error") if isinstance(data, dict) else None
    candidates = [error.get("code"), error.get("type")] if isinstance(error, dict) else []
    if isinstance(data, dict):
        candidates += [data.get("code"), data.get("type")]
    for value in candidates:
        if isinstance(value, str) and CODE.fullmatch(value):
            return value
    return None


def _read() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record(backend: str, status: int, code: str | None = None, now: float | None = None) -> None:
    """Record the newest upstream failure for a backend. Never raises."""
    try:
        stamp = time.time() if now is None else now
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with (path.parent / ".provider-failures.lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            data = {
                name: item
                for name, item in _read().items()
                if isinstance(item, dict) and stamp - item.get("at", 0) < MAX_AGE_SECONDS
            }
            data[backend] = {"at": stamp, "status": int(status), "code": code}
            data = dict(sorted(data.items(), key=lambda item: -item[1]["at"])[:MAX_BACKENDS])
            fd, temp = tempfile.mkstemp(prefix=".provider-failures-", dir=path.parent)
            try:
                with os.fdopen(fd, "w") as file:
                    json.dump(data, file)
                os.replace(temp, path)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
    except (OSError, ValueError, TypeError):
        pass


def failed_since(backend: str, since: float, now: float | None = None) -> dict[str, Any] | None:
    """Return the backend's failure if it happened after ``since`` (epoch seconds)."""
    item = _read().get(backend)
    if not isinstance(item, dict):
        return None
    at = item.get("at")
    stamp = time.time() if now is None else now
    if not isinstance(at, (int, float)) or at < since or at > stamp + 60:
        return None
    return item
