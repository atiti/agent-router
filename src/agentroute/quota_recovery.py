"""Prepare a bounded retry from a native, confirmed quota error.

No prompts or tool operations are replayed here. Native Codex owns cancellation,
checkpoint admission and the retry; this module only narrows routing candidates.
"""
from __future__ import annotations

import json

from .capacity import backend_spend
from .claude_profiles import split_profile_model
from .models import RouteContext, Tier
from .provider_selection import candidate_capacity


def prepare_recovery(payload, config, store, scope, agent_id):
    failed = payload.get("quota_recovery")
    if not isinstance(failed, list) or not 1 <= len(failed) <= 8:
        raise ValueError("Invalid quota recovery attempt list")
    previous = store.latest_route(str(payload["session_id"]), scope, agent_id)
    if previous is None or previous["turn_id"] != payload.get("turn_id"):
        raise ValueError("No routing decision belongs to this active turn")
    receipt = json.loads(previous["selection_receipt"] or "{}")
    policy = receipt.get("quota_recovery_policy")
    if not isinstance(policy, dict):
        raise ValueError("Original routing constraints are unavailable; submit a new turn")
    active_model = payload.get("quota_recovery_active_model", payload.get("model", ""))
    if not isinstance(active_model, str) or not active_model:
        raise ValueError("Active recovery model identity is unavailable")
    if (previous["model_provider"] != payload.get("model_provider")
            or previous["model"] != split_profile_model(active_model)[0]):
        raise ValueError("Active route does not match the last routing decision")
    if not config.enabled or not config.capacity.enabled:
        raise ValueError("Automatic capacity routing is disabled")
    last = failed[-1]
    if not isinstance(last, dict) or any(
        last.get(key) != payload.get(key) for key in ("model_provider", "model", "account_id")
    ):
        raise ValueError("Quota failure does not identify the active route")
    adjusted = config.model_copy(deep=True)
    excluded = set()
    for route in failed:
        if not isinstance(route, dict) or not route.get("model_provider"):
            raise ValueError("Quota failure has no provider identity")
        for name, backend in adjusted.backends.items():
            if backend.codex_provider != route["model_provider"]:
                continue
            if name == "gpt" and route.get("account_id"):
                excluded.add(str(route["account_id"]))
            else:
                # Bridges own their internal account failover. A terminal quota failure
                # exhausts that bridge route; native code never guesses its account owner.
                backend.enabled = False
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
    tier = Tier.parse(policy["tier"])
    tags = [f"@{tier}"]
    if policy.get("backend"):
        tags.append(f"@{policy['backend']}")
    if policy.get("model"):
        tags.append(f"@model:{policy['model']}")
    if policy.get("effort"):
        tags.append(f"@{policy['effort']}")
    if policy.get("claude_profile"):
        tags.insert(0, f"@claude:{policy['claude_profile']}")
    return adjusted, " ".join(tags) + " continue", frozenset(excluded), policy
