import json
import time

from agentroute.config import default_config
from agentroute.models import RouteContext
from agentroute.provider_failures import (
    context_overflow,
    failed_since,
    record,
    request_shape,
    safe_error_code,
    safe_error_detail,
)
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


def test_error_detail_names_the_rejected_field_and_redacts_secrets():
    body = json.dumps(
        {"detail": [{"loc": ["body", "input", 12, "type"], "msg": "unknown item type"}]}
    )
    assert safe_error_detail(body) == "input.12.type: unknown item type"
    leaked = '{"error": {"message": "bad key sk-abcdefghijkl1234 and Bearer tok123"}}'
    detail = safe_error_detail(leaked)
    assert "sk-abcdef" not in detail and "tok123" not in detail
    assert len(safe_error_detail(json.dumps({"message": "x" * 5000}))) <= 400
    assert safe_error_detail(leaked, free_text=False) is None
    assert safe_error_detail(body, free_text=False) == "input.12.type: unknown item type"
    assert safe_error_detail(b"<html>secret prompt</html>") == "non-JSON response (26 chars)"
    assert safe_error_detail(None) is None


def test_request_shape_has_counts_but_no_content():
    body = {
        "model": "grok-4.6",
        "input": [
            {"role": "user", "content": "private text"},
            {"type": "function_call", "name": "x"},
            {"type": "function_call_output", "output": "private"},
            {"type": "function_call", "name": "y"},
        ],
        "tools": [{}, {}],
    }
    shape = request_shape(body)
    assert "items=4[function_call=2,function_call_output=1,user=1]" in shape
    assert "tools=2" in shape and "private" not in shape
    assert request_shape(None) == "shape=unknown"


def test_context_overflow_keeps_only_the_token_counts():
    detail = (
        "Failed to start sampling: [input_too_large] The prompt is too long for this model's "
        "context window (500185 tokens > 500000 tokens)"
    )
    assert context_overflow(detail) == "500185 tokens > 500000 tokens"
    assert "prompt" not in context_overflow(detail)
    assert context_overflow("the context window is too small") == (
        "the request is larger than the model's context window"
    )
    assert context_overflow("field required") is None
    assert context_overflow(None) is None
