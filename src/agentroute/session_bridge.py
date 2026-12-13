"""Authenticated HTTP access to the local Codex owner for a private routed client."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

from . import dashboard_actions, dashboard_packet_routes, herdr_team, waits
from .config import agentroute_home, codex_home
from .shared_server import RpcClient, socket_path
from .voice import delivery_status, request_identity, session_instruction, team_receipt

MAX_BODY = 16384
MAX_HISTORY = 1048576


def ident(value):
    return str(UUID(value))


def sessions(limit=50, cursor=None):
    limit = min(max(int(limit), 1), 100)
    before_time, before_id = None, None
    if cursor is not None:
        before_time, before_id = json.loads(cursor)
        before_time, before_id = int(before_time), ident(before_id)
    db = codex_home() / "state_5.sqlite"
    with sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id,title,source,cwd,updated_at,archived FROM threads "
            "WHERE (? IS NULL OR updated_at < ? OR (updated_at = ? AND id < ?)) "
            "ORDER BY updated_at DESC,id DESC LIMIT ?",
            (before_time, before_time, before_time, before_id, limit + 1),
        ).fetchall()
    page = [dict(row) for row in rows[:limit]]
    next_cursor = (
        json.dumps([page[-1]["updated_at"], page[-1]["id"]]) if len(rows) > limit else None
    )
    return {"sessions": page, "next_cursor": next_cursor}


def history(thread, limit=30, cursor=0):
    thread = ident(thread)
    limit = min(max(int(limit), 1), 50)
    cursor = int(cursor)
    db = codex_home() / "state_5.sqlite"
    with sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True) as conn:
        row = conn.execute("SELECT rollout_path FROM threads WHERE id=?", (thread,)).fetchone()
    if not row:
        raise ValueError("Session not found")
    root = codex_home().resolve()
    path = Path(row[0]).resolve(strict=True)
    if not any(path.is_relative_to(root / part) for part in ("sessions", "archived_sessions")):
        raise ValueError("Session history is outside Codex home")
    result = []
    with path.open("rb") as stream:
        header = json.loads(stream.readline(65536))
        if header.get("payload", {}).get("id") != thread:
            raise ValueError("Session history identity mismatch")
        first = stream.tell()
        size = stream.seek(0, 2)
        if cursor == 0:
            cursor = first
        if cursor < first or cursor > size:
            raise ValueError("Invalid history cursor")
        stream.seek(cursor - 1)
        if stream.read(1) != b"\n":
            raise ValueError("Invalid history cursor")
        stream.seek(cursor)
        start = cursor
        while len(result) < limit and stream.tell() < size and stream.tell() - start < MAX_HISTORY:
            line = stream.readline(16 * MAX_HISTORY + 1)
            if not line.endswith(b"\n"):
                if len(line) > 16 * MAX_HISTORY:
                    raise ValueError("History record exceeds 16 MiB")
                break
            cursor = stream.tell()
            try:
                record = json.loads(line)
                payload = record.get("payload", {})
                if record.get("type") != "response_item" or payload.get("type") != "message":
                    continue
                if payload.get("role") not in ("user", "assistant"):
                    continue
                parts = payload.get("content") or []
                text = "\n".join(
                    p.get("text", "")
                    for p in parts
                    if isinstance(p, dict) and p.get("type") in ("input_text", "output_text")
                )
                if text:
                    result.append(
                        {
                            "role": payload["role"],
                            "text": text,
                            "timestamp": record.get("timestamp"),
                        }
                    )
            except (ValueError, TypeError, AttributeError):
                continue
    return {"messages": result, "next_cursor": cursor if cursor < size else None}


def _deliver(thread, request_id, message):
    thread, request_id = ident(thread), ident(request_id)
    message = session_instruction(message)
    marker = request_identity("rakazo-owner-bridge", request_id)
    with RpcClient(socket_path(), name="agentroute_rakazo", timeout=10) as client:
        info = client.request("thread/read", {"threadId": thread, "includeTurns": False})["thread"]
        if info.get("id") != thread:
            raise ValueError("Session unavailable")
        if info.get("archived"):
            return {
                "state": "unsupported",
                "reason": "Archived sessions cannot be resumed",
                "recipient": thread,
            }
    member = dashboard_packet_routes.core_member(thread)
    if member:
        team, name, _ = member
        mid = "voice-" + marker
        entry = herdr_team.submit_message(
            team, name, mid, message, expected_thread=thread, voice_reply_marker=marker
        )
        return team_receipt(team, mid, entry)
    fingerprint = hashlib.sha256(json.dumps([thread, message]).encode()).hexdigest()
    wait = waits.register(
        thread,
        "external",
        {
            "dashboard_request": marker,
            "dashboard_fingerprint": fingerprint,
            "dashboard_kind": "owner",
            "voice_reply_marker": marker,
        },
        note="Owner instruction from Rakazo. Preserve existing approval boundaries.",
        fired_payload=message,
        timeout=waits.MAX_TIMEOUT,
    )
    return dashboard_actions.queued(wait)


def followup(thread, request_id, message):
    """Record intent before delivery. An uncertain result is never automatically repeated."""
    thread, request_id = ident(thread), ident(request_id)
    message = session_instruction(message)
    fingerprint = hashlib.sha256(json.dumps([thread, message]).encode()).hexdigest()
    directory = agentroute_home() / "session-bridge"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    db_path = directory / "receipts.sqlite"
    fd = os.open(db_path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, digest TEXT, receipt TEXT)"
        )
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT digest, receipt FROM requests WHERE id=?", (request_id,)
        ).fetchone()
        if old:
            if old[0] != fingerprint:
                raise ValueError("Request ID already used for different content")
            return (
                json.loads(old[1]) if old[1] else {"state": "unconfirmed", "request_id": request_id}
            )
        db.execute("INSERT INTO requests VALUES (?, ?, NULL)", (request_id, fingerprint))
        db.commit()
    result = _deliver(thread, request_id, message)
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute("UPDATE requests SET receipt=? WHERE id=?", (json.dumps(result), request_id))
    return result


TOOLS = [
    {
        "name": "sessions",
        "description": "List owner sessions.",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer"}, "cursor": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "history",
        "description": "Read recent session messages.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread": {"type": "string"},
                "limit": {"type": "integer"},
                "cursor": {"type": "integer"},
            },
            "required": ["thread"],
            "additionalProperties": False,
        },
    },
    {
        "name": "followup",
        "description": "Send an instruction. Reuse request_id for retries.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread": {"type": "string"},
                "request_id": {"type": "string", "description": "Unique UUID for this instruction"},
                "message": {"type": "string"},
            },
            "required": ["thread", "request_id", "message"],
            "additionalProperties": False,
        },
    },
    {
        "name": "receipt",
        "description": "Check follow-up delivery and read receipt.",
        "inputSchema": {
            "type": "object",
            "properties": {"receipt_id": {"type": "string"}},
            "required": ["receipt_id"],
            "additionalProperties": False,
        },
    },
]


def call_operation(operation, args):
    if not isinstance(args, dict):
        raise ValueError("Invalid arguments")
    if operation == "sessions":
        return sessions(**args)
    if operation == "history":
        return history(**args)
    if operation == "followup":
        return followup(**args)
    if operation == "receipt":
        return delivery_status(args["receipt_id"])
    raise ValueError("Unknown operation")


def mcp_call(data):
    if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
        raise ValueError("Invalid JSON-RPC")
    method = data.get("method")
    request_id = data.get("id")
    if method == "notifications/initialized" and "id" not in data:
        return None
    if "id" not in data:
        raise ValueError("Request ID required")
    if method == "initialize":
        version = (data.get("params") or {}).get("protocolVersion")
        if version not in {"2024-11-05", "2025-03-26", "2025-06-18"}:
            version = "2025-03-26"
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "agentroute-sessions", "version": "1.0"},
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = data.get("params") or {}
        try:
            output = call_operation(params.get("name"), params.get("arguments", {}))
            result = {"content": [{"type": "text", "text": json.dumps(output)}]}
        except (ValueError, TypeError, KeyError):
            result = {
                "isError": True,
                "content": [{"type": "text", "text": "Invalid request or unavailable session"}],
            }
        except Exception:
            result = {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": "Outcome unconfirmed. Retry using the same request ID.",
                    }
                ],
            }
    elif method == "ping":
        result = {}
    else:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": "Method not found"},
        }
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentRouteSessionBridge/1"

    def log_message(self, format, *args):
        return

    def respond(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if not hmac.compare_digest(
            self.headers.get("Authorization", ""), "Bearer " + self.server.token
        ):
            return self.respond(401, {"error": "Unauthorized"})
        if self.path not in ("/v1/call", "/mcp"):
            return self.respond(404, {"error": "Not found"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY or self.headers.get("Transfer-Encoding"):
                raise ValueError("Invalid request size")
            data = json.loads(self.rfile.read(size))
            if self.path == "/mcp":
                result = mcp_call(data)
                if result is None:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self.respond(200, result)
            result = call_operation(data.get("operation"), data.get("arguments", {}))
            self.respond(200, {"result": result})
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            self.respond(400, {"error": "Invalid request or unavailable session"})
        except Exception:
            self.respond(
                503,
                {"error": "Outcome unconfirmed. Check receipt before retrying."},
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18982)
    parser.add_argument("--token-file", required=True, type=Path)
    args = parser.parse_args()
    stat = args.token_file.stat()
    if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
        raise SystemExit("Token file must be owned by this user and mode 0600")
    token = args.token_file.read_text().strip()
    if len(token) < 32 or not re.fullmatch(r"[A-Za-z0-9._~-]+", token):
        raise SystemExit("Token must contain at least 32 URL-safe characters")
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.token = token
    server.serve_forever()


if __name__ == "__main__":
    main()
