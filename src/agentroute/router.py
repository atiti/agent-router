from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable

from .capacity import CapacityState, backend_state, fallback_chain
from .classifier import (
    JevShadowClassifier,
    OpenAICompatibleClassifier,
    TierClassifier,
    catalog_age_seconds,
    normalize_task_type,
)
from .claude_models import EFFORT_MODELS, claude_effort
from .config import AppConfig, ModelTarget, load_config, model_capabilities
from .economics import cache_switch_estimate
from .model_selection import DirectModelError, resolve_model, source_models
from .models import (
    ORDINARY_TIERS,
    ReasonCode,
    RouteContext,
    RouteDecision,
    ScoreContribution,
    Tier,
)
from .profiles import TurnProfileSelection
from .provider_selection import candidate_capacity as selection_candidate_capacity
from .provider_selection import failed_capacity, inferred_task_type, select_provider
from .providers import backend_readiness
from .signals import (
    contains_credential,
    continues_previous_task,
    extract_signals,
    is_confirmation,
    model_route_overrides,
    reason_codes,
    route_overrides,
)
from .subscription_classifier import SubscriptionClassifier
from .yolo import effort_problem as yolo_effort_problem
from .yolo import resolve_target as resolve_yolo_target

CLASSIFIER_VERSION = "hybrid-v10"

FAST_SAFE_TASK_TYPES = {
    "greeting",
    "acknowledgment",
    "no_op",
    "status",
    "retrieval",
    "formatting",
}
REASONING_EFFORT_RANK = {
    "none": 0,
    "minimal": 1,
    "low": 2,
    "medium": 3,
    "high": 4,
    "xhigh": 5,
    "max": 6,
    "ultra": 6,
    "persistent": 7,
}


def _stronger_reasoning_effort(*values: str | None) -> str | None:
    available = [value for value in values if value]
    return max(available, key=lambda value: REASONING_EFFORT_RANK.get(value, -1), default=None)


def _minimum_model_reasoning_effort(backend: str, model: str) -> str | None:
    """Keep GPT-6 Luna on GPT/Azure at the operator-requested xhigh floor."""
    if backend in {"gpt", "azure", "azure-direct"} and re.search(
        r"(?:^|[-_/])luna(?:$|[-_/])", model, re.I
    ):
        return "xhigh"
    return None


def tier_from_score(score: float) -> Tier:
    if score <= -1:
        return Tier.FAST
    if score < 3:
        return Tier.NORMAL
    if score < 5.5:
        return Tier.SMART
    return Tier.MAX


def confidence_for(score: float, tier: Tier, signal_count: int) -> float:
    boundaries = {-1.0, 3.0, 5.5}
    distance = min(abs(score - value) for value in boundaries)
    base = 0.60 + min(distance, 3.0) * 0.09 + min(signal_count, 4) * 0.025
    if tier in (Tier.FAST, Tier.MAX) and distance >= 2:
        base += 0.04
    return round(min(base, 0.99), 2)


class Router:
    def __init__(
        self,
        config: AppConfig | None = None,
        classifier: TierClassifier | None = None,
        fallback_classifier: TierClassifier | None = None,
        gpt_profile_selector: Callable[[Tier], TurnProfileSelection | None] | None = None,
    ) -> None:
        self.config = config or load_config()
        self.gpt_profile_selector = gpt_profile_selector
        classifier_config = self.config.routing.classifier
        self.classifier = classifier
        if self.classifier is None and classifier_config.enabled:
            self.classifier = (
                JevShadowClassifier(classifier_config.jev_shadow)
                if classifier_config.engine == "jev"
                else (
                    SubscriptionClassifier(self.config)
                    if classifier_config.transport == "codex_subscription"
                    else OpenAICompatibleClassifier(classifier_config)
                )
            )
        self.fallback_classifier = fallback_classifier
        if (
            self.fallback_classifier is None
            and classifier_config.enabled
            and classifier_config.engine == "jev"
            and classifier_config.jev_shadow.llm_fallback_enabled
        ):
            self.fallback_classifier = (
                SubscriptionClassifier(self.config)
                if classifier_config.transport == "codex_subscription"
                else OpenAICompatibleClassifier(classifier_config)
            )
        self._last_classifier: TierClassifier | None = None
        self._jev_observation: dict[str, object] | None = None

    def route(self, context: RouteContext) -> RouteDecision:
        self._last_classifier = None
        self._jev_observation = None
        override, backend_override, parsed_reasoning_effort, parsed_model, _, _ = (
            model_route_overrides(context.latest_prompt, self.config.backends)
        )
        # The hook resolves named profile selectors before building latest_prompt.
        # Explicit provider choices must win over interrupted-turn affinity.
        backend_override = context.explicit_backend or backend_override
        interrupted_turn_affinity = context.interrupted_turn_affinity and override != "auto"
        reasoning_effort_override = context.requested_reasoning_effort or parsed_reasoning_effort
        requested_model = context.requested_model or parsed_model
        model_target = None
        if (
            requested_model is None
            and context.requested_backend in self.config.backends
            and context.spawn_model_explicit
            and context.current_model in source_models(
                self.config, context.requested_backend,
                self.config.capacity.active_profile if context.requested_backend == "gpt" else None,
            )
        ):
            requested_model = context.current_model
        if requested_model:
            backend_override = (
                backend_override
                or context.requested_backend
                or context.sticky_backend
                or context.inherited_backend
                or (context.interrupted_backend if interrupted_turn_affinity else None)
                or ("claude" if requested_model in {"haiku", "sonnet", "opus"} else None)
                or self.config.routing.backend_by_tier.get("normal", "gpt")
            )
            backend = self.config.backends.get(backend_override)
            if (
                backend is None
                or not backend.enabled
                or not backend_readiness(self.config, backend_override)[0]
            ):
                raise DirectModelError(
                    f"Source {backend_override} is unavailable; no fallback requested."
                )
            model_target = resolve_model(
                self.config,
                backend_override,
                requested_model,
                self.config.capacity.active_profile if backend_override == "gpt" else None,
                prefer_ordinary=override != "yolo",
            )
        # Use the original turn's explicit choice even when scoring a prior task
        # definition. A worker's automatic provider preference is not a pin.
        provider_pin = backend_override or context.requested_backend or context.sticky_backend
        if override == "auto":
            provider_pin = None
        contributions = extract_signals(context)
        if reasoning_effort_override:
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.REASONING_EFFORT_OVERRIDE,
                    weight=0,
                    detail=f"explicit @{reasoning_effort_override} reasoning override",
                )
            )
        raw_score = sum(item.weight for item in contributions)
        inherited = False
        task_context_used = False
        manual = override not in (None, "auto") or (
            requested_model is not None and not context.inherited_yolo_model
        )
        classification_source = "heuristic"
        classifier_confidence: float | None = None
        classifier_task_type: str | None = None
        classifier_reasoning_effort: str | None = None
        classifier_reason_hash: str | None = None
        # Where an explicit YOLO choice came from. Without one, YOLO is never selected.
        yolo_opt_in: str | None = None

        retained = (
            self.config.routing.keep_explicit_tier
            and context.route_scope == "root"
            and context.retained_tier in ORDINARY_TIERS
            and bool(context.sticky_backend)
            and not (manual or backend_override or override)
        )
        if retained:
            # Apply the same tier policy as the original tag without rewriting the
            # prompt or counting this reply as a second manual correction.
            manual = True
            proposed = context.retained_tier
            confidence = 1.0
            classification_source = "session_affinity"
            contributions.append(ScoreContribution(
                code=ReasonCode.TIER_AFFINITY, weight=0,
                detail=f"retained explicit {proposed} tier on {context.sticky_backend}",
            ))
        elif (
            context.retain_worker_settings and context.requested_backend_inherited
            and context.route_scope == "subagent" and context.current_tier in ORDINARY_TIERS
            and not (manual or override or reasoning_effort_override)
        ):
            # Start from the child's native model. Automatic floors, policy caps,
            # provider admission and budget checks still apply below.
            proposed = context.current_tier
            confidence = 1.0
            classification_source = "worker_settings"
            contributions.append(ScoreContribution(
                code=ReasonCode.WORKER_SETTINGS, weight=0,
                detail="started from the bound worker's current model",
            ))
        elif manual:
            matching_tiers = (
                [
                    name
                    for name, target in self.config.backends[backend_override].tiers.items()
                    # A direct model selects a model, never an implicit YOLO opt-in.
                    if model_target is not None
                    and target.model == model_target.model
                    and name != str(Tier.YOLO)
                ]
                if model_target is not None
                else []
            )
            proposed = Tier.parse(
                override
                or (
                    "normal"
                    if "normal" in matching_tiers
                    else matching_tiers[0]
                    if matching_tiers
                    else "normal"
                )
            )
            if model_target is not None:
                selected_backend = self.config.backends[backend_override]
                tier_target = selected_backend.tiers.get(str(proposed))
                if backend_override == "gpt" and tier_target is not None:
                    profile = self.config.capacity.profiles.get(
                        self.config.capacity.active_profile or ""
                    )
                    if profile:
                        tier_target = profile.target(proposed, tier_target)
                if tier_target is not None and tier_target.model == model_target.model:
                    model_target = tier_target
            confidence = 1.0
            classification_source = "manual"
            if proposed is Tier.YOLO:
                yolo_opt_in = "explicit_tag"
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.MODEL_OVERRIDE
                    if requested_model
                    else ReasonCode.MANUAL_OVERRIDE,
                    weight=0,
                    detail=(
                        f"explicit model {requested_model} resolved to {model_target.model}"
                        if model_target
                        else f"explicit @{override} override"
                    ),
                )
            )
        elif interrupted_turn_affinity and context.previous_task_tier is not None:
            inherited = True
            proposed = context.previous_task_tier
            confidence = 0.99
            classification_source = "interrupted_turn_affinity"
        elif is_confirmation(context.latest_prompt) and context.agent_requested_tier is not None:
            inherited = True
            task_context_used = context.task_definition is not None
            if context.task_definition:
                task_context = context.model_copy(
                    update={"latest_prompt": context.task_definition, "task_definition": None}
                )
                contributions = extract_signals(task_context)
                raw_score = sum(item.weight for item in contributions)
            proposed = context.agent_requested_tier
            confidence = 0.99
            classification_source = "agent_request"
            if proposed is Tier.YOLO:
                yolo_opt_in = "agent_request"
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.AGENT_ESCALATION,
                    weight=0,
                    detail=(
                        f"auto-approved assistant request for {proposed}"
                        if context.agent_request_auto
                        else f"user approved assistant request for {proposed}"
                    ),
                )
            )
        elif continues_previous_task(context.latest_prompt):
            inherited = True
            if context.sticky_backend and context.previous_task_tier is not None:
                proposed = context.previous_task_tier
                confidence = 0.99
                classification_source = "session_affinity"
                contributions.append(
                    ScoreContribution(
                        code=ReasonCode.SESSION_AFFINITY,
                        weight=0,
                        detail="follow-up retained the explicit session route model",
                    )
                )
            elif context.task_definition:
                task_context = context.model_copy(
                    update={"latest_prompt": context.task_definition, "task_definition": None}
                )
                contributions = extract_signals(task_context)
                raw_score = sum(item.weight for item in contributions)
                proposed, confidence = self._score(raw_score, contributions)
                (
                    proposed,
                    confidence,
                    classification_source,
                    classifier_confidence,
                    classifier_task_type,
                    classifier_reason_hash,
                    classifier_reasoning_effort,
                ) = self._maybe_classify(
                    task_context, proposed, confidence, contributions, provider_pin
                )
                task_context_used = True
                contributions.append(
                    ScoreContribution(
                        code=ReasonCode.TASK_DEFINITION_INHERITANCE,
                        weight=0,
                        detail=(
                            "continuation classified from the previous assistant task definition"
                        ),
                    )
                )
            elif context.previous_task_tier is not None:
                proposed = context.previous_task_tier
                confidence = 0.98
                classification_source = "inheritance"
                contributions.append(
                    ScoreContribution(
                        code=ReasonCode.PREVIOUS_TASK_INHERITANCE,
                        weight=0,
                        detail="continuation inherited the previous selected tier",
                    )
                )
            else:
                proposed, confidence = self._score(raw_score, contributions)
        else:
            proposed, confidence = self._score(raw_score, contributions)
            (
                proposed,
                confidence,
                classification_source,
                classifier_confidence,
                classifier_task_type,
                classifier_reason_hash,
                classifier_reasoning_effort,
            ) = self._maybe_classify(
                context, proposed, confidence, contributions, provider_pin
            )

        if interrupted_turn_affinity:
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.INTERRUPTED_TURN_AFFINITY,
                    weight=0,
                    detail=(
                        "retained prior turn settings after interruption; explicit prompt tags "
                        "override their matching settings"
                    ),
                )
            )

        if (
            not manual
            and override != "auto"
            and classification_source != "agent_request"
            and inherited
            and context.previous_task_tier is Tier.YOLO
            and context.previous_yolo_opt_in
        ):
            # Continuations (including interrupted-turn recovery) keep the task's
            # recorded YOLO opt-in. A new task, @auto or an explicit tier exits it.
            proposed = Tier.YOLO
            confidence = max(confidence, 0.98)
            yolo_opt_in = "interrupted_turn" if interrupted_turn_affinity else "continuation"
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.YOLO_OPT_IN,
                    weight=0,
                    detail=(
                        "continuation retained the task's explicit YOLO opt-in "
                        f"({context.previous_yolo_opt_in})"
                    ),
                )
            )
        if (
            not manual
            and self.config.routing.fast_quality_floor
            and classification_source
            in {
                "local_llm",
                "private_llm",
                "cloud_llm",
                "local_llm_fallback",
                "subscription_llm",
                "subscription_llm_fallback",
                "private_llm_fallback",
                "cloud_llm_fallback",
                "local_jev",
                "cloud_jev",
            }
            and proposed is Tier.FAST
            and classifier_task_type not in FAST_SAFE_TASK_TYPES
        ):
            proposed = Tier.NORMAL
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.FAST_QUALITY_FLOOR,
                    weight=0,
                    detail=f"{classifier_task_type or 'unknown'} requires at least NORMAL",
                )
            )
        bump = self.config.routing.uncertainty_bump
        if (
            not manual
            and bump.enabled
            and classifier_confidence is not None
            and classifier_confidence < bump.below_confidence
            and classifier_task_type is not None
            and normalize_task_type(classifier_task_type).value in set(bump.task_types)
            and Tier.FAST <= proposed < Tier.parse(bump.max_tier)
        ):
            proposed = Tier(int(proposed) + 1)
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.UNCERTAINTY_BUMP,
                    weight=0,
                    detail=(
                        f"{classifier_task_type} classified at {classifier_confidence:.0%}; "
                        f"raised to {proposed.name}"
                    ),
                )
            )
        if (
            not manual
            and context.learned_task_floors
            and classifier_task_type is not None
        ):
            learned = context.learned_task_floors.get(
                normalize_task_type(classifier_task_type).value
            )
            if learned is not None and proposed < Tier.parse(learned):
                proposed = Tier.parse(learned)
                contributions.append(
                    ScoreContribution(
                        code=ReasonCode.LEARNED_FLOOR,
                        weight=0,
                        detail=(
                            f"{classifier_task_type} is often corrected upward; "
                            f"started at {proposed.name}"
                        ),
                    )
                )
        if (
            not manual
            and inherited
            and self.config.routing.continuation_capability_floor
            and context.previous_task_tier is not None
            and proposed < context.previous_task_tier.automatic()
        ):
            proposed = context.previous_task_tier.automatic()
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.CONTINUATION_CAPABILITY_FLOOR,
                    weight=0,
                    detail="continuation retained the previous task's model tier",
                )
            )

        score_proposed = proposed
        # Automatic paths see a YOLO session as MAX, so hysteresis, cache retention
        # and task stickiness can hold MAX but never carry YOLO into a new task.
        auto_context = (
            context
            if context.current_tier <= Tier.MAX
            else context.model_copy(update={"current_tier": Tier.MAX})
        )

        # An explicit tier is an escape hatch and therefore bypasses automatic
        # risk floors and hysteresis. Policy max_tier still caps every route.
        risk_floor_applied = False
        if not manual and yolo_opt_in is None:
            proposed, risk_floor_applied = self._apply_risk_floor(proposed, context, contributions)
            if risk_floor_applied:
                confidence = max(confidence, 0.90)
            proposed, confidence = self._apply_switching(
                proposed, confidence, auto_context, contributions
            )
        economics = (
            cache_switch_estimate(self.config, auto_context, proposed)
            if not manual
            and yolo_opt_in is None
            and override != "auto"
            and not backend_override
            and not reasoning_effort_override
            and context.agent_requested_tier is None
            else {}
        )
        if economics.get("retain"):
            proposed = auto_context.current_tier
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.CACHE_REUSE,
                    weight=0,
                    detail="retained active model: estimated next-request cache reuse is cheaper",
                )
            )
        # Counting cache loss: with a large context every model change re-reads the whole
        # conversation uncached, and an A->B->A reversal pays that twice. A lower tier is
        # therefore applied only once it has been proposed on consecutive prompts.
        switching = self.config.routing.switching
        context_tokens = context.previous_response_usage.get("input_tokens", 0)
        stickiness: dict[str, object] = {}
        if (
            not manual
            and yolo_opt_in is None
            and override != "auto"
            and context.agent_requested_tier is None
            and switching.downgrade_confirmations > 1
            and context_tokens >= switching.hold_context_tokens
            and proposed < auto_context.current_tier
        ):
            streak = context.downgrade_streak + 1
            held = streak < switching.downgrade_confirmations
            stickiness = {
                "proposed": str(proposed),
                "streak": streak,
                "required": switching.downgrade_confirmations,
                "held": held,
                "context_tokens": context_tokens,
            }
            if held:
                proposed = auto_context.current_tier
                contributions.append(
                    ScoreContribution(
                        code=ReasonCode.TASK_STICKINESS,
                        weight=0,
                        detail=(
                            f"kept {proposed.name}: a lower tier must repeat on "
                            f"{switching.downgrade_confirmations} consecutive prompts once "
                            f"{context_tokens:,} context tokens would be re-read uncached"
                        ),
                    )
                )
        # The current short coordination report does not replace the supervisor's
        # continuing objective. Explicit user routes and policy caps still win.
        if not manual and context.coordination_role == "supervisor" and proposed < Tier.SMART:
            proposed = Tier.SMART
            contributions.append(ScoreContribution(
                code=ReasonCode.SUPERVISOR_CAPABILITY_FLOOR, weight=0,
                detail="registered supervisor retains at least SMART for its ongoing objective",
            ))
        if proposed is Tier.YOLO and yolo_opt_in is None:
            # Invariant: classifiers, risk floors, hysteresis and progress review
            # cannot introduce YOLO. Anything automatic is clamped to MAX.
            proposed = Tier.MAX
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.YOLO_CLAMPED,
                    weight=0,
                    detail="automatic routing cannot select YOLO without an explicit opt-in",
                )
            )
        max_tier = Tier.parse(self.config.policy.max_tier)
        if requested_model and model_target is not None:
            policy_profile = (
                self.config.capacity.profiles.get(self.config.capacity.active_profile or "")
                if backend_override == "gpt" else None
            )
            model_tiers = [
                Tier.parse(name)
                for name, value in self.config.backends[backend_override].tiers.items()
                if name != str(Tier.YOLO)
                and (
                    policy_profile.target(Tier.parse(name), value) if policy_profile else value
                ).model == model_target.model
            ]
            if model_tiers and min(model_tiers) > max_tier:
                raise DirectModelError(
                    f"Direct model exceeds policy max_tier {max_tier.name}; "
                    "an explicit tier cannot bypass that limit."
                )
        yolo_block: str | None = None
        if proposed > max_tier:
            if requested_model:
                raise DirectModelError(
                    f"Direct model requires {proposed.name}, above policy max_tier {max_tier.name}."
                )
            if proposed is Tier.YOLO:
                # Never run MAX under a YOLO label (or silently instead of YOLO).
                yolo_block = (
                    f"@yolo is not admitted: policy.max_tier is {max_tier}. Set "
                    "policy.max_tier: yolo in ~/.agentroute/config.yaml to enable YOLO, "
                    "or use @max. Nothing was run."
                )
                contributions.append(
                    ScoreContribution(
                        code=ReasonCode.YOLO_BLOCKED, weight=0, detail="policy max_tier"
                    )
                )
            else:
                proposed = max_tier
                contributions.append(
                    ScoreContribution(
                        code=ReasonCode.QUOTA_LIMIT, weight=0, detail="policy max tier"
                    )
                )

        backend_name = (
            backend_override
            or context.requested_backend
            or (context.interrupted_backend if interrupted_turn_affinity else None)
            or context.sticky_backend
            or context.inherited_backend
            or self.config.routing.backend_by_tier.get(str(proposed), "gpt")
        )
        provider_lock = (
            "explicit_backend" if backend_override else
            "requested_backend" if context.requested_backend else
            "explicit_session_preference" if context.sticky_backend else
            "interrupted_turn" if interrupted_turn_affinity and context.interrupted_backend else
            "explicit_spawn_model" if context.spawn_model_explicit else None
        )
        yolo_route = proposed is Tier.YOLO
        # Adaptive routing, and every unpinned YOLO route, rank admitted providers.
        # YOLO ranks subscriptions (GPT, Claude, Grok) strictly before Azure.
        ranked_selection = (
            self.config.routing.provider_selection.mode == "adaptive" or yolo_route
        ) and not provider_lock
        if ranked_selection and not yolo_route:
            backend_name = self.config.routing.backend_by_tier.get(str(proposed), "gpt")
        selected_provider, provider_selection = select_provider(
            self.config, context, proposed,
            classifier_task_type or inferred_task_type(context, reason_codes(contributions)),
            backend_name,
            # A blocked YOLO request is not ranked: it must not look like a selection.
            locked_by=provider_lock or ("yolo_not_admitted" if yolo_block else None),
            gpt_profile_selector=self.gpt_profile_selector,
            risk_codes=reason_codes(contributions), enforce_risk_floors=not manual,
        )
        if yolo_block:
            ranked_selection = False
        adaptive_unavailable = selected_provider is None
        if selected_provider:
            backend_name = selected_provider
        if ranked_selection:
            contributions.append(ScoreContribution(
                code=ReasonCode.PROVIDER_SELECTION_BLOCKED if adaptive_unavailable
                else ReasonCode.PROVIDER_SELECTION,
                weight=0,
                detail="no admitted provider is eligible" if adaptive_unavailable else
                f"task/capacity policy selected {backend_name}; see provider selection receipt",
            ))
        backend = self.config.backends.get(backend_name)
        if backend_override:
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.BACKEND_OVERRIDE,
                    weight=0,
                    detail=f"explicit @{backend_override} backend override",
                )
            )
        elif context.sticky_backend:
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.SESSION_AFFINITY,
                    weight=0,
                    detail=f"continued explicit {context.sticky_backend} session route",
                )
            )
        elif context.requested_backend:
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.PROVIDER_AFFINITY,
                    weight=0,
                    detail=f"child kept the task's explicit {context.requested_backend} provider",
                )
                if context.requested_backend_inherited
                else ScoreContribution(
                    code=ReasonCode.SPAWN_BACKEND_OVERRIDE,
                    weight=0,
                    detail=f"explicit child {context.requested_backend} backend override",
                )
            )
        elif context.inherited_backend:
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.PROVIDER_INHERITANCE,
                    weight=0,
                    detail=(f"subagent retained inherited {context.inherited_backend} provider"),
                )
            )
        backend_unavailable = bool(
            backend is None
            or not backend.enabled
            or not backend_readiness(self.config, backend_name)[0]
        )
        explicit_child_backend_unavailable = bool(context.requested_backend and backend_unavailable)
        explicit_child_model_mismatch = bool(
            context.requested_backend
            and context.spawn_model_explicit
            and backend is not None
            and context.current_model
            and context.current_model not in source_models(
                self.config, backend_name,
                self.config.capacity.active_profile if backend_name == "gpt" else None,
            )
        )
        unavailable_requested_backend: str | None = None
        unavailable_locked = False
        if backend_unavailable:
            unavailable_requested_backend = backend_name
            unavailable_locked = bool(
                backend_override
                or context.requested_backend
                or context.sticky_backend == backend_name
            )
            selected_ready: str | None = None
            if not unavailable_locked or (
                not self.config.capacity.enabled and not context.requested_backend
            ):
                candidates = (
                    [] if ranked_selection
                    # A pinned YOLO route is binding: never substitute a provider.
                    or (yolo_route and unavailable_locked)
                    else fallback_chain(self.config, backend_name)
                    if self.config.capacity.enabled
                    else ["gpt"]
                )
                for candidate in candidates:
                    configured = self.config.backends.get(candidate)
                    if (
                        configured is not None
                        and configured.enabled
                        and backend_readiness(self.config, candidate)[0]
                    ):
                        selected_ready = candidate
                        break
            if ranked_selection and selected_ready is None:
                adaptive_unavailable = True
            backend_name = selected_ready or (
                unavailable_requested_backend
                if unavailable_requested_backend in self.config.backends
                else "gpt"
            )
            backend = self.config.backends[backend_name]
            contributions.append(
                ScoreContribution(
                    code=(
                        ReasonCode.CAPACITY_BLOCKED
                        if unavailable_locked and self.config.capacity.enabled
                        else ReasonCode.BACKEND_FALLBACK
                    ),
                    weight=0,
                    detail=(
                        f"explicit session route {unavailable_requested_backend} is unavailable"
                        if unavailable_locked and self.config.capacity.enabled
                        else f"backend {unavailable_requested_backend} is unavailable; "
                        f"used {backend_name}"
                    ),
                )
            )
        if (
            proposed is Tier.MAX
            and auto_context.current_tier is not Tier.MAX
            and not manual
            and not interrupted_turn_affinity
            and backend_name == "gpt"
        ):
            proposed = Tier.SMART
            backend_name = (
                backend_override
                or context.sticky_backend
                or context.requested_backend
                or context.inherited_backend
                or self.config.routing.backend_by_tier.get(str(proposed), "gpt")
            )
            selected_provider, provider_selection = select_provider(
                self.config, context, proposed,
                classifier_task_type or inferred_task_type(context, reason_codes(contributions)),
                backend_name, locked_by=provider_lock,
                gpt_profile_selector=self.gpt_profile_selector,
                risk_codes=reason_codes(contributions), enforce_risk_floors=not manual,
            )
            adaptive_unavailable = selected_provider is None
            backend_name = selected_provider or backend_name
            backend = self.config.backends.get(backend_name)
            if (
                backend is None
                or not backend.enabled
                or not backend_readiness(self.config, backend_name)[0]
            ):
                backend_name = "gpt"
                backend = self.config.backends[backend_name]
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.MODEL_COMPATIBILITY_FALLBACK,
                    weight=0,
                    detail=(
                        "automatic MAX transition is incompatible with admitted Codex "
                        "Node REPL safety metadata; used SMART"
                    ),
                )
            )

        if requested_model and backend_name != backend_override:
            raise DirectModelError(
                "The selected source changed during routing; direct models cannot fall back."
            )

        capacity_requested_backend = backend_name
        capacity = backend_state(
            self.config,
            backend_name,
            rate_limits=context.rate_limits,
            account_id=context.account_id,
            daily_spend=context.backend_daily_spend.get(backend_name, 0.0),
            monthly_spend=context.backend_monthly_spend.get(backend_name, 0.0),
            recovery_hold=(
                context.previous_capacity_backend == backend_name
                and context.previous_capacity_status in {"fallback", "blocked", "exhausted"}
            ),
        )
        if ranked_selection:
            for candidate in provider_selection.get("candidates", []):
                if candidate["backend"] == backend_name and candidate.get("profile_capacity"):
                    capacity = CapacityState(**candidate["profile_capacity"])
        elif backend_name == "gpt" and self.gpt_profile_selector is not None:
            # Resolve quota after classification and before capacity fallback.
            # The hook caches this result for its later account-switch output.
            profile_selection = self.gpt_profile_selector(proposed)
            if profile_selection and profile_selection.selected is not None:
                capacity = profile_selection.selected.capacity
            elif (profile_selection and profile_selection.current is not None
                  and profile_selection.current.capacity.status == "exhausted"):
                capacity = profile_selection.current.capacity
        # A provider that just failed the user's turn is skipped on the retry unless this
        # prompt names a provider; an earlier session preference does not block the fallback.
        failed_capacity_state = (
            None if backend_override or context.requested_backend
            else failed_capacity(context, backend_name)
        )
        if failed_capacity_state is not None:
            capacity = failed_capacity_state
        capacity_blocked = False
        capacity_detail = capacity.detail
        capacity_trigger = capacity.trigger
        capacity_status = capacity.status
        capacity_locked = bool(
            backend_override
            or context.requested_backend
            or (context.sticky_backend == backend_name and failed_capacity_state is None)
        )
        if explicit_child_model_mismatch:
            capacity_blocked = True
            capacity_status = "blocked"
            capacity_trigger = "spawn_model_backend_mismatch"
            capacity_requested_backend = context.requested_backend
            capacity_detail = (
                f"explicit child model {context.current_model} is not configured for "
                f"backend {context.requested_backend}"
            )
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.CAPACITY_BLOCKED,
                    weight=0,
                    detail=capacity_detail,
                )
            )
        elif explicit_child_backend_unavailable:
            capacity_blocked = True
            capacity_status = "blocked"
            capacity_trigger = "spawn_backend_unavailable"
            capacity_requested_backend = unavailable_requested_backend
            capacity_detail = (
                f"{unavailable_requested_backend}, chosen for this task, is unavailable. "
                "Choose another provider or @auto on the parent task."
                if context.requested_backend_inherited
                else f"explicit child backend {unavailable_requested_backend} is unavailable. "
                "Choose a configured, ready backend or omit backend to inherit the parent."
            )
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.CAPACITY_BLOCKED,
                    weight=0,
                    detail=capacity_detail,
                )
            )
        elif unavailable_locked and self.config.capacity.enabled:
            capacity_blocked = True
            capacity_status = "blocked"
            capacity_trigger = "backend_unavailable"
            capacity_requested_backend = unavailable_requested_backend
            capacity_detail = (
                f"explicit session route {unavailable_requested_backend} is unavailable. "
                "Use @auto to permit backend fallback."
            )
        elif capacity.status == "warning":
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.CAPACITY_WARNING,
                    weight=0,
                    detail=capacity.detail,
                )
            )
        elif not capacity.available:
            if capacity_locked:
                capacity_blocked = True
                capacity_status = "blocked"
                capacity_detail = (
                    f"{capacity.detail}; explicit session route {backend_name} is "
                    "capacity-locked. Configure another signed-in ChatGPT profile or use "
                    "@auto to permit backend fallback."
                )
                contributions.append(
                    ScoreContribution(
                        code=ReasonCode.CAPACITY_BLOCKED,
                        weight=0,
                        detail=capacity_detail,
                    )
                )
            else:
                fallback_details: list[str] = []
                selected_fallback: str | None = None
                fallback_candidates = fallback_chain(self.config, backend_name)
                if ranked_selection and yolo_route:
                    # Continue down the YOLO priority list: subscriptions, then Azure.
                    fallback_candidates = [
                        name
                        for name in provider_selection.get("yolo_priority", [])
                        if name != backend_name
                    ]
                elif ranked_selection:
                    # Keep the original admission boundary when capacity changes after ranking.
                    admitted = {row["backend"] for row in provider_selection["candidates"]
                                if row.get("eligible")}
                    fallback_candidates = [name for name in fallback_candidates if name in admitted]
                    alternatives = [
                        row for row in provider_selection["candidates"]
                        if row.get("eligible") and row["backend"] != backend_name
                        and row["backend"] not in fallback_candidates
                    ]
                    alternatives.sort(
                        key=lambda row: (
                            self.config.routing.provider_selection.prefer_subscriptions
                            and row.get("billing_class") == "subscription",
                            row.get("score", 0),
                        ), reverse=True,
                    )
                    fallback_candidates.extend(row["backend"] for row in alternatives)
                for candidate in fallback_candidates:
                    candidate_backend = self.config.backends.get(candidate)
                    ready = bool(
                        candidate_backend
                        and candidate_backend.enabled
                        and backend_readiness(self.config, candidate)[0]
                    )
                    if not ready:
                        fallback_details.append(f"{candidate}: unavailable")
                        continue
                    candidate_capacity = selection_candidate_capacity(
                        self.config, context, candidate
                    )
                    if (candidate == "gpt" and self.gpt_profile_selector is not None
                            and self.config.capacity.profiles):
                        candidate_profile = self.gpt_profile_selector(proposed)
                        if candidate_profile is None or candidate_profile.selected is None:
                            fallback_details.append("gpt: no compatible account")
                            continue
                        candidate_capacity = candidate_profile.selected.capacity
                    if not candidate_capacity.available:
                        fallback_details.append(f"{candidate}: {candidate_capacity.detail}")
                        continue
                    selected_fallback = candidate
                    break
                if selected_fallback:
                    previous_backend = backend_name
                    backend_name = selected_fallback
                    backend = self.config.backends[backend_name]
                    capacity_status = "fallback"
                    capacity_detail = (
                        f"{previous_backend} capacity unavailable ({capacity.detail}); "
                        f"using {backend_name}"
                    )
                    contributions.append(
                        ScoreContribution(
                            code=ReasonCode.CAPACITY_FALLBACK,
                            weight=0,
                            detail=capacity_detail,
                        )
                    )
                else:
                    capacity_blocked = True
                    capacity_status = "blocked"
                    attempted = "; ".join(fallback_details)
                    if not attempted:
                        attempted = ("no configured fallback passed admission"
                                     if fallback_chain(self.config, backend_name)
                                     else "no fallback configured")
                    capacity_detail = (
                        f"{backend_name} capacity unavailable ({capacity.detail}); "
                        f"{attempted}. No safe backend has capacity."
                    )
                    contributions.append(
                        ScoreContribution(
                            code=ReasonCode.CAPACITY_BLOCKED,
                            weight=0,
                            detail=capacity_detail,
                        )
                    )
        if adaptive_unavailable:
            capacity_blocked = True
            capacity_status = "blocked"
            capacity_trigger = "provider_selection"
            capacity_detail = (
                "No admitted provider meets task/capacity constraints; see exclusions."
            )
        yolo_unavailable: str | None = None
        if model_target is not None:
            target = model_target
        elif proposed is Tier.YOLO:
            yolo_profile = (
                next(
                    (
                        str(candidate["subscription_profile"])
                        for candidate in provider_selection.get("candidates", [])
                        if candidate["backend"] == "gpt" and candidate.get("subscription_profile")
                    ),
                    self.config.capacity.active_profile,
                )
                if backend_name == "gpt"
                else None
            )
            mapped, reason = resolve_yolo_target(self.config, backend_name, yolo_profile)
            if mapped is None:
                # An omitted mapping or unsupported effort is unavailable; never an
                # implicit MAX target and never a silently lowered effort.
                yolo_unavailable = f"backend {backend_name}: {reason}"
            elif unavailable_locked and backend_unavailable:
                yolo_unavailable = f"pinned backend {backend_name} is unavailable"
            elif adaptive_unavailable:
                yolo_unavailable = "no eligible provider; " + "; ".join(
                    f"{row['backend']}: {', '.join(row['exclusions'])}"
                    for row in provider_selection.get("candidates", [])
                    if row.get("exclusions")
                )
            target = mapped or ModelTarget(model="unavailable")
        else:
            target = backend.target(proposed)
        if backend_name == "gpt" and model_target is None and proposed is not Tier.YOLO:
            for candidate in provider_selection.get("candidates", []):
                if candidate["backend"] == "gpt" and candidate.get("subscription_profile"):
                    profile = self.config.capacity.profiles[candidate["subscription_profile"]]
                    target = profile.target(proposed, target)
        if yolo_block or yolo_unavailable:
            capacity_blocked = True
            # Distinct from capacity blocks: it must not trigger capacity recovery holds,
            # and the hook never continues a blocked attempt as YOLO.
            capacity_status = "yolo_blocked"
            capacity_trigger = "yolo_admission" if yolo_block else "yolo_unavailable"
            capacity_detail = yolo_block or (
                f"No YOLO route is available: {yolo_unavailable}. Nothing was run; "
                "use @max or configure a verified YOLO mapping."
            )
            if yolo_unavailable:
                contributions.append(
                    ScoreContribution(
                        code=ReasonCode.YOLO_BLOCKED, weight=0, detail=yolo_unavailable
                    )
                )
        inherited_effort = (
            context.previous_reasoning_effort if inherited or interrupted_turn_affinity else None
        )
        tier_effort_policy = self.config.routing.reasoning_effort_policy == "tier_default"
        automatic_effort = (
            _stronger_reasoning_effort(classifier_reasoning_effort, inherited_effort)
            if classifier_reasoning_effort or inherited_effort
            else target.reasoning_effort
        )
        # Carry explicit persistent effort across backends so unsupported fallbacks
        # fail validation instead of silently abandoning persistent execution. Other
        # explicit efforts carry only on the same backend.
        yolo_carried_effort = (
            context.previous_yolo_effort
            if proposed is Tier.YOLO
            and yolo_opt_in in {"continuation", "interrupted_turn"}
            and (context.previous_yolo_backend == backend_name
                 or context.previous_yolo_effort == "persistent")
            else None
        )
        yolo_explicit_effort = reasoning_effort_override or yolo_carried_effort
        retained_effort = context.retained_effort if retained else None
        selected_reasoning_effort = reasoning_effort_override or retained_effort or (
            (yolo_carried_effort or target.reasoning_effort)
            if proposed is Tier.YOLO
            else target.reasoning_effort
            if tier_effort_policy
            else automatic_effort
        )
        minimum_reasoning_effort = _minimum_model_reasoning_effort(backend_name, target.model)
        if (
            minimum_reasoning_effort
            and REASONING_EFFORT_RANK.get(selected_reasoning_effort or "none", -1)
            < REASONING_EFFORT_RANK[minimum_reasoning_effort]
        ):
            selected_reasoning_effort = minimum_reasoning_effort
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.MODEL_REASONING_FLOOR,
                    weight=0,
                    detail=(
                        f"{backend_name} Luna models require at least "
                        f"{minimum_reasoning_effort} reasoning"
                    ),
                )
            )
            reasoning_effort_source = "model_floor"
        else:
            reasoning_effort_source = (
                "manual"
                if reasoning_effort_override
                else "tier_affinity"
                if retained_effort
                else "yolo_preset"
                if proposed is Tier.YOLO and not yolo_carried_effort
                else "inheritance"
                if proposed is Tier.YOLO
                else "tier_default"
                if tier_effort_policy
                else "classifier+inheritance"
                if classifier_reasoning_effort and inherited_effort
                else "classifier"
                if classifier_reasoning_effort
                else "inheritance"
                if (inherited or interrupted_turn_affinity) and context.previous_reasoning_effort
                else "tier_default"
            )
        if proposed is Tier.YOLO and not capacity_blocked:
            # Validate the final applied pair; never send an effort the provider
            # does not accept (for example `@grok @yolo @ultra`).
            effort_problem = yolo_effort_problem(
                self.config, backend_name, target.model, selected_reasoning_effort
            )
            if effort_problem:
                capacity_blocked = True
                capacity_status = "yolo_blocked"
                capacity_trigger = "yolo_unavailable"
                capacity_detail = (
                    f"No YOLO route is available: backend {backend_name}: {effort_problem}. "
                    "Nothing was run; choose a supported effort or use @max."
                )
                contributions.append(
                    ScoreContribution(
                        code=ReasonCode.YOLO_BLOCKED, weight=0, detail=effort_problem
                    )
                )
        if target.model in EFFORT_MODELS and not (capacity_blocked and proposed is Tier.YOLO):
            normalized = claude_effort(target.model, selected_reasoning_effort)
            selected_reasoning_effort = "ultra" if normalized == "max" else normalized
        elif target.model.startswith("claude-haiku"):
            selected_reasoning_effort = None
        digest = hashlib.sha256(context.latest_prompt.encode("utf-8")).hexdigest()
        comparison_tier = context.previous_task_tier or context.current_tier
        classifier_config = self.config.routing.classifier
        resolved_task_inherited = task_context_used
        classifier_attempted = classification_source in {
            "local_llm",
            "private_llm",
            "cloud_llm",
            "local_llm_fallback",
                "subscription_llm",
                "subscription_llm_fallback",
            "private_llm_fallback",
            "cloud_llm_fallback",
            "local_jev",
            "cloud_jev",
            "heuristic_jev_low_confidence",
            "heuristic_fallback",
        }
        classifier_latency_ms = (
            getattr(self._last_classifier, "last_latency_ms", None)
            if classifier_attempted
            else None
        )
        classifier_request_hash = (
            getattr(self._last_classifier, "last_request_hash", None)
            if classifier_attempted
            else None
        )
        classifier_usage = (
            getattr(self._last_classifier, "last_usage", {}) if classifier_attempted else {}
        )
        default_classifier_status = (
            "succeeded"
            if classification_source
            in {
                "local_llm",
                "private_llm",
                "cloud_llm",
                "local_llm_fallback",
                "subscription_llm",
                "subscription_llm_fallback",
                "private_llm_fallback",
                "cloud_llm_fallback",
                "local_jev",
                "cloud_jev",
                "heuristic_jev_low_confidence",
            }
            else "error"
        )
        classifier_status = (
            getattr(self._last_classifier, "last_status", default_classifier_status)
            if classifier_attempted
            else "skipped"
        )
        if classifier_status == "started":
            classifier_status = "error"
        classifier_error_type = (
            getattr(self._last_classifier, "last_error_type", None)
            if classifier_attempted
            else None
        )
        previous_context_sent = bool(
            classifier_request_hash
            and (getattr(self._last_classifier, "last_previous_context_chars", 0)
                 or getattr(self._last_classifier, "last_objective_context_chars", 0))
        )
        task_context_used = resolved_task_inherited or previous_context_sent
        active_config = getattr(
            self._last_classifier,
            "config",
            (
                classifier_config.jev_shadow
                if classifier_config.engine == "jev"
                else classifier_config
            ),
        )
        catalog_age = catalog_age_seconds(active_config)
        if catalog_age is None:
            catalog_status = "unverified"
        elif catalog_age <= active_config.catalog_ttl_seconds:
            catalog_status = "fresh"
        else:
            catalog_status = "stale"
        candidates: list[dict[str, object]] = []
        for candidate_tier in ORDINARY_TIERS:
            candidate_backend_name = self.config.routing.backend_by_tier.get(
                str(candidate_tier), "gpt"
            )
            candidate_backend = self.config.backends.get(candidate_backend_name)
            if (
                candidate_backend is None
                or not candidate_backend.enabled
                or not backend_readiness(self.config, candidate_backend_name)[0]
            ):
                candidate_backend_name = "gpt"
                candidate_backend = self.config.backends[candidate_backend_name]
            candidate_target = candidate_backend.target(candidate_tier)
            candidate_minimum_effort = _minimum_model_reasoning_effort(
                candidate_backend_name, candidate_target.model
            )
            candidate_effort = _stronger_reasoning_effort(
                candidate_target.reasoning_effort, candidate_minimum_effort
            )
            candidate_capabilities = model_capabilities(
                self.config, candidate_backend_name, candidate_target.model
            )
            exclusions: list[str] = []
            if candidate_tier > max_tier:
                exclusions.append("policy_max_tier")
            if (
                candidate_tier is Tier.MAX
                and not manual
                and auto_context.current_tier is not Tier.MAX
            ):
                exclusions.append("codex_step_safety_metadata_incompatible")
            candidates.append(
                {
                    "tier": str(candidate_tier),
                    "model": candidate_target.model,
                    "backend": candidate_backend_name,
                    "model_provider": candidate_backend.codex_provider,
                    "reasoning_effort": candidate_effort,
                    "capabilities": candidate_capabilities.model_dump(
                        mode="json", exclude_none=True
                    ),
                    "eligible": not exclusions,
                    "exclusions": exclusions,
                }
            )
        resolved_task = (
            context.task_definition
            if resolved_task_inherited and context.task_definition
            else context.latest_prompt
        )
        receipt: dict[str, object] = {
            "version": "selection-v1",
            "classifier": {
                "policy_version": CLASSIFIER_VERSION,
                "source": classification_source,
                "model": (
                    getattr(self._last_classifier, "config", classifier_config).model
                    if classifier_attempted
                    else None
                ),
                "acceptance_threshold": (
                    classifier_config.jev_shadow.acceptance_threshold
                    if classifier_config.engine == "jev"
                    else None
                ),
                "status": classifier_status,
                "error_type": classifier_error_type,
                "catalog_hash": active_config.catalog_hash,
                "catalog_checked_at": active_config.catalog_checked_at,
                "catalog_status": catalog_status,
                "provider_response": getattr(self._last_classifier, "last_response_metadata", {}),
                "request_hash": classifier_request_hash,
                "latency_ms": classifier_latency_ms,
                "usage": classifier_usage,
                "previous_context_sent": previous_context_sent,
                "previous_context_chars": getattr(
                    self._last_classifier, "last_previous_context_chars", 0
                ),
                "objective_context_chars": getattr(
                    self._last_classifier, "last_objective_context_chars", 0
                ),
            },
            "resolved_task_hash": hashlib.sha256(resolved_task.encode("utf-8")).hexdigest(),
            "candidates": candidates,
            "provider_selection": provider_selection,
            "proposed_tier": str(score_proposed),
            "selected": {
                "tier": str(proposed),
                "model": target.model,
                "backend": backend_name,
                "model_provider": backend.codex_provider,
                "reasoning_effort": selected_reasoning_effort,
            },
            "explicit_model": {"requested": requested_model, "resolved": target.model}
            if requested_model
            else None,
            "capacity": {
                "status": capacity_status,
                "detail": capacity_detail,
                "trigger": capacity_trigger,
                "requested_backend": capacity_requested_backend,
                "selected_backend": backend_name,
                "blocked": capacity_blocked,
            },
            "policy": {
                "max_tier": str(max_tier),
                "risk_floor_applied": risk_floor_applied,
                "reasoning_effort_override": reasoning_effort_override,
                "classifier_reasoning_effort": classifier_reasoning_effort,
                "reasoning_effort_source": reasoning_effort_source,
                "reasoning_effort_policy": self.config.routing.reasoning_effort_policy,
                "minimum_model_reasoning_effort": minimum_reasoning_effort,
            },
            "context": {
                "previous_context_sent": previous_context_sent,
                "resolved_task_inherited": resolved_task_inherited,
            },
        }
        if proposed is Tier.YOLO or yolo_block or ReasonCode.YOLO_CLAMPED in reason_codes(
            contributions
        ):
            receipt["yolo"] = {
                "requested": proposed is Tier.YOLO,
                # A blocked attempt records no opt-in, so it cannot be continued.
                "opt_in_source": (
                    (yolo_opt_in if not capacity_blocked else "continuation")
                    if not capacity_blocked or (context.previous_yolo_opt_in is not None
                        and context.previous_yolo_effort == "persistent")
                    else None
                ),
                "attempted_opt_in": yolo_opt_in,
                "admitted": max_tier >= Tier.YOLO,
                "status": (
                    "blocked"
                    if capacity_blocked
                    else "selected"
                    if proposed is Tier.YOLO
                    else "clamped_to_max"
                ),
                "blocked_reason": capacity_detail if capacity_blocked else None,
                "backend": (context.previous_yolo_backend if capacity_blocked
                            and context.previous_yolo_effort == "persistent" else backend_name),
                "model": target.model,
                "preset_reasoning_effort": target.reasoning_effort,
                "requested_reasoning_effort": reasoning_effort_override,
                # Explicit user effort, carried by continuations on the same backend.
                "explicit_reasoning_effort": (
                    "persistent" if capacity_blocked
                    and context.previous_yolo_effort == "persistent" else yolo_explicit_effort
                ),
                "applied_reasoning_effort": selected_reasoning_effort,
            }
        if economics:
            receipt["cache_economics"] = economics
        if stickiness:
            receipt["task_stickiness"] = stickiness
        if self._jev_observation is not None:
            receipt["jev_first_pass"] = self._jev_observation
        receipt_hash = hashlib.sha256(
            json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return RouteDecision(
            tier=proposed,
            model=target.model,
            reasoning_effort=selected_reasoning_effort,
            requested_reasoning_effort=reasoning_effort_override,
            requested_model=requested_model,
            confidence=confidence,
            raw_score=round(raw_score, 2),
            reason_codes=reason_codes(contributions),
            contributions=contributions,
            provider=context.provider,
            backend=backend_name,
            model_provider=backend.codex_provider,
            sticky_backend=(
                backend_override
                or context.requested_backend
                or (
                    context.sticky_backend
                    if not interrupted_turn_affinity or context.sticky_backend == backend_name
                    else None
                )
            ),
            route_scope=context.route_scope,
            agent_id=context.agent_id,
            session_id=context.session_id,
            turn_id=context.turn_id,
            prompt_hash=digest,
            manual_override=manual and not retained,
            inherited=inherited or retained or classification_source == "worker_settings",
            switched=(
                proposed != comparison_tier
                or backend.codex_provider != context.current_model_provider
                or (requested_model is not None and target.model != context.current_model)
            ),
            proposed_tier=score_proposed,
            comparison_tier=comparison_tier,
            classifier_version=CLASSIFIER_VERSION,
            classification_source=classification_source,
            classifier_confidence=classifier_confidence,
            classifier_task_type=classifier_task_type,
            classifier_reasoning_effort=classifier_reasoning_effort,
            reasoning_effort_source=reasoning_effort_source,
            classifier_reason_hash=classifier_reason_hash,
            task_context_used=task_context_used,
            previous_context_sent=previous_context_sent,
            resolved_task_inherited=resolved_task_inherited,
            classifier_latency_ms=classifier_latency_ms,
            classifier_request_hash=classifier_request_hash,
            classifier_usage=classifier_usage,
            classifier_status=classifier_status,
            classifier_error_type=classifier_error_type,
            risk_floor_applied=risk_floor_applied,
            agent_requested_tier=context.agent_requested_tier,
            agent_request_reason_hash=context.agent_request_reason_hash,
            selection_receipt=receipt,
            selection_receipt_hash=receipt_hash,
            capacity_status=capacity_status,
            capacity_detail=capacity_detail,
            capacity_trigger=capacity_trigger,
            capacity_requested_backend=capacity_requested_backend,
            capacity_account_id=(
                hashlib.sha256(context.account_id.encode("utf-8")).hexdigest()[:16]
                if context.account_id
                else None
            ),
            capacity_blocked=capacity_blocked,
        )

    def _maybe_classify(
        self,
        context: RouteContext,
        proposed: Tier,
        confidence: float,
        contributions: list[ScoreContribution],
        provider_pin: str | None,
    ) -> tuple[Tier, float, str, float | None, str | None, str | None, str | None]:
        routing = self.config.routing
        if routing.mode == "heuristic" or self.classifier is None:
            return proposed, confidence, "heuristic", None, None, None, None
        codes = {item.code for item in contributions}
        if (ReasonCode.CREDENTIAL_EXPOSURE in codes
                or contains_credential(context.task_definition)
                or contains_credential(context.ongoing_objective)):
            return proposed, confidence, "heuristic_sensitive", None, None, None, None
        if (
            routing.mode == "hybrid"
            and routing.classifier.engine != "jev"
            and confidence >= routing.classifier.ambiguity_threshold
        ):
            return proposed, confidence, "heuristic", None, None, None, None
        if (
            routing.classifier.engine == "jev"
            and proposed is Tier.FAST
            and confidence >= routing.classifier.jev_shadow.deterministic_fast_bypass_confidence
        ):
            return proposed, confidence, "heuristic", None, None, None, None
        skip_subscription = (
            routing.classifier.respect_provider_pin
            and routing.classifier.transport == "codex_subscription"
            and provider_pin is not None
            and provider_pin != routing.classifier.backend
        )
        if skip_subscription and routing.classifier.engine != "jev":
            contributions.append(ScoreContribution(
                code=ReasonCode.SUBSCRIPTION_CLASSIFIER_SKIPPED,
                weight=0,
                detail="subscription classifier differs from pinned provider",
            ))
            return proposed, confidence, "heuristic", None, None, None, None
        try:
            result = self.classifier.classify(context)
            self._last_classifier = self.classifier
        except Exception as error:
            if getattr(self.classifier, "last_status", None) in {None, "started"}:
                self.classifier.last_status = "error"
            if getattr(self.classifier, "last_error_type", None) is None:
                self.classifier.last_error_type = type(error).__name__
            self._last_classifier = self.classifier
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.CLASSIFIER_FALLBACK,
                    weight=0,
                    detail=f"classifier unavailable ({type(error).__name__}); used heuristic",
                )
            )
            return proposed, confidence, "heuristic_fallback", None, None, None, None
        if self.classifier.source in {"local_jev", "cloud_jev"}:
            self._jev_observation = {
                "tier": str(result.tier),
                "confidence": result.confidence,
                "task_type": result.task_type.value,
                "acceptance_threshold": (
                    self.config.routing.classifier.jev_shadow.acceptance_threshold
                ),
                "tier_signals": getattr(self.classifier, "last_tier_signals", {}),
            }
        if (
            self.classifier.source in {"local_jev", "cloud_jev"}
            and result.confidence < self.config.routing.classifier.jev_shadow.acceptance_threshold
        ):
            if skip_subscription and self.fallback_classifier is not None:
                contributions.append(ScoreContribution(
                    code=ReasonCode.SUBSCRIPTION_CLASSIFIER_SKIPPED,
                    weight=0,
                    detail="subscription fallback differs from pinned provider",
                ))
            use_fallback = self.fallback_classifier is not None and not skip_subscription
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.JEV_LOW_CONFIDENCE,
                    weight=0,
                    detail=(
                        f"JEV confidence {result.confidence:.0%} below "
                        f"{self.config.routing.classifier.jev_shadow.acceptance_threshold:.0%}; "
                        "requesting configured LLM fallback"
                        if use_fallback
                        else "retained heuristic route"
                    ),
                )
            )
            if use_fallback:
                try:
                    fallback_result = self.fallback_classifier.classify(context)
                    self._last_classifier = self.fallback_classifier
                except Exception as error:
                    if getattr(self.fallback_classifier, "last_status", None) in {None, "started"}:
                        self.fallback_classifier.last_status = "error"
                    if getattr(self.fallback_classifier, "last_error_type", None) is None:
                        self.fallback_classifier.last_error_type = type(error).__name__
                    self._last_classifier = self.fallback_classifier
                    contributions.append(
                        ScoreContribution(
                            code=ReasonCode.CLASSIFIER_FALLBACK,
                            weight=0,
                            detail=(
                                "JEV was low confidence and LLM fallback was unavailable "
                                f"({type(error).__name__}); used heuristic"
                            ),
                        )
                    )
                    return proposed, confidence, "heuristic_fallback", None, None, None, None
                contributions.append(
                    ScoreContribution(
                        code=ReasonCode.LLM_CLASSIFIER,
                        weight=0,
                        detail=(
                            f"{self.fallback_classifier.source} selected "
                            f"{fallback_result.tier.name} after low-confidence JEV"
                        ),
                    )
                )
                return (
                    fallback_result.tier,
                    fallback_result.confidence,
                    f"{self.fallback_classifier.source}_fallback",
                    fallback_result.confidence,
                    fallback_result.task_type.value,
                    fallback_result.reason_hash,
                    fallback_result.reasoning_effort,
                )
            return (
                proposed,
                confidence,
                "heuristic_jev_low_confidence",
                result.confidence,
                result.task_type.value,
                result.reason_hash,
                None,
            )
        contributions.append(
            ScoreContribution(
                code=(
                    ReasonCode.JEV_CLASSIFIER
                    if self.classifier.source in {"local_jev", "cloud_jev"}
                    else ReasonCode.LLM_CLASSIFIER
                ),
                weight=0,
                detail=f"{self.classifier.source} selected {result.tier.name}",
            )
        )
        return (
            result.tier,
            result.confidence,
            self.classifier.source,
            result.confidence,
            result.task_type.value,
            result.reason_hash,
            result.reasoning_effort,
        )

    @staticmethod
    def _score(raw_score: float, contributions: list[ScoreContribution]) -> tuple[Tier, float]:
        proposed = tier_from_score(raw_score)
        confidence = confidence_for(raw_score, proposed, len(contributions))
        codes = {item.code for item in contributions}
        high_confidence_fast_codes = {
            ReasonCode.MECHANICAL_TASK,
            ReasonCode.READ_ONLY_RETRIEVAL,
            ReasonCode.SIMPLE_CONTEXT_QUESTION,
            ReasonCode.READ_ONLY_STATUS,
        }
        if proposed is Tier.FAST and codes & high_confidence_fast_codes:
            confidence = max(confidence, 0.90)
        if codes & {ReasonCode.CREDENTIAL_EXPOSURE, ReasonCode.OPERATIONAL_INCIDENT}:
            confidence = max(confidence, 0.90)
        if codes <= {ReasonCode.SMALL_SCOPE}:
            confidence = min(confidence, 0.55)
        return proposed, confidence

    def _apply_risk_floor(
        self,
        proposed: Tier,
        context: RouteContext,
        contributions: list[ScoreContribution],
    ) -> tuple[Tier, bool]:
        flags = set(context.task_risk_flags)
        codes = {item.code for item in contributions}
        if ReasonCode.SECURITY in codes:
            flags.add("security")
        if ReasonCode.MIGRATION in codes:
            flags.add("database_migration")
        if ReasonCode.CREDENTIAL_EXPOSURE in codes:
            flags.add("security")
        if ReasonCode.OPERATIONAL_INCIDENT in codes:
            flags.add("production")
        _, explicit_backend, _, _ = route_overrides(context.latest_prompt, self.config.backends)
        backend_name = (
            context.explicit_backend
            or explicit_backend
            or context.requested_backend
            or (context.interrupted_backend if context.interrupted_turn_affinity else None)
            or context.sticky_backend
            or context.inherited_backend
            or self.config.routing.backend_by_tier.get(str(proposed), "gpt")
        )
        backend_floors = self.config.policy.backend_risk_floors.get(backend_name, {})
        floor = Tier.FAST
        matched: list[str] = []
        for flag in flags:
            configured = backend_floors.get(flag, self.config.policy.risk_floors.get(flag))
            if configured:
                candidate = Tier.parse(configured)
                if candidate > floor:
                    floor = candidate
                matched.append(flag)
        if floor > proposed:
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.RISK_FLOOR,
                    weight=0,
                    detail=f"risk floor from {', '.join(sorted(matched))}",
                )
            )
            return floor, True
        return proposed, False

    def _apply_switching(
        self,
        proposed: Tier,
        confidence: float,
        context: RouteContext,
        contributions: list[ScoreContribution],
    ) -> tuple[Tier, float]:
        if proposed == context.current_tier:
            return proposed, confidence
        switching = self.config.routing.switching
        if proposed > context.current_tier and confidence < switching.upgrade_confidence:
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.SESSION_AFFINITY,
                    weight=-switching.switch_penalty,
                    detail="upgrade confidence below threshold",
                )
            )
            return context.current_tier, confidence
        if proposed < context.current_tier and confidence < switching.downgrade_confidence:
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.DOWNGRADE_HYSTERESIS,
                    weight=-switching.switch_penalty,
                    detail="kept current tier; downgrade requires stronger confidence",
                )
            )
            return context.current_tier, confidence
        jump = abs(int(proposed) - int(context.current_tier))
        if jump >= 3 and confidence < 0.9:
            proposed = Tier(
                int(context.current_tier) + (1 if proposed > context.current_tier else -1)
            )
            confidence = max(0.6, confidence - 0.05)
            contributions.append(
                ScoreContribution(
                    code=ReasonCode.SESSION_AFFINITY,
                    weight=-switching.switch_penalty,
                    detail="limited an uncertain three-tier jump",
                )
            )
        return proposed, math.floor(confidence * 100) / 100
