import os
import time
from datetime import datetime, timezone

import pytest

from agentroute.capacity import fallback_chain, local_time_description, subscription_state
from agentroute.config import default_config
from agentroute.models import ReasonCode, RouteContext
from agentroute.router import Router


def enabled_config():
    config = default_config()
    config.capacity.enabled = True
    return config


def test_authoritative_false_overrides_sparse_quota_data():
    state = subscription_state(
        enabled_config(),
        {"ordinaryUsageAllowed": False, "rateLimits": {"primary": {"usedPercent": 2}}},
        "private-account",
    )

    assert state.status == "exhausted"
    assert state.trigger == "subscription"


def test_warning_and_recovery_hysteresis_are_explicit():
    config = enabled_config()
    warning = subscription_state(config, {"primary": {"usedPercent": 90}})
    held = subscription_state(
        config, {"primary": {"usedPercent": 80}}, recovery_hold=True
    )

    assert warning.status == "warning"
    assert warning.detail == "subscription 90% used / 10% remaining"
    assert held.status == "exhausted"
    assert held.trigger == "subscription_recovery"


def test_subscription_usage_reports_used_and_remaining_percentages():
    state = subscription_state(enabled_config(), {"primary": {"usedPercent": 62}})

    assert state.status == "healthy"
    assert state.detail == "subscription 62% used / 38% remaining"


def test_reset_description_uses_the_local_timezone(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("changing the process timezone requires time.tzset")
    prior_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        expected = datetime.fromisoformat("2026-09-26T22:00:00+00:00")
        assert local_time_description("2026-09-26T22:00:00Z") == expected.astimezone().strftime(
            "%Y-%m-%d %H:%M %Z"
        )
    finally:
        if prior_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", prior_tz)
        time.tzset()


def test_fallback_ring_is_bounded_and_deduplicated():
    config = enabled_config()

    assert fallback_chain(config, "gpt") == ["azure", "deepseek"]


def test_budget_exhaustion_uses_next_ready_backend(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = enabled_config()
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["gpt"].daily_budget_usd = 1  # ignored: subscription is authoritative
    config.backends["azure"].daily_budget_usd = 1

    decision = Router(config).route(
        RouteContext(
            session_id="capacity-test",
            latest_prompt="check status",
            backend_daily_spend={"azure": 1},
        )
    )

    # GPT has unknown subscription telemetry so it remains valid; make Azure explicit to
    # demonstrate budget failover is guarded rather than silently selecting an over-budget API.
    explicit = Router(config).route(
        RouteContext(
            session_id="capacity-test-2",
            latest_prompt="@azure check status",
            backend_daily_spend={"azure": 1},
        )
    )
    assert decision.capacity_blocked is False
    assert explicit.capacity_blocked is True
    assert ReasonCode.CAPACITY_BLOCKED in explicit.reason_codes


def test_automatic_subscription_failover_strips_provider_state(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = enabled_config()
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"

    decision = Router(config).route(
        RouteContext(
            session_id="capacity-test",
            latest_prompt="check status",
            current_model_provider="openai",
            rate_limits={"ordinary_usage_allowed": False},
        )
    )

    assert decision.backend == "azure"
    assert decision.capacity_status == "fallback"
    assert ReasonCode.CAPACITY_FALLBACK in decision.reason_codes


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("limit_id", ["claude", "deepseek"])
def test_foreign_limits_do_not_exhaust_chatgpt_capacity(nested, limit_id):
    limits = {
        "limit_id": limit_id,
        "primary": {"used_percent": 100},
        "spend_control_reached": True,
        "rate_limit_reached_type": "rate_limit_reached",
    }
    snapshot = {"rateLimits": limits} if nested else limits
    state = subscription_state(enabled_config(), snapshot)

    assert state.status == "unknown"
    assert state.available
    assert state.used_percent is None


def test_foreign_limits_preserve_independent_chatgpt_account_lock():
    state = subscription_state(enabled_config(), {
        "ordinaryUsageAllowed": False,
        "rateLimits": {"limitId": "claude", "primary": {"usedPercent": 100}},
    })

    assert state.status == "exhausted"
    assert state.used_percent is None


@pytest.mark.parametrize("limit_id", [None, "codex", "codex_other", "codex-other"])
def test_chatgpt_limit_families_still_enforce_exhaustion(limit_id):
    state = subscription_state(enabled_config(), {
        "limit_id": limit_id,
        "primary": {"usedPercent": 100},
    })

    assert state.status == "exhausted"
    assert state.used_percent == 100



def test_month_spend_query_preserves_utc_boundaries_and_late_usage(tmp_path):
    from agentroute.audit import AuditStore
    from agentroute.capacity import backend_spend
    from agentroute.models import RouteContext, Tier
    from agentroute.router import Router

    now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    config = default_config()
    store = AuditStore(tmp_path / "audit.db")
    decision = Router(config).route(
        RouteContext(session_id="spend", latest_prompt="@normal check status")
    )
    cases = [
        ("2026-10-25T00:00:00+00:00", now.isoformat()),
        ("2026-11-30T23:30:00-01:00", now.isoformat()),
        ("2026-12-01T00:30:00+01:00", now.isoformat()),
        ("2026-12-01T00:00:00+00:00", None),
        ("2026-12-31T23:30:00+00:00", now.isoformat()),
        ("2027-01-01T00:30:00+01:00", now.isoformat()),
        ("2027-01-04T00:00:00+00:00", now.isoformat()),
    ]
    for created_at, usage_recorded_at in cases:
        row_id = store.record(decision, Tier.NORMAL)
        with store.connection() as connection:
            connection.execute(
                "UPDATE routing_decisions SET created_at = ?, usage_recorded_at = ?, "
                "answer_model = 'claude-haiku-5-5', answer_input_tokens = 1000000, "
                "answer_cached_input_tokens = 0, answer_cache_write_input_tokens = 0, "
                "answer_output_tokens = 0 WHERE id = ?",
                (created_at, usage_recorded_at, row_id),
            )

    rows = store.spend_rows(now)
    assert [row["created_at"] for row in rows] == [cases[i][0] for i in (1, 2, 4, 5)]
    expected = backend_spend(store.rows_since(), config, now=now)
    assert backend_spend(rows, config, now=now) == expected
    daily, monthly = expected
    assert 0 < daily[decision.backend] < monthly[decision.backend]
