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


_SECRET = re.compile(
    r"(sk-[A-Za-z0-9_-]{8,}|xai-[A-Za-z0-9_-]{8,}|Bearer\s+\S+|eyJ[A-Za-z0-9_-]{20,})"
)
MAX_DETAIL = 400


def _clean(text: str) -> str:
    text = _SECRET.sub("[redacted]", text)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[: MAX_DETAIL - 3] + "..." if len(text) > MAX_DETAIL else text


def safe_error_detail(body: bytes | str | None, *, free_text: bool = True) -> str | None:
    """Return a short, redacted description of an upstream error body.

    Validation errors name the offending field (``loc``) and the rule it broke (``msg``),
    which is what makes a 4xx diagnosable. The text is truncated and secret-like tokens are
    redacted. With ``free_text=False`` only the error code and validation field paths remain,
    which is safe to return to a client. Non-JSON bodies are reported by size only. It is not
    a full response dump, because a message may echo prompt data.
    """
    if not body:
        return None
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    try:
        data: Any = json.loads(body)
    except (ValueError, TypeError):
        return f"non-JSON response ({len(body)} chars)"
    parts: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value:
            parts.append(value)

    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            if free_text:
                add(error.get("message"))
            add(error.get("code") if isinstance(error.get("code"), str) else None)
        elif free_text:
            add(error)
        if free_text:
            add(data.get("message"))
        detail = data.get("detail")
        if isinstance(detail, str):
            if free_text:
                add(detail)
        elif isinstance(detail, list):
            for item in detail[:5]:
                if isinstance(item, dict):
                    where = ".".join(str(x) for x in item.get("loc", []) if x != "body")
                    add(f"{where}: {item.get('msg', '')}".strip(": "))
                else:
                    add(str(item))
    text = _clean(" | ".join(parts))
    return text or None


_OVERFLOW = re.compile(r"input_too_large|prompt is too long|context (window|length)", re.I)
_TOKENS = re.compile(r"(\d[\d,]*)\s*tokens?\s*>\s*(\d[\d,]*)\s*tokens?", re.I)


def context_overflow(detail: str | None) -> str | None:
    """Describe an upstream context-limit rejection, or return None for other errors.

    Only the two token counts are kept, so the message is safe to return to a client.
    """
    if not detail or not _OVERFLOW.search(detail):
        return None
    counts = _TOKENS.search(detail)
    if counts:
        return f"{counts.group(1)} tokens > {counts.group(2)} tokens"
    return "the request is larger than the model's context window"


def request_shape(body: Any) -> str:
    """Summarize a Responses request without any content: item types, tools and size."""
    if not isinstance(body, dict):
        return "shape=unknown"
    items = body.get("input")
    kinds: dict[str, int] = {}
    if isinstance(items, list):
        for item in items:
            kind = item.get("type") or item.get("role") if isinstance(item, dict) else None
            kinds[str(kind or "other")] = kinds.get(str(kind or "other"), 0) + 1
    tools = body.get("tools")
    try:
        size = len(json.dumps(body))
    except (TypeError, ValueError):
        size = -1
    histogram = ",".join(f"{k}={v}" for k, v in sorted(kinds.items()))
    return (
        f"shape bytes={size} items={sum(kinds.values())}[{histogram}] "
        f"tools={len(tools) if isinstance(tools, list) else 0}"
    )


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
