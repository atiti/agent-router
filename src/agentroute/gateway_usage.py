"""Daily request and token counts for the Responses gateway.

Only counts are stored: backend, tier, model, outcome and token totals per UTC day.
Prompts, outputs and credentials are never recorded.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import agentroute_home

SCHEMA = """
CREATE TABLE IF NOT EXISTS gateway_usage (
    day TEXT NOT NULL,
    backend TEXT NOT NULL,
    tier TEXT NOT NULL,
    model TEXT NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, backend, tier, model)
)
"""
MAX_TAIL_BYTES = 512 * 1024


def usage_path() -> Path:
    return agentroute_home() / "gateway-usage.db"


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=5)
    connection.execute(SCHEMA)
    return connection


def record(
    backend: str,
    tier: str,
    model: str,
    *,
    ok: bool,
    usage: dict[str, Any] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> None:
    """Add one gateway request to today's totals. Failures here never affect serving."""
    usage = usage or {}
    day = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    input_tokens = int(usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("output_tokens") or 0)
    try:
        with closing(_connect(path or usage_path())) as connection, connection:
            connection.execute(
                "INSERT INTO gateway_usage VALUES (?, ?, ?, ?, 1, ?, ?, ?) "
                "ON CONFLICT(day, backend, tier, model) DO UPDATE SET "
                "requests = requests + 1, failures = failures + excluded.failures, "
                "input_tokens = input_tokens + excluded.input_tokens, "
                "output_tokens = output_tokens + excluded.output_tokens",
                (day, backend, tier, model, 0 if ok else 1, input_tokens, output_tokens),
            )
    except (sqlite3.Error, OSError):
        pass


def summary(days: int = 7, *, path: Path | None = None, now: datetime | None = None) -> list[dict]:
    """Return per-backend totals for the last ``days`` UTC days, newest activity first."""
    path = path or usage_path()
    if not path.exists():
        return []
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    try:
        with closing(_connect(path)) as connection:
            rows = connection.execute(
                "SELECT backend, SUM(requests), SUM(failures), SUM(input_tokens), "
                "SUM(output_tokens), MAX(day) FROM gateway_usage WHERE day >= ? "
                "GROUP BY backend ORDER BY MAX(day) DESC, SUM(requests) DESC",
                (since,),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    return [
        {
            "backend": backend,
            "requests": requests,
            "failures": failures,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "last_day": last_day,
        }
        for backend, requests, failures, input_tokens, output_tokens, last_day in rows
    ]


def usage_from_tail(tail: bytes) -> dict[str, Any] | None:
    """Find token usage in the end of a Responses body, streamed or not."""
    try:
        body = json.loads(tail)
        if isinstance(body, dict) and isinstance(body.get("usage"), dict):
            return body["usage"]
    except ValueError:
        pass
    for line in reversed(tail.splitlines()):
        if not line.startswith(b"data:") or b"response.completed" not in line:
            continue
        try:
            event = json.loads(line[5:].strip())
            usage = event["response"]["usage"]
        except (ValueError, KeyError, TypeError):
            return None
        return usage if isinstance(usage, dict) else None
    return None
