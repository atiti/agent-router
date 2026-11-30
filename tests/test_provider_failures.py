import json
import time

from agentroute.config import default_config
from agentroute.models import RouteContext
from agentroute.provider_failures import failed_since, record, safe_error_code
from agentroute.router import Router


def test_safe_error_code_keeps_only_a_short_machine_code():
    assert safe_error_code(b'{"error": {"code": "quota_exceeded", "message": "your prompt"}}') == (
        "quota_exceeded"
    )
    assert safe_error_code('{"error": {"type": "rate_limit_error"}}') == "rate_limit_error"
    assert safe_error_code(b'{"error": {"code": "has spaces and text"}}') is None
    assert safe_error_code(b"not json") is None
    assert safe_error_code(None) is None


def test_failure_is_visible_only_to_turns_that_started_before_it(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    now = time.time()
    record("grok", 422, "invalid_request", now=now)
    assert failed_since("grok", now - 5, now=now + 1)["status"] == 422
    assert failed_since("grok", now + 5, now=now + 10) is None
    assert failed_since("claude", now - 5, now=now + 1) is None
    stored = json.loads((tmp_path / "state" / "provider-failures.json").read_text())
    assert set(stored["grok"]) == {"at", "status", "code"}


def test_record_never_raises_when_state_is_unwritable(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("AGENTROUTE_HOME", str(blocker))
    record("grok", 500)


def test_retry_after_a_provider_failure_falls_back_to_another_provider(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    decision = Router(config).route(
        RouteContext(
            session_id="failed-provider",
            latest_prompt="check status",
            failed_backends={"gpt": "HTTP 422"},
        )
    )
    assert decision.backend == "azure"
    assert decision.capacity_status == "fallback"
    assert "failed the previous turn" in decision.capacity_detail


def test_session_preference_does_not_block_the_fallback(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    decision = Router(config).route(
        RouteContext(
            session_id="failed-sticky",
            latest_prompt="check status",
            sticky_backend="gpt",
            failed_backends={"gpt": "HTTP 422"},
        )
    )
    assert decision.backend == "azure"
    assert decision.capacity_blocked is False


def test_explicit_provider_in_the_prompt_is_retried_not_blocked(monkeypatch):
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    decision = Router(config).route(
        RouteContext(
            session_id="failed-pinned",
            latest_prompt="@gpt check status",
            failed_backends={"gpt": "HTTP 422"},
        )
    )
    assert decision.backend == "gpt"
    assert decision.capacity_blocked is False
