from unittest.mock import Mock

import pytest

from agentroute.classifier import ClassifierResult
from agentroute.config import default_config
from agentroute.models import ReasonCode, RouteContext, Tier
from agentroute.router import Router


@pytest.fixture
def config(monkeypatch):
    config = default_config()
    config.enabled = True
    config.routing.mode = "llm"
    config.routing.classifier.enabled = True
    config.routing.classifier.transport = "codex_subscription"
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.invalid/v1"
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    return config


def classify(confidence=0.9):
    return Mock(return_value=ClassifierResult(
        tier=Tier.SMART, confidence=confidence, task_type="debugging", reason="Check timing"
    ))


@pytest.mark.parametrize("context", [
    {"latest_prompt": "@azure inspect the queue"},
    {"sticky_backend": "azure"},
    {"route_scope": "subagent", "requested_backend": "azure"},
    {"explicit_backend": "azure", "latest_prompt": "continue", "task_definition": "Check timing"},
])
def test_pinned_route_skips_other_subscription(config, context):
    config.routing.classifier.respect_provider_pin = True
    router = Router(config)
    call = router.classifier.classify = classify()
    context.setdefault("latest_prompt", "Inspect the queue")
    decision = router.route(RouteContext(session_id="example", **context))
    call.assert_not_called()
    assert decision.backend == "azure"
    assert decision.classifier_status == "skipped"
    assert decision.classification_source == "heuristic"
    assert ReasonCode.SUBSCRIPTION_CLASSIFIER_SKIPPED in decision.reason_codes
    assert not decision.previous_context_sent


@pytest.mark.parametrize(("opt_in", "transport", "context"), [
    (False, "codex_subscription", {"sticky_backend": "azure"}),
    (True, "openai_compatible", {"sticky_backend": "azure"}),
    (True, "codex_subscription", {"sticky_backend": "gpt"}),
    (True, "codex_subscription", {"sticky_backend": "azure", "latest_prompt": "@gpt inspect"}),
    (True, "codex_subscription", {"route_scope": "subagent", "inherited_backend": "azure"}),
    (True, "codex_subscription", {"sticky_backend": "azure", "latest_prompt": "@auto inspect"}),
    (True, "codex_subscription", {}),
])
def test_independent_classification_unchanged(config, opt_in, transport, context):
    config.routing.classifier.transport = transport
    if opt_in:
        config.routing.classifier.respect_provider_pin = True
    router = Router(config)
    call = router.classifier.classify = classify()
    context.setdefault("latest_prompt", "Inspect the queue")
    decision = router.route(RouteContext(session_id="example", **context))
    call.assert_called_once()
    assert ReasonCode.SUBSCRIPTION_CLASSIFIER_SKIPPED not in decision.reason_codes


@pytest.mark.parametrize(("confidence", "backend", "expected_calls"), [
    (0.3, "azure", 0),
    (0.9, "azure", 0),
    (0.3, "gpt", 1),
])
def test_jev_respects_pin_on_fallback(config, confidence, backend, expected_calls):
    config.routing.classifier.respect_provider_pin = True
    config.routing.classifier.engine = "jev"
    router = Router(config)
    primary = router.classifier.classify = classify(confidence)
    fallback = router.fallback_classifier.classify = classify()
    decision = router.route(RouteContext(
        session_id="example", latest_prompt="Inspect the queue", sticky_backend=backend
    ))
    primary.assert_called_once()
    assert fallback.call_count == expected_calls
    assert decision.selection_receipt["jev_first_pass"]["confidence"] == confidence
    skipped = ReasonCode.SUBSCRIPTION_CLASSIFIER_SKIPPED in decision.reason_codes
    assert skipped == (confidence == 0.3 and backend == "azure")
    if skipped:
        assert decision.classification_source == "heuristic_jev_low_confidence"


def test_manual_tier_never_records_an_extra_classifier_skip(config):
    config.routing.classifier.respect_provider_pin = True
    router = Router(config)
    call = router.classifier.classify = classify()
    decision = router.route(RouteContext(
        session_id="example", latest_prompt="@azure @smart check the queue"
    ))
    call.assert_not_called()
    assert ReasonCode.SUBSCRIPTION_CLASSIFIER_SKIPPED not in decision.reason_codes


def test_provider_pin_compares_the_configured_subscription_backend(config):
    config.routing.classifier.respect_provider_pin = True
    config.routing.classifier.backend = "grok"
    router = Router(config)
    call = router.classifier.classify = classify()
    decision = router.route(RouteContext(session_id="example", latest_prompt="@gpt check this"))
    call.assert_not_called()
    assert ReasonCode.SUBSCRIPTION_CLASSIFIER_SKIPPED in decision.reason_codes
