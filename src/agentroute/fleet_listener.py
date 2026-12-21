"""Worker-side HTTP listener for master pushes and status requests.

The master's signature and per-worker encryption authenticate every envelope, so the
listener needs no separate password. Bind it to a private address, such as a Tailscale IP.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import fleet
from .fleet_protocol import (
    MAX_ENVELOPE_BYTES,
    STATUS_MAX_SKEW_SECONDS,
    load_identity,
    sign_status_report,
    verify_status_request,
)

DEFAULT_LISTEN_HOST = "127.0.0.1"
DEFAULT_LISTEN_PORT = 8097
MAX_STATUS_REQUEST_BYTES = 4096
REQUEST_TIMEOUT_SECONDS = 30


class FleetListener(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, host: str, port: int, home: Path | None = None) -> None:
        self.home = home or fleet.fleet_home()
        settings = fleet.read_private(self.home / "worker.json")
        if settings.get("role") != "worker":
            raise fleet.FleetError("Only an enrolled worker can listen for pushes")
        self.worker_id = settings["id"]
        self.master = settings["master"]
        self.seen_nonces: dict[str, float] = {}
        self.nonce_lock = threading.Lock()
        super().__init__((host, port), FleetHandler)

    def accept_nonce(self, nonce: str, now: float) -> bool:
        """Reject a status request that was already answered within its validity window."""
        with self.nonce_lock:
            horizon = now - 2 * STATUS_MAX_SKEW_SECONDS
            for old in [key for key, seen in self.seen_nonces.items() if seen < horizon]:
                del self.seen_nonces[old]
            if nonce in self.seen_nonces:
                return False
            self.seen_nonces[nonce] = now
            return True


class FleetHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "agentroute-fleet"
    timeout = REQUEST_TIMEOUT_SECONDS
    server: FleetListener

    def log_message(self, *_: Any) -> None:
        pass  # Envelopes and reports stay out of logs.

    def _reply(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def _body(self, limit: int) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._reply(411, {"error": "length_required"})
            return None
        if length <= 0 or length > limit:
            self._reply(413, {"error": "too_large"})
            return None
        return self.rfile.read(length)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if self.path.split("?")[0].rstrip("/") == "/healthz":
            self._reply(200, {"status": "ok"})
            return
        self._reply(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        path = self.path.split("?")[0].rstrip("/")
        if path == fleet.RECEIVE_PATH:
            self._receive()
        elif path == fleet.STATUS_PATH:
            self._status()
        else:
            self._reply(404, {"error": "not_found"})

    def _receive(self) -> None:
        envelope = self._body(MAX_ENVELOPE_BYTES)
        if envelope is None:
            return
        try:
            receipt = fleet.receive(envelope, self.server.home)
        except (OSError, ValueError) as error:
            self._reply(400, {"error": "rejected", "reason": type(error).__name__})
            return
        self._reply(200, receipt)

    def _status(self) -> None:
        body = self._body(MAX_STATUS_REQUEST_BYTES)
        if body is None:
            return
        now = time.time()
        try:
            request = verify_status_request(
                json.loads(body), self.server.master, self.server.worker_id, now
            )
        except (ValueError, TypeError):
            self._reply(401, {"error": "unauthorized"})
            return
        if not self.server.accept_nonce(request["nonce"], now):
            self._reply(401, {"error": "replayed"})
            return
        try:
            worker = load_identity(self.server.home / "identity.json")
            report = fleet.worker_status_report(self.server.home)
            signed = sign_status_report(report, worker, request)
        except (OSError, ValueError) as error:
            self._reply(500, {"error": "status_unavailable", "reason": type(error).__name__})
            return
        self._reply(200, signed)


def serve(host: str = DEFAULT_LISTEN_HOST, port: int = DEFAULT_LISTEN_PORT) -> None:
    server = FleetListener(host, port)
    print(
        f"AgentRoute fleet worker {server.worker_id} listening on http://{host}:{port}", flush=True
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
