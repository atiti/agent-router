import json
import subprocess
from datetime import datetime, timedelta, timezone
from io import BytesIO

import pytest

from agentroute.config import default_config
from agentroute.grok_bridge import (
    PATCH_FUNCTION,
    GrokCredential,
    ensure_backend,
    request_headers,
    translate_request,
    translate_stream,
    wire_name,
)
from agentroute.grok_cli import service_definition


def login(tmp_path, seconds=3600, token="secret"):
    record = {
        "key": token,
        "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(),
    }
    (tmp_path / "auth.json").write_text(json.dumps({"https://auth.x.ai::client": record}))


def test_credential_reads_current_file_without_exporting_or_caching(tmp_path, monkeypatch):
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path)
    credential = GrokCredential("grok", tmp_path)
    assert credential.token() == "secret"
    login(tmp_path, token="rotated")
    assert credential.token() == "rotated"
    assert request_headers(credential, "1.0.70", "grok-4.7")["x-grok-model-override"] == "grok-4.7"


def test_refresh_delegates_to_cli_and_rereads_rotation(tmp_path, monkeypatch):
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path, -1)

    def refresh(args, **kwargs):
        assert args == ["/grok", "models"]
        assert kwargs["stdout"] == subprocess.DEVNULL
        login(tmp_path, token="new")
        return type("Refresh", (), {"wait": lambda self, **kw: 0})()

    monkeypatch.setattr(subprocess, "Popen", refresh)
    assert GrokCredential("/grok", tmp_path).token() == "new"


def test_expired_refresh_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path, -1)
    monkeypatch.setattr(
        subprocess, "Popen", lambda *a, **k: type("Refresh", (), {"wait": lambda self, **kw: 0})()
    )
    with pytest.raises(ValueError, match="expired"):
        GrokCredential("grok", tmp_path).token()


@pytest.mark.parametrize("expiry", [None, 123, "2026-01-01T00:00:00", "invalid"])
def test_malformed_login_expiry_fails_closed(tmp_path, monkeypatch, expiry):
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    (tmp_path / "auth.json").write_text(
        json.dumps({"https://auth.x.ai::client": {"key": "secret", "expires_at": expiry}})
    )
    with pytest.raises(ValueError):
        GrokCredential("grok", tmp_path).token()


def test_backend_install_preserves_routes_and_custom_tiers():
    config = default_config()
    before = dict(config.routing.backend_by_tier)
    ensure_backend(config)
    assert config.routing.backend_by_tier == before
    config.backends["grok"].tiers["fast"].model = "grok-4.5"
    ensure_backend(config, 9000)
    assert config.backends["grok"].tiers["fast"].model == "grok-4.5"
    assert config.backends["grok"].base_url == "http://127.0.0.1:9000/v1"
    assert config.capabilities.models["grok-4.7"].context_window == 450000


def test_legacy_grok_transport_migrates_without_changing_routes_or_identity():
    from agentroute.config import _with_default_backends

    config = default_config()
    ensure_backend(config)
    backend = config.backends["grok"]
    backend.tool_compatibility = "functions_and_apply_patch_preserve_reasoning"
    backend.tiers["smart"].model = "grok-4.5"
    config.capabilities.models["grok-4.5"].tool_calling = "apply_patch_only"
    routes = dict(config.routing.backend_by_tier)
    provider = backend.codex_provider
    endpoint = backend.base_url

    _with_default_backends(config)

    assert backend.tool_compatibility == "full"
    assert backend.tiers["smart"].model == "grok-4.5"
    assert backend.codex_provider == provider and backend.base_url == endpoint
    assert backend.api_key_env is None
    assert config.routing.backend_by_tier == routes
    assert config.capabilities.models["grok-4.5"].tool_calling == "full"


def test_patch_roundtrip_and_reasoning_passthrough():
    patch = "*** Begin Patch\n*** End Patch"
    request = {
        "tools": [{"type": "custom", "name": "apply_patch"}],
        "input": [
            {"type": "custom_tool_call", "name": "apply_patch", "input": patch, "call_id": "c"},
            {"type": "custom_tool_call_output", "call_id": "c", "output": "ok"},
            {"type": "reasoning", "summary": [], "content": None, "encrypted_content": "opaque"},
        ],
    }
    converted = translate_request(request)
    assert converted["tools"][0]["name"] == PATCH_FUNCTION
    assert converted["input"][0]["arguments"] == json.dumps({"input": patch})
    assert converted["input"][1]["type"] == "function_call_output"
    assert "content" not in converted["input"][2]
    assert converted["input"][2]["summary"] == []
    assert request["tools"][0]["type"] == "custom"
    item = {"type": "function_call", "name": PATCH_FUNCTION, "id": "i", "arguments": ""}
    events = [
        {"type": "response.output_item.added", "item": item},
        {"type": "response.function_call_arguments.delta", "item_id": "i", "delta": "{"},
        {
            "type": "response.function_call_arguments.done",
            "item_id": "i",
            "arguments": json.dumps({"input": patch}),
        },
        {
            "type": "response.output_item.done",
            "item": dict(item, arguments=json.dumps({"input": patch})),
        },
        {"type": "response.completed", "response": {"output": [converted["input"][2]]}},
    ]
    stream = BytesIO(b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events))
    result = b"".join(translate_stream(stream))
    parsed = [json.loads(row[6:]) for row in result.splitlines() if row.startswith(b"data: ")]
    assert parsed[0]["item"]["type"] == "custom_tool_call"
    assert parsed[1]["delta"] == patch
    assert parsed[2]["item"]["input"] == patch
    assert parsed[3]["response"]["output"][0]["encrypted_content"] == "opaque"


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_services_are_independent_of_claude(monkeypatch, system):
    monkeypatch.setattr("agentroute.grok_cli.platform.system", lambda: system)
    monkeypatch.setattr("agentroute.grok_cli._agentroute_executable", lambda: "/agentroute")
    definition = service_definition("/usr/bin/grok", 8092)
    assert b"grok" in definition and b"claude" not in definition


def test_credential_rejects_other_issuers(tmp_path, monkeypatch):
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    (tmp_path / "auth.json").write_text(json.dumps({"https://enterprise::id": {"key": "secret"}}))
    with pytest.raises(ValueError):
        GrokCredential("grok", tmp_path).token()


def test_namespaces_are_flattened_and_openai_metadata_removed():
    body = translate_request(
        {
            "model": "grok-4.7",
            "service_tier": "priority",
            "tools": [
                {
                    "type": "namespace",
                    "name": "functions",
                    "tools": [{"type": "function", "name": "read", "parameters": {}}],
                }
            ],
        }
    )
    assert "service_tier" not in body
    assert body["tools"][0]["type"] == "function"
    assert body["tools"][0]["name"] == wire_name("functions", "read")


def test_code_mode_custom_tool_roundtrip_preserves_namespace_and_input():
    from agentroute.grok_bridge import patch_item, tool_names

    source = "const result = await tools.check({value: 'quoted'});\ntext(result);"
    request = {
        "tools": [
            {
                "type": "namespace",
                "name": "functions",
                "tools": [{"type": "custom", "name": "exec", "description": "Run JavaScript"}],
            }
        ],
        "input": [
            {
                "type": "custom_tool_call",
                "namespace": "functions",
                "name": "exec",
                "input": source,
                "call_id": "call-code",
            },
            {"type": "custom_tool_call_output", "call_id": "call-code", "output": "done"},
        ],
        "tool_choice": {"type": "custom", "namespace": "functions", "name": "exec"},
    }
    body = translate_request(request)
    name = body["tools"][0]["name"]
    assert body["tools"][0]["type"] == "function"
    assert body["tools"][0]["parameters"]["required"] == ["input"]
    assert body["input"][0]["name"] == name
    assert json.loads(body["input"][0]["arguments"]) == {"input": source}
    assert body["input"][1]["type"] == "function_call_output"
    assert body["tool_choice"] == {"type": "function", "name": name}
    item = {"type": "function_call", "name": name, "arguments": json.dumps({"input": source})}
    restored = patch_item(item, tool_names(request))
    assert restored["type"] == "custom_tool_call"
    assert restored["namespace"] == "functions"
    assert restored["name"] == "exec"
    assert restored["input"] == source
    assert "arguments" not in restored


@pytest.mark.parametrize(
    "choice",
    [{"type": "custom"}, {"type": "custom", "name": ""}, {"type": "custom", "name": None}],
)
def test_custom_tool_choice_without_name_is_invalid_request(choice):
    with pytest.raises(ValueError, match="Custom tool_choice requires a non-empty name"):
        translate_request({"model": "grok-4.7", "tools": [], "tool_choice": choice})


def test_code_mode_custom_stream_waits_for_complete_json_arguments():
    from agentroute.grok_bridge import tool_names

    request = {"tools": [{"type": "custom", "name": "exec"}]}
    name = translate_request(request)["tools"][0]["name"]
    source = 'text("hello\\nworld");'
    events = [
        {
            "type": "response.output_item.added",
            "item": {"type": "function_call", "name": name, "id": "code", "arguments": ""},
        },
        {"type": "response.function_call_arguments.delta", "item_id": "code", "delta": '{"input":'},
        {
            "type": "response.function_call_arguments.done",
            "item_id": "code",
            "arguments": json.dumps({"input": source}),
        },
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "name": name,
                "id": "code",
                "arguments": json.dumps({"input": source}),
            },
        },
    ]
    upstream = BytesIO(
        b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
    )
    stream = b"".join(translate_stream(upstream, tool_names(request)))
    parsed = [json.loads(line[6:]) for line in stream.splitlines() if line.startswith(b"data: ")]
    assert parsed[0]["item"]["type"] == "custom_tool_call"
    assert "namespace" not in parsed[0]["item"]
    assert parsed[1]["type"] == "response.custom_tool_call_input.delta"
    assert parsed[1]["delta"] == source
    assert parsed[2]["item"]["input"] == source


def test_custom_and_function_tools_with_matching_names_stay_distinct():
    from agentroute.grok_bridge import patch_item, tool_names

    request = {
        "tools": [
            {"type": "namespace", "name": namespace, "tools": [
                {"type": "custom", "name": "exec"},
                {"type": "function", "name": "exec", "parameters": {"type": "object"}},
            ]}
            for namespace in ("first", "second")
        ]
    }
    tools = translate_request(request)["tools"]
    assert len({tool["name"] for tool in tools}) == 4
    for tool, namespace, kind in zip(
        tools, ("first", "first", "second", "second"),
        ("custom_tool_call", "function_call", "custom_tool_call", "function_call"), strict=True
    ):
        item = {"type": "function_call", "name": tool["name"], "arguments": '{"input":"code"}'}
        restored = patch_item(item, tool_names(request))
        assert (restored["namespace"], restored["name"], restored["type"]) == (
            namespace, "exec", kind
        )


def test_compaction_without_tools_removes_tool_controls():
    body = translate_request(
        {"model": "grok-4.7", "tools": [], "tool_choice": "auto", "parallel_tool_calls": True}
    )
    assert body["tools"] == []
    assert "tool_choice" not in body and "parallel_tool_calls" not in body


def test_owned_request_matches_copy_and_direct_call_keeps_input_independent():
    raw = json.dumps({
        "model": "grok-4.6",
        "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            {"type": "reasoning", "content": None, "summary": []},
            {"type": "function_call", "name": "read", "namespace": "files", "arguments": "{}"},
        ],
        "tools": [{"type": "web_search", "external_web_access": True}],
    })
    original = json.loads(raw)
    copied = translate_request(original)
    assert translate_request(json.loads(raw), copy_input=False) == copied
    copied["input"][0]["content"][0]["text"] = "changed"
    assert original == json.loads(raw)


def test_http_streams_and_rejects_browser_origin(monkeypatch):
    import threading
    import urllib.error
    import urllib.request

    from agentroute.grok_bridge import GrokServer

    credential = type(
        "Credential", (), {"version": lambda self: "1.0.70", "token": lambda self: "token"}
    )()
    server = GrokServer(0, credential)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{server.server_port}"
    try:
        request = urllib.request.Request(
            address + "/v1/responses", data=b"{}", headers={"Origin": "https://example.com"}
        )
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        assert error.value.code == 403
        assert json.load(urllib.request.urlopen(address + "/healthz"))["provider"] == "grok"
    finally:
        server.shutdown()
        server.server_close()


def test_namespace_collisions_keep_distinct_tools_and_history():
    from agentroute.grok_bridge import patch_item, tool_names

    request = {
        "tools": [
            {
                "type": "namespace",
                "name": namespace,
                "tools": [{"type": "function", "name": "read", "parameters": {"type": "object"}}],
            }
            for namespace in ("first", "second")
        ],
        "input": [
            {
                "type": "function_call",
                "namespace": "second",
                "name": "read",
                "call_id": "c",
                "arguments": "{}",
            }
        ],
    }
    body = translate_request(request)
    assert len({t["name"] for t in body["tools"]}) == 2
    assert body["input"][0]["name"] == body["tools"][1]["name"]
    item = {"type": "function_call", "name": body["tools"][1]["name"]}
    assert patch_item(item, tool_names(request))["namespace"] == "second"
    assert item["name"] == "read"


def test_grok_billing_capacity_account_binding_and_staleness(tmp_path, monkeypatch):
    import time

    from agentroute.capacity import backend_state
    from agentroute.grok_usage import parse_billing, write_snapshot

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "route"))
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path)
    credential = GrokCredential("grok", tmp_path)
    config = default_config()
    config.capacity.enabled = True
    ensure_backend(config)
    snapshot = parse_billing(
        {"config": {"creditUsagePercent": 90, "currentPeriod": {"end": "2099-01-01T00:00:00Z"}}}
    )
    write_snapshot(credential, snapshot)
    state = backend_state(config, "grok", probe=False)
    assert state.status == "warning" and state.used_percent == 90
    assert state.backend == "grok" and state.resets_at is not None
    assert backend_state(config, "grok", recovery_hold=True, probe=False).status == "exhausted"
    write_snapshot(credential, {"used_percent": 100})
    assert not backend_state(config, "grok", probe=False).available
    write_snapshot(credential, {"blocked_until": time.time() + 60})
    assert backend_state(config, "grok", probe=False).status == "unavailable"
    login(tmp_path, token="another-account")
    assert backend_state(config, "grok", probe=False).status == "unknown"


def test_billing_schema_and_invalid_measurements():
    from agentroute.grok_usage import parse_billing

    assert (
        parse_billing({"config": {"monthlyLimit": {"val": 100}, "used": {"val": 25}}})[
            "used_percent"
        ]
        == 25
    )
    assert parse_billing({"config": {}})["used_percent"] is None
    assert parse_billing({"config": {"monthlyLimit": {"val": "100"}}})["used_percent"] is None
    for value in (float("nan"), float("inf"), -1):
        with pytest.raises(ValueError):
            parse_billing({"config": {"creditUsagePercent": value}})


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"config": []},
        {"config": {"monthlyLimit": "100"}},
        {"config": {"monthlyLimit": {"val": -100}}},
        {"config": {"monthlyLimit": {"val": 100}, "used": []}},
        {"config": {"creditUsagePercent": True}},
        {"config": {"creditUsagePercent": 1, "currentPeriod": []}},
        {"config": {"creditUsagePercent": 1, "billingPeriodEnd": 123}},
        {"config": {"creditUsagePercent": 1, "billingPeriodEnd": "2026-12-01T00:00:00"}},
    ],
)
def test_malformed_billing_is_unavailable(tmp_path, monkeypatch, payload):
    import agentroute.grok_bridge as bridge
    from agentroute.grok_usage import fetch_usage, read_snapshot

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "route"))
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path)
    credential = GrokCredential("grok", tmp_path)
    monkeypatch.setattr(
        bridge, "open_upstream", lambda *a, **k: BytesIO(json.dumps(payload).encode())
    )
    assert fetch_usage(credential, "1.0.70")["error"] == "subscription telemetry unavailable"
    assert read_snapshot(credential) == {}


@pytest.mark.parametrize(
    "field,value",
    [
        ("observed_at", True),
        ("observed_at", 10**400),
        ("observed_at", 999999999999),
        ("used_percent", "90"),
        ("used_percent", float("nan")),
        ("used_percent", -1),
        ("resets_at", []),
        ("blocked_until", None),
        ("blocked_until", "tomorrow"),
        ("blocked_until", float("inf")),
    ],
)
def test_invalid_cached_measurements_are_ignored(tmp_path, monkeypatch, field, value):
    from agentroute.grok_usage import capacity_snapshot, write_snapshot

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "route"))
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path)
    data = write_snapshot(GrokCredential("grok", tmp_path), {"used_percent": 50})
    data[field] = value
    (tmp_path / "route/grok-usage.json").write_text(json.dumps(data))
    assert capacity_snapshot("http://127.0.0.1:8092/v1", offline=True) == {}


def test_billing_request_keeps_token_identity_and_account_together(tmp_path, monkeypatch):
    import agentroute.grok_bridge as bridge
    from agentroute.grok_usage import account_key, fetch_usage, read_snapshot

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "route"))
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path, token="first-account")
    credential = GrokCredential("grok", tmp_path)
    first = credential.current()
    first["user_id"] = "first-user"

    def switch_account():
        login(tmp_path, token="second-account")
        return first

    def upstream(request, **kwargs):
        assert request.headers["Authorization"] == "Bearer first-account"
        assert request.headers["X-userid"] == "first-user"
        return BytesIO(b'{"config":{"creditUsagePercent":90}}')

    monkeypatch.setattr(credential, "current", switch_account)
    monkeypatch.setattr(bridge, "open_upstream", upstream)
    result = fetch_usage(credential, "1.0.70")
    assert result["account"] == account_key(credential, login=first)
    assert read_snapshot(credential) == {}


def test_grok_documented_price_rates_and_long_context():
    from agentroute.pricing import token_cost

    pricing = default_config().pricing
    usage = {"input_tokens": 100_000, "cached_input_tokens": 50_000, "output_tokens": 10_000}
    assert token_cost("grok-4.7", usage, pricing) == pytest.approx(0.185)
    assert "grok-4.7-build-fast" not in pricing.models
    for model in ("grok-4.7", "grok-4.6", "grok-4.5"):
        assert token_cost(model, {"input_tokens": 199_999}, pricing) == pytest.approx(0.399998)
        assert token_cost(model, {"input_tokens": 200_000}, pricing) == pytest.approx(0.8)
    # Existing providers keep their original exclusive threshold behavior.
    rate = pricing.models["grok-4.7"]
    rate.long_context_threshold_inclusive = False
    assert token_cost("grok-4.7", {"input_tokens": 200_000}, pricing) == pytest.approx(0.4)


def test_unreleased_grok_prices_migrate_and_custom_prices_survive():
    from agentroute.config import ModelPrice, _with_default_backends

    config = default_config()
    config.pricing.models["grok-4.7"].long_context_threshold_inclusive = False
    config.pricing.models["grok-4.6"].input_per_million = 3
    previous_fast = ModelPrice(
        input_per_million=4, cached_input_per_million=1, output_per_million=12,
        long_context_threshold_tokens=200_000, long_context_multiplier=1.5,
    )
    config.pricing.models["grok-4.7-build-fast"] = previous_fast
    _with_default_backends(config)
    assert config.pricing.models["grok-4.7"].long_context_threshold_inclusive
    assert config.pricing.models["grok-4.6"].input_per_million == 3
    assert "grok-4.7-build-fast" not in config.pricing.models
    previous_fast.input_per_million = 5
    config.pricing.models["grok-4.7-build-fast"] = previous_fast
    _with_default_backends(config)
    assert config.pricing.models["grok-4.7-build-fast"].input_per_million == 5


def test_http_tool_stream_and_rate_limit_cooldown(tmp_path, monkeypatch):
    import threading
    import urllib.error
    import urllib.request
    from email.message import Message

    import agentroute.grok_bridge as bridge
    from agentroute.grok_usage import read_snapshot

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "route"))
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path)
    credential = GrokCredential("grok", tmp_path)
    monkeypatch.setattr(credential, "version", lambda: "1.0.70")
    seen = []
    limited = False
    switch_account = False
    original_account = credential.current()

    def upstream(request, *, timeout):
        assert request.headers["Authorization"] == "Bearer secret"
        seen.append(json.loads(request.data))
        headers = Message()
        if limited:
            if switch_account:
                login(tmp_path, token="second-account")
            headers["Retry-After"] = "300"
            raise urllib.error.HTTPError(
                request.full_url, 429, "limited", headers, BytesIO(b"sensitive upstream diagnostic")
            )
        headers["Content-Type"] = "text/event-stream"
        response = BytesIO(b'data: {"type":"response.completed","response":{"output":[]}}\n\n')
        response.headers = headers
        return response

    monkeypatch.setattr(bridge, "open_upstream", upstream)
    server = bridge.GrokServer(0, credential)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    address = f"http://127.0.0.1:{server.server_port}"

    def request():
        return urllib.request.Request(
            address + "/v1/responses", data=json.dumps({"model": "grok-4.7"}).encode()
        )

    try:
        with urllib.request.urlopen(request()) as response:
            assert b"response.completed" in response.read()
        assert seen[0]["store"] is False and seen[0]["stream"] is True
        limited = True
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request())
        assert error.value.code == 429
        assert b"sensitive" not in error.value.read()
        assert read_snapshot(credential)["blocked_until"] > datetime.now(timezone.utc).timestamp()
        switch_account = True
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(request())
        # The rejected request used the first token, even though the file changed in flight.
        from agentroute.grok_usage import account_key

        saved = json.loads((tmp_path / "route/grok-usage.json").read_text())
        assert saved["account"] == account_key(credential, login=original_account)
        assert read_snapshot(credential) == {}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_rejected_request_reports_the_field_and_logs_the_shape(tmp_path, monkeypatch, capsys):
    import threading
    import urllib.error
    import urllib.request
    from email.message import Message

    import agentroute.grok_bridge as bridge

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "route"))
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path)
    credential = GrokCredential("grok", tmp_path)
    monkeypatch.setattr(credential, "version", lambda: "1.0.70")

    def upstream(request, *, timeout):
        body = b'{"detail":[{"loc":["body","input",3,"content"],"msg":"field required"}]}'
        raise urllib.error.HTTPError(request.full_url, 422, "bad", Message(), BytesIO(body))

    monkeypatch.setattr(bridge, "open_upstream", upstream)
    server = bridge.GrokServer(0, credential)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        data = json.dumps(
            {"model": "grok-4.7", "input": [{"role": "user", "content": "secret prompt"}]}
        ).encode()
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}/v1/responses", data=data
                )
            )
        message = json.loads(error.value.read())["error"]
        assert error.value.code == 422
        assert message == "Grok upstream HTTP 422: input.3.content: field required"
        logged = capsys.readouterr().err
        assert "HTTP 422" in logged and "input.3.content: field required" in logged
        assert "items=1[user=1]" in logged and "model=grok-4.7" in logged
        assert "secret prompt" not in logged
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_context_overflow_is_reported_as_context_length_exceeded(tmp_path, monkeypatch):
    import threading
    import urllib.error
    import urllib.request
    from email.message import Message

    import agentroute.grok_bridge as bridge

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "route"))
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path)
    credential = GrokCredential("grok", tmp_path)
    monkeypatch.setattr(credential, "version", lambda: "1.0.70")

    def upstream(request, *, timeout):
        body = (
            b'{"code":"invalid-argument","error":"Failed to start sampling: [input_too_large] '
            b"The prompt is too long for this model's context window "
            b'(500185 tokens > 500000 tokens)"}'
        )
        raise urllib.error.HTTPError(request.full_url, 400, "bad", Message(), BytesIO(body))

    monkeypatch.setattr(bridge, "open_upstream", upstream)
    server = bridge.GrokServer(0, credential)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}/v1/responses",
                    data=json.dumps({"model": "grok-4.7", "input": []}).encode(),
                )
            )
        body = json.loads(error.value.read())
        assert error.value.code == 400
        assert body["error"]["code"] == "context_length_exceeded"
        assert "500185 tokens > 500000 tokens" in body["error"]["message"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_stale_failed_probe_does_not_relabel_old_success(tmp_path, monkeypatch):
    import time
    import urllib.request

    from agentroute.grok_usage import capacity_snapshot, read_snapshot, write_snapshot

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "route"))
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path)
    credential = GrokCredential("grok", tmp_path)
    snapshot = write_snapshot(credential, {"used_percent": 25})
    path = tmp_path / "route/grok-usage.json"
    snapshot["observed_at"] = time.time() - 70
    path.write_text(json.dumps(snapshot))
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda url, **k: BytesIO(
            b'{"provider":"grok","credential_mode":"subscription"}'
            if url.endswith("/healthz")
            else b'{"error":"failed"}'
        ),
    )
    assert capacity_snapshot("http://127.0.0.1:8092/v1") == {}
    assert capacity_snapshot("http://127.0.0.1:8092/v1", offline=True)["used_percent"] == 25
    snapshot["observed_at"] = time.time() - 200
    path.write_text(json.dumps(snapshot))
    assert capacity_snapshot("http://127.0.0.1:8092/v1", offline=True) == {}
    snapshot["blocked_until"] = time.time() + 60
    path.write_text(json.dumps(snapshot))
    assert (
        capacity_snapshot("http://127.0.0.1:8092/v1", offline=True)["blocked_until"] > time.time()
    )
    path.write_text("[]")
    assert read_snapshot(credential) == {}


def test_grok_quota_fallback_and_explicit_lock(monkeypatch):
    from agentroute.models import RouteContext
    from agentroute.router import Router

    monkeypatch.setattr(
        "agentroute.grok_usage.capacity_snapshot", lambda *a, **k: {"used_percent": 100}
    )
    config = default_config()
    config.capacity.enabled = True
    ensure_backend(config)
    config.routing.backend_by_tier = {tier: "grok" for tier in ("fast", "normal", "smart", "max")}
    config.backends["grok"].fallback_backend = "gpt"
    automatic = Router(config).route(RouteContext(session_id="grok-quota", latest_prompt="hello"))
    assert automatic.backend == "gpt" and automatic.capacity_status == "fallback"
    locked = Router(config).route(
        RouteContext(session_id="grok-quota", latest_prompt="@grok hello")
    )
    assert locked.backend == "grok" and locked.capacity_blocked


def test_default_output_is_bounded_and_explicit_limit_preserved():
    assert translate_request({"model": "grok-4.6"})["max_output_tokens"] == 16384
    explicit = translate_request({"model": "grok-4.6", "max_output_tokens": 1024})
    assert explicit["max_output_tokens"] == 1024


def test_subscription_compaction_has_headroom_without_raising_turn_limits(tmp_path, monkeypatch):
    import threading
    import urllib.request
    from email.message import Message

    import agentroute.grok_bridge as bridge

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "route"))
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path)
    credential = GrokCredential("grok", tmp_path)
    monkeypatch.setattr(credential, "version", lambda: "1.0.70")
    limits = []

    def upstream(request, *, timeout):
        body = json.loads(request.data)
        assert "client_metadata" not in body
        assert not any(key.lower() == "x-codex-turn-metadata" for key in request.headers)
        limit = body["max_output_tokens"]
        limits.append(limit)
        # A summary that needs 17,000 output tokens exhausted the old default.
        event = {"type": "response.completed", "response": {"output": []}}
        if limit < 17_000:
            event["type"] = "response.incomplete"
            event["response"]["incomplete_details"] = {"reason": "max_output_tokens"}
        response = BytesIO(b"data: " + json.dumps(event).encode() + b"\n\n")
        response.headers = Message()
        return response

    monkeypatch.setattr(bridge, "open_upstream", upstream)
    with bridge.GrokServer(0, credential) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(kind, **overrides):
            body = {"model": "grok-4.6", "tools": [], "client_metadata": {}, **overrides}
            target = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/v1/responses",
                data=json.dumps(body).encode(),
                headers={"x-codex-turn-metadata": kind},
            )
            with urllib.request.urlopen(target) as response:
                return response.read()

        try:
            compaction = '{"request_kind":"compaction"}'
            assert b"response.completed" in request(compaction)
            assert b"response.incomplete" in request('{"request_kind":"turn"}')
            assert b"response.incomplete" in request(compaction, max_output_tokens=1024)
            assert b"response.incomplete" in request(compaction, tools=[{"type": "web_search"}])
            assert b"response.incomplete" in request("invalid")
        finally:
            server.shutdown()
            thread.join()
    assert limits == [32_768, 16_384, 1024, 16_384, 16_384]


def test_interleaved_search_and_tool_calls_preserve_active_message():
    events = [
        {"type": "response.output_item.added", "output_index": 0,
         "item": {"id": "m", "type": "message", "role": "assistant", "content": []}},
        {"type": "response.output_text.delta", "output_index": 0,
         "item_id": "m", "delta": "Before "},
        {"type": "response.output_item.added", "output_index": 1,
         "item": {"id": "s", "type": "web_search_call"}},
        {"type": "response.output_item.added", "output_index": 2,
         "item": {"id": "f", "type": "function_call", "name": "read"}},
        {"type": "response.output_item.done", "output_index": 2,
         "item": {"id": "f", "type": "function_call", "name": "read"}},
        {"type": "response.output_text.delta", "output_index": 0,
         "item_id": "m", "delta": "after"},
        {"type": "response.output_item.done", "output_index": 0,
         "item": {"id": "m", "type": "message", "role": "assistant", "content": []}},
        # A buffered item can become active before its own done event arrives.
        {"type": "response.output_item.done", "output_index": 1,
         "item": {"id": "s", "type": "web_search_call"}},
        {"type": "response.completed", "response": {"output": []}},
    ]
    source = iter(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)
    stream = translate_stream(source)
    # The first item's deltas remain streaming, before the source is exhausted.
    assert next(stream) == b"event: response.output_item.added\n"
    result = b"".join(stream)
    parsed = [json.loads(row[6:]) for row in result.splitlines() if row.startswith(b"data: ")]
    active = None
    text = ""
    for event in parsed:
        if event["type"] == "response.output_item.added":
            assert active is None
            active = event["item"]["id"]
        elif event["type"] == "response.output_item.done":
            assert active == event["item"]["id"]
            active = None
        elif event["type"] == "response.output_text.delta":
            assert active == event["item_id"]
            text += event["delta"]
    assert text == "Before after"
    assert parsed[-1]["type"] == "response.completed"
    frames = [frame for frame in result.split(b"\n\n") if frame.strip()]
    assert all(frame.count(b"data: ") == 1 for frame in frames)


def test_stream_preserves_raw_lines_and_frames_valid_events():
    source = [
        b": keepalive\n\n",
        b"data: [DONE]\n\n",
        b"data: null\n\n",
        b"event: original-name\n",
        b'data: {"type":"response.completed","response":{"output":[]}}\n\n',
    ]
    assert b"".join(translate_stream(source)) == (
        b": keepalive\n\n"
        b"data: [DONE]\n\n"
        b"data: null\n\n"
        b"event: response.completed\n"
        b'data: {"type": "response.completed", "response": {"output": []}}\n\n'
    )


@pytest.mark.parametrize(
    ("status", "code", "cooldown"),
    [(422, "invalid_request", False), (402, "payment_required", True),
     (403, "insufficient_credits", True)],
)
def test_upstream_error_is_recorded_for_failover_without_leaking_its_body(
    tmp_path, monkeypatch, status, code, cooldown
):
    import threading
    import time
    import urllib.error
    import urllib.request
    from email.message import Message

    import agentroute.grok_bridge as bridge
    from agentroute.grok_usage import read_snapshot
    from agentroute.provider_failures import failed_since

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "route"))
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    login(tmp_path)
    credential = GrokCredential("grok", tmp_path)
    monkeypatch.setattr(credential, "version", lambda: "1.0.70")

    def upstream(request, *, timeout):
        body = json.dumps({"error": {"code": code, "message": "the user prompt text"}})
        raise urllib.error.HTTPError(
            request.full_url, status, "error", Message(), BytesIO(body.encode())
        )

    monkeypatch.setattr(bridge, "open_upstream", upstream)
    server = bridge.GrokServer(0, credential)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    started = time.time() - 1
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/v1/responses",
            data=json.dumps({"model": "grok-4.7"}).encode(),
        )
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        assert error.value.code == status
        assert b"prompt" not in error.value.read()
        failure = failed_since("grok", started)
        assert failure["status"] == status and failure["code"] == code
        assert "prompt" not in json.dumps(failure)
        blocked = read_snapshot(credential).get("blocked_until", 0) > time.time()
        assert blocked is cooldown
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_additional_tools_history_item_becomes_developer_context_not_a_tool():
    from agentroute.grok_bridge import translate_request

    history_item = {
        "type": "additional_tools",
        "role": "developer",
        "tools": [{"type": "function", "name": "exec", "parameters": {"type": "object"}}],
    }
    user_message = {"type": "message", "role": "user", "content": []}
    body = translate_request({"model": "grok-4.6", "input": [history_item, user_message]})
    assert body["input"][0]["type"] == "message" and body["input"][0]["role"] == "developer"
    assert body["input"][1] == user_message
    assert [tool["name"] for tool in body["tools"]] == []


def test_default_context_window_upgrade_keeps_operator_choices():
    from agentroute.config import AppConfig, _with_default_backends

    config = default_config()
    ensure_backend(config)
    backend = config.backends["grok"]
    for target in backend.tiers.values():
        target.context_window = 256000
    backend.tiers["smart"].context_window = 300000
    for model in ("grok-4.6", "grok-4.7", "grok-4.7-build-fast", "grok-4.5"):
        config.capabilities.models[model].context_window = 256000
    config.capabilities.models["grok-4.5"].context_window = 128000

    upgraded = _with_default_backends(AppConfig.model_validate(config.model_dump()))

    assert upgraded.backends["grok"].tiers["fast"].context_window == 450000
    assert upgraded.backends["grok"].tiers["smart"].context_window == 300000
    assert upgraded.capabilities.models["grok-4.7"].context_window == 450000
    assert upgraded.capabilities.models["grok-4.7-build-fast"].context_window == 450000
    assert upgraded.capabilities.models["grok-4.5"].context_window == 128000


def test_health_and_models_do_not_start_cli_and_version_timeout_is_recoverable(monkeypatch):
    import threading
    import urllib.error
    import urllib.request
    from unittest.mock import Mock

    from agentroute import grok_bridge

    lookup = Mock(side_effect=[subprocess.TimeoutExpired("grok", 10), "1.0.70"])
    credential = GrokCredential("grok")
    monkeypatch.setattr(credential, "version", lookup)
    monkeypatch.setattr(grok_bridge, "read_managed_credential", lambda *_: None)
    with grok_bridge.GrokServer(0, credential) as server:
        runner = threading.Thread(target=server.serve_forever, daemon=True)
        runner.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            for path in ("/healthz", "/v1/models"):
                with urllib.request.urlopen(base + path, timeout=2) as response:
                    assert response.status == 200
            lookup.assert_not_called()
            with pytest.raises(urllib.error.HTTPError) as failed:
                urllib.request.urlopen(base + "/usage", timeout=2)
            assert failed.value.code == 503
            assert server.cli_version == "1.0.70"
            assert server.cli_version == "1.0.70"
            assert lookup.call_count == 2
        finally:
            server.shutdown()
            runner.join(timeout=2)


def test_grok_simultaneous_version_lookups_share_one_call(monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import Mock

    from agentroute import grok_bridge

    lookup = Mock(side_effect=lambda: (time.sleep(0.05), "1.2.3")[1])
    credential = GrokCredential("grok")
    monkeypatch.setattr(credential, "version", lookup)
    monkeypatch.setattr(grok_bridge, "read_managed_credential", lambda *_: None)
    with grok_bridge.GrokServer(0, credential) as server, ThreadPoolExecutor(6) as pool:
        lookup.assert_not_called()
        assert list(pool.map(lambda _: server.cli_version, range(6))) == ["1.2.3"] * 6
        lookup.assert_called_once_with()


@pytest.mark.parametrize("port", [None, 9111])
def test_grok_status_uses_one_startup_budget(tmp_path, monkeypatch, port, capsys):
    from unittest.mock import Mock

    from agentroute import bridge_service, grok_cli
    from agentroute.bridge_service import BridgeHealth

    unit = tmp_path / "grok.service"
    unit.write_text("ExecStart=agentroute grok serve --port 9001\n")
    monkeypatch.setattr(grok_cli, "unit_path", lambda: unit)
    monkeypatch.setattr(grok_cli.platform, "system", lambda: "Linux")
    clock = Mock()
    clock.monotonic.side_effect = [0.0, 7.5, 7.75]
    monkeypatch.setattr(bridge_service, "time", clock)
    probe = Mock(side_effect=[
        BridgeHealth("unreachable", "starting"),
        BridgeHealth("healthy", "ready", {"provider": "grok"}),
    ])
    monkeypatch.setattr(bridge_service, "probe_health", probe)
    grok_cli.status(port)
    assert json.loads(capsys.readouterr().out)["status"] == "healthy"
    first, second = probe.call_args_list
    assert first.args[0] == second.args[0] == (port or 9001)
    assert first.kwargs["response_timeout"] == 8
    assert second.kwargs["response_timeout"] == 0.25


def test_grok_status_rejects_non_object_health_payload(monkeypatch, tmp_path):
    import typer

    from agentroute import grok_cli

    monkeypatch.setattr(grok_cli, "unit_path", lambda: tmp_path / "absent")
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: BytesIO(b'["grok"]'))
    with pytest.raises(typer.Exit) as result:
        grok_cli.status()
    assert result.value.exit_code == 1
