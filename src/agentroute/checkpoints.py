"""Read checkpoint ownership without changing or exporting saved conversation content."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

MAX_SCAN_BYTES = 256 * 1024 * 1024
MAX_RECORD_BYTES = 64 * 1024 * 1024
SCAN_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class Checkpoint:
    provider: str | None
    created_at: str


def _recent_lines(source: BinaryIO, end: int, offset: int) -> Iterator[bytes]:
    """Read a fixed suffix newest-first without buffering the entire scan window."""
    partial: list[bytes] = []
    partial_size = 0
    at_end = True
    while end > offset:
        size = min(SCAN_CHUNK_BYTES, end - offset)
        end -= size
        source.seek(end)
        chunk = source.read(size)
        if len(chunk) != size:
            raise ValueError("Transcript was truncated during checkpoint inspection")

        left, *lines = chunk.split(b"\n")
        if lines:
            right = lines.pop()
            if len(right) + partial_size > MAX_RECORD_BYTES:
                raise ValueError("Oversized transcript record")
            if right or partial or not at_end:
                yield b"".join([right, *reversed(partial)])
            yield from reversed(lines)
            partial = []
            partial_size = 0

        partial.append(left)
        partial_size += len(left)
        if partial_size > MAX_RECORD_BYTES:
            raise ValueError("Oversized transcript record")
        at_end = False

    if offset == 0 and partial:
        yield b"".join(reversed(partial))


def latest_checkpoint(path: object, session_id: str) -> Checkpoint | None:
    """Inspect the newest replacement history in a bounded transcript suffix.

    A child must supply its own transcript; parent checkpoint ownership is not
    evidence for a different thread. Missing evidence never clears native guards.
    """
    if not isinstance(path, str) or not path:
        return Checkpoint(None, "")
    corrupt_tail = False
    try:
        with Path(path).open("rb") as source:
            header = source.readline(MAX_RECORD_BYTES + 1)
            if len(header) > MAX_RECORD_BYTES and not header.endswith(b"\n"):
                return Checkpoint(None, "")
            first = json.loads(header)
            if first.get("type") != "session_meta" or session_id not in {
                first.get("payload", {}).get("id"),
                first.get("payload", {}).get("session_id"),
            }:
                return Checkpoint(None, "")
            source.seek(0, 2)
            end = source.tell()
            offset = max(0, end - MAX_SCAN_BYTES)
            for line in _recent_lines(source, end, offset):
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    corrupt_tail = True
                    continue
                kind = event.get("type")
                if kind == "compacted":
                    return Checkpoint(None, "") if corrupt_tail else _checkpoint(event)
                if kind == "event_msg":
                    payload = event.get("payload")
                    if isinstance(payload, dict) and payload.get("type") == "thread_rolled_back":
                        # Codex reconstructs which older turns survived the rollback.
                        # The bounded scanner cannot prove their checkpoint ownership.
                        return Checkpoint(None, "")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return Checkpoint(None, "")
    # A bounded tail without a checkpoint cannot establish portable history.
    return Checkpoint(None, "") if offset or corrupt_tail else None


def _checkpoint(event: dict) -> Checkpoint | None:
    payload = event.get("payload", {})
    history = payload.get("replacement_history")
    if not isinstance(history, list) or not history:
        return Checkpoint(None, "")
    allowed = {
        "message",
        "reasoning",
        "function_call",
        "function_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "local_shell_call",
        "web_search_call",
        "image_generation_call",
        "tool_search_call",
        "tool_search_output",
        "agent_message",
        "additional_tools",
        "configuration_update",
        "compaction",
        "context_compaction",
    }
    if any(not isinstance(item, dict) or item.get("type") not in allowed for item in history):
        return Checkpoint(None, "")
    for item in history:
        if item["type"] == "message" and (
            item.get("role") not in {"system", "developer", "user", "assistant"}
            or not isinstance(item.get("content"), list)
        ):
            return Checkpoint(None, "")
        if item["type"] == "reasoning" and not isinstance(item.get("summary"), list):
            return Checkpoint(None, "")
    indices = [
        i for i, item in enumerate(history) if item["type"] in {"compaction", "context_compaction"}
    ]
    if not indices:
        # Native Codex filters retained provider-bound reasoning separately
        # from opaque compaction items that hold the saved conversation.
        if any(
            item.get("encrypted_function_args")
            or (
                item.get("encrypted_content")
                and not (
                    item["type"] == "reasoning" and isinstance(item["encrypted_content"], str)
                )
            )
            for item in history
        ):
            return Checkpoint(None, "")
        return None
    metadata = payload.get("replacement_history_metadata") or []
    owners = {
        metadata[i].get("model_provider_id")
        if i < len(metadata) and isinstance(metadata[i], dict)
        else None
        for i in indices
    }
    timestamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
    return Checkpoint(next(iter(owners)) if len(owners) == 1 else None, timestamp.isoformat())
