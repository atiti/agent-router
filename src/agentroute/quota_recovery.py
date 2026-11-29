"""Read exact quota failure and account evidence before a guarded continuation."""

from __future__ import annotations

import base64
import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import AppConfig, codex_home
from .models import Tier
from .profiles import (
    ProfileStatus,
    account_credential_home,
    account_hash,
    probe_profile,
    profile_account_hash,
    profile_catalog_slugs,
)

MAX_ROLLOUT_TAIL = 2 * 1024 * 1024
_TURN_STARTS = {"task_started", "turn_started"}
_TURN_ENDS = {"task_complete", "turn_complete"}
_USER_TRIGGERS = (None, "composer", "exec", "user")
_PASSIVE_EVENTS = {
    "agent_message",
    "agent_reasoning",
    "agent_reasoning_raw_content",
    "error",
    "item_completed",
    "item_started",
    "thread_settings_applied",
    "token_count",
    "user_message",
    "warning",
}
_PASSIVE_ITEMS = (
    "AgentMessage",
    "Reasoning",
    "UserMessage",
    "agent_message",
    "reasoning",
    "user_message",
)


@dataclass(frozen=True)
class QuotaFailure:
    session_id: str
    turn_id: str
    completed_at: int
    model: str | None = None
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class RecoveryProfile:
    name: str
    account_hash: str
    codex_home: Path
    model: str
    reasoning_effort: str | None
    login_fingerprint: str


def _read_rollout(transcript_path: object) -> tuple[dict, list[dict]]:
    if not isinstance(transcript_path, (str, Path)) or not transcript_path:
        raise ValueError("missing rollout path")
    path = Path(transcript_path)
    if not path.is_file():
        raise ValueError("missing rollout")
    with path.open("rb") as source:
        header = json.loads(source.readline(MAX_ROLLOUT_TAIL))
        size = source.seek(0, 2)
        offset = max(0, size - MAX_ROLLOUT_TAIL)
        source.seek(offset)
        data = source.read(size - offset)
    if (
        header.get("type") != "session_meta"
        or not isinstance(header.get("payload"), dict)
        or not data.endswith(b"\n")
    ):
        raise ValueError("unverified rollout boundary")
    events = [json.loads(line) for line in data.splitlines()[1 if offset else 0 :] if line]
    if any(
        not isinstance(event, dict)
        or not isinstance(event.get("type"), str)
        or not isinstance(event.get("payload"), dict)
        or (
            event["type"] in {"event_msg", "response_item"}
            and not isinstance(event["payload"].get("type"), str)
        )
        for event in events
    ):
        raise ValueError("invalid rollout record")
    return header["payload"], events


def _has_effect_or_hold(record: dict) -> bool:
    payload = record["payload"]
    kind = payload.get("type")
    if record.get("type") == "response_item":
        return kind not in {"additional_tools", "configuration_update", "message", "reasoning"}
    if record.get("type") == "event_msg":
        if kind in {"item_completed", "item_started"}:
            item = payload.get("item")
            return not isinstance(item, dict) or item.get("type") not in _PASSIVE_ITEMS
        return kind not in _PASSIVE_EVENTS
    return record.get("type") not in {"token_usage_record", "turn_context", "world_state"}


def latest_quota_failure(
    transcript_path: object, *, session_id: str, turn_id: str | None = None
) -> tuple[QuotaFailure | None, str]:
    """Recognize only an exact terminal quota error on the latest, side-effect-free root turn."""
    try:
        header, records = _read_rollout(transcript_path)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return None, "rollout evidence unavailable"
    if (
        header.get("id") != session_id
        or header.get("session_id", session_id) != session_id
        or header.get("parent_thread_id")
        or header.get("thread_source") not in (None, "user")
        or isinstance(header.get("source"), dict)
    ):
        return None, "rollout is not the expected root session"

    start_index = next(
        (
            i
            for i in range(len(records) - 1, -1, -1)
            if records[i].get("type") == "event_msg"
            and records[i]["payload"].get("type") in _TURN_STARTS
        ),
        None,
    )
    if start_index is None:
        return None, "latest turn start is unavailable"
    start = records[start_index]["payload"]
    latest_id = start.get("turn_id")
    if not isinstance(latest_id, str) or not latest_id or (turn_id and turn_id != latest_id):
        return None, "failed turn is no longer current"
    attribution = start.get("turn_attribution")
    if (
        not isinstance(attribution, dict)
        or attribution.get("turn_id") != latest_id
        or attribution.get("root_turn_id") != latest_id
        or attribution.get("parent_turn_id")
        or attribution.get("initiating_agent_path")
        or attribution.get("turn_trigger") not in _USER_TRIGGERS
    ):
        return None, "latest turn is not an original user root turn"

    terminal_index = next(
        (
            i
            for i in range(len(records) - 1, start_index, -1)
            if records[i].get("type") == "event_msg"
            and records[i]["payload"].get("type") in _TURN_ENDS | {"turn_aborted"}
        ),
        None,
    )
    if terminal_index is None:
        return None, "latest turn has not terminated"
    terminal = records[terminal_index]["payload"]
    error = terminal.get("error")
    completed_at = terminal.get("completed_at")
    if (
        terminal.get("type") not in _TURN_ENDS
        or terminal.get("turn_id") != latest_id
        or not isinstance(error, dict)
        or error.get("codex_error_info") != "usage_limit_exceeded"
        or not isinstance(completed_at, int)
        or isinstance(completed_at, bool)
        or completed_at <= 0
    ):
        return None, "latest turn has no exact account-exhaustion receipt"
    if any(_has_effect_or_hold(record) for record in records[start_index + 1 : terminal_index]):
        return None, "failed turn contains a tool, hold, or unverified event"
    if any(
        record.get("type") != "event_msg"
        or record["payload"].get("type") not in {"token_count", "warning"}
        for record in records[terminal_index + 1 :]
    ):
        return None, "rollout changed after the quota failure"
    context = next(
        (
            record["payload"]
            for record in reversed(records[start_index + 1 : terminal_index])
            if record["type"] == "turn_context" and record["payload"].get("turn_id") == latest_id
        ),
        {},
    )
    model = context.get("model")
    effort = context.get("effort")
    if not isinstance(model, str) or not model or not isinstance(effort, (str, type(None))):
        return None, "persisted model settings for failed turn are unavailable"
    return QuotaFailure(session_id, latest_id, completed_at, model, effort), "verified"


def failed_account_fingerprint(failure: QuotaFailure) -> str | None:
    """Read the native sidecar for this exact terminal turn. No audit inference."""
    for value in (failure.session_id, failure.turn_id):
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", value):
            return None
    path = (
        codex_home() / "agentroute-quota-failures" / failure.session_id / f"{failure.turn_id}.json"
    )
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_size > 1024
            ):
                return None
            data = json.loads(stream.read(1025))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or data.get("thread_id") != failure.session_id
        or data.get("turn_id") != failure.turn_id
    ):
        return None
    value = data.get("account_fingerprint")
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{16}", value) else None


def profile_login_fingerprint(home: Path, expected_account: str) -> str | None:
    """Bind the destination to the same workspace and user as the native OAuth login."""
    try:
        tokens = json.loads((home / "auth.json").read_text(encoding="utf-8"))["tokens"]
        account = tokens["account_id"]
        if (
            not isinstance(account, str)
            or "\0" in account
            or account_hash(account) != expected_account
        ):
            return None
        encoded = tokens["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        identity = claims["https://api.openai.com/auth"]
        user = identity.get("chatgpt_user_id")
        if user is None:
            user = identity.get("user_id")
        if isinstance(user, str) and user and "\0" not in user:
            return account_hash(f"{account}\0{user}")
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        pass
    return None


def select_recovery_profile(
    config: AppConfig,
    route: Mapping[str, Any] | None,
    failure: QuotaFailure,
    *,
    failed_account_hash: str | None,
    probe: Callable[..., ProfileStatus] = probe_profile,
) -> tuple[RecoveryProfile | None, str]:
    """Preserve the exact GPT route and select a separately verified account."""
    backend = config.backends.get("gpt")
    if (
        not config.enabled
        or not config.capacity.enabled
        or not config.capacity.auto_select_profile
        or not backend
        or not backend.enabled
        or backend.codex_provider != "openai"
    ):
        return None, "GPT account failover is disabled"
    # API spend caps are governed by the ordinary router. This account-only planner
    # has no per-turn spend ledger, so it cannot certify a route with a spend cap.
    if backend.daily_budget_usd is not None or backend.monthly_budget_usd is not None:
        return None, "GPT route has a configured spend cap"
    route = dict(route) if route is not None else {}
    if (
        route.get("session_id") != failure.session_id
        or route.get("turn_id") != failure.turn_id
        or route.get("route_scope") != "root"
        or route.get("agent_id") is not None
        or route.get("provider") != "codex"
        or route.get("backend") != "gpt"
        or route.get("model_provider") != "openai"
        or route.get("sticky_backend") not in (None, "", "gpt")
        or route.get("capacity_blocked")
        or route.get("route_application_state") not in {"pending", "applied"}
        or route.get("actual_model_provider") not in (None, "openai")
        or route.get("actual_backend") not in (None, "gpt")
    ):
        return None, "no matching GPT root routing receipt"
    if not isinstance(failed_account_hash, str) or not re.fullmatch(
        r"[0-9a-f]{16}", failed_account_hash
    ):
        return None, "failed account identity is unverified"
    try:
        receipt = json.loads(route["selection_receipt"])
        selected = receipt["selected"]
        account = receipt["chatgpt_account"]
        tier = Tier.parse(route["selected_tier"])
        max_tier = Tier.parse(config.policy.max_tier)
        model = route["model"]
        effort = route["reasoning_effort"]
        source_name = account["name"]
        source_profile = config.capacity.profiles[source_name]
        if (
            receipt.get("version") != "selection-v1"
            or not isinstance(model, str)
            or not model
            or effort not in (None, "none", "minimal", "low", "medium", "high", "xhigh", "max")
            or tier is Tier.YOLO
            or tier > max_tier
            or selected.get("backend") != "gpt"
            or selected.get("model_provider") != "openai"
            or selected.get("tier") != str(tier)
            or selected.get("model") != model
            or selected.get("reasoning_effort") != effort
            or (
                failure.model is not None
                and (failure.model, failure.reasoning_effort) != (model, effort)
            )
            or route.get("actual_model") not in (None, model)
            or route.get("actual_reasoning_effort") not in (None, effort)
        ):
            return None, "failed route cannot be preserved"
        if (
            account["account_hash"] != failed_account_hash
            or route.get("capacity_account_id") != failed_account_hash
            or profile_account_hash(source_name, source_profile) != failed_account_hash
        ):
            return None, "failed account does not match the routing receipt"
    except (AttributeError, KeyError, TypeError, ValueError):
        return None, "route or account receipt is incomplete"

    ordered = sorted(config.capacity.profiles.items(), key=lambda pair: (pair[1].priority, pair[0]))
    for name, profile in ordered:
        if name == source_name or not profile.enabled:
            continue
        candidate_hash = profile_account_hash(name, profile)
        if (
            not candidate_hash
            or candidate_hash == failed_account_hash
            or model not in (profile_catalog_slugs(name, profile) or ())
        ):
            continue
        home = account_credential_home(name, profile)
        login = profile_login_fingerprint(home, candidate_hash)
        if not login:
            continue
        status = probe(name, profile, config, timeout=2.0)
        if (
            status.enabled
            and status.authenticated
            and status.account_hash == candidate_hash
            and status.capacity.status in {"healthy", "warning"}
            and profile_login_fingerprint(home, candidate_hash) == login
        ):
            return RecoveryProfile(name, candidate_hash, home, model, effort, login), "verified"
    return None, "no distinct authenticated GPT account has verified capacity and model access"
