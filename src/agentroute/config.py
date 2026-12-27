from __future__ import annotations

import datetime
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field, PrivateAttr, field_validator

from .claude_models import MODERN_CLAUDE_MODELS
from .models import Tier

AZURE_MAX_INPUT_IMAGES = 50


class TierUnavailableError(KeyError):
    """A backend has no mapping for the requested tier (an omitted YOLO mapping)."""


class ModelTarget(BaseModel):
    model: str
    reasoning_effort: str | None = None
    context_window: int | None = Field(default=None, ge=1)


class ExecutionBackendConfig(BaseModel):
    """One Codex model provider plus its tier-specific model deployments."""

    enabled: bool = False
    codex_provider: str
    display_name: str
    base_url: str | None = None
    api_key_env: str | None = None
    api_key_header: str = "authorization"
    tool_compatibility: (
        Literal[
            "full",
            "functions_and_apply_patch",
            "functions_and_apply_patch_preserve_reasoning",
        ]
        | None
    ) = None
    review_model: str | None = None
    daily_budget_usd: float | None = Field(default=None, gt=0)
    monthly_budget_usd: float | None = Field(default=None, gt=0)
    fallback_backend: str | None = None
    # Maximum images Codex may send in one request to this provider. None means
    # "use the provider default": Azure-hosted backends reject more than 50.
    max_input_images: int | None = Field(default=None, ge=0)
    tiers: dict[str, ModelTarget]
    models: dict[str, ModelTarget] = Field(default_factory=dict)
    # The bundled YOLO target merged in memory. It is never written by save_config
    # unless the operator changed it, so older releases can still read the file.
    _bundled_yolo: ModelTarget | None = PrivateAttr(default=None)

    def effective_max_input_images(self, name: str = "") -> int | None:
        """Explicit setting, else Azure's documented per-request image limit."""
        if self.max_input_images is not None:
            return self.max_input_images
        host = urlparse(self.base_url or "").hostname or ""
        azure_host = host.endswith(
            (".openai.azure.com", ".cognitiveservices.azure.com", ".services.ai.azure.com")
        )
        if azure_host or name.lower().startswith("azure") or "azure" in self.codex_provider.lower():
            return AZURE_MAX_INPUT_IMAGES
        return None

    def target(self, tier: Tier) -> ModelTarget:
        try:
            return self.tiers[str(tier)]
        except KeyError as error:
            # An omitted mapping (normally YOLO) means unavailable on this backend;
            # it never falls back to another tier's target.
            raise TierUnavailableError(f"{self.display_name} has no {tier.name} mapping") from error


class ProviderConfig(BaseModel):
    enabled: bool = True
    tiers: dict[str, ModelTarget]

    def target(self, tier: Tier) -> ModelTarget:
        return self.tiers[str(tier)]

    def tier_for_model(self, model: str) -> Tier:
        for name, target in self.tiers.items():
            # A model alone never proves a YOLO opt-in; only a recorded route can.
            if target.model == model and name != str(Tier.YOLO):
                return Tier.parse(name)
        return Tier.NORMAL


class SwitchingConfig(BaseModel):
    upgrade_confidence: float = 0.60
    downgrade_confidence: float = 0.85
    switch_penalty: float = 0.35
    cache_economics: Literal["off", "shadow", "retain"] = "off"
    cache_minimum_fraction: float = Field(default=0.80, ge=0, le=1)
    cache_minimum_savings: float = Field(default=0.10, ge=0, le=1)
    # Once a conversation carries this much context, a lower tier must be proposed on this
    # many consecutive prompts before it is applied. Upgrades always apply immediately.
    downgrade_confirmations: int = Field(default=2, ge=1, le=5)
    hold_context_tokens: int = Field(default=40_000, ge=0)


class ContextConfig(BaseModel):
    """Optional reference retrieval from existing Codex memory artifacts."""

    mode: Literal["off", "shadow", "references"] = "off"
    related_cwds: list[str] = Field(default_factory=list, max_length=20)
    max_age_days: int = Field(default=30, ge=1, le=365)
    max_references: int = Field(default=3, ge=1, le=5)
    max_chars: int = Field(default=2400, ge=500, le=4000)


class JevShadowConfig(BaseModel):
    """System One endpoint settings for primary or shadow classification."""

    _fleet_key: str | None = PrivateAttr(default=None)
    _fleet_managed: bool = PrivateAttr(default=False)

    enabled: bool = False
    endpoint: str = "http://127.0.0.1:8091/v1/systemone"
    model: str = "nli-deberta-large"
    allow_remote: bool = False
    api_key_env: str = "TYPESAFE_API_KEY"
    api_key_file: str | None = None
    catalog_ttl_seconds: int = Field(default=86_400, ge=60)
    catalog_checked_at: str | None = None
    catalog_hash: str | None = None
    catalog_models: list[str] = Field(default_factory=list)
    timeout_seconds: float = Field(default=0.75, ge=0.05, le=10)
    acceptance_threshold: float = Field(default=0.55, ge=0, le=1)
    llm_fallback_enabled: bool = True
    deterministic_fast_bypass_confidence: float = Field(default=0.85, ge=0, le=1)
    max_context_chars: int = Field(default=1_000, ge=0, le=10_000)
    include_previous_assistant: bool = False


class ClassifierConfig(BaseModel):
    _fleet_key: str | None = PrivateAttr(default=None)
    _fleet_managed: bool = PrivateAttr(default=False)
    transport: Literal["openai_compatible", "codex_subscription"] = "openai_compatible"
    backend: str = "gpt"
    respect_provider_pin: bool = False
    chatgpt_profile: str | None = None
    codex_binary: Path | None = None
    engine: Literal["llm", "jev"] = "llm"
    enabled: bool = False
    endpoint: str = "https://api.openai.com/v1/chat/completions"
    model: str = "gpt-5.6-luna"
    api_key_env: str = "AGENTROUTE_CLASSIFIER_API_KEY"
    api_key_file: str | None = None
    tls_ca_file: str | None = None
    allow_remote: bool = False
    allow_private_http: bool = False
    timeout_seconds: float = Field(default=5.0, ge=0.1, le=30)
    ambiguity_threshold: float = Field(default=0.80, ge=0, le=1)
    max_context_chars: int = Field(default=4_000, ge=0, le=50_000)
    include_previous_assistant: bool = True
    reasoning_effort: str | None = "low"
    max_completion_tokens: int = Field(default=1_024, ge=128, le=8_192)
    catalog_ttl_seconds: int = Field(default=86_400, ge=60, le=2_592_000)
    catalog_checked_at: str | None = None
    catalog_hash: str | None = None
    catalog_models: list[str] = Field(default_factory=list)
    jev_shadow: JevShadowConfig = Field(default_factory=JevShadowConfig)


class ProviderSelectionConfig(BaseModel):
    """Explicitly admitted providers, with operator-tunable task preferences.

    Preferences are policy priors, not claims of measured model quality. Shadow
    mode produces the same receipt without changing the execution provider.
    """

    mode: Literal["static", "shadow", "adaptive"] = "static"
    candidates: list[str] = Field(
        default_factory=lambda: ["gpt", "claude", "grok", "deepseek"], max_length=20
    )
    task_preferences: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "implementation": ["gpt", "claude", "deepseek", "grok"],
            "debugging": ["gpt", "claude", "grok", "deepseek"],
            "operations": ["gpt", "claude", "grok", "deepseek"],
            "orchestration": ["gpt", "claude", "grok", "deepseek"],
            "security": ["gpt", "claude", "grok", "deepseek"],
            "architecture": ["claude", "gpt", "grok", "deepseek"],
            "communication": ["claude", "gpt", "deepseek", "grok"],
            "research": ["grok", "gpt", "claude", "deepseek"],
            "formatting": ["deepseek", "claude", "gpt", "grok"],
        }
    )
    prefer_subscriptions: bool = True
    # A provider change re-reads the whole conversation uncached, so its penalty grows with
    # the measured context: penalty = switch_penalty * (1 + context / this). 0 keeps it flat.
    switch_context_scale_tokens: int = Field(default=50_000, ge=0)
    subscription_backends: list[str] = Field(default_factory=lambda: ["gpt", "grok"], max_length=20)
    switch_penalty: float = Field(default=1.0, ge=0, le=10)
    usage_weight: float = Field(default=4.0, ge=0, le=20)
    unknown_capacity_penalty: float = Field(default=1.0, ge=0, le=10)
    cost_weight: float = Field(default=0.5, ge=0, le=10)


class UncertaintyBumpConfig(BaseModel):
    """Raise the tier one step when the classifier is unsure on consequential work.

    Disabled by default so existing routing is unchanged. The bump never reaches
    MAX or YOLO and never applies to explicit or manual tier choices.
    """

    enabled: bool = False
    below_confidence: float = Field(default=0.70, ge=0, le=1)
    task_types: list[str] = Field(
        default_factory=lambda: ["implementation", "debugging", "security", "architecture"]
    )
    max_tier: Literal["normal", "smart"] = "smart"


class LearnedFloorsConfig(BaseModel):
    """Start a task type one tier higher once it is repeatedly corrected upward.

    Uses only the local audit history. Disabled by default.
    """

    enabled: bool = False
    window_days: int = Field(default=30, ge=1, le=365)
    min_samples: int = Field(default=20, ge=1)
    min_bump_rate: float = Field(default=0.25, ge=0, le=1)
    max_tier: Literal["normal", "smart"] = "smart"


class AgentRequestConfig(BaseModel):
    """Let an agent's visible MODEL_REQUEST apply on unattended goal continuations.

    Off by default: requests otherwise wait for the user's explicit confirmation.
    Auto-approval never reaches YOLO, stays within ``max_tier`` and stops after
    ``max_per_session`` agent-request escalations in one session.
    """

    auto_approve: bool = False
    max_tier: Literal["normal", "smart", "max"] = "smart"
    max_per_session: int = Field(default=3, ge=1, le=50)


class RoutingConfig(BaseModel):
    keep_explicit_tier: bool = False
    keep_explicit_provider: bool = False
    keep_worker_settings: bool = False
    mode: Literal["heuristic", "hybrid", "llm"] = "hybrid"
    progress_review_live_switching: bool = False
    progress_review_backend: str | None = None
    progress_review_tier: Literal["fast", "normal", "smart", "max"] = "fast"
    reasoning_effort_policy: Literal["adaptive", "tier_default"] = "adaptive"
    switching: SwitchingConfig = Field(default_factory=SwitchingConfig)
    classifier: ClassifierConfig = Field(default_factory=ClassifierConfig)
    provider_selection: ProviderSelectionConfig = Field(default_factory=ProviderSelectionConfig)
    fast_quality_floor: bool = True
    uncertainty_bump: UncertaintyBumpConfig = Field(default_factory=UncertaintyBumpConfig)
    learned_floors: LearnedFloorsConfig = Field(default_factory=LearnedFloorsConfig)
    agent_requests: AgentRequestConfig = Field(default_factory=AgentRequestConfig)
    continuation_capability_floor: bool = True
    security_daybreak_enabled: bool = False
    backend_by_tier: dict[str, str] = Field(
        default_factory=lambda: {
            "fast": "gpt",
            "normal": "gpt",
            "smart": "gpt",
            "max": "gpt",
        }
    )


class PolicyConfig(BaseModel):
    # The admission ceiling. The default "max" keeps the explicit YOLO tier blocked
    # until an operator sets max_tier: yolo.
    max_tier: str = "max"
    backend_risk_floors: dict[str, dict[str, str]] = Field(default_factory=dict)
    risk_floors: dict[str, str] = Field(
        default_factory=lambda: {
            "auth": "smart",
            "security": "smart",
            "database_migration": "smart",
            "data_deletion": "smart",
            "production": "smart",
            "cryptography": "max",
        }
    )

    @field_validator("max_tier")
    @classmethod
    def normalized_max_tier(cls, value: str) -> str:
        # Normalize known tiers (including yolo); keep any other value as before,
        # where it is reported when routing parses it.
        try:
            return str(Tier.parse(value))
        except ValueError:
            return value

    @field_validator("risk_floors")
    @classmethod
    def ordinary_risk_floors(cls, value: dict[str, str]) -> dict[str, str]:
        _reject_yolo_floors(value)
        return value

    @field_validator("backend_risk_floors")
    @classmethod
    def ordinary_backend_risk_floors(
        cls, value: dict[str, dict[str, str]]
    ) -> dict[str, dict[str, str]]:
        for floors in value.values():
            _reject_yolo_floors(floors)
        return value


def _reject_yolo_floors(floors: dict[str, str]) -> None:
    """Risk floors are automatic; they may never enter the explicit YOLO tier."""
    for flag, tier in floors.items():
        if str(tier).strip().lower() == str(Tier.YOLO):
            raise ValueError(
                f"risk floor {flag!r} cannot be yolo; YOLO requires an explicit @yolo opt-in"
            )


class AuditConfig(BaseModel):
    enabled: bool = True
    store_prompts: bool = False
    # Keep the first line of each routed prompt (at most 160 characters) so sampled
    # decisions can be judged later without matching transcripts.
    store_task_summary: bool = False


class UIConfig(BaseModel):
    verbosity: Literal["silent", "compact", "verbose", "debug"] = "compact"


class SubscriptionProfileConfig(BaseModel):
    """One ChatGPT account used for turn-boundary routing.

    ``codex_home`` is retained for configurations written by AgentRoute <= 0.5.33.
    New accounts use ``credential_home`` and share the running Codex process's
    canonical ``CODEX_HOME`` for config, sessions, hooks, MCP servers, and skills.
    """

    codex_home: str | None = None
    credential_home: str | None = None
    enabled: bool = True
    priority: int = 100
    tiers: dict[str, ModelTarget] = Field(default_factory=dict)
    models: dict[str, ModelTarget] = Field(default_factory=dict)

    def target(self, tier: Tier, fallback: ModelTarget) -> ModelTarget:
        """Return a profile-compatible target, falling back to the GPT default."""
        return self.tiers.get(str(tier), fallback)


class CapacityConfig(BaseModel):
    """Opt-in subscription and API spend guardrails."""

    enabled: bool = False
    warn_percent: float = Field(default=85, ge=0, le=100)
    switch_percent: float = Field(default=95, ge=0, le=100)
    recovery_margin_percent: float = Field(default=20, ge=0, le=100)
    default_fallback_backend: str | None = None
    active_profile: str | None = None
    auto_select_profile: bool = True
    auto_continue_on_exhaustion: bool = False
    profiles: dict[str, SubscriptionProfileConfig] = Field(default_factory=dict)


class ClaudeSubscriptionProfile(BaseModel):
    """One Claude Code credential store; no credentials live in AgentRoute config."""

    config_dir: str | None = None
    enabled: bool = True
    priority: int = Field(default=100, ge=0)
    auth_generation: str = "default"

    @field_validator("config_dir")
    @classmethod
    def absolute_config_dir(cls, value: str | None) -> str | None:
        if value is not None and not Path(value).expanduser().is_absolute():
            raise ValueError("Claude config_dir must be an absolute path")
        return value


class ClaudeSubscriptionsConfig(BaseModel):
    active_profile: str = "default"
    auto_select: bool = True
    profiles: dict[str, ClaudeSubscriptionProfile] = Field(
        default_factory=lambda: {"default": ClaudeSubscriptionProfile(priority=0)}, max_length=20
    )

    @field_validator("profiles")
    @classmethod
    def valid_profile_names(cls, profiles: dict) -> dict:
        if any(not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name) for name in profiles):
            raise ValueError("Claude profile names must be lowercase letters, digits, or hyphens")
        return profiles


class ClaudeCacheConfig(BaseModel):
    """Anthropic prefix caching; telemetry contains only bounded numeric receipts."""

    mode: Literal["auto", "off"] = "auto"
    ttl: Literal["5m", "1h"] = "5m"


class PriceChange(BaseModel):
    """A published rate that applies from a date, such as a promotional end."""

    effective_from: datetime.date
    input_per_million: float = Field(ge=0)
    cached_input_per_million: float | None = Field(default=None, ge=0)
    output_per_million: float = Field(ge=0)


class ModelPrice(BaseModel):
    input_per_million: float = Field(ge=0)
    cached_input_per_million: float = Field(ge=0)
    output_per_million: float = Field(ge=0)
    cache_write_per_million: float | None = Field(default=None, ge=0)
    cache_write_1h_per_million: float | None = Field(default=None, ge=0)
    # Scheduled changes keep a dated table accurate instead of silently stale.
    scheduled: list[PriceChange] = Field(default_factory=list)
    long_context_threshold_tokens: int | None = Field(default=None, gt=0)
    long_context_threshold_inclusive: bool = False
    long_context_multiplier: float = Field(default=1, ge=1)
    long_context_output_multiplier: float | None = Field(default=None, ge=1)


class ModelCapabilities(BaseModel):
    """Operator-maintained facts used to admit models into agent workflows."""

    tool_calling: Literal["full", "apply_patch_only", "none", "unknown"] = "unknown"
    # None means "not declared". A provider that returns one call per reply must
    # say False so Codex does not send parallel-call guidance it cannot honour.
    parallel_tool_calls: bool | None = None
    reasoning: bool | None = None
    vision: bool | None = None
    context_window: int | None = Field(default=None, ge=1)
    pricing_model: str | None = None


class CapabilityConfig(BaseModel):
    models: dict[str, ModelCapabilities] = Field(default_factory=dict)


class PricingConfig(BaseModel):
    currency: str = "USD"
    baseline_model: str = "gpt-6-astra"
    source_checked_at: str = "2026-10-08"
    models: dict[str, ModelPrice] = Field(
        default_factory=lambda: {
            # https://docs.x.ai/developers/pricing (checked 2026-11-01).
            # Token-rate equivalents; subscription allowance comes from billing telemetry.
            "grok-4.7": ModelPrice(
                input_per_million=2,
                cached_input_per_million=0.50,
                output_per_million=6,
                long_context_threshold_tokens=200_000,
                long_context_multiplier=2,
                long_context_threshold_inclusive=True,
            ),
            "grok-4.6": ModelPrice(
                input_per_million=2,
                cached_input_per_million=0.50,
                output_per_million=6,
                long_context_threshold_tokens=200_000,
                long_context_multiplier=2,
                long_context_threshold_inclusive=True,
            ),
            "grok-4.5": ModelPrice(
                input_per_million=2,
                cached_input_per_million=0.30,
                output_per_million=6,
                long_context_threshold_tokens=200_000,
                long_context_multiplier=2,
                long_context_threshold_inclusive=True,
            ),
            "gpt-5.6-luna": ModelPrice(
                input_per_million=0.20,
                cached_input_per_million=0.02,
                output_per_million=1.20,
            ),
            "gpt-5.6-terra": ModelPrice(
                input_per_million=2.00,
                cached_input_per_million=0.20,
                output_per_million=12.00,
            ),
            "gpt-5.6-sol": ModelPrice(
                input_per_million=4.00,
                cached_input_per_million=0.40,
                output_per_million=20.00,
            ),
            "gpt-6-luna": ModelPrice(
                input_per_million=0.10,
                cached_input_per_million=0.01,
                output_per_million=0.50,
            ),
            "gpt-6-sol": ModelPrice(
                input_per_million=2.00,
                cached_input_per_million=0.20,
                output_per_million=10.00,
            ),
            # https://developers.openai.com/api/docs/models/gpt-6.1-terra
            # Standard API rates, checked 2026-11-03; default 30-minute cache writes.
            "gpt-6.1-terra": ModelPrice(
                input_per_million=1.00,
                cached_input_per_million=0.05,
                cache_write_per_million=1.25,
                output_per_million=5.00,
                long_context_threshold_tokens=272_000,
                long_context_multiplier=2,
                long_context_output_multiplier=1.5,
            ),
            "gpt-6.1-sol": ModelPrice(
                input_per_million=2.00,
                cached_input_per_million=0.10,
                cache_write_per_million=2.50,
                output_per_million=10.00,
            ),
            "gpt-6-astra": ModelPrice(
                input_per_million=10.00,
                cached_input_per_million=1.00,
                cache_write_per_million=12.50,
                output_per_million=50.00,
            ),
            "deepseek-flash": ModelPrice(
                input_per_million=0.30,
                cached_input_per_million=0.006,
                output_per_million=1.20,
            ),
            "deepseek-v4-pro": ModelPrice(
                input_per_million=1.32,
                cached_input_per_million=0.044,
                output_per_million=3.96,
            ),
            # TypeSafe Jev 1.13 charges $0.042/MTok input; output is free.
            "jev-latest": ModelPrice(
                input_per_million=0.042,
                cached_input_per_million=0.042,
                output_per_million=0,
            ),
            "jev-preview": ModelPrice(
                input_per_million=0.042,
                cached_input_per_million=0.042,
                output_per_million=0,
            ),
            "jev-1.13.0": ModelPrice(
                input_per_million=0.042,
                cached_input_per_million=0.042,
                output_per_million=0,
            ),
            # Claude rates come from Anthropic's published pricing page
            # (platform.claude.com/docs/en/about-claude/pricing). `cache_write`
            # is the 5-minute cache-write rate; the 1-hour tier costs more.
            "claude-haiku-5-5": ModelPrice(
                input_per_million=0.10,
                cached_input_per_million=0.01,
                cache_write_per_million=0.125,
                cache_write_1h_per_million=0.20,
                output_per_million=0.50,
                long_context_threshold_tokens=100_000,
                long_context_multiplier=5,
            ),
            "claude-haiku-4-5-20251001": ModelPrice(
                input_per_million=1.00,
                cached_input_per_million=0.10,
                cache_write_per_million=1.25,
                cache_write_1h_per_million=2.00,
                output_per_million=5.00,
            ),
            "claude-sonnet-5": ModelPrice(
                input_per_million=2.00,
                cached_input_per_million=0.20,
                cache_write_per_million=2.50,
                cache_write_1h_per_million=4.00,
                output_per_million=10.00,
            ),
            "claude-sonnet-5-5": ModelPrice(
                input_per_million=2.00,
                cached_input_per_million=0.20,
                cache_write_per_million=2.50,
                cache_write_1h_per_million=4.00,
                output_per_million=10.00,
            ),
            "claude-sonnet-5-6": ModelPrice(
                input_per_million=2.00,
                cached_input_per_million=0.10,
                cache_write_per_million=2.50,
                cache_write_1h_per_million=4.00,
                output_per_million=10.00,
            ),
            "claude-fable-5-1": ModelPrice(
                input_per_million=10.00,
                cached_input_per_million=0.25,
                cache_write_per_million=12.50,
                cache_write_1h_per_million=20.00,
                output_per_million=50.00,
            ),
            # Fable 5.2 (platform.claude.com/docs/en/models/fable-5-2/overview):
            # 1M context at standard pricing, no long-context multiplier.
            "claude-fable-5-2": ModelPrice(
                input_per_million=8.00,
                cached_input_per_million=0.20,
                cache_write_per_million=10.00,
                cache_write_1h_per_million=16.00,
                output_per_million=40.00,
            ),
            "claude-opus-5": ModelPrice(
                input_per_million=5.00,
                cached_input_per_million=0.50,
                cache_write_per_million=6.25,
                cache_write_1h_per_million=10.00,
                output_per_million=25.00,
            ),
            "claude-opus-5-5": ModelPrice(
                input_per_million=4.00,
                cached_input_per_million=0.20,
                cache_write_per_million=5.00,
                cache_write_1h_per_million=8.00,
                output_per_million=20.00,
            ),
            "claude-opus-5-6": ModelPrice(
                input_per_million=4.00,
                cached_input_per_million=0.20,
                cache_write_per_million=5.00,
                cache_write_1h_per_million=8.00,
                output_per_million=20.00,
            ),
            # Gemini Developer API, Standard tier (ai.google.dev/gemini-api/docs/pricing,
            # checked 2026-11-26). Family keys cover every version the tier discovery
            # picks; dated changes encode the published promotional end dates.
            "gemini-pro": ModelPrice(
                input_per_million=2.00,
                cached_input_per_million=0.10,
                output_per_million=10.00,
                scheduled=[
                    PriceChange(
                        effective_from=datetime.date(2026, 12, 1),
                        input_per_million=4.00,
                        cached_input_per_million=0.20,
                        output_per_million=20.00,
                    )
                ],
            ),
            "gemini-flash": ModelPrice(
                input_per_million=0.75,
                cached_input_per_million=0.075,
                output_per_million=3.75,
                scheduled=[
                    PriceChange(
                        effective_from=datetime.date(2027, 1, 1),
                        input_per_million=1.50,
                        cached_input_per_million=0.15,
                        output_per_million=7.50,
                    )
                ],
            ),
            "gemini-flash-lite": ModelPrice(
                input_per_million=0.30,
                cached_input_per_million=0.03,
                output_per_million=2.50,
            ),
            # Superseded models keep their own rates for historical audit rows.
            "gemini-2.5-pro": ModelPrice(
                input_per_million=1.25,
                cached_input_per_million=0.125,
                output_per_million=10.00,
                long_context_threshold_tokens=200_000,
                long_context_multiplier=2,
                long_context_output_multiplier=1.5,
            ),
            "gemini-2.5-flash": ModelPrice(
                input_per_million=0.30,
                cached_input_per_million=0.03,
                output_per_million=2.50,
            ),
            "gemini-2.5-flash-lite": ModelPrice(
                input_per_million=0.10,
                cached_input_per_million=0.025,
                output_per_million=0.40,
            ),
        }
    )
    aliases: dict[str, str] = Field(default_factory=dict)
    # Model ID to published price key, for providers that bill a whole family at
    # one rate. Kept apart from `aliases`, which also drives Codex catalog
    # metadata and therefore needs a real catalog model as its target.
    families: dict[str, str] = Field(default_factory=dict)


class SharedServerConfig(BaseModel):
    """Opt in to one routed session owner for terminal and mobile clients."""

    enabled: bool = False
    startup_config: list[str] = Field(default_factory=list)
    analytics_default_enabled: bool = False


class ZellijNamespaceConfig(BaseModel):
    """Local project identity rules for one Zellij workspace namespace."""

    project_roots: list[str] = Field(default_factory=list)
    git_remotes: list[str] = Field(default_factory=list)


class ZellijConfig(BaseModel):
    """Names and project rules used to sort and filter shared terminal sessions."""

    default_namespace: str = "Private"
    namespaces: dict[str, ZellijNamespaceConfig] = Field(
        default_factory=lambda: {
            "Markster": ZellijNamespaceConfig(),
            "Private": ZellijNamespaceConfig(),
        }
    )

    @field_validator("default_namespace")
    @classmethod
    def valid_default_namespace(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,31}", value):
            raise ValueError("namespace names must be 1-32 letters, digits, spaces, dots, _ or -")
        return value

    @field_validator("namespaces")
    @classmethod
    def valid_namespace_names(cls, value: dict[str, ZellijNamespaceConfig]):
        seen = set()
        normalized = {}
        for name, namespace in value.items():
            name = name.strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,31}", name):
                raise ValueError(
                    "namespace names must be 1-32 letters, digits, spaces, dots, _ or -"
                )
            if name.casefold() in seen:
                raise ValueError("namespace names must be unique without regard to case")
            seen.add(name.casefold())
            normalized[name] = namespace
        return normalized


class AppConfig(BaseModel):
    preset: str = "balanced"
    enabled: bool = False
    launch_config: str | None = None
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    providers: dict[str, ProviderConfig]
    backends: dict[str, ExecutionBackendConfig] = Field(default_factory=dict)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    audit: AuditConfig = Field(default_factory=AuditConfig)
    ui: UIConfig = Field(default_factory=UIConfig)
    capacity: CapacityConfig = Field(default_factory=CapacityConfig)
    claude_subscriptions: ClaudeSubscriptionsConfig = Field(
        default_factory=ClaudeSubscriptionsConfig
    )
    claude_cache: ClaudeCacheConfig = Field(default_factory=ClaudeCacheConfig)
    pricing: PricingConfig = Field(default_factory=PricingConfig)
    capabilities: CapabilityConfig = Field(default_factory=CapabilityConfig)
    shared_server: SharedServerConfig = Field(default_factory=SharedServerConfig)
    zellij: ZellijConfig = Field(default_factory=ZellijConfig)


def default_config() -> AppConfig:
    gpt_tiers = {
        "fast": ModelTarget(model="gpt-6-luna", reasoning_effort="xhigh"),
        "normal": ModelTarget(model="gpt-6-luna", reasoning_effort="xhigh"),
        "smart": ModelTarget(model="gpt-6.2-sol", reasoning_effort="high"),
        "max": ModelTarget(model="gpt-6.2-astra", reasoning_effort="xhigh"),
    }
    config = AppConfig(
        providers={
            "codex": ProviderConfig(tiers=dict(gpt_tiers)),
            "claude": ProviderConfig(
                enabled=False,
                tiers={
                    "fast": ModelTarget(model="haiku", reasoning_effort="low"),
                    "normal": ModelTarget(model="sonnet"),
                    "smart": ModelTarget(model="sonnet", reasoning_effort="high"),
                    "max": ModelTarget(model="opus"),
                },
            ),
        },
        backends={
            "gpt": ExecutionBackendConfig(
                enabled=True,
                codex_provider="openai",
                display_name="ChatGPT subscription",
                fallback_backend="azure",
                tiers=gpt_tiers,
            ),
            "azure": ExecutionBackendConfig(
                codex_provider="agentroute-azure",
                display_name="Azure OpenAI API",
                api_key_env="AZURE_OPENAI_API_KEY",
                api_key_header="api-key",
                fallback_backend="deepseek",
                tiers={
                    "fast": ModelTarget(model="gpt-5-mini", reasoning_effort="low"),
                    "normal": ModelTarget(model="gpt-5", reasoning_effort="medium"),
                    "smart": ModelTarget(model="gpt-5", reasoning_effort="high"),
                    "max": ModelTarget(model="gpt-5", reasoning_effort="high"),
                },
            ),
            "deepseek": ExecutionBackendConfig(
                codex_provider="agentroute-deepseek",
                display_name="DeepSeek API",
                base_url="https://api.deepseek.com",
                api_key_env="DEEPSEEK_API_KEY",
                tool_compatibility="functions_and_apply_patch",
                fallback_backend="gpt",
                tiers={
                    "fast": ModelTarget(model="deepseek-flash", reasoning_effort="low"),
                    "normal": ModelTarget(model="deepseek-flash", reasoning_effort="medium"),
                    "smart": ModelTarget(model="deepseek-flash", reasoning_effort="high"),
                    "max": ModelTarget(model="deepseek-flash", reasoning_effort="max"),
                },
            ),
        },
    )
    config.capabilities.models = {
        "claude-haiku-5-5": ModelCapabilities(
            tool_calling="apply_patch_only",
            reasoning=True,
            vision=True,
            context_window=1_000_000,
            pricing_model="claude-haiku-5-5",
        ),
        "gpt-5.6-luna": ModelCapabilities(
            tool_calling="full",
            reasoning=True,
            vision=True,
            pricing_model="gpt-5.6-luna",
        ),
        "gpt-5.6-terra": ModelCapabilities(
            tool_calling="full",
            reasoning=True,
            vision=True,
            pricing_model="gpt-5.6-terra",
        ),
        "gpt-5.6-sol": ModelCapabilities(
            tool_calling="full",
            reasoning=True,
            vision=True,
            pricing_model="gpt-5.6-sol",
        ),
        "gpt-6-luna": ModelCapabilities(
            tool_calling="full",
            reasoning=True,
            vision=True,
            pricing_model="gpt-6-luna",
        ),
        "gpt-6-sol": ModelCapabilities(
            tool_calling="full",
            reasoning=True,
            vision=True,
            pricing_model="gpt-6-sol",
        ),
        "gpt-6.1-sol": ModelCapabilities(
            tool_calling="full",
            reasoning=True,
            vision=True,
            context_window=872_000,
            pricing_model="gpt-6.1-sol",
        ),
        "gpt-6-astra": ModelCapabilities(
            tool_calling="full",
            reasoning=True,
            vision=True,
            pricing_model="gpt-6-astra",
        ),
        "deepseek-flash": ModelCapabilities(
            tool_calling="apply_patch_only",
            reasoning=True,
            vision=True,
            context_window=1_048_576,
            pricing_model="deepseek-flash",
        ),
        "deepseek-v4-pro": ModelCapabilities(
            tool_calling="none",
            reasoning=True,
            vision=False,
            context_window=1_048_576,
            pricing_model="deepseek-v4-pro",
        ),
    }
    for model in ("gpt-6.2-sol", "gpt-6.2-astra"):
        config.capabilities.models[model] = ModelCapabilities(
            tool_calling="full",
            reasoning=True,
            vision=True,
            context_window=872_000,
            pricing_model=model,
        )
    config.capacity.profiles["default"] = SubscriptionProfileConfig(priority=0)
    for model in MODERN_CLAUDE_MODELS:
        config.capabilities.models.setdefault(
            model,
            ModelCapabilities(
                tool_calling="apply_patch_only",
                reasoning=True,
                context_window=1_000_000,
                pricing_model=model,
            ),
        )
    config.capacity.active_profile = "default"
    merge_default_yolo_targets(config)
    return config


# Published Gemini price keys. An alias pointing at one of these cannot resolve
# to catalog metadata, so it belongs in `pricing.families` instead.
GEMINI_PRICE_KEYS = frozenset({"gemini-pro", "gemini-flash", "gemini-flash-lite"})


def repair_price_families(config: AppConfig) -> list[str]:
    """Move Gemini price keys out of `aliases`, which drives catalog metadata.

    An earlier build recorded `gemini-<version>` as an alias of its price key.
    Because `aliases` also supplies catalog descriptors, provider sync then
    failed with "catalog has no metadata". Repair the saved config on load so an
    existing install heals without hand editing.
    """
    moved: list[str] = []
    for alias, target in list(config.pricing.aliases.items()):
        if alias.startswith("gemini-") and target in GEMINI_PRICE_KEYS:
            config.pricing.aliases.pop(alias)
            config.pricing.families.setdefault(alias, target)
            moved.append(alias)
    return moved


RETIRED_BACKENDS: frozenset[str] = frozenset({"antigravity"})


def retire_backends(config: AppConfig) -> list[str]:
    """Drop backends whose provider was removed from AgentRoute.

    A saved config can still name the retired Antigravity (`agy`) backend. Left
    in place it would keep emitting a dead provider block and remain selectable
    as a route target, so the entry, its models and every reference to it are
    removed together.
    """
    removed: list[str] = []
    for name in sorted(RETIRED_BACKENDS):
        backend = config.backends.pop(name, None)
        if backend is None:
            continue
        removed.append(name)
        for target in [*backend.tiers.values(), *backend.models.values()]:
            config.capabilities.models.pop(target.model, None)
            config.pricing.aliases.pop(target.model, None)
        if config.routing.progress_review_backend == name:
            config.routing.progress_review_backend = None
        if config.capacity.default_fallback_backend == name:
            config.capacity.default_fallback_backend = None
        for other in config.backends.values():
            if other.fallback_backend == name:
                other.fallback_backend = None
    if removed:
        for tier, name in list(config.routing.backend_by_tier.items()):
            if name in RETIRED_BACKENDS:
                config.routing.backend_by_tier[tier] = "gpt"
    return removed


# Bundled YOLO targets: backend -> (Codex provider identity, model, router effort,
# context window). Router effort `ultra` is the existing spelling for the highest GPT
# effort, and the Claude bridge translates `ultra` to Anthropic `max`. Grok has no
# effort above xhigh. GPT and Azure have no bundled model: they reuse the Astra model
# or deployment their MAX already names. Other backends (Gemini, DeepSeek, local,
# custom) get no mapping; an omitted mapping means that backend cannot serve YOLO.
# Grok subscription models accept 500,000 prompt tokens. Codex counts fewer tokens than Grok for
# the same history (about 11% in one measured session) and compacts at 95% of this window, so
# the catalog window leaves headroom.
GROK_SUBSCRIPTION_CONTEXT_WINDOW = 450_000
_GROK_PREVIOUS_CONTEXT_WINDOW = 256_000
BUNDLED_YOLO_TARGETS: dict[str, tuple[str, str | None, str, int | None]] = {
    "gpt": ("openai", None, "ultra", None),
    "azure": ("agentroute-azure", None, "ultra", None),
    "claude": ("agentroute-claude", "claude-fable-5-2", "ultra", None),
    "fable": ("agentroute-claude-fable", "claude-fable-5-2", "ultra", None),
    "grok": ("agentroute-grok", "grok-4.7", "xhigh", GROK_SUBSCRIPTION_CONTEXT_WINDOW),
}
_ASTRA = re.compile(r"(?:^|[-_/])astra(?:$|[-_/])", re.I)
AZURE_ASTRA_MAX_MODELS = frozenset({"gpt-6-astra", "dev-gpt-6-astra", "gpt-6.2-astra"})


def bundled_yolo_target(name: str, backend: ExecutionBackendConfig) -> ModelTarget | None:
    """Return the bundled YOLO target for a recognised backend, if any.

    GPT and Azure reuse the exact Astra model or deployment name their MAX target
    already uses (for example ``gpt-6-astra`` or ``dev-gpt-6-astra``) at a raised
    effort. When MAX is not an Astra model, YOLO stays unmapped (unavailable).
    """
    spec = BUNDLED_YOLO_TARGETS.get(name)
    if spec is None or backend.codex_provider != spec[0]:
        return None
    _, model, effort, context_window = spec
    if model is None:
        configured_max = backend.tiers.get(str(Tier.MAX))
        if configured_max is None or not _ASTRA.search(configured_max.model):
            return None
        model = configured_max.model
        context_window = configured_max.context_window
        if name == "azure" and model in AZURE_ASTRA_MAX_MODELS:
            effort = "max"
    return ModelTarget(model=model, reasoning_effort=effort, context_window=context_window)


def merge_default_yolo_targets(config: AppConfig) -> list[str]:
    """Add bundled YOLO targets in memory without changing any existing mapping."""
    added: list[str] = []
    for name in BUNDLED_YOLO_TARGETS:
        backend = config.backends.get(name)
        if backend is None or str(Tier.YOLO) in backend.tiers:
            continue
        target = bundled_yolo_target(name, backend)
        if target is not None:
            backend.tiers[str(Tier.YOLO)] = target
            backend._bundled_yolo = target.model_copy()
            added.append(name)
    return added


def _with_default_backends(config: AppConfig) -> AppConfig:
    """Add backend defaults and migrate former bundled GPT SMART/MAX targets."""
    defaults = default_config()
    repair_price_families(config)
    retire_backends(config)
    # The normal Codex credential is deliberately an implicit account.  Keep it
    # available for old installations instead of forcing users to move or copy
    # ~/.codex/auth.json before capacity routing can begin.
    config.capacity.profiles.setdefault("default", SubscriptionProfileConfig(priority=0))
    if config.capacity.active_profile is None:
        config.capacity.active_profile = "default"
    if not config.backends:
        # Copy: YOLO merged into the GPT backend must not leak into providers.codex.
        defaults.backends["gpt"].tiers = dict(config.providers["codex"].tiers)
        defaults.backends["gpt"]._bundled_yolo = None
        config.backends = defaults.backends
    else:
        for name, backend in defaults.backends.items():
            config.backends.setdefault(name, backend)
            configured = config.backends[name]
            if configured.tool_compatibility is None:
                configured.tool_compatibility = backend.tool_compatibility
    merge_default_yolo_targets(config)
    for name in ("grok", "grok-api"):
        backend = config.backends.get(name)
        if backend is None or backend.codex_provider != f"agentroute-{name}":
            continue
        if backend.tool_compatibility in {
            "functions_and_apply_patch",
            "functions_and_apply_patch_preserve_reasoning",
        }:
            backend.tool_compatibility = "full"
        if backend.tool_compatibility != "full":
            continue
        for target in (*backend.tiers.values(), *backend.models.values()):
            capabilities = config.capabilities.models.get(target.model)
            if capabilities is not None and capabilities.tool_calling == "apply_patch_only":
                capabilities.tool_calling = "full"
    # Raise the original conservative Grok subscription window. Only entries still at that
    # exact value change, so an operator-chosen window other than 256,000 survives.
    subscription = config.backends.get("grok")
    if subscription is not None and subscription.codex_provider == "agentroute-grok":
        for target in (*subscription.tiers.values(), *subscription.models.values()):
            if target.context_window == _GROK_PREVIOUS_CONTEXT_WINDOW:
                target.context_window = GROK_SUBSCRIPTION_CONTEXT_WINDOW
        for model in ("grok-4.7-build-fast", "grok-4.7", "grok-4.6", "grok-4.5"):
            capabilities = config.capabilities.models.get(model)
            if capabilities is not None and capabilities.context_window == (
                _GROK_PREVIOUS_CONTEXT_WINDOW
            ):
                capabilities.context_window = GROK_SUBSCRIPTION_CONTEXT_WINDOW
    # Hooks reload configuration inside already-running Codex processes. Those
    # processes retain their startup model catalog, so silently upgrading an
    # existing target can select a model with fallback metadata (small context,
    # eager tools) and cause repeated compaction. New installs get current
    # defaults; existing model selections change only through an explicit update.
    deepseek = config.backends.get("deepseek")
    if deepseek:
        legacy_models = {"deepseek-chat", "deepseek-reasoner"}
        previous_bundled_models = {
            "fast": "deepseek-flash",
            "normal": "deepseek-flash",
            "smart": "deepseek-v4-pro",
            "max": "deepseek-v4-pro",
        }
        uses_previous_bundled_defaults = all(
            deepseek.tiers.get(tier) and deepseek.tiers[tier].model == model
            for tier, model in previous_bundled_models.items()
        )
        if (
            any(target.model in legacy_models for target in deepseek.tiers.values())
            or uses_previous_bundled_defaults
        ):
            deepseek.tiers = defaults.backends["deepseek"].tiers
        fast_target = deepseek.tiers.get("fast")
        if (
            fast_target
            and fast_target.model == "deepseek-flash"
            and fast_target.reasoning_effort == "none"
        ):
            fast_target.reasoning_effort = "low"
    for model, price in defaults.pricing.models.items():
        config.pricing.models.setdefault(model, price)
    # Upgrade exact defaults written by the unreleased Grok integration, retaining
    # operator-supplied prices and threshold choices.
    for model in ("grok-4.7", "grok-4.6", "grok-4.5"):
        current = defaults.pricing.models[model]
        previous = current.model_copy(update={"long_context_threshold_inclusive": False})
        if config.pricing.models.get(model) == previous:
            config.pricing.models[model] = current
    previous_fast = ModelPrice(
        input_per_million=4,
        cached_input_per_million=1,
        output_per_million=12,
        long_context_threshold_tokens=200_000,
        long_context_multiplier=1.5,
    )
    if config.pricing.models.get("grok-4.7-build-fast") == previous_fast:
        del config.pricing.models["grok-4.7-build-fast"]
    for backend in config.backends.values():
        for target in backend.tiers.values():
            canonical = target.model.removeprefix("dev-")
            if target.model not in config.pricing.models and canonical in config.pricing.models:
                config.pricing.aliases.setdefault(target.model, canonical)
    # Older AgentRoute releases recorded the original DeepSeek Flash limit.
    # Upgrade only untouched bundled entries so operator overrides survive.
    previous_deepseek_capabilities = {
        "deepseek-flash": ModelCapabilities(
            tool_calling="apply_patch_only",
            reasoning=True,
            vision=False,
            context_window=128_000,
            pricing_model="deepseek-flash",
        ),
        "deepseek-v4-pro": ModelCapabilities(
            tool_calling="none",
            reasoning=True,
            vision=False,
            pricing_model="deepseek-v4-pro",
        ),
    }
    for model, previous in previous_deepseek_capabilities.items():
        if config.capabilities.models.get(model) == previous:
            config.capabilities.models[model] = defaults.capabilities.models[model]
    previous_gpt_context = ModelCapabilities(
        tool_calling="full",
        reasoning=True,
        vision=True,
        context_window=1_050_000,
        pricing_model="gpt-6.1-sol",
    )
    if config.capabilities.models.get("gpt-6.1-sol") == previous_gpt_context:
        config.capabilities.models["gpt-6.1-sol"] = defaults.capabilities.models["gpt-6.1-sol"]
    for model, capabilities in defaults.capabilities.models.items():
        config.capabilities.models.setdefault(model, capabilities)
    previous_flash_price = ModelPrice(
        input_per_million=0.14,
        cached_input_per_million=0.0028,
        output_per_million=0.28,
    )
    if config.pricing.models.get("deepseek-flash") == previous_flash_price:
        config.pricing.models["deepseek-flash"] = defaults.pricing.models["deepseek-flash"]
        config.pricing.source_checked_at = defaults.pricing.source_checked_at
    previous_pro_price = ModelPrice(
        input_per_million=0.435,
        cached_input_per_million=0.003625,
        output_per_million=0.87,
    )
    if config.pricing.models.get("deepseek-v4-pro") == previous_pro_price:
        config.pricing.models["deepseek-v4-pro"] = defaults.pricing.models["deepseek-v4-pro"]
        config.pricing.source_checked_at = defaults.pricing.source_checked_at
    return config


def model_capabilities(config: AppConfig, backend_name: str, model: str) -> ModelCapabilities:
    """Resolve configured model facts, falling back to conservative backend facts."""
    configured = config.capabilities.models.get(model)
    if configured is not None:
        return configured
    canonical = model.removeprefix("dev-")
    configured = config.capabilities.models.get(canonical)
    if configured is not None:
        return configured.model_copy(update={"pricing_model": canonical})
    backend = config.backends[backend_name]
    tool_calling = (
        "apply_patch_only"
        if backend.tool_compatibility
        in {
            "functions_and_apply_patch",
            "functions_and_apply_patch_preserve_reasoning",
        }
        else "full"
        if (
            backend.tool_compatibility == "full"
            or backend_name == "gpt"
            or backend.codex_provider.startswith("agentroute-azure")
        )
        else "unknown"
    )
    return ModelCapabilities(
        tool_calling=tool_calling,
        pricing_model=model if model in config.pricing.models else None,
    )


def config_path() -> Path:
    override = os.environ.get("AGENTROUTE_CONFIG")
    if override:
        return Path(override).expanduser()
    return agentroute_home() / "config.yaml"


def data_dir() -> Path:
    override = os.environ.get("AGENTROUTE_DATA_DIR")
    if override:
        return Path(override).expanduser()
    return agentroute_home()


def agentroute_home() -> Path:
    override = os.environ.get("AGENTROUTE_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".agentroute"


def codex_home() -> Path:
    """Return the one canonical Codex state directory for this process."""
    return Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()


def load_config(path: Path | None = None) -> AppConfig:
    explicit = path is not None
    path = path or config_path()
    if not path.exists():
        config = default_config()
    else:
        config = _with_default_backends(
            AppConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        )
    if not explicit:
        from .fleet import worker_overlay

        config = worker_overlay(config)
    return config


def save_config(config: AppConfig, path: Path | None = None) -> Path:
    if (path is None or path == config_path()) and (
        agentroute_home() / "fleet" / "worker.json"
    ).exists():
        raise ValueError(
            "This worker's settings are managed by sync; "
            "edit worker-local overrides with sync trust"
        )
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = config.model_dump(mode="json", exclude_none=True)
    # Bundled YOLO targets live in memory only; persist an entry only when the
    # operator configured or changed it.
    for name, backend in config.backends.items():
        bundled = backend._bundled_yolo
        if bundled is not None and backend.tiers.get(str(Tier.YOLO)) == bundled:
            payload["backends"][name]["tiers"].pop(str(Tier.YOLO), None)
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return path
