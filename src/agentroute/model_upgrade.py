"""One-shot automatic model upgrades for ordinary Codex conversations."""

from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from . import waits
from .checkpoints import latest_checkpoint
from .config import agentroute_home
from .models import Tier
from .shared_server import RpcClient, socket_path
from .transcript import parse_agent_model_request

if TYPE_CHECKING:
    from .audit import AuditStore
    from .config import AppConfig

FEATURE = "agentroute_model_upgrade"
TRIGGER = FEATURE + ":"
PREFIX = "[agentroute model upgrade "
CONTINUATION = (
    "Continue the existing task with the upgraded model. This grants no new authorization."
)
TURN_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
MARKER = re.compile(rf"^{re.escape(PREFIX)}({TURN_ID.pattern}) ([0-9a-f]{{32}})\] ")
MAX_AGE = 180


@dataclass(frozen=True)
class Upgrade:
    parent: str
    tier: Tier
    reason_hash: str
    prefix_bytes: int


def intent_dir() -> Path:
    return agentroute_home() / "state" / "model-upgrades"


def eligible(
    config: AppConfig, store: AuditStore, thread: str, tier: Tier, row
) -> bool:
    """Use the configured ceiling and limit for both ordinary and goal continuations."""
    settings = config.routing.agent_requests
    if not config.enabled or not settings.auto_approve or row is None:
        return False
    if not Tier.parse(row["selected_tier"]) < tier <= Tier.parse(settings.max_tier):
        return False
    # The router keeps GPT MAX transitions manual because its tool safety policy differs.
    if tier is Tier.MAX and (row["actual_backend"] or row["backend"]) == "gpt":
        return False
    used = sum(
        row["classification_source"] == "agent_request"
        for row in store.rows_since(session_id=thread)
    )
    return used < settings.max_per_session


def waiting(thread: str, records: list[dict]) -> bool:
    return any(
        w["thread_id"] == thread and (
            w["state"] in {"pending", "fired"}
            or (w["state"] == "delivered" and not w.get("disposition"))
        )
        for w in records
    )


def enqueue(config: AppConfig, store: AuditStore, payload: dict) -> None:
    """Record the exact model request produced by this completed foreground turn."""
    if not config.enabled or not config.routing.agent_requests.auto_approve:
        return
    request = parse_agent_model_request(payload.get("last_assistant_message"))
    thread, parent = payload["session_id"], payload["turn_id"]
    if not request or not all(
        isinstance(value, str) and TURN_ID.fullmatch(value) for value in (thread, parent)
    ):
        return
    row = store.latest_route(thread)
    if (row is None or row["turn_id"] != parent or row["turn_outcome"] != "completed"
            or row["route_application_state"] != "applied"
            or not eligible(config, store, thread, Tier.parse(request.tier), row)
            or latest_checkpoint(payload.get("transcript_path"), thread)):
        return
    directory = intent_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"{parent}.json"
    from .supervisor_inbox import atomic_write

    # A repeated Stop call leaves the original pending or attempted intent in place.
    with waits.locked_snapshot() as records:
        if waiting(thread, records) or path.exists() or path.with_suffix(".attempted").exists():
            return
        atomic_write(path, {
            "thread": thread,
            "tier": request.tier,
            "reason_hash": sha256(request.reason.encode()).hexdigest(),
            "nonce": secrets.token_hex(16),
            "at": time.time(),
        })


def consume(prompt: str, thread: str) -> Upgrade | None:
    """Match one dispatcher intent to a hook invocation and consume it once."""
    marker = MARKER.match(prompt)
    if marker is None or prompt[marker.end():] != CONTINUATION:
        return None
    parent, nonce = marker.groups()
    path = intent_dir() / f"{parent}.attempted"
    try:
        intent = json.loads(path.read_text())
        if (intent["thread"] != thread or not secrets.compare_digest(intent["nonce"], nonce)
                or not 0 <= time.time() - intent["at"] <= MAX_AGE
                or waiting(thread, waits.load())):
            return None
        reason_hash = intent["reason_hash"]
        if not re.fullmatch(r"[0-9a-f]{64}", reason_hash):
            return None
        upgrade = Upgrade(parent, Tier.parse(intent["tier"]), reason_hash, marker.end())
        with path.with_suffix(".consumed").open("x"):
            pass
        return upgrade
    except (OSError, ValueError, KeyError, TypeError):
        return None



def consume_goal(config: AppConfig, store: AuditStore, thread: str, source) -> Upgrade | None:
    """Use only the exact completed source when a persistent goal starts a new turn."""
    if source is None or source["turn_outcome"] != "completed":
        return None
    parent = source["turn_id"]
    if not isinstance(parent, str) or not TURN_ID.fullmatch(parent):
        return None
    path = intent_dir() / f"{parent}.json"
    attempt = path.with_suffix(".attempted")
    with waits.locked_snapshot() as records:
        if waiting(thread, records) or not path.is_file() or attempt.exists():
            return None
        intent = json.loads(path.read_text())
        tier = Tier.parse(intent["tier"])
        if (intent["thread"] != thread or not 0 <= time.time() - intent["at"] <= MAX_AGE
                or not eligible(config, store, thread, tier, source)):
            return None
        path.rename(attempt)
        return Upgrade(parent, tier, intent["reason_hash"], 0)


def reconcile(config: AppConfig, store: AuditStore, *, client_factory=None) -> dict:
    """Start at most one continuation via Codex's idle and source-turn guard."""
    if not config.enabled or not config.routing.agent_requests.auto_approve:
        return {"state": "disabled"}
    directory = intent_dir()
    now = time.time()
    client_factory = client_factory or (lambda: RpcClient(socket_path(), timeout=5))
    try:
        for path in directory.glob("*"):
            if path.suffix in {".json", ".attempted", ".consumed"}:
                try:
                    if now - path.stat().st_mtime > 86400:
                        path.unlink(missing_ok=True)
                except FileNotFoundError:
                    continue
        pending = sorted(directory.glob("*.json"), key=lambda path: path.name)
        if not pending:
            return {"state": "no_candidate"}
        with client_factory() as client:
            features = client.request("experimentalFeature/list", {})
            if not any(row.get("name") == FEATURE and row.get("enabled") is True
                       for row in features["data"]):
                return {"state": "guard_unavailable"}
            loaded = set(client.request("thread/loaded/list", {})["data"])
            for path in pending:
                intent = json.loads(path.read_text())
                thread, parent = intent["thread"], path.stem
                route = store.latest_route(thread)
                if (not 0 <= now - intent["at"] <= MAX_AGE
                        or route is None or route["turn_id"] != parent
                        or route["turn_outcome"] != "completed"
                        or not eligible(config, store, thread, Tier.parse(intent["tier"]), route)):
                    path.unlink(missing_ok=True)
                    continue
                if thread not in loaded:
                    continue
                snapshot = client.request("thread/read", {"threadId": thread})["thread"]
                if snapshot.get("status", {}).get("type") != "idle" or snapshot.get("archived"):
                    continue
                goal = client.request("thread/goal/get", {"threadId": thread}).get("goal")
                if goal and goal.get("status") != "complete":
                    # The native goal continuation can consume the completed turn's request.
                    continue
                with waits.locked_snapshot() as records:
                    if waiting(thread, records):
                        path.unlink(missing_ok=True)
                        continue
                    # Persist the only attempt before admission. A lost reply never resends it.
                    attempt = path.with_suffix(".attempted")
                    if not path.exists() or attempt.exists():
                        continue
                    path.rename(attempt)
                    turn = client.request("turn/start", {
                        "threadId": thread,
                        "turnTrigger": TRIGGER + parent,
                        "parentTurnId": parent,
                        "input": [{"type": "text", "text":
                                   f"{PREFIX}{parent} {intent['nonce']}] {CONTINUATION}"}],
                    })["turn"]
                return {"state": "admitted", "thread": thread, "source_turn": parent,
                        "turn": turn["id"], "tier": intent["tier"]}
    except Exception as error:  # noqa: BLE001 - maintenance survives unavailable Codex or files
        return {"state": "held", "reason": type(error).__name__}
    return {"state": "no_candidate"}
