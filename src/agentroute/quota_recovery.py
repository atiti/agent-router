"""Prepare a bounded retry from a native, confirmed quota error.

No prompts or tool operations are replayed here. Native Codex owns cancellation,
checkpoint admission and the retry; this module only narrows routing candidates.
"""
from __future__ import annotations

import json
import uuid

from .capacity import backend_spend
from .claude_profiles import split_profile_model
from .config import model_capabilities
from .models import RouteContext, Tier
from .profiles import account_hash
from .provider_selection import candidate_capacity


def routing_invocation_id(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None
    return value if parsed.version == 4 and str(parsed) == value else None


def _deployment_target(config, name, tier, failed_models, policy):
    backend = config.backends[name]
    original = backend.tiers.get(str(tier))
    if original is None:
        return None
    if original.model not in failed_models:
        return original
    # The operator orders alternatives of comparable capability. Neither model
    # names nor billing aliases establish that two deployments are interchangeable.
    models = {target.model: target for target in backend.tiers.values()} | backend.models
    source = model_capabilities(config, name, original.model)
    required_input = policy.get("previous_response_usage", {}).get("input_tokens", 0)
    for model in backend.rate_limit_fallbacks.get(original.model, []):
        target = models.get(model)
        if target is None or model != target.model or model in failed_models:
            continue
        caps = model_capabilities(config, name, model)
        window = target.context_window or caps.context_window
        if not window or required_input >= window:
            continue
        if (caps.tool_calling not in {"full", source.tool_calling}
                or caps.tool_calling in {"unknown", "none"}):
            continue
        if source.vision and caps.vision is not True:
            continue
        if policy.get("effort") and caps.reasoning is not True:
            continue
        return target
    return None


def prepare_recovery(payload, config, store, scope, agent_id):
    failed = payload.get("quota_recovery")
    if not isinstance(failed, list) or not 1 <= len(failed) <= 8:
        raise ValueError("Invalid quota recovery attempt list")
    policy_id = routing_invocation_id(payload.get("quota_recovery_policy_id"))
    invocation_id = routing_invocation_id(payload.get("routing_invocation_id"))
    turn_id = payload.get("turn_id")
    if (payload.get("quota_recovery_supported") is not True or not policy_id
            or not invocation_id or invocation_id == policy_id
            or not isinstance(turn_id, str) or not turn_id):
        raise ValueError("Accepted routing invocation is unavailable; submit a new turn")
    previous = store.route_for_invocation(
        str(payload["session_id"]), turn_id, scope, agent_id, policy_id,
    )
    if previous is None or previous["capacity_blocked"]:
        raise ValueError("Accepted routing decision is unavailable for this active turn")
    receipt = json.loads(previous["selection_receipt"] or "{}")
    policy = receipt.get("quota_recovery_policy")
    if not isinstance(policy, dict):
        raise ValueError("Original routing constraints are unavailable; submit a new turn")
    active_model = payload.get("quota_recovery_active_model", payload.get("model", ""))
    if not isinstance(active_model, str) or not active_model:
        raise ValueError("Active recovery model identity is unavailable")
    active_base_model, active_claude_profile = split_profile_model(active_model)
    if (previous["model_provider"] != payload.get("model_provider")
            or previous["model"] != active_base_model
            or (previous["backend"] == "claude"
                and policy.get("claude_profile") != active_claude_profile)
            or (previous["reasoning_effort"] and previous["reasoning_effort"]
                != payload.get("quota_recovery_active_reasoning_effort"))):
        raise ValueError("Active route does not match the accepted routing decision")
    selected_account = receipt.get("chatgpt_account") or receipt.get("subscription_profile") or {}
    accepted_account_hash = selected_account.get("account_hash")
    if (previous["backend"] == "gpt" and accepted_account_hash
            and account_hash(payload.get("account_id")) != accepted_account_hash):
        raise ValueError("Active ChatGPT account does not match the accepted routing decision")
    if not config.enabled or not config.capacity.enabled:
        raise ValueError("Automatic capacity routing is disabled")
    last = failed[-1]
    if not isinstance(last, dict) or any(
        last.get(key) != payload.get(key) for key in ("model_provider", "model", "account_id")
    ):
        raise ValueError("Quota failure does not identify the active route")
    adjusted = config.model_copy(deep=True)
    tier = Tier.parse(policy["tier"])
    excluded = set()
    throttled = {}
    for route in failed:
        if not isinstance(route, dict) or not route.get("model_provider"):
            raise ValueError("Quota failure has no provider identity")
        cause = route.get("cause", "quota")
        if cause not in ("quota", "rate_limit"):
            raise ValueError("Unrecognized recovery cause")
        if cause == "rate_limit":
            # The first throttled request can be a previous-model compactor.
            if "preferred_throttle_model" not in policy:
                policy["preferred_throttle_model"] = active_base_model
                accepted_backend = config.backends.get(previous["backend"])
                if accepted_backend is not None:
                    policy["preferred_throttle_fallbacks"] = (
                        accepted_backend.rate_limit_fallbacks.get(active_base_model, [])
                    )
        for name, backend in adjusted.backends.items():
            if backend.codex_provider != route["model_provider"]:
                continue
            if cause == "rate_limit" and name == "azure":
                if not isinstance(route.get("model"), str) or not route["model"]:
                    raise ValueError("Rate-limited deployment has no model identity")
                throttled.setdefault(name, set()).add(route["model"])
            elif name == "gpt" and route.get("account_id"):
                excluded.add(str(route["account_id"]))
            else:
                # Bridges own their internal account failover. A terminal quota failure
                # exhausts that bridge route; native code never guesses its account owner.
                backend.enabled = False
    for name, failed_models in throttled.items():
        backend = adjusted.backends[name]
        if pinned_model := policy.get("model"):
            # An exact selection can still run after a different compactor was throttled.
            if split_profile_model(pinned_model)[0] in failed_models:
                backend.enabled = False
            continue
        if tier is Tier.YOLO:
            # YOLO retains its reserved deployment and never uses an ordinary tier here.
            backend.enabled = False
            continue
        target = _deployment_target(adjusted, name, tier, failed_models, policy)
        if target is None:
            backend.enabled = False
        else:
            backend.tiers[str(tier)] = target
    daily, monthly = backend_spend(store.rows_since(), adjusted)
    context = RouteContext(
        session_id=str(payload["session_id"]), latest_prompt="continue",
        backend_daily_spend=daily, backend_monthly_spend=monthly,
    )
    if adjusted.backends["gpt"].codex_provider != payload.get("model_provider"):
        # The latest native snapshot belongs to the failed provider; it cannot
        # establish the identity or remaining capacity of a different GPT account.
        if not adjusted.capacity.profiles:
            adjusted.backends["gpt"].enabled = False
    for name, backend in adjusted.backends.items():
        if name != "gpt" and candidate_capacity(adjusted, context, name).status not in {
            "healthy", "warning",
        }:
            backend.enabled = False
    tags = [f"@{tier}"]
    if policy.get("backend"):
        tags.append(f"@{policy['backend']}")
    if policy.get("model"):
        tags.append(f"@model:{policy['model']}")
    if policy.get("claude_profile"):
        tags.insert(0, f"@claude:{policy['claude_profile']}")
    return adjusted, " ".join(tags) + " continue", frozenset(excluded), policy, previous, receipt
