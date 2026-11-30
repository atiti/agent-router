"""Bounded GPT quota continuation via the shared Codex owner."""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path

from . import waits
from .config import agentroute_home
from .profiles import (
    account_credential_home,
    account_hash,
    profile_catalog_slugs,
)
from .shared_server import RpcClient, socket_path

FEATURE = "agentroute_quota_continuation"
TRIGGER = "agentroute_quota_continue:"
MARKER = re.compile(
    r"^\[agentroute quota continuation ([0-9a-f-]{36}) ([0-9a-f]{32}) ([0-9a-f]{16})\] "
)
CONTINUATION = "Continue the existing task using retained context."
MAX_AGE = 120


def _receipt(turn_id: str) -> Path:
    return agentroute_home() / "state" / "quota-continuation" / f"{turn_id}.json"


def _waiting(thread: str, records: list[dict] | None = None) -> bool:
    records = waits.load() if records is None else records
    return any(
        wait["thread_id"] == thread
        and (
            wait["state"] in {"pending", "fired"}
            or (wait["state"] == "delivered" and not wait.get("disposition"))
        )
        for wait in records
    )


def hook_route(prompt: str, payload: dict, config) -> dict | None:
    """Resolve a one-shot local intent. Unknown recovery prompts fail closed."""
    from .quota_recovery import profile_login_fingerprint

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
            or not secrets.compare_digest(marker[3], intent["destination_login"])
            or _waiting(intent["thread"])
            or not config.enabled
            or not config.capacity.enabled
            or not config.capacity.auto_continue_on_exhaustion
            or payload.get("session_id") != intent["thread"]
            or payload.get("model_provider") != "openai"
            or account_hash(payload.get("account_id")) != intent["owner_account"]
            or not 0 <= time.time() - intent["at"] <= MAX_AGE
        ):
            return denied
        profile = config.capacity.profiles.get(intent["profile"])
        if not profile or not profile.enabled:
            return denied
        home = account_credential_home(intent["profile"], profile)
        if profile_login_fingerprint(home, intent["destination_account"]) != intent[
            "destination_login"
        ] or intent["model"] not in (profile_catalog_slugs(intent["profile"], profile) or ()):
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
        "chatgptProfileHome": str(home),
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
    from .quota_recovery import (
        failed_account_fingerprint,
        latest_quota_failure,
        select_recovery_profile,
    )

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
            limits = client.request(
                "account/rateLimits/read",
                {"supportsLunaReserve": False, "excludeResetCreditDetails": True},
            )
            owner_account = account_hash(limits.get("accountId") or limits.get("account_id"))
            if not owner_account:
                return {"state": "server_account_unverified"}
            loaded = client.request("thread/loaded/list", {"limit": 256})["data"]
            for thread in loaded:
                route = store.latest_route(thread)
                if route is None:
                    continue
                original = route["turn_id"]
                if (
                    not original
                    or route["route_scope"] != "root"
                    or route["backend"] != "gpt"
                    or _waiting(thread)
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
                fingerprint = failed_account_fingerprint(failure)
                if not fingerprint or fingerprint != route["capacity_account_id"]:
                    continue
                profile, _ = select_recovery_profile(
                    config, route, failure, failed_account_hash=fingerprint
                )
                if not profile:
                    continue
                nonce = secrets.token_hex(16)
                intent = dict(
                    nonce=nonce,
                    thread=thread,
                    at=time.time(),
                    profile=profile.name,
                    owner_account=owner_account,
                    source_account=fingerprint,
                    destination_account=profile.account_hash,
                    destination_login=profile.login_fingerprint,
                    model=profile.model,
                    effort=profile.reasoning_effort,
                )
                # A wait registered during account probing takes priority. Keep
                # registry writers ordered with the native admission request.
                with waits.locked_snapshot() as records:
                    if _waiting(thread, records):
                        continue
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    try:
                        with path.open("x") as stream:
                            os.fchmod(stream.fileno(), 0o600)
                            json.dump(intent, stream)
                            stream.flush()
                            os.fsync(stream.fileno())
                    except FileExistsError:
                        continue
                    # Keep the exact source intent if the admission result is ambiguous.
                    turn = client.request(
                        "turn/start",
                        {
                            "threadId": thread,
                            "turnTrigger": TRIGGER + original,
                            "parentTurnId": original,
                            "input": [
                                {
                                    "type": "text",
                                    "text": f"[agentroute quota continuation {original} {nonce} "
                                    f"{profile.login_fingerprint}] " + CONTINUATION,
                                }
                            ],
                        },
                    )["turn"]
                return {
                    "state": "admitted",
                    "source_turn": original,
                    "turn": turn["id"],
                    "profile": profile.name,
                    "model": profile.model,
                }
            return {"state": "no_candidate"}
    except Exception as error:  # noqa: BLE001 - maintenance must continue on unavailable RPC
        return {"state": "held", "reason": type(error).__name__}
