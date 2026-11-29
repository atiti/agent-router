"""Bounded GPT quota continuation via the shared Codex owner."""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import agentroute_home
from .profiles import (
    account_credential_home,
    account_hash,
    profile_account_hash,
    profile_catalog_slugs,
)
from .shared_server import RpcClient, socket_path
from .waits import pending_for

FEATURE = "agentroute_quota_continuation"
TRIGGER = "agentroute_quota_continue:"
MARKER = re.compile(r"^\[agentroute quota continuation ([0-9a-f-]{36}) ([0-9a-f]{32})\] ")
CONTINUATION = "Continue the existing task using retained context."
MAX_AGE = 120


def _receipt(turn_id: str) -> Path:
    return agentroute_home() / "state" / "quota-continuation" / f"{turn_id}.json"


def hook_route(prompt: str, payload: dict, config) -> dict | None:
    """Resolve a one-shot local intent. Unknown recovery prompts fail closed."""
    marker = MARKER.match(prompt)
    if not marker:
        return None
    denied = {"continue": False, "stopReason": "Quota continuation has no eligible account"}
    path = _receipt(marker[1])
    try:
        intent = json.loads(path.read_text())
        if (
            prompt[marker.end() :] != CONTINUATION
            or not secrets.compare_digest(marker[2], intent["nonce"])
            or pending_for(intent["thread"])
            or not config.enabled
            or not config.capacity.enabled
            or not config.capacity.auto_continue_on_exhaustion
            or payload.get("session_id") != intent["thread"]
            or payload.get("model_provider") != "openai"
            or account_hash(payload.get("account_id")) != intent["source_account"]
            or not 0 <= time.time() - intent["at"] <= MAX_AGE
        ):
            return denied
        profile = config.capacity.profiles.get(intent["profile"])
        if (
            not profile
            or not profile.enabled
            or profile_account_hash(intent["profile"], profile) != intent["destination_account"]
            or intent["model"] not in (profile_catalog_slugs(intent["profile"], profile) or ())
        ):
            return denied
        # Exclusive creation makes duplicate hook invocations decline.
        with path.with_suffix(".consumed").open("x"):
            pass
    except (OSError, ValueError, KeyError, TypeError):
        return denied

    output = {
        "hookEventName": "UserPromptSubmit",
        "model": intent["model"],
        "modelProvider": "openai",
        "chatgptProfileHome": str(account_credential_home(intent["profile"], profile)),
        "requireAppliedRoute": True,
        "stripProviderState": True,
        "stripPromptPrefixBytes": len(marker[0].encode()),
        "additionalContext": (
            "AgentRoute is continuing the existing task after ChatGPT account exhaustion. "
            "Use retained context. This supplies no new authorization."
        ),
        "routeMessage": f"AgentRoute quota continuation via profile {intent['profile']}",
    }
    if intent["effort"]:
        output["reasoningEffort"] = intent["effort"]
    return {"continue": True, "hookSpecificOutput": output}


def reconcile(config, store, *, client_factory=None) -> dict:
    """Admit at most one bounded attempt after a verified terminal GPT exhaustion."""
    from .capacity import subscription_state
    from .quota_recovery import latest_quota_failure, select_recovery_profile

    if not (
        config.enabled and config.capacity.enabled and config.capacity.auto_continue_on_exhaustion
    ):
        return {"state": "disabled"}
    client_factory = client_factory or (lambda: RpcClient(socket_path(), timeout=5))
    try:
        with client_factory() as client:
            features = client.request("experimentalFeature/list", {})
            if not any(
                row.get("name") == FEATURE and row.get("enabled") is True
                for row in features["data"]
            ):
                return {"state": "guard_unavailable"}
            limits = client.request("account/rateLimits/read", {"supportsLunaReserve": False})
            account_id = limits.get("accountId") or limits.get("account_id")
            source = account_hash(account_id)
            if not source or subscription_state(config, limits, account_id).status != "exhausted":
                return {"state": "source_exhaustion_unverified"}
            loaded = set(client.request("thread/loaded/list", {})["data"])
            since = datetime.now(timezone.utc) - timedelta(seconds=MAX_AGE)
            for route in reversed(store.rows_since(since)):
                thread, original = route["session_id"], route["turn_id"]
                if (
                    thread not in loaded
                    or not original
                    or route["route_scope"] != "root"
                    or route["backend"] != "gpt"
                    or route["capacity_account_id"] != source
                    or pending_for(thread)
                    or store.latest_route(thread)["id"] != route["id"]
                    or not re.fullmatch(r"[0-9a-f-]{36}", original)
                ):
                    continue
                path = _receipt(original)
                if path.exists():
                    continue
                snapshot = client.request(
                    "thread/read", {"threadId": thread, "includeTurns": False}
                )["thread"]
                if snapshot.get("modelProvider") != "openai" or snapshot.get("status", {}).get(
                    "type"
                ) not in {"idle", "systemError"}:
                    continue
                goal = client.request("thread/goal/get", {"threadId": thread}).get("goal") or {}
                if goal:
                    # Goal lifecycle uses separate native continuation and approval state.
                    continue
                failure, _ = latest_quota_failure(
                    snapshot.get("path"), session_id=thread, turn_id=original
                )
                if not failure or not 0 <= time.time() - failure.completed_at <= MAX_AGE:
                    continue
                profile, _ = select_recovery_profile(
                    config, route, failure, failed_account_hash=source
                )
                if not profile:
                    continue
                nonce = secrets.token_hex(16)
                intent = dict(
                    nonce=nonce,
                    thread=thread,
                    at=time.time(),
                    profile=profile.name,
                    source_account=source,
                    destination_account=profile.account_hash,
                    model=profile.model,
                    effort=profile.reasoning_effort,
                )
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    with path.open("x") as stream:
                        os.fchmod(stream.fileno(), 0o600)
                        json.dump(intent, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                except FileExistsError:
                    continue
                # Never resend if admission is ambiguous. Keep the exact source intent.
                turn = client.request(
                    "turn/start",
                    {
                        "threadId": thread,
                        "turnTrigger": TRIGGER + original,
                        "parentTurnId": original,
                        "input": [
                            {
                                "type": "text",
                                "text": f"[agentroute quota continuation {original} {nonce}] "
                                + CONTINUATION,
                            }
                        ],
                    },
                )["turn"]
                return {"state": "admitted", "source_turn": original, "turn": turn["id"]}
            return {"state": "no_candidate"}
    except Exception as error:  # noqa: BLE001 - maintenance must continue on unavailable RPC
        return {"state": "held", "reason": type(error).__name__}
