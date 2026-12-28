from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, TextIO

from . import __version__
from .audit import AuditDatabaseBusy, AuditStore
from .bridge_service import service_credential
from .capacity import backend_spend, fallback_chain, local_time_description, subscription_state
from .checkpoints import latest_checkpoint
from .classifier import JevShadowClassifier
from .claude_bridge import read_usage_state
from .claude_profiles import (
    model_for_profile,
    profile_account_identity,
    profile_usage_path,
    split_profile_model,
)
from .config import AppConfig, codex_home, load_config
from .context import context_receipt, reference_context, related_memories
from .efficiency import execution_receipt
from .learned_floors import learned_floors
from .model_selection import DirectModelError, resolve_model, source_models
from .models import ReasonCode, RouteContext, RouteDecision, ScoreContribution, Tier
from .profiles import (
    TurnProfileSelection,
    account_credential_home,
    profile_has_daybreak_blue,
    profile_model_support,
    reviewer_fallback_profiles,
    select_turn_profile,
)
from .providers import backend_readiness
from .router import Router, _minimum_model_reasoning_effort, _stronger_reasoning_effort
from .signals import (
    continues_previous_task,
    is_confirmation,
    model_route_overrides,
)
from .transcript import parse_agent_model_request, previous_assistant_task, turn_token_usage
from .waits import hook_context as wait_hook_context
from .yolo import admitted as yolo_admitted
from .yolo import effort_problem as yolo_effort_problem
from .yolo import resolve_target as resolve_yolo_target


def _failed_previous_backends(previous_route) -> dict[str, str]:
    """The backend that failed the previous failed or interrupted turn, if a bridge saw it fail."""
    if previous_route is None or previous_route["turn_outcome"] not in {"interrupted", "failed"}:
        return {}
    backend = str(previous_route["actual_backend"] or previous_route["backend"] or "")
    try:
        from .provider_failures import failed_since

        started = datetime.fromisoformat(str(previous_route["created_at"])).timestamp()
        failure = failed_since(backend, started) if backend else None
    except Exception:
        return {}
    if not failure:
        return {}
    code = failure.get("code")
    return {backend: f"HTTP {failure.get('status')}" + (f" {code}" if code else "")}

def _auto_approved_request(
    config: AppConfig, store: AuditStore, session_id: str, transcript_path: object
):
    """An agent's own model request, applied on an unattended goal continuation.

    Returns None unless auto-approval is enabled and the request is within the
    configured tier ceiling and per-session limit. YOLO is never auto-approved.
    """
    settings = config.routing.agent_requests
    if not settings.auto_approve:
        return None
    request = parse_agent_model_request(previous_assistant_task(transcript_path))
    if request is None:
        return None
    try:
        tier = Tier.parse(request.tier)
        if tier is Tier.YOLO or tier > Tier.parse(settings.max_tier):
            return None
        used = sum(
            1
            for row in store.rows_since(session_id=session_id)
            if row["classification_source"] == "agent_request"
        )
    except Exception:
        return None
    return request if used < settings.max_per_session else None

def _learned_task_floors(config: AppConfig, store: AuditStore) -> dict[str, str]:
    """Per-task-type floors from the user's own manual tier bumps; never blocks routing."""
    settings = config.routing.learned_floors
    if not settings.enabled:
        return {}
    try:
        since = datetime.now(timezone.utc) - timedelta(days=settings.window_days)
        floors = learned_floors(
            store.rows_since(since),
            min_samples=settings.min_samples,
            min_bump_rate=settings.min_bump_rate,
            max_tier=Tier.parse(settings.max_tier),
        )
    except Exception:
        return {}
    return {task_type: str(tier) for task_type, tier in floors.items()}

def _prompt_help(config: AppConfig) -> str:
    """Render the configured prompt-tag reference for the terminal CLI."""
    enabled_backends = ["gpt"]
    enabled_backends.extend(
        name
        for name, backend in config.backends.items()
        if name != "gpt" and backend.enabled
    )
    backend_tags = ", ".join(f"@{name}" for name in dict.fromkeys(enabled_backends))
    return "\n".join(
        [
            "AgentRoute prompt tags",
            "",
            "Tier: @fast @normal @smart @max @auto",
            "Opt-in tier: @yolo ("
            + ("admitted" if yolo_admitted(config) else "blocked until policy.max_tier: yolo")
            + "; subscriptions before Azure)",
            f"Backend (enabled): {backend_tags}",
            "Model: @terra @sol @luna @astra @haiku @sonnet @opus or @model:EXACT_ID",
            "Claude subscription: @claude:<profile>",
            "Reasoning: @none @minimal @low @medium @high @xhigh @ultra @persistent",
            "",
            "Use at most one tier, backend, and reasoning tag; "
            "put a Claude profile selector first.",
            "Examples:",
            "  @azure @max @ultra implement this end to end",
            "  @gpt @normal @medium explain this architecture",
            "  @qwen @normal @low fix this focused test failure",
            "  @claude:second @max review this migration",
            "  @gpt @yolo review this design",
            "  @auto continue",
            "",
            "Prefixes are removed before the model receives the task. @auto clears a",
            "manual tier/backend preference and returns routing to AgentRoute.",
            "For the full reference: https://github.com/atiti/agent-router#prompt-tags",
        ]
    )


def _runtime_label() -> str | None:
    """Return a compact, non-sensitive label for the managed Codex runtime."""
    build_id = os.environ.get("AGENTROUTE_RUNTIME_BUILD_ID")
    if not build_id:
        return None
    marker = "-provider-routing-v"
    if marker in build_id:
        version = build_id.rsplit(marker, 1)[1]
        if version.isdigit():
            return f"v{version}"
    return "managed"


def _claude_route_usage(profile_name: str | None = None) -> str:
    """Show recorded subscription windows only for an installed subscription bridge."""
    config = load_config()
    profile = profile_name or config.claude_subscriptions.active_profile
    account = config.claude_subscriptions.profiles[profile]
    state = read_usage_state(
        profile_usage_path(profile, profile_account_identity(account), account.auth_generation)
    )
    snapshot = state.get("snapshot")
    windows = snapshot.get("windows") if isinstance(snapshot, dict) else None
    if not isinstance(windows, dict):
        return " · Claude limits unavailable; run agentroute claude usage"
    parts = []
    for key, label in (("five_hour", "5h"), ("seven_day", "weekly")):
        window = windows.get(key)
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent")
        reset = window.get("resets_at")
        if not isinstance(used, (int, float)) or isinstance(used, bool):
            continue
        if not 0 <= used <= 100:
            continue
        detail = f"{label} {used:g}% used"
        reset_local = local_time_description(reset)
        if reset_local:
            detail += f", resets {reset_local}"
        parts.append(detail)
    if not parts:
        return " · Claude limits unavailable; run agentroute claude usage"
    recorded_at = local_time_description(state.get("updated_at"))
    recorded = f" · recorded {recorded_at}" if recorded_at else ""
    return f" · Claude limits {'; '.join(parts)}{recorded}"


def _capacity_route_detail(
    decision: RouteDecision, claude_profile: str | None = None
) -> str:
    if (
        decision.model_provider.startswith("agentroute-claude")
        and service_credential() == "claude-code"
    ):
        return _claude_route_usage(claude_profile)
    if decision.capacity_status not in {"disabled", "healthy", "unknown"}:
        return f" · CAPACITY {decision.capacity_status.upper()}: {decision.capacity_detail}"
    if decision.capacity_status == "healthy":
        return f" · capacity {decision.capacity_detail}"
    return ""


def _subagent_identity(payload: dict[str, Any]) -> tuple[str, str | None]:
    """Read Codex-native flat child fields, retaining nested compatibility."""
    nested = payload.get("subagent")
    subagent = nested if isinstance(nested, dict) else {}
    raw_agent_id = payload.get("agent_id") or subagent.get("agent_id")
    agent_id = str(raw_agent_id) if raw_agent_id else None
    return ("subagent" if agent_id else "root", agent_id)


def _unique_backend_for_model(config: AppConfig, model: str) -> str | None:
    """Resolve an explicitly requested model to an unambiguous configured backend."""
    matches = {
        name
        for name, backend in config.backends.items()
        # YOLO mappings are opt-in targets; they do not identify a child's backend.
        if any(
            target.model == model
            for tier, target in backend.tiers.items()
            if tier != str(Tier.YOLO)
        )
    }
    return next(iter(matches)) if len(matches) == 1 else None


def _backend_for_model_provider(config: AppConfig, model_provider: str) -> str | None:
    """Resolve a Codex provider id to one configured AgentRoute backend."""
    matches = [
        name
        for name, backend in config.backends.items()
        if backend.codex_provider == model_provider
    ]
    return matches[0] if len(matches) == 1 else None


def _apply_profile_selection(
    decision: RouteDecision,
    selection: TurnProfileSelection,
    config: AppConfig,
) -> None:
    """Keep a GPT route on the selected ChatGPT account."""
    if selection.selected is None:
        return
    if decision.capacity_blocked and str(decision.capacity_trigger).startswith("yolo_"):
        # A blocked YOLO request stays blocked; account selection cannot admit it.
        return
    backend = config.backends["gpt"]
    profile = config.capacity.profiles.get(selection.selected.name)
    if decision.tier is Tier.YOLO and not decision.requested_model:
        # The account may override YOLO; an unsupported or missing target blocks
        # the turn rather than lowering effort or substituting another tier.
        yolo_target, reason = resolve_yolo_target(config, "gpt", selection.selected.name)
        if yolo_target is None:
            decision.capacity_blocked = True
            decision.capacity_status = "yolo_blocked"
            decision.capacity_trigger = "yolo_unavailable"
            decision.capacity_detail = (
                f"No YOLO route is available on ChatGPT account {selection.selected.name}: "
                f"{reason}. Nothing was run; use @max or fix the account's YOLO mapping."
            )
            yolo_receipt = decision.selection_receipt.get("yolo")
            if isinstance(yolo_receipt, dict):
                yolo_receipt.update(
                    status="blocked",
                    blocked_reason=decision.capacity_detail,
                    opt_in_source=(
                        yolo_receipt.get("opt_in_source")
                        if yolo_receipt.get("opt_in_source") in {"continuation", "interrupted_turn"}
                        and yolo_receipt.get("explicit_reasoning_effort") == "persistent"
                        else None
                    ),
                )
            return
        target = yolo_target
        if decision.reasoning_effort_source == "yolo_preset":
            decision.reasoning_effort = target.reasoning_effort
        problem = yolo_effort_problem(config, "gpt", target.model, decision.reasoning_effort)
        if problem:
            decision.capacity_blocked = True
            decision.capacity_status = "yolo_blocked"
            decision.capacity_trigger = "yolo_unavailable"
            decision.capacity_detail = (
                f"No YOLO route is available on ChatGPT account {selection.selected.name}: "
                f"{problem}. Nothing was run; choose a supported effort or use @max."
            )
            yolo_receipt = decision.selection_receipt.get("yolo")
            if isinstance(yolo_receipt, dict):
                yolo_receipt.update(
                    status="blocked",
                    blocked_reason=decision.capacity_detail,
                    opt_in_source=(
                        yolo_receipt.get("opt_in_source")
                        if yolo_receipt.get("opt_in_source") in {"continuation", "interrupted_turn"}
                        and yolo_receipt.get("explicit_reasoning_effort") == "persistent"
                        else None
                    ),
                )
            return
    else:
        fallback = backend.target(decision.tier)
        target = (
            resolve_model(
                config, "gpt", decision.requested_model, selection.selected.name,
                prefer_ordinary=decision.tier is not Tier.YOLO,
            )
            if decision.requested_model
            else profile.target(decision.tier, fallback)
            if profile
            else fallback
        )
        if decision.tier is Tier.YOLO:
            effort = (
                decision.requested_reasoning_effort
                or decision.reasoning_effort
                or target.reasoning_effort
            )
            problem = yolo_effort_problem(config, "gpt", target.model, effort)
            if problem:
                decision.capacity_blocked = True
                decision.capacity_status = "yolo_blocked"
                decision.capacity_trigger = "yolo_unavailable"
                decision.capacity_detail = (
                    f"No YOLO route is available on ChatGPT account {selection.selected.name}: "
                    f"{problem}. Nothing was run; choose a supported effort or use @max."
                )
                yolo_receipt = decision.selection_receipt.get("yolo")
                if isinstance(yolo_receipt, dict):
                    source = yolo_receipt.get("opt_in_source")
                    if source not in {"continuation", "interrupted_turn"} or (
                        yolo_receipt.get("explicit_reasoning_effort") != "persistent"
                    ):
                        source = None
                    yolo_receipt.update(
                        status="blocked", blocked_reason=decision.capacity_detail,
                        opt_in_source=source,
                    )
                return
    decision.backend = "gpt"
    decision.model_provider = backend.codex_provider
    # Account selection can change the target after the initial effort check.
    # Record the floor for the model actually selected, including tier overrides.
    effort = decision.requested_reasoning_effort or decision.reasoning_effort
    retained_floor = (
        target.model == decision.model and decision.reasoning_effort_source == "model_floor"
    )
    if decision.reasoning_effort_source == "model_floor" and target.model != decision.model:
        effort = decision.requested_reasoning_effort or target.reasoning_effort
        decision.reasoning_effort_source = (
            "manual" if decision.requested_reasoning_effort else "tier_default"
        )
    decision.model = target.model
    minimum = _minimum_model_reasoning_effort("gpt", target.model)
    effort = effort or target.reasoning_effort
    decision.reasoning_effort = _stronger_reasoning_effort(effort, minimum)
    decision.contributions = [
        item for item in decision.contributions if item.code != ReasonCode.MODEL_REASONING_FLOOR
    ]
    if decision.reasoning_effort != effort or retained_floor:
        decision.reasoning_effort_source = "model_floor"
        decision.contributions.append(
            ScoreContribution(
                code=ReasonCode.MODEL_REASONING_FLOOR,
                weight=0,
                detail=f"gpt Luna models require at least {minimum} reasoning",
            )
        )
    decision.selection_receipt.setdefault("policy", {}).update(
        minimum_model_reasoning_effort=minimum,
        reasoning_effort_source=decision.reasoning_effort_source,
    )
    yolo_receipt = decision.selection_receipt.get("yolo")
    if decision.tier is Tier.YOLO and isinstance(yolo_receipt, dict):
        yolo_receipt.update(
            backend="gpt",
            model=target.model,
            preset_reasoning_effort=target.reasoning_effort,
            applied_reasoning_effort=decision.reasoning_effort,
        )
    decision.capacity_status = selection.selected.capacity.status
    decision.capacity_detail = (
        f"account {selection.selected.name}: {selection.selected.capacity.detail}"
    )
    decision.capacity_trigger = selection.selected.capacity.trigger
    decision.capacity_requested_backend = "gpt"
    decision.capacity_account_id = selection.selected.account_hash
    decision.capacity_blocked = False
    decision.contributions = [
        item
        for item in decision.contributions
        if item.code not in {ReasonCode.CAPACITY_FALLBACK, ReasonCode.CAPACITY_BLOCKED}
    ]
    if selection.switched:
        decision.contributions.append(
            ScoreContribution(
                code=ReasonCode.PROFILE_FAILOVER,
                weight=0,
                detail=(
                    f"ChatGPT account selection ({selection.source}); "
                    f"using {selection.selected.name}"
                ),
            )
        )
    decision.reason_codes = [item.code for item in decision.contributions]
    decision.selection_receipt["selected"] = {
        "tier": str(decision.tier),
        "model": target.model,
        "backend": "gpt",
        "model_provider": backend.codex_provider,
        "reasoning_effort": decision.reasoning_effort,
    }
    decision.selection_receipt["chatgpt_account"] = {
        "name": selection.selected.name,
        "account_hash": selection.selected.account_hash,
        "source": selection.source,
    }
    decision.selection_receipt_hash = hashlib.sha256(
        json.dumps(decision.selection_receipt, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def _record_jev_shadow(decision: RouteDecision, context: RouteContext, config: AppConfig) -> None:
    """Add a best-effort local JEV observation to the receipt, never the route."""
    shadow_config = config.routing.classifier.jev_shadow
    if not shadow_config.enabled:
        return
    if decision.classifier_confidence is None:
        return
    if ReasonCode.CREDENTIAL_EXPOSURE in decision.reason_codes:
        return
    try:
        result = JevShadowClassifier(shadow_config).evaluate(context)
        decision.selection_receipt["shadow_jev"] = {
            "status": "succeeded",
            "model": result.model,
            "latency_ms": result.latency_ms,
            "tier": str(result.tier),
            "reasoning_effort": result.reasoning_effort,
            "task_type": result.task_type.value,
            "confidence": {
                "tier": result.tier_confidence,
                "reasoning_effort": result.reasoning_effort_confidence,
                "task_type": result.task_type_confidence,
            },
            "tier_signals": result.tier_signals,
            "agreement": {
                "selected_tier": str(result.tier) == str(decision.tier),
                "reasoning_effort": result.reasoning_effort
                == decision.classifier_reasoning_effort,
                "task_type": result.task_type.value == decision.classifier_task_type,
            },
        }
    except Exception as error:
        # Shadow measurement must have zero availability impact on Codex.
        decision.selection_receipt["shadow_jev"] = {
            "status": "timeout" if isinstance(error, TimeoutError) else "error",
            "error_type": type(error).__name__,
        }
    decision.selection_receipt_hash = hashlib.sha256(
        json.dumps(decision.selection_receipt, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def _previous_response_usage(
    row: Any, current_model: str, current_provider: str
) -> dict[str, int]:
    """Use recent, observed per-response evidence only; no cumulative turn estimates."""
    if row is None:
        return {}
    try:
        from datetime import datetime, timezone

        if (row["actual_model"] or row["answer_model"]) != current_model:
            return {}
        if (row["actual_model_provider"] or row["model_provider"]) != current_provider:
            return {}
        completed = datetime.fromisoformat(row["turn_completed_at"])
        age = (datetime.now(timezone.utc) - completed).total_seconds()
        if not 0 <= age <= 300 or row["turn_outcome"] != "completed":
            return {}
        receipt = json.loads(row["execution_receipt"])
        usage = receipt.get("last_response_usage", {})
        return {
            key: value
            for key, value in usage.items()
            if key in {"input_tokens", "cached_input_tokens", "output_tokens"}
            and isinstance(value, int)
            and not isinstance(value, bool)
            and value >= 0
        }
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return {}


def _explicit_provider(row: Any) -> str | None:
    """Return the provider the user typed, while that root route still holds it."""
    if row is None or row["route_application_state"] == "rejected":
        return None
    try:
        chosen = json.loads(row["selection_receipt"] or "{}").get("explicit_provider")
    except (TypeError, ValueError, AttributeError):
        return None
    return chosen if chosen and row["sticky_backend"] == chosen else None


def _can_retain_tier(row: Any, backend: str | None, turn_id: str | None) -> bool:
    """A pending choice is usable for steering only within its own turn."""
    if (
        row is None
        or not backend
        or row["sticky_backend"] != backend
        or row["backend"] != backend
        or row["actual_backend"] not in (None, backend)
        or row["capacity_blocked"]
        or row["selected_tier"] == "yolo"
    ):
        return False
    if row["turn_outcome"] == "pending":
        if not turn_id or row["turn_id"] != turn_id or row["route_application_state"] != "pending":
            return False
    elif row["turn_outcome"] != "completed" or row["route_application_state"] != "applied":
        return False
    try:
        codes = json.loads(row["reason_codes"])
    except (TypeError, ValueError):
        return False
    return isinstance(codes, list) and (
        (row["manual_override"] and ReasonCode.MANUAL_OVERRIDE.value in codes)
        or ReasonCode.TIER_AFFINITY.value in codes
    )


def _effective_current_tier(
    config: AppConfig, model: str, provider: str, row: Any
) -> tuple[Tier, str]:
    """Use a proved matching applied route to disambiguate shared tier models."""
    if row is not None:
        try:
            actual_model, _ = split_profile_model(str(row["actual_model"] or ""))
            if (
                row["route_application_state"] == "applied"
                and row["turn_outcome"] == "completed"
                and actual_model == model
                and row["actual_model_provider"] == provider
            ):
                return Tier.parse(row["selected_tier"]), "matching_applied_route"
        except (KeyError, IndexError, TypeError, ValueError):
            pass
    backend = next((b for b in config.backends.values() if b.codex_provider == provider), None)
    if backend is not None:
        # A shared model never proves YOLO; only a matching applied route does.
        tiers = [
            Tier.parse(name)
            for name, target in backend.tiers.items()
            if target.model == model and name != str(Tier.YOLO)
        ]
        if tiers:
            return max(tiers), "backend_model_conservative"
    return config.providers["codex"].tier_for_model(model), "codex_model_fallback"


def _has_routing_tag(prompt: str, config: AppConfig) -> bool:
    """Whether the prompt starts with an explicit (possibly malformed) routing tag."""
    try:
        overrides = model_route_overrides(prompt, config.backends)
    except DirectModelError:
        return True
    return any(value is not None for value in overrides[:5])


def _abstain(sink: TextIO, prompt: str, config: AppConfig, reason: str) -> None:
    """Keep native settings; tell the user only when an explicit tag was ignored."""
    output: dict[str, Any] = {"continue": True}
    if _has_routing_tag(prompt, config):
        output["systemMessage"] = (
            f"AgentRoute did not apply the routing tag: {reason}, so native model "
            "settings are kept until a plaintext compaction. A plain /compact on a GPT or "
            "Azure route writes another provider-owned checkpoint; set compact_prompt in "
            "~/.codex/config.toml, restart this session, then run /compact."
        )
    json.dump(output, sink)
    sink.write("\n")


WAIT_WAKE_PREFIX = re.compile(r"^\[agentroute wait-event (w-[0-9a-f]{8})\] ")


def _verified_wait_wake(
    wait_id: str, prompt: str, session_id: str, turn_id: str | None,
) -> dict[str, Any] | None:
    from .waits import find, wake_text

    for wait in find(wait_id):
        if (
            wait["id"] == wait_id
            and wait["thread_id"] == session_id
            and wait["delivery"]["state"] in {"unknown", "queued"}
            and turn_id
            and wait["delivery"].get("hook_turn_id") in {None, turn_id}
            and prompt.strip() == wake_text(wait)
        ):
            return wait
    return None


def _wait_fallback_block(
    config: AppConfig, previous, prior_receipt: dict[str, Any], decision: RouteDecision,
    previous_tier: Tier | None, sticky_backend: str | None, claude_profile: str | None,
    previous_effort: str | None,
) -> str | None:
    """Check a replacement already selected by the normal router."""
    if decision.capacity_blocked or not backend_readiness(config, decision.backend)[0]:
        return "routing policy found no available replacement"
    if previous_tier in {None, Tier.YOLO} or decision.tier != previous_tier:
        return "a replacement would change the previous tier"
    if prior_receipt.get("explicit_model") or claude_profile:
        return "the explicit model or account selection must be preserved"
    prior_backend = previous["actual_backend"] or previous["backend"]
    if sticky_backend and decision.backend != sticky_backend:
        return "the explicit backend selection must be preserved"
    if decision.backend != prior_backend and not (
        # A previous rejected override can leave a different native backend in
        # place. Restoring the explicit backend still respects the user's lock.
        sticky_backend == decision.backend
        or (
            config.capacity.enabled
            and decision.backend in fallback_chain(config, prior_backend)
        )
    ):
        return "policy has no configured fallback to the selected backend"
    backend = config.backends[decision.backend]
    if decision.model_provider != backend.codex_provider:
        return "the replacement provider could not be verified"
    if decision.reasoning_effort != previous_effort:
        return "a replacement would change the previous reasoning effort"
    application = previous["route_application_state"]
    if application not in {"applied", "rejected"}:
        return "the previous route application is unverified"
    if application == "rejected" and (
        decision.backend, decision.model_provider, decision.model, decision.reasoning_effort,
    ) == (
        previous["backend"], previous["model_provider"], previous["model"],
        previous["reasoning_effort"],
    ):
        return "Codex previously rejected the same replacement route"
    return None


def _stop_wait_wake(
    sink: TextIO, wait_id: str, reason: str, *, payload: dict[str, Any] | None = None,
) -> None:
    from .waits import WaitError, record_wake_route_block

    if payload is not None:
        try:
            record_wake_route_block(
                wait_id, str(payload["session_id"]), payload.get("turn_id"), reason
            )
        except (OSError, ValueError, WaitError):
            pass  # The wake still stops if its operator receipt cannot be written.
    message = f"AgentRoute held wake {wait_id}: {reason}. No substitute model was run."
    json.dump({"continue": False, "stopReason": message, "systemMessage": message}, sink)
    sink.write("\n")


def codex_user_prompt_submit(
    source: TextIO = sys.stdin,
    sink: TextIO = sys.stdout,
    *,
    config: AppConfig | None = None,
    store: AuditStore | None = None,
) -> int:
    """Handle Codex's UserPromptSubmit JSON protocol, failing open on errors."""
    explicit_intent = False
    wake_id = None
    bound_wake = False
    wake_stage = "binding the wake to its turn"
    try:
        payload: dict[str, Any] = json.load(source)
        route_scope, agent_id = _subagent_identity(payload)
        prompt = str(payload.get("prompt", ""))
        # Treat an unrecognized leading handle as explicit until configuration
        # and parsing establish whether it is an AgentRoute selector.
        explicit_intent = bool(re.match(r"^\s*@[a-zA-Z0-9][^\s]*", prompt))
        config = config or load_config()
        parsed = model_route_overrides(prompt, config.backends)
        tier, backend, effort, model, profile, _ = parsed
        explicit_intent = bool(backend or effort or model or profile or (tier and tier != "auto"))
        from .quota_continuation import hook_route

        quota_route = hook_route(prompt, payload, config)
        if quota_route is not None:
            json.dump(quota_route, sink)
            sink.write("\n")
            return 0
        current_model, current_claude_profile = split_profile_model(str(payload.get("model", "")))
        session_id = str(payload["session_id"])
        if config.enabled and route_scope == "root" and (wake := WAIT_WAKE_PREFIX.match(prompt)):
            explicit_intent = True
            turn_id = payload.get("turn_id")
            wait = _verified_wait_wake(wake.group(1), prompt, session_id, turn_id)
            if wait is None:
                _stop_wait_wake(sink, wake.group(1), "the wake could not be verified")
                return 0
            wake_id = wake.group(1)
            if client_message_id := wait["delivery"].get("client_message_id"):
                from .waits import record_wake_route_turn

                bound_wake = record_wake_route_turn(
                    wake_id, session_id, turn_id, client_message_id=client_message_id,
                )
                if not bound_wake:
                    _stop_wait_wake(sink, wake_id, "the submitted wake no longer owns this turn")
                    return 0
        # A direct selection or wake cannot proceed until its audit row is committed.
        wake_stage = "opening the routing audit"
        store = store or (AuditStore(timeout=12.0) if explicit_intent else AuditStore())
        wake_stage = "verifying saved history"
        checkpoint_path = (
            payload.get("agent_transcript_path") or payload.get("transcript_path")
            if route_scope == "subagent"
            else payload.get("transcript_path")
        )
        if not checkpoint_path:
            # Some native auxiliary sessions have no durable transcript. Leave
            # their native settings untouched; never guess history or route them.
            if wake_id:
                _stop_wait_wake(sink, wake_id, "no transcript is available", payload=payload)
                return 0
            if explicit_intent and config.enabled:
                message = "Explicit route cannot be verified without a conversation transcript."
                json.dump(
                    {"continue": False, "stopReason": message, "systemMessage": message}, sink
                )
                return 0
            _abstain(sink, prompt, config, "no conversation transcript is available")
            return 0
        checkpoint = latest_checkpoint(
            checkpoint_path,
            session_id,
        )
        if checkpoint and config.enabled:
            if wake_id:
                _stop_wait_wake(
                    sink, wake_id, "saved checkpoint needs verification", payload=payload
                )
                return 0
            if explicit_intent:
                message = "Explicit route cannot be verified with an opaque compaction checkpoint."
                json.dump(
                    {"continue": False, "stopReason": message, "systemMessage": message}, sink
                )
                return 0
            # The native runtime owns checkpoint validation. Abstain from every
            # route override, including explicit tags, rather than blocking valid
            # same-owner turns or inferring account ownership from audit records.
            # Never clear strip state or rewrite history to manufacture admission.
            _abstain(
                sink,
                prompt,
                config,
                "this conversation has an opaque or unverifiable compaction checkpoint",
            )
            return 0
        prompt = str(payload.get("prompt", ""))
        (
            tier_override,
            backend_override,
            reasoning_effort_override,
            requested_model,
            claude_profile,
            routed_prompt,
        ) = model_route_overrides(prompt, config.backends)
        # Only a provider the user typed counts as a deliberate choice for delegation.
        typed_backend = backend_override or ("claude" if claude_profile else None)
        explicit_route = bool(
            backend_override or claude_profile or (tier_override and tier_override != "auto")
            or requested_model or reasoning_effort_override
        )
        explicit_intent = explicit_intent or explicit_route
        # Retain a routing prompt without the account selector, as before.
        prompt_without_profile = prompt
        if claude_profile is not None:
            prompt_without_profile = re.sub(
                r"@claude:[a-z][a-z0-9-]{0,31}(?=\s|$)",
                "@claude",
                prompt,
                count=1,
                flags=re.I,
            )
        wake_stage = "reading the prior route"
        previous_route = store.latest_route(session_id, route_scope, agent_id)
        if wake_id:
            if previous_route is None:
                _stop_wait_wake(sink, wake_id, "no prior route is recorded", payload=payload)
                return 0
            if previous_route["capacity_blocked"]:
                _stop_wait_wake(sink, wake_id, "the prior route is blocked", payload=payload)
                return 0
        current_tier, current_tier_source = _effective_current_tier(
            config, current_model, str(payload.get("model_provider", "openai")), previous_route
        )
        previous_tier = store.previous_tier(session_id, route_scope, agent_id)
        previous_yolo_opt_in = previous_yolo_effort = previous_yolo_backend = None
        if previous_tier is Tier.YOLO and previous_route is not None:
            # Only a route that recorded an explicit opt-in can be continued as YOLO.
            try:
                previous_yolo = json.loads(previous_route["selection_receipt"] or "{}").get(
                    "yolo"
                )
            except (ValueError, AttributeError):
                previous_yolo = None
            if isinstance(previous_yolo, dict):
                previous_yolo_opt_in = previous_yolo.get("opt_in_source")
                previous_yolo_effort = previous_yolo.get("explicit_reasoning_effort")
                previous_yolo_backend = previous_yolo.get("backend")
        previous_reasoning_effort = store.previous_reasoning_effort(
            session_id, route_scope, agent_id
        )
        if previous_tier is Tier.YOLO and previous_yolo_opt_in is None:
            # A blocked @yolo attempt (audited with capacity_status yolo_blocked and
            # no opt-in source) never ran. It must not leave the thread in YOLO, so
            # the next plain prompt is routed by ordinary classification.
            previous_tier = None
            previous_reasoning_effort = None
        inherited_yolo_model = False
        if (
            requested_model is None
            and tier_override is None
            and backend_override is None
            and previous_route is not None
            and not previous_route["capacity_blocked"]
            and continues_previous_task(routed_prompt)
        ):
            # A required switch can end before Stop runs. Only a matching native
            # refusal and a confirmed same-provider predecessor can restore it.
            if (
                route_scope == "root" and not (wake_id or payload.get("goal_id"))
                and previous_route["turn_outcome"] == "pending"
                and previous_route["route_application_state"] == "pending"
                and payload.get("turn_id") and previous_route["turn_id"] != payload["turn_id"]
                and previous_route["model_provider"] == payload.get("model_provider")
                and previous_route["model"] != current_model
                and previous_tier is not Tier.YOLO and previous_route["manual_override"]
            ):
                from .transcript import refused_model_switch

                if refused_model_switch(
                    checkpoint_path, session_id, previous_route["turn_id"],
                    previous_route["model_provider"], previous_route["model"],
                ):
                    prior = store.confirmed_predecessor(session_id, previous_route["id"])
                    if (
                        prior is not None and prior["actual_model"] == current_model
                        and prior["actual_model_provider"] == payload["model_provider"]
                        and prior["backend"] == previous_route["backend"]
                        and prior["selected_tier"] != "yolo"
                    ):
                        previous_route = prior
                        previous_tier = current_tier = Tier.parse(prior["selected_tier"])
                        current_tier_source = "matching_applied_route"
                        previous_reasoning_effort = prior["reasoning_effort"]
            previous_receipt = json.loads(previous_route["selection_receipt"] or "{}")
            explicit_model = previous_receipt.get("explicit_model") or {}
            if explicit_model.get("requested") and not explicit_model.get("rejection"):
                inherited_yolo_model = previous_tier is Tier.YOLO and bool(previous_yolo_opt_in)
                requested_model = str(previous_route["actual_model"] or previous_route["model"])
                backend_override = str(
                    previous_route["actual_backend"] or previous_route["backend"]
                )
                reasoning_effort_override = reasoning_effort_override or previous_reasoning_effort
                explicit_intent = True
        if wake_id and previous_route is not None:
            previous_receipt = json.loads(previous_route["selection_receipt"] or "{}")
            _, previous_profile = split_profile_model(
                previous_route["actual_model"] or previous_route["model"]
            )
            claude_profile = previous_receipt.get("claude_profile") or previous_profile
            if (
                previous_route["backend"] == "claude"
                and current_model == (previous_route["actual_model"] or previous_route["model"])
            ):
                claude_profile = claude_profile or current_claude_profile
        if claude_profile is not None:
            configured_profile = config.claude_subscriptions.profiles.get(claude_profile)
            claude_backend = config.backends.get("claude")
            error = None
            if configured_profile is None or not configured_profile.enabled:
                error = (
                    f"Claude profile {claude_profile!r} is unknown or disabled; "
                    "check `agentroute account list --provider claude`."
                )
            elif claude_backend is None or not claude_backend.enabled:
                error = "The Claude backend is not enabled in AgentRoute configuration."
            elif backend_override not in {None, "claude"} or tier_override == "auto":
                error = (
                    "A Claude profile selector cannot be combined with a different "
                    "backend or @auto."
                )
            if error:
                if wake_id:
                    _stop_wait_wake(sink, wake_id, error, payload=payload)
                    return 0
                json.dump(
                    {"continue": False, "stopReason": error, "systemMessage": error},
                    sink,
                    separators=(",", ":"),
                )
                sink.write("\n")
                return 0
            backend_override = "claude"
        interrupted_route = (
            previous_route
            if previous_route is not None
            and (wake_id or previous_route["turn_outcome"] == "interrupted")
            and tier_override != "auto"
            else None
        )
        failed_backends = {} if wake_id else _failed_previous_backends(previous_route)
        if failed_backends:
            # The provider failed the user's last turn; do not pin the retry back to it.
            interrupted_route = None
        # Tier affinity may prefer a model, but only an explicit model, account or
        # backend selection forbids continuing on the thread's own settings.
        preference = (
            store.route_preference(session_id, route_scope, agent_id) if wake_id else None
        )
        # Codex refused the preferred Claude backend and left the thread elsewhere, so
        # holding the wake cannot honour the preference. Typed follow-ups run there too.
        refused_preference = bool(
            preference == "claude"
            and previous_route is not None
            and previous_route["backend"] == preference
            and previous_route["route_application_state"] == "rejected"
            and previous_route["actual_backend"] not in {None, preference}
        )
        unpinned_wake = bool(
            wake_id
            and previous_route is not None
            and claude_profile is None
            and not json.loads(previous_route["selection_receipt"] or "{}").get("explicit_model")
            and (preference is None or refused_preference)
        )
        interrupted_backend = None
        interrupted_model = None
        interrupted_model_provider = None
        if interrupted_route is not None:
            # A refused route leaves the thread's own settings in the actual_* columns.
            # They are not a selection, so an unpinned wake resumes the requested route.
            resume_requested = (
                unpinned_wake and interrupted_route["route_application_state"] == "rejected"
            )

            def interrupted_value(column: str) -> str:
                actual = None if resume_requested else interrupted_route[f"actual_{column}"]
                return str(actual or interrupted_route[column] or "")

            interrupted_backend = interrupted_value("backend")
            interrupted_model, _ = split_profile_model(interrupted_value("model"))
            interrupted_model_provider = interrupted_value("model_provider")
            previous_reasoning_effort = (
                interrupted_value("reasoning_effort") or None
            )
        goal_id = payload.get("goal_id")
        goal_id = goal_id if isinstance(goal_id, str) and goal_id else None
        goal_hash = (
            hashlib.sha256(prompt_without_profile.encode("utf-8")).hexdigest() if goal_id else None
        )
        goal_continuation = bool(
            goal_id
            and previous_route is not None
            and store.goal_route_is_current(session_id, route_scope, agent_id, goal_id, goal_hash)
        )
        if goal_continuation and claude_profile is None and requested_model is None:
            # Objective tags apply on activation; later explicit turns may change the route.
            tier_override = backend_override = reasoning_effort_override = None
        if wake_id and interrupted_route is not None:
            reasoning_effort_override = previous_reasoning_effort
        if goal_id and not goal_continuation and not wake_id:
            # A new or edited objective must not inherit a prior task's tier.
            interrupted_route = None
            previous_tier = None
            previous_reasoning_effort = None
        sticky_backend = store.route_preference(session_id, route_scope, agent_id)
        if (
            previous_route is not None
            and previous_route["capacity_blocked"]
            and previous_yolo_opt_in
            and previous_yolo_effort == "persistent"
            and tier_override is None
            and backend_override is None
            and continues_previous_task(routed_prompt)
        ):
            sticky_backend = previous_yolo_backend
        adaptive_provider = config.routing.provider_selection.mode == "adaptive"
        if goal_continuation and sticky_backend is None and not adaptive_provider:
            sticky_backend = store.previous_backend(session_id, route_scope, agent_id)
        requested_backend = (
            str(payload.get("requested_backend"))
            if route_scope == "subagent" and payload.get("requested_backend")
            else None
        )
        spawn_model_explicit = bool(
            route_scope == "subagent" and payload.get("spawn_model_explicit") is True
        )
        inherited_backend = None
        if route_scope == "subagent" and sticky_backend is None:
            inherited_backend = store.previous_backend(session_id, route_scope, agent_id)
            if inherited_backend is None and spawn_model_explicit:
                inherited_backend = _unique_backend_for_model(config, current_model)
            if inherited_backend is None:
                inherited_backend = _backend_for_model_provider(
                    config,
                    str(
                        payload.get("inherited_model_provider")
                        or payload.get("model_provider", "openai")
                    ),
                )
        previous_capacity_status, previous_capacity_backend = store.previous_capacity(
            session_id, route_scope, agent_id
        )
        opaque_subagent_followup = (
            route_scope == "subagent" and not routed_prompt.strip() and previous_tier is not None
        )
        if opaque_subagent_followup and sticky_backend is None and not adaptive_provider:
            sticky_backend = store.previous_backend(session_id, route_scope, agent_id)
        if tier_override == "auto":
            sticky_backend = None
            requested_backend = None
            inherited_backend = None
        elif backend_override:
            sticky_backend = backend_override
        # An unqualified child keeps the root's typed provider only when its sender is
        # on that provider, so nested or concurrent workers elsewhere are unaffected.
        parent_choice = None
        retain_worker = False
        if (
            config.enabled
            and config.routing.keep_explicit_provider
            and route_scope == "subagent"
            and not (tier_override == "auto" or backend_override or requested_backend)
            and not (spawn_model_explicit or requested_model or claude_profile)
            and sticky_backend is None
        ):
            root = store.latest_route(session_id)
            chosen = _explicit_provider(root)
            sender = str(
                payload.get("inherited_model_provider")
                or payload.get("model_provider", "openai")
            )
            # A child that already ran elsewhere without being bound made its own
            # choice, for example a qualified model at spawn. Leave it there.
            own_route = bool(
                previous_route is not None
                and previous_route["backend"] != chosen
                and "inherited_provider_choice" not in (previous_route["selection_receipt"] or "")
            )
            if chosen and _backend_for_model_provider(config, sender) == chosen:
                if (
                    config.routing.keep_worker_settings
                    and not (goal_id or wake_id or failed_backends or interrupted_route)
                    and not (tier_override or reasoning_effort_override or current_claude_profile)
                    and payload.get("model_provider") == sender
                    and root["turn_id"] and root["backend"] == chosen
                    and not root["capacity_blocked"]
                    and root["actual_backend"] in (None, chosen)
                    and root["route_application_state"] in ("pending", "applied")
                    and root["turn_outcome"] in ("completed", "pending")
                    and current_tier != Tier.YOLO
                    and (target := config.backends[chosen].tiers.get(str(current_tier)))
                    and target.model == current_model
                ):
                    if previous_route is None:
                        retain_worker = bool(payload.get("inherited_model_provider"))
                    else:
                        retain_worker = store.worker_binding_continues(
                            session_id, agent_id, chosen, current_model,
                            root["id"], previous_route["id"],
                        )
                if retain_worker or not own_route:
                    parent_choice = requested_backend = chosen
                    explicit_intent = explicit_intent or retain_worker
        if (
            requested_model is None
            and spawn_model_explicit
            and (requested_backend or inherited_backend) == "gpt"
        ):
            # Resolve profile-owned declarations before the router validates this child.
            requested_model = current_model
            explicit_intent = True
        routing_input = (
            "continue" if wake_id or opaque_subagent_followup or goal_continuation
            else prompt_without_profile
        )
        continuation = continues_previous_task(routing_input)
        classifier_needs_context = (
            config.routing.classifier.enabled
            and config.routing.classifier.include_previous_assistant
            and config.routing.mode in {"hybrid", "llm"}
        )
        task_definition = (
            previous_assistant_task(payload.get("transcript_path"))
            if not goal_id and (continuation or classifier_needs_context)
            else None
        )
        agent_request = (
            parse_agent_model_request(task_definition)
            if not wake_id and is_confirmation(routing_input)
            else None
        )
        agent_request_auto = False
        if agent_request is None and goal_continuation and not wake_id:
            agent_request = _auto_approved_request(
                config, store, session_id, payload.get("transcript_path")
            )
            agent_request_auto = agent_request is not None
        retain_tier = (
            config.enabled
            and config.routing.keep_explicit_tier
            and route_scope == "root"
            and not (tier_override or requested_model or claude_profile or agent_request)
            and not backend_override
            and not (goal_id or wake_id or interrupted_route or failed_backends)
            and _can_retain_tier(previous_route, sticky_backend, payload.get("turn_id"))
        )
        # Spend affects API budget routing only while capacity management is enabled.
        daily_spend, monthly_spend = {}, {}
        if config.capacity.enabled:
            now = datetime.now(timezone.utc)
            daily_spend, monthly_spend = backend_spend(store.spend_rows(now), config, now=now)
        rate_limits = (
            dict(payload.get("rate_limits"))
            if isinstance(payload.get("rate_limits"), dict)
            else dict(payload.get("rateLimits"))
            if isinstance(payload.get("rateLimits"), dict)
            else {}
        )
        # `false` is authoritative: never use truthiness here, and preserve the
        # app-server's account-validated signal alongside sparse rolling windows.
        if payload.get("ordinary_usage_allowed") is not None:
            rate_limits["ordinary_usage_allowed"] = payload["ordinary_usage_allowed"]
        elif payload.get("ordinaryUsageAllowed") is not None:
            rate_limits["ordinary_usage_allowed"] = payload["ordinaryUsageAllowed"]
        current_account_id = str(payload.get("account_id")) if payload.get("account_id") else None
        current_subscription = subscription_state(
            config,
            rate_limits,
            current_account_id,
        )
        sticky_profile = store.subscription_profile_affinity(session_id)
        from .supervisor_inbox import routing_context

        supervision = routing_context(session_id) if route_scope == "root" else None
        if supervision:
            task_definition = supervision["objective"] or task_definition
        context = RouteContext(
            learned_task_floors=_learned_task_floors(config, store),
            failed_backends=failed_backends,
            session_id=session_id,
            turn_id=str(payload["turn_id"]) if payload.get("turn_id") else None,
            provider="codex",
            current_model_provider=str(payload.get("model_provider", "openai")),
            route_scope=route_scope,
            agent_id=agent_id,
            latest_prompt=routing_input,
            retained_tier=Tier.parse(previous_route["selected_tier"]) if retain_tier else None,
            retained_effort=(
                previous_route["reasoning_effort"]
                if retain_tier and previous_route["reasoning_effort_source"] in {
                    "manual", "tier_affinity",
                }
                else None
            ),
            sticky_backend=sticky_backend,
            explicit_backend=backend_override,
            requested_backend=requested_backend,
            requested_backend_inherited=parent_choice is not None,
            retain_worker_settings=retain_worker and not agent_request,
            requested_reasoning_effort=reasoning_effort_override,
            requested_model=requested_model,
            inherited_yolo_model=inherited_yolo_model,
            spawn_model_explicit=spawn_model_explicit,
            inherited_backend=inherited_backend,
            current_model=current_model,
            previous_response_usage=_previous_response_usage(
                previous_route, current_model, str(payload.get("model_provider", "openai"))
            ),
            current_tier=current_tier,
            downgrade_streak=store.downgrade_streak(session_id, route_scope, agent_id),
            previous_task_tier=previous_tier,
            previous_yolo_opt_in=previous_yolo_opt_in if previous_tier is Tier.YOLO else None,
            previous_yolo_effort=previous_yolo_effort if previous_tier is Tier.YOLO else None,
            previous_yolo_backend=previous_yolo_backend if previous_tier is Tier.YOLO else None,
            previous_reasoning_effort=previous_reasoning_effort,
            interrupted_turn_affinity=interrupted_route is not None,
            interrupted_backend=interrupted_backend,
            interrupted_model=interrupted_model,
            interrupted_model_provider=interrupted_model_provider,
            task_definition=task_definition,
            coordination_role="supervisor" if supervision else None,
            ongoing_objective=supervision["objective"] if supervision else None,
            agent_requested_tier=(Tier.parse(agent_request.tier) if agent_request else None),
            agent_request_auto=agent_request_auto,
            agent_request_reason_hash=(
                hashlib.sha256(agent_request.reason.encode("utf-8")).hexdigest()
                if agent_request
                else None
            ),
            account_id=current_account_id,
            rate_limits=rate_limits,
            backend_daily_spend=daily_spend,
            backend_monthly_spend=monthly_spend,
            previous_capacity_status=previous_capacity_status,
            previous_capacity_backend=previous_capacity_backend,
        )
        route_config = config
        explicit_profile_selection = None
        direct_backend = (
            backend_override
            or requested_backend
            or sticky_backend
            or inherited_backend
            or (interrupted_backend if interrupted_route is not None else None)
            or ("claude" if requested_model in {"haiku", "sonnet", "opus"} else None)
            or config.routing.backend_by_tier.get("normal", "gpt")
        )
        if requested_model and direct_backend == "gpt":
            explicit_profile_selection = select_turn_profile(
                config,
                current_subscription,
                current_account_id=current_account_id,
                sticky_profile=sticky_profile,
                requested_model=requested_model,
            )
            if (
                explicit_profile_selection is not None
                and explicit_profile_selection.selected is not None
            ):
                route_config = config.model_copy(deep=True)
                route_config.capacity.active_profile = explicit_profile_selection.selected.name
        adaptive_profiles = {}

        def adaptive_gpt_profile(tier):
            if explicit_profile_selection is not None:
                return explicit_profile_selection
            if tier not in adaptive_profiles:
                adaptive_profiles[tier] = select_turn_profile(
                    config, current_subscription, current_account_id=current_account_id,
                    sticky_profile=sticky_profile, tier=tier, requested_model=requested_model,
                )
            return adaptive_profiles[tier]

        wake_stage = "checking route policy and capacity"
        decision = Router(
            route_config, gpt_profile_selector=adaptive_gpt_profile,
        ).route(context)
        profile_selection = (
            explicit_profile_selection
            or adaptive_profiles.get(decision.tier)
            or select_turn_profile(
                config,
                current_subscription,
                current_account_id=current_account_id,
                sticky_profile=sticky_profile,
                tier=decision.tier,
                requested_model=requested_model,
            )
            if decision.capacity_requested_backend == "gpt"
            and decision.capacity_trigger != "provider_selection"
            and (not adaptive_provider or decision.backend == "gpt")
            and backend_override in {None, "gpt"}
            and sticky_backend in {None, "gpt"}
            else None
        )
        if (
            profile_selection is not None
            and profile_selection.selected is not None
            and (decision.capacity_requested_backend == "gpt" or decision.backend == "gpt")
        ):
            _apply_profile_selection(decision, profile_selection, config)
        if (
            profile_selection is not None
            and profile_selection.selected is None
            and decision.backend == "gpt"
        ):
            decision.capacity_blocked = True
            decision.capacity_detail = (
                "No ChatGPT account has verified model support and available capacity. "
                "Refresh account model catalogs or configure an account tier override."
            )
        if (
            config.routing.security_daybreak_enabled
            and decision.backend == "gpt"
            and not decision.manual_override
            and ReasonCode.SECURITY in decision.reason_codes
            and ReasonCode.CREDENTIAL_EXPOSURE not in decision.reason_codes
            and decision.model in {"gpt-6-sol", "gpt-6.1-sol", "gpt-6.2-sol", "gpt-6-luna"}
        ):
            selected_name = (
                profile_selection.selected.name
                if profile_selection is not None and profile_selection.selected is not None
                else None
            )
            profile = config.capacity.profiles.get(selected_name or "")
            eligible = bool(
                selected_name and profile and profile_has_daybreak_blue(selected_name, profile)
            )
            if eligible:
                decision.model = "gpt-daybreak-blue-latest"
            decision.metadata["daybreak_selection"] = (
                "catalog_available" if eligible else "catalog_unavailable"
            )
            decision.contributions.append(
                ScoreContribution(
                    code=ReasonCode.DAYBREAK_BLUE if eligible else ReasonCode.DAYBREAK_FALLBACK,
                    weight=0,
                    detail=(
                        f"selected account {selected_name} lists Daybreak Blue access"
                        if eligible
                        else (
                            "Daybreak Blue unavailable for selected account "
                            f"{selected_name or 'unknown'}"
                        )
                    ),
                )
            )
            decision.reason_codes = [item.code for item in decision.contributions]
            decision.selection_receipt["daybreak"] = {
                "model": decision.model if eligible else None,
                "profile": selected_name,
                "catalog_hint": eligible,
            }
            decision.selection_receipt["selected"]["model"] = decision.model
            decision.selection_receipt["selected"]["reasoning_effort"] = decision.reasoning_effort
            decision.selection_receipt_hash = hashlib.sha256(
                json.dumps(
                    decision.selection_receipt, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            ).hexdigest()
        if interrupted_route is not None:
            preserve_interrupted_model = bool(
                interrupted_model
                and not decision.requested_model
                and tier_override is None
                and decision.tier == previous_tier
                and decision.backend == interrupted_backend
                and decision.model_provider == interrupted_model_provider
                and not decision.capacity_blocked
                and not (profile_selection is not None and profile_selection.switched)
                and ReasonCode.CAPACITY_FALLBACK not in decision.reason_codes
                and ReasonCode.BACKEND_FALLBACK not in decision.reason_codes
            )
            if preserve_interrupted_model and interrupted_model == "gpt-daybreak-blue-latest":
                selected_name = (
                    profile_selection.selected.name
                    if profile_selection is not None and profile_selection.selected is not None
                    else None
                )
                profile = config.capacity.profiles.get(selected_name or "")
                preserve_interrupted_model = bool(
                    selected_name and profile and profile_has_daybreak_blue(selected_name, profile)
                )
            if preserve_interrupted_model and decision.backend == "gpt" and profile_selection:
                selected = profile_selection.selected
                preserve_interrupted_model = bool(
                    selected
                    and profile_model_support(
                        config, selected.name, decision.tier, interrupted_model
                    )
                    is not False
                )
            if preserve_interrupted_model and wake_id and interrupted_model != decision.model:
                profile = profile_selection.selected if profile_selection else None
                # A stale audit mapping alone cannot admit a retired model.
                preserve_interrupted_model = (
                    interrupted_model in source_models(
                        config, decision.backend, profile.name if profile else None
                    )
                    or bool(
                        profile and profile_model_support(
                            config, profile.name, decision.tier, interrupted_model
                        ) is True
                    )
                )
            if preserve_interrupted_model:
                decision.model = interrupted_model
            selected = decision.selection_receipt.get("selected")
            if isinstance(selected, dict):
                selected["model"] = decision.model
                selected["backend"] = decision.backend
                selected["model_provider"] = decision.model_provider
                selected["reasoning_effort"] = decision.reasoning_effort
            decision.selection_receipt["interrupted_turn_affinity"] = {
                "previous_turn_id": interrupted_route["turn_id"],
                "previous_outcome": "interrupted",
                "model_preserved": preserve_interrupted_model,
                "reasoning_effort_inherited": reasoning_effort_override is None,
            }
            decision.selection_receipt_hash = hashlib.sha256(
                json.dumps(
                    decision.selection_receipt, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            ).hexdigest()
        if wake_id:
            wake_stage = "verifying the replacement route"
            routed_model = (
                model_for_profile(decision.model, claude_profile)
                if claude_profile is not None and decision.backend == "claude"
                else decision.model
            )
            previous_model = (
                previous_route["model"]
                if unpinned_wake and previous_route["route_application_state"] == "rejected"
                else previous_route["actual_model"] or previous_route["model"]
            )
            if claude_profile and previous_model == decision.model:
                previous_model = model_for_profile(previous_model, claude_profile)
            prior_receipt = json.loads(previous_route["selection_receipt"] or "{}")
            exact = (
                not decision.capacity_blocked
                and decision.tier == previous_tier
                and decision.backend == interrupted_backend
                and (sticky_backend is None or decision.backend == sticky_backend)
                and decision.model_provider == interrupted_model_provider
                and routed_model == previous_model
                and decision.reasoning_effort == previous_reasoning_effort
            )
            resume = {"wait_id": wake_id, "previous_route_id": previous_route["id"]}
            if not exact:
                reason = _wait_fallback_block(
                    config, previous_route, prior_receipt, decision, previous_tier,
                    sticky_backend, claude_profile, previous_reasoning_effort,
                )
                if reason is None and not bound_wake:
                    reason = "the queued wake could not be bound to this turn"
                if reason:
                    _stop_wait_wake(
                        sink, wake_id, f"the previous route is unavailable; {reason}",
                        payload=payload,
                    )
                    return 0
                resume["fallback"] = "policy_selected"
            decision.selection_receipt["wait_resume"] = resume
            prior_model_choice = prior_receipt.get("explicit_model")
            if prior_model_choice and not prior_model_choice.get("rejection"):
                decision.selection_receipt["explicit_model"] = prior_model_choice
        decision.strip_provider_state = (
            store.provider_state_is_mixed(session_id, route_scope, agent_id)
            or decision.model_provider != context.current_model_provider
            or (profile_selection.use_profile_home if profile_selection is not None else False)
            # Account changes must use the routed account for pre-turn compaction,
            # even when both accounts share the Claude provider identifier.
            or (
                decision.backend == "claude"
                and claude_profile is not None
                and claude_profile != current_claude_profile
            )
        )
        if parent_choice:
            # Re-read the root's choice on every child turn, so @auto there releases it.
            decision.sticky_backend = None
            decision.selection_receipt["inherited_provider_choice"] = parent_choice
            if (
                decision.classification_source == "worker_settings"
                and not decision.capacity_blocked and decision.backend == parent_choice
                and decision.model == current_model and decision.tier == current_tier
                and decision.model_provider == context.current_model_provider
                and not decision.selection_receipt["policy"]["minimum_model_reasoning_effort"]
            ):
                # The input has no native effort field. Omitting the output override
                # preserves the worker's actual setting instead of guessing a preset.
                decision.reasoning_effort = None
                decision.reasoning_effort_source = "native_worker"
                decision.selection_receipt["selected"]["reasoning_effort"] = None
                decision.selection_receipt["policy"]["reasoning_effort_source"] = "native_worker"
        elif config.routing.keep_explicit_provider and route_scope == "root":
            chosen = typed_backend or _explicit_provider(previous_route)
            if chosen and tier_override != "auto" and decision.sticky_backend == chosen:
                decision.selection_receipt["explicit_provider"] = chosen
        # @auto clears affinity even though the router's ordinary backend choice may be GPT.
        if tier_override == "auto":
            decision.sticky_backend = None
            if route_scope == "subagent" and config.routing.keep_worker_settings:
                decision.selection_receipt["provider_reset"] = True
        related_context = ""
        if config.enabled and config.context.mode != "off" and not decision.capacity_blocked:
            try:
                references = related_memories(
                    codex_home() / "memories",
                    routed_prompt,
                    str(payload.get("cwd") or ""),
                    session_id,
                    config.context,
                )
                if config.context.mode == "references":
                    related_context = reference_context(references, config.context.max_chars)
                decision.selection_receipt["related_context"] = context_receipt(
                    references,
                    config.context.mode,
                    len(related_context),
                )
            except Exception:
                decision.selection_receipt["related_context"] = {"status": "unavailable"}
            decision.selection_receipt_hash = hashlib.sha256(
                json.dumps(
                    decision.selection_receipt, sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest()
        if goal_id:
            decision.selection_receipt["goal_routing"] = {
                "goal_id": goal_id,
                "objective_hash": goal_hash,
                "mode": "continuation" if goal_continuation else "classify_objective",
            }
            decision.selection_receipt_hash = hashlib.sha256(
                json.dumps(
                    decision.selection_receipt, sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest()
        decision.selection_receipt["current_tier_attribution"] = {
            "tier": str(current_tier), "source": current_tier_source,
            "previous_response_usage_observed": bool(context.previous_response_usage),
        }
        if claude_profile is not None and decision.backend == "claude":
            decision.selection_receipt["claude_profile"] = claude_profile
        _record_jev_shadow(decision, context, config)
        decision.selection_receipt_hash = hashlib.sha256(
            json.dumps(decision.selection_receipt, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        wake_stage = "recording the route in the audit"
        decision_id = store.record(
            decision,
            current_tier,
            context.latest_prompt if config.audit.store_prompts else None,
            application_state=(
                "pending" if config.enabled and not decision.capacity_blocked else "not_requested"
            ),
            task_summary=prompt_without_profile if config.audit.store_task_summary else None,
            goal_route=(
                (goal_id, goal_hash)
                if goal_id and not wake_id and config.enabled and not decision.capacity_blocked
                else None
            ),
        )
        action = "Selected" if config.enabled else "Would select"
        reasons = ", ".join(code.value for code in decision.reason_codes) or "DEFAULT"
        confidence_kind = (
            "classifier confidence"
            if decision.classifier_confidence is not None
            and decision.classification_source != "heuristic_jev_low_confidence"
            else "rule confidence"
        )
        route_source = (
            f"LLM/{decision.classification_source.removesuffix('_llm')}"
            if decision.classification_source in {"local_llm", "private_llm", "cloud_llm"}
            else "DETERMINISTIC/FALLBACK"
            if decision.classification_source == "heuristic_fallback"
            else f"{decision.classification_source.upper()}"
        )
        jev_first_pass = decision.selection_receipt.get("jev_first_pass", {})
        jev_confidence = (
            float(jev_first_pass.get("confidence", 0)) if isinstance(jev_first_pass, dict) else 0.0
        )
        output: dict[str, Any] = {
            "continue": not decision.capacity_blocked,
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": (
                    "[AgentRoute routing metadata — not a user task]\n"
                    f"{action} {decision.tier.name} → {decision.model} "
                    f"({decision.confidence:.0%} {confidence_kind}); reasons: {reasons}.\n"
                    "If this tier is materially insufficient, end your final response with "
                    "two plain lines: MODEL_REQUEST: "
                    + (
                        "<FAST|NORMAL|SMART|MAX|YOLO>"
                        if yolo_admitted(config)
                        else "<FAST|NORMAL|SMART|MAX>"
                    )
                    + " and "
                    "MODEL_REQUEST_REASON: <one-line reason>. Request only when needed; "
                    + (
                        "it applies automatically on an unattended goal continuation within "
                        f"{config.routing.agent_requests.max_tier.upper()}, otherwise after "
                        "explicit user confirmation."
                        if config.routing.agent_requests.auto_approve
                        else "it is applied only after explicit user confirmation."
                    )
                    + " Before the two lines, tell the user they can reply 'approve model upgrade' "
                    "to accept the requested tier, or start their next instruction with the "
                    "matching tier tag, for example '@smart'."
                    + related_context
                    + (
                        wait_hook_context(session_id, goal_continuation)
                        if route_scope == "root"
                        else ""
                    )
                ),
            },
        }
        if routed_prompt != prompt:
            output["hookSpecificOutput"]["stripPromptPrefixBytes"] = len(
                prompt.encode("utf-8")
            ) - len(routed_prompt.encode("utf-8"))
        if config.enabled:
            specific = output["hookSpecificOutput"]
            if decision.backend == "gpt" and os.environ.get("AGENTROUTE_FLEET_ACCESS_ONLY") == "1":
                name = config.capacity.active_profile or "default"
                profile = config.capacity.profiles.get(name)
                if profile is not None:
                    specific["chatgptProfileHome"] = str(account_credential_home(name, profile))
            specific["model"] = (
                model_for_profile(decision.model, claude_profile)
                if claude_profile is not None and decision.backend == "claude"
                else decision.model
            )
            specific["modelProvider"] = decision.model_provider
            # Codex drops the input when a required route is refused. An unpinned wake
            # continues on the thread's settings instead, with a visible route notice.
            if (
                decision.requested_model or explicit_route or retain_tier or parent_choice
                or (wake_id and not unpinned_wake)
            ):
                specific["requireAppliedRoute"] = True
            if wake_id and not bound_wake and payload.get("turn_id"):
                from .waits import WaitError, record_wake_route_turn

                try:
                    record_wake_route_turn(wake_id, session_id, payload["turn_id"])
                except (OSError, ValueError, WaitError):
                    pass  # History still reconciles an accepted user message by its client ID.
            if (
                profile_selection is not None
                and profile_selection.selected is not None
                and profile_selection.use_profile_home
            ):
                profile = config.capacity.profiles[profile_selection.selected.name]
                specific["chatgptProfileHome"] = str(
                    account_credential_home(profile_selection.selected.name, profile)
                )
            if (
                profile_selection is not None
                and profile_selection.selected is not None
                and decision.backend == "gpt"
                and decision.model_provider == "openai"
            ):
                reviewer_fallbacks = reviewer_fallback_profiles(config, profile_selection.selected)
                specific["reviewerProfileName"] = profile_selection.selected.name
                if reviewer_fallbacks:
                    specific["reviewerFallbackProfiles"] = [
                        {
                            "name": candidate.name,
                            "codexHome": str(
                                account_credential_home(
                                    candidate.name,
                                    config.capacity.profiles[candidate.name],
                                )
                            ),
                        }
                        for candidate in reviewer_fallbacks
                    ]
            if decision.strip_provider_state:
                specific["stripProviderState"] = True
            if decision.reasoning_effort:
                specific["reasoningEffort"] = decision.reasoning_effort
            effort = (
                f" · {decision.reasoning_effort} reasoning" if decision.reasoning_effort else ""
            )
            model_route_message = (
                f"◆ MODEL ROUTE · {decision.tier.name} → {decision.model}{effort}"
                f" · backend {decision.backend}/{decision.model_provider}"
                f" · scope {decision.route_scope}"
                f" · source {route_source}"
                f" · {confidence_kind} {decision.confidence:.0%}"
                f" · rule score {decision.raw_score:g}"
                + (f" · {decision.classifier_task_type}" if decision.classifier_task_type else "")
                + (
                    " · INTERRUPTED TURN AFFINITY"
                    if ReasonCode.INTERRUPTED_TURN_AFFINITY in decision.reason_codes
                    else ""
                )
                + (
                    " · CREDENTIAL RISK"
                    if ReasonCode.CREDENTIAL_EXPOSURE in decision.reason_codes
                    else ""
                )
                + (
                    " · DAYBREAK BLUE MODEL (ACCOUNT CATALOG)"
                    if ReasonCode.DAYBREAK_BLUE in decision.reason_codes
                    else " · DAYBREAK UNAVAILABLE ON THIS ACCOUNT; STANDARD MODEL"
                    if ReasonCode.DAYBREAK_FALLBACK in decision.reason_codes
                    else ""
                )
                + (
                    " · MAX→SMART SAFETY FALLBACK"
                    if ReasonCode.MODEL_COMPATIBILITY_FALLBACK in decision.reason_codes
                    else ""
                )
                + (
                    f" · YOLO OPT-IN ({decision.selection_receipt['yolo']['opt_in_source']})"
                    if decision.tier is Tier.YOLO
                    and not decision.capacity_blocked
                    and isinstance(decision.selection_receipt.get("yolo"), dict)
                    else " · YOLO NOT RUN"
                    if decision.tier is Tier.YOLO
                    else " · YOLO CLAMPED TO MAX"
                    if ReasonCode.YOLO_CLAMPED in decision.reason_codes
                    else ""
                )
                + (
                    " · AGENT REQUEST APPROVED"
                    if ReasonCode.AGENT_ESCALATION in decision.reason_codes
                    else ""
                )
                + (
                    " · CLASSIFIER FALLBACK"
                    if ReasonCode.CLASSIFIER_FALLBACK in decision.reason_codes
                    else ""
                )
                + (
                    " · JEV "
                    f"{jev_confidence:.0%} "
                    "below acceptance threshold; used local LLM fallback"
                    if ReasonCode.JEV_LOW_CONFIDENCE in decision.reason_codes
                    else ""
                )
                + _capacity_route_detail(decision, claude_profile)
                + (
                    f" · AgentRoute v{__version__} · runtime {runtime_label}"
                    if (runtime_label := _runtime_label())
                    else f" · AgentRoute v{__version__}"
                )
            )
            if wake_id and decision.selection_receipt["wait_resume"].get("fallback"):
                model_route_message += f" · WAIT {wake_id} POLICY FALLBACK"
            if claude_profile is not None:
                model_route_message += f" · Claude profile {claude_profile}"
            if (
                decision.manual_override
                and previous_route is not None
                and not bool(previous_route["manual_override"])
            ):
                model_route_message += (
                    f"\n◆ ROUTE FEEDBACK · previous #{previous_route['id']}: "
                    f"agentroute label {previous_route['id']} "
                    "too-low|too-high|changed-task|correct"
                )
            if profile_selection is not None and profile_selection.selected is not None:
                support = profile_model_support(
                    config, profile_selection.selected.name, decision.tier, decision.model
                )
                access = "model listed" if support is True else "model access unverified"
                label = "ACCOUNT FAILOVER" if profile_selection.switched else "ACCOUNT ROUTE"
                accounts = (
                    f"{profile_selection.current_name or 'current'} → "
                    if profile_selection.switched
                    else ""
                ) + profile_selection.selected.name
                profile_message = (
                    f"◆ {label} · {accounts} · "
                    f"{profile_selection.source.replace('_', ' ')} · {access}"
                )
                specific["routeMessage"] = f"{profile_message}\n{model_route_message}"
            else:
                specific["routeMessage"] = model_route_message
            if decision.capacity_blocked:
                output["stopReason"] = decision.capacity_detail
                output["systemMessage"] = (
                    "AgentRoute did not run this @yolo turn. "
                    if str(decision.capacity_trigger).startswith("yolo_")
                    else "AgentRoute blocked this turn to avoid an unsafe or over-budget route. "
                ) + (decision.capacity_detail or "No backend has available capacity.")
        json.dump(output, sink, separators=(",", ":"))
        sink.write("\n")
        return 0
    except DirectModelError as error:
        if wake_id:
            _stop_wait_wake(sink, wake_id, str(error), payload=payload)
            return 0
        try:
            requested = locals().get("requested_model")
            rejected = RouteDecision(
                tier=Tier.NORMAL,
                model=requested or str(payload.get("model", "")),
                requested_model=requested,
                confidence=1,
                raw_score=0,
                reason_codes=[ReasonCode.MODEL_OVERRIDE],
                contributions=[
                    ScoreContribution(code=ReasonCode.MODEL_OVERRIDE, weight=0, detail=str(error))
                ],
                provider="codex",
                session_id=str(payload["session_id"]),
                backend=locals().get("backend_override") or "gpt",
                route_scope=locals().get("route_scope") or "root",
                agent_id=locals().get("agent_id"),
                turn_id=str(payload.get("turn_id") or ""),
                prompt_hash=hashlib.sha256(str(payload.get("prompt", "")).encode()).hexdigest(),
                manual_override=True,
                capacity_blocked=True,
                capacity_detail=str(error),
                selection_receipt={
                    "explicit_model": {"requested": requested, "rejection": str(error)}
                },
            )
            (store or AuditStore()).record(rejected, Tier.NORMAL, application_state="not_requested")
        except Exception:
            pass  # Explicit rejection stays fail-closed even if audit is unavailable.
        json.dump({"continue": False, "stopReason": str(error), "systemMessage": str(error)}, sink)
        sink.write("\n")
        return 0
    except Exception as error:  # Hooks must not make Codex unusable.
        if wake_id:
            detail = (
                "routing audit is busy" if isinstance(error, AuditDatabaseBusy)
                else type(error).__name__
            )
            _stop_wait_wake(
                sink, wake_id, f"the route could not be verified while {wake_stage} ({detail})",
                payload=payload,
            )
            return 0
        json.dump(
            {
                "continue": not explicit_intent,
                "systemMessage": (
                    f"Direct model selection failed: {type(error).__name__}: {error}. "
                    "No substitute model was run."
                    if explicit_intent
                    else f"AgentRoute failed open: {type(error).__name__}: {error}"
                ),
                **(
                    {
                        "stopReason": (
                            "AgentRoute audit database is busy. Retry the same selection shortly."
                            if isinstance(error, AuditDatabaseBusy)
                            else "Direct model selection could not be verified."
                        ),
                    }
                    if explicit_intent
                    else {}
                ),
            },
            sink,
            separators=(",", ":"),
        )
        sink.write("\n")
        return 0


def codex_stop(
    source: TextIO = sys.stdin,
    sink: TextIO = sys.stdout,
    *,
    store: AuditStore | None = None,
) -> int:
    """Attach Codex's final per-turn token counters to the matching route decision."""
    try:
        payload: dict[str, Any] = json.load(source)
        route_scope, agent_id = _subagent_identity(payload)
        transcript_path = (
            payload.get("agent_transcript_path")
            if route_scope == "subagent"
            else payload.get("transcript_path")
        )
        usage = turn_token_usage(transcript_path, payload.get("turn_id"))
        application_receipt = payload.get("agentroute_application")
        if not isinstance(application_receipt, dict):
            application_receipt = None
        if application_receipt is not None:
            receipt_profiles: dict[str, str | None] = {}
            for endpoint_name in ("requested", "actual"):
                endpoint = application_receipt.get(endpoint_name)
                if isinstance(endpoint, dict) and isinstance(endpoint.get("model"), str):
                    endpoint_model, selected_profile = split_profile_model(endpoint["model"])
                    receipt_profiles[endpoint_name] = selected_profile
                    if selected_profile is None:
                        continue
                    application_receipt = {
                        **application_receipt,
                        endpoint_name: {**endpoint, "model": endpoint_model},
                    }
            if (
                set(receipt_profiles) == {"requested", "actual"}
                and receipt_profiles["requested"] != receipt_profiles["actual"]
                and any(receipt_profiles.values())
                and application_receipt.get("status") == "applied"
            ):
                application_receipt = {
                    **application_receipt,
                    "status": "mismatch",
                    "reason": "Codex applied a different Claude subscription profile",
                }
        reported_model, _ = split_profile_model(str(payload.get("model", "")))
        actual = application_receipt.get("actual") if application_receipt else None
        actual_provider = (
            str(actual.get("provider"))
            if isinstance(actual, dict) and actual.get("provider")
            else None
        )
        actual_backend = None
        if actual_provider == "openai":
            actual_backend = "gpt"
        elif actual_provider:
            try:
                actual_backend = _backend_for_model_provider(load_config(), actual_provider)
            except Exception:
                # Completion accounting must still work if local config is temporarily invalid.
                actual_backend = None
        reported_outcome = str(payload.get("turn_outcome") or payload.get("status") or "completed")
        outcome = (
            reported_outcome
            if reported_outcome in {"completed", "failed", "interrupted"}
            else "completed"
        )
        store = store or AuditStore()
        store.record_completion(
            str(payload["session_id"]),
            str(payload["turn_id"]),
            reported_model,
            usage,
            outcome=outcome,
            completion_source="stop_hook",
            route_scope=route_scope,
            agent_id=agent_id,
            application_receipt=application_receipt,
            actual_backend=actual_backend,
        )
        store.record_execution(
            str(payload["session_id"]),
            str(payload["turn_id"]),
            execution_receipt(transcript_path, payload.get("turn_id")),
            route_scope,
            agent_id,
        )
        json.dump({"continue": True, "suppressOutput": True}, sink, separators=(",", ":"))
        sink.write("\n")
        return 0
    except Exception:  # Usage accounting must never prevent a turn from stopping.
        json.dump({"continue": True, "suppressOutput": True}, sink, separators=(",", ":"))
        sink.write("\n")
        return 0


def codex_interrupt(
    source: TextIO = sys.stdin,
    sink: TextIO = sys.stdout,
    *,
    store: AuditStore | None = None,
) -> int:
    """Record an explicit Codex main-thread interruption for next-turn affinity."""
    try:
        payload: dict[str, Any] = json.load(source)
        route_scope, agent_id = _subagent_identity(payload)
        (store or AuditStore(timeout=2.0)).record_interruption(
            str(payload["session_id"]),
            str(payload["turn_id"]),
            route_scope=route_scope,
            agent_id=agent_id,
        )
    except Exception:
        # Interrupt hooks must be fast and must never interfere with stopping the turn.
        pass
    return 0
