from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_TRANSCRIPT_TAIL_BYTES = 2 * 1024 * 1024
MAX_TASK_DEFINITION_CHARS = 12_000
MODEL_REQUEST = re.compile(
    r"(?:^|\n)MODEL_REQUEST:\s*(FAST|NORMAL|SMART|MAX|YOLO)\s*\n"
    r"MODEL_REQUEST_REASON:\s*([^\n]{3,500})\s*\Z",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AgentModelRequest:
    tier: str
    reason: str


def parse_agent_model_request(text: str | None) -> AgentModelRequest | None:
    """Parse a strict, visible request placed at the end of an assistant final answer."""
    if not text:
        return None
    match = MODEL_REQUEST.search(text)
    if not match:
        return None
    return AgentModelRequest(tier=match.group(1).lower(), reason=match.group(2).strip())


def previous_assistant_task(transcript_path: object) -> str | None:
    """Return the latest assistant final answer from a bounded local transcript tail."""
    if not isinstance(transcript_path, str) or not transcript_path:
        return None
    path = Path(transcript_path).expanduser()
    try:
        with path.open("rb") as source:
            source.seek(0, 2)
            size = source.tell()
            offset = max(0, size - MAX_TRANSCRIPT_TAIL_BYTES)
            source.seek(offset)
            data = source.read()
    except OSError:
        return None

    lines = data.splitlines()
    if offset and lines:
        lines = lines[1:]
    for raw_line in reversed(lines):
        try:
            event: dict[str, Any] = json.loads(raw_line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if event.get("type") != "response_item":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("type") != "message" or payload.get("role") != "assistant":
            continue
        if payload.get("phase") not in (None, "final_answer"):
            continue
        content = payload.get("content")
        if not isinstance(content, list):
            continue
        parts = [
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "output_text"
        ]
        text = "\n".join(part for part in parts if isinstance(part, str)).strip()
        if text:
            return text[:MAX_TASK_DEFINITION_CHARS]
    return None


def turn_token_usage(transcript_path: object, turn_id: object) -> dict[str, int] | None:
    """Return the latest cumulative token counters for one exact Codex turn."""
    if not isinstance(transcript_path, str) or not transcript_path:
        return None
    if not isinstance(turn_id, str) or not turn_id:
        return None
    path = Path(transcript_path).expanduser()
    try:
        with path.open("rb") as source:
            source.seek(0, 2)
            size = source.tell()
            offset = max(0, size - MAX_TRANSCRIPT_TAIL_BYTES)
            source.seek(offset)
            data = source.read()
    except OSError:
        return None
    lines = data.splitlines()
    if offset and lines:
        lines = lines[1:]
    for raw_line in reversed(lines):
        try:
            event: dict[str, Any] = json.loads(raw_line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if event.get("type") != "token_usage_record":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("turn_id") != turn_id:
            continue
        raw_usage = payload.get("turn_token_usage") or payload.get("usage")
        if not isinstance(raw_usage, dict):
            continue
        return {
            key: int(value)
            for key in (
                "input_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
                "output_tokens",
                "reasoning_output_tokens",
                "total_tokens",
            )
            if isinstance((value := raw_usage.get(key)), (int, float))
            and not isinstance(value, bool)
            and value >= 0
        }
    return None


def refused_model_switch(path: object, session: str, turn: str, provider: str, model: str) -> bool:
    """Match the native refusal notice and terminal event of the same unsent turn."""
    if not isinstance(path, str) or not path or not turn:
        return False
    try:
        with Path(path).open("rb") as stream:
            stream.seek(0, 2)
            offset = max(0, stream.tell() - MAX_TRANSCRIPT_TAIL_BYTES)
            stream.seek(offset)
            if offset:
                stream.readline(MAX_TRANSCRIPT_TAIL_BYTES)
            data = stream.read(MAX_TRANSCRIPT_TAIL_BYTES)
    except (OSError, ValueError):
        return False
    prefix = (
        f"◆ MODEL ROUTE NOT APPLIED · requested {provider}/{model} · "
        "current turn settings kept · "
    )
    ended = False
    for line in reversed(data.splitlines()):
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            return False
        if not isinstance(event, dict) or event.get("type") != "event_msg":
            continue
        row = event.get("payload")
        if not isinstance(row, dict) or row.get("turn_id") != turn:
            continue
        if row.get("type") == "task_complete":
            if row.get("error") or row.get("last_agent_message"):
                return False
            ended = True
        if row.get("type") != "item_completed" or not ended:
            continue
        item = row.get("item")
        if not isinstance(item, dict) or item.get("id") != f"agentroute-route-{turn}":
            continue
        content = item.get("content")
        return (
            row.get("thread_id") == session
            and item.get("type") == "AgentMessage" and item.get("phase") == "commentary"
            and isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict)
            and content[0].get("type") == "Text"
            and str(content[0].get("text", "")).startswith(prefix)
        )
    return False
