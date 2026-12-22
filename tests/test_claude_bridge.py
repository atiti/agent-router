import base64
import copy
import hashlib
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from agentroute.claude_bridge import (
    API_KEY_BETAS,
    CLAUDE_CODE_BETAS,
    CLAUDE_CODE_USER_AGENT,
    CLAUDE_PROGRESS_GUIDANCE,
    CREDENTIAL_EXPIRY_SKEW_MS,
    DEFAULT_MODEL,
    GUARDIAN_PARENT_RESPONSE_HEADER,
    GUARDIAN_PARENT_THREAD_HEADER,
    LONG_CONTEXT_BETA,
    RATE_LIMIT_EVENT,
    REFRESH_FAILURE_COOLDOWN_SECONDS,
    THINKING_BINDING_BETA,
    ApiKeyCredential,
    BridgeHandler,
    BridgeServer,
    ClaudeCodeCredential,
    CredentialError,
    ResponsesStream,
    UpstreamRateLimitError,
    _reasoning_prefix_digests,
    anthropic_headers,
    anthropic_stream,
    anthropic_tool_name,
    catalog_from_config,
    codex_rate_limit_headers,
    collect_tools,
    describe_usage,
    fetch_subscription_usage,
    model_catalog,
    neutralize_codex_identity,
    parse_unified_rate_limits,
    read_usage_state,
    record_usage_snapshot,
    resolve_credential,
    summarize_subscription_usage,
    translate_request,
)
from agentroute.claude_profile_pool import ClaudeProfilePool
from agentroute.claude_profiles import (
    model_for_profile,
    profile_login_lock,
    profile_scope,
    profile_usage_path,
)
from agentroute.config import (
    ClaudeSubscriptionProfile,
    ExecutionBackendConfig,
    ModelTarget,
    default_config,
)


@pytest.mark.parametrize("omit_assistant_ids", [False, True])
def test_selected_reasoning_prefixes_match_legacy_digests(omit_assistant_ids):
    history = [
        {"type": "message", "role": "user", "id": "keep", "content": "Olá"},
        {"type": "message", "role": "assistant", "id": "omit", "content": "Hello"},
        {"type": "reasoning", "encrypted_content": "replayed"},
        {"type": "function_call_output", "call_id": "tool-1", "output": "result"},
    ]
    body = {"instructions": "Follow the task.", "tools": [{"name": "lookup", "type": "function"}]}
    selected = {0, 2, len(history)}
    legacy_history = copy.deepcopy(history)
    if omit_assistant_ids:
        del legacy_history[1]["id"]
    expected = {}
    for index in selected:
        canonical = json.dumps(
            {**body, "input": legacy_history[:index]}, sort_keys=True, separators=(",", ":")
        )
        expected[index] = hashlib.sha256(canonical.encode()).hexdigest()

    assert _reasoning_prefix_digests(
        body, history, selected, omit_assistant_ids=omit_assistant_ids
    ) == expected


def test_messages_and_instructions_translate_for_api_key_mode():
    payload, freeform, renames = translate_request(
        {
            "model": "claude-sonnet-5",
            "instructions": "Be terse.",
            "input": [
                {
                    "type": "message",
                    "role": "system",
                    "content": [{"type": "input_text", "text": "ignored system role"}],
                },
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hello"}],
                },
            ],
        },
        mode="api-key",
    )

    assert payload["model"] == "claude-sonnet-5"
    assert payload["stream"] is True
    # An API key request must not impersonate Claude Code.
    assert payload["system"] == [
        {"type": "text", "text": "Be terse.", "cache_control": {"type": "ephemeral", "ttl": "5m"}}
    ]
    assert [m["role"] for m in payload["messages"]] == ["user", "user"]
    assert payload["messages"][0]["content"] == [{"type": "text", "text": "ignored system role"}]
    assert freeform == set()
    assert renames == {}


def test_subscription_mode_prepends_claude_code_identity():
    payload, _, _ = translate_request(
        {
            "model": DEFAULT_MODEL,
            "instructions": "Be terse.",
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hello"}],
                }
            ],
        },
        mode="claude-code",
    )

    assert len(payload["system"]) == 3
    assert payload["system"][0]["text"].startswith("x-anthropic-billing-header: cc_version=")
    assert payload["system"][1]["text"].startswith("You are Claude Code,")
    assert payload["system"][2] == {
        "type": "text",
        "text": "Be terse.",
        "cache_control": {"type": "ephemeral", "ttl": "5m"},
    }


def test_tool_calls_outputs_and_reasoning_history_translate():
    payload, _, _ = translate_request(
        {
            "model": DEFAULT_MODEL,
            "input": [
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": "think"}]},
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "get_weather",
                    "arguments": '{"city": "Budapest"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "18C",
                },
                {"type": "reasoning", "summary": []},
            ],
        },
        mode="api-key",
    )

    # Reasoning history is dropped: Anthropic rejects unsigned thinking blocks.
    assert [m["role"] for m in payload["messages"]] == ["assistant", "user"]
    assert payload["messages"][0]["content"] == [
        {
            "type": "tool_use",
            "id": "call_1",
            "name": "get_weather",
            "input": {"city": "Budapest"},
        }
    ]
    assert payload["messages"][1]["content"] == [
        {"type": "tool_result", "tool_use_id": "call_1", "content": "18C"}
    ]


def test_parallel_tool_outputs_are_grouped_into_one_user_message():
    payload, _, _ = translate_request(
        {
            "model": DEFAULT_MODEL,
            "input": [
                {"type": "function_call", "call_id": "a", "name": "one", "arguments": "{}"},
                {"type": "function_call", "call_id": "b", "name": "two", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "a", "output": "1"},
                {"type": "function_call_output", "call_id": "b", "output": "2"},
            ],
        },
        mode="api-key",
    )

    assert [m["role"] for m in payload["messages"]] == ["assistant", "user"]
    assert [block["id"] for block in payload["messages"][0]["content"]] == ["a", "b"]
    assert [block["tool_use_id"] for block in payload["messages"][-1]["content"]] == ["a", "b"]


def test_interrupted_parallel_tool_calls_receive_missing_results_before_next_turn():
    payload, _, _ = translate_request(
        {
            "model": DEFAULT_MODEL,
            "input": [
                {"type": "function_call", "call_id": "a", "name": "one", "arguments": "{}"},
                {"type": "function_call", "call_id": "b", "name": "two", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "a", "output": "1"},
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "continue"}],
                },
            ],
        },
        mode="api-key",
    )

    assert [message["role"] for message in payload["messages"]] == ["assistant", "user"]
    results = [
        block for block in payload["messages"][1]["content"] if block["type"] == "tool_result"
    ]
    assert {block["tool_use_id"] for block in results} == {"a", "b"}
    assert next(block for block in results if block["tool_use_id"] == "b")["is_error"] is True


def test_replayed_orphan_and_duplicate_outputs_preserve_evidence():
    payload, _, _ = translate_request(
        {
            "model": DEFAULT_MODEL,
            "input": [
                {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "resume"}]},
                {"type": "function_call_output", "output": "unidentified output"},
                {"type": "function_call", "call_id": "a", "name": "one", "arguments": "{}"},
                {"type": "function_call", "call_id": "b", "name": "two", "arguments": "{}"},
                {"type": "custom_tool_call_output", "call_id": "older", "output": "old output"},
                {"type": "function_call_output", "call_id": "a", "output": "valid output"},
                {"type": "function_call_output", "call_id": "a", "output": "late duplicate"},
                {"type": "function_call_output", "output": "another unidentified output"},
            ],
        },
    )

    first, assistant, following = payload["messages"]
    assert assistant["role"] == "assistant"
    assert all(block["type"] == "text" for block in first["content"])
    assert "unidentified output" in first["content"][-1]["text"]
    results = following["content"][:2]
    assert {block["tool_use_id"] for block in results} == {"a", "b"}
    assert next(block for block in results if block["tool_use_id"] == "a")["content"] == (
        "valid output"
    )
    assert next(block for block in results if block["tool_use_id"] == "b")["is_error"]
    evidence = following["content"][2:]
    assert all(block["type"] == "text" for block in evidence)
    assert all(value in str(evidence) for value in (
        "old output", "late duplicate", "another unidentified output",
    ))


def test_custom_tool_becomes_string_parameter_and_is_tracked():
    tools, freeform, renames = collect_tools(
        [
            {
                "type": "custom",
                "name": "apply_patch",
                "description": "Edit files.",
                "format": {"type": "grammar", "syntax": "lark", "definition": "start: patch"},
            },
            {
                "type": "function",
                "name": "weird.name",
                "description": "Dotted name.",
                "parameters": {"type": "object", "properties": {}},
            },
            {"type": "web_search"},
            {"type": "tool_search", "execution": "client"},
        ]
    )

    assert freeform == {"apply_patch"}
    assert [tool["name"] for tool in tools] == ["apply_patch", "weird_name"]
    assert renames == {"weird_name": "weird.name"}
    patch_tool = tools[0]
    assert patch_tool["input_schema"]["required"] == ["input"]
    assert "start: patch" in patch_tool["description"]
    # Unsupported hosted tools are dropped rather than mis-declared.
    assert len(tools) == 2


def test_repeated_declarations_are_declared_once_but_namespaces_stay_distinct():
    grammar = {"type": "grammar", "syntax": "lark", "definition": "start: patch"}
    tools, freeform, renames = collect_tools(
        [
            {"type": "function", "name": "shell", "parameters": {"type": "object"}},
            {"type": "function", "name": "shell", "parameters": {"type": "object"}},
            {
                "type": "namespace",
                "name": "outer",
                "tools": [
                    {"type": "custom", "name": "apply_patch", "format": grammar},
                    {"type": "custom", "name": "apply_patch", "format": grammar},
                ],
            },
            {"type": "custom", "name": "apply_patch", "format": {**grammar, "definition": "x"}},
        ]
    )

    # An exact repeat is dropped, but the same bare name in another namespace is a
    # different tool and keeps its own declaration.
    assert [tool["name"] for tool in tools] == ["shell", "outer__apply_patch", "apply_patch"]
    assert freeform == {"outer__apply_patch", "apply_patch"}
    assert renames == {"outer__apply_patch": "apply_patch"}
    assert "start: patch" in tools[1]["description"]
    assert tools[2]["description"].endswith("\nx")


def _function(name, description=""):
    return {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": {"type": "object", "properties": {}},
    }


def _emit_call(tools, anthropic_name, call_id, arguments="{}"):
    stream = ResponsesStream("resp_ns", "claude-sonnet-5", request_body={"tools": tools})
    events = stream.feed(
        "content_block_start",
        {"index": 0, "content_block": {"type": "tool_use", "id": call_id, "name": anthropic_name}},
    )
    events += stream.feed(
        "content_block_delta",
        {"index": 0, "delta": {"type": "input_json_delta", "partial_json": arguments}},
    )
    events += stream.feed("content_block_stop", {"index": 0})
    for event in events:
        data = json.loads(event.decode().split("data: ", 1)[1])
        if data["type"] == "response.output_item.done":
            return data["item"]
    raise AssertionError("no completed tool item")


def test_namespaced_tools_round_trip_through_declaration_stream_and_history():
    tools = [
        {"type": "namespace", "name": "alpha", "tools": [_function("spawn_agent", "alpha")]},
        {"type": "namespace", "name": "beta", "tools": [_function("spawn_agent", "beta")]},
        _function("spawn_agent", "default"),
    ]
    declared, _, _ = collect_tools(tools)
    by_description = {tool["description"]: tool["name"] for tool in declared}
    # The default tool keeps its bare name, so existing history stays valid.
    assert by_description["default"] == "spawn_agent"
    assert len(set(by_description.values())) == 3

    calls = {
        description: _emit_call(tools, name, f"toolu_{description}")
        for description, name in by_description.items()
    }
    # Every call returns to Codex under the namespace and name it was declared with.
    assert {(call["name"], call.get("namespace")) for call in calls.values()} == {
        ("spawn_agent", "alpha"),
        ("spawn_agent", "beta"),
        ("spawn_agent", None),
    }
    assert "namespace" not in calls["default"]

    body = {
        "model": "claude-sonnet-5",
        "tools": tools,
        "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]},
            *calls.values(),
            *[
                {
                    "type": "function_call_output",
                    "call_id": call["call_id"],
                    "output": call["call_id"],
                }
                for call in calls.values()
            ],
        ],
    }
    original = copy.deepcopy(body)
    payload, _, _ = translate_request(body)
    assert body == original

    replayed = {
        block["id"]: block["name"]
        for message in payload["messages"]
        for block in message["content"]
        if isinstance(block, dict) and block.get("type") == "tool_use"
    }
    assert replayed == {
        f"toolu_{description}": name for description, name in by_description.items()
    }
    results = {
        block["tool_use_id"]: block["content"]
        for message in payload["messages"]
        for block in message["content"]
        if isinstance(block, dict) and block.get("type") == "tool_result"
    }
    assert results == {call["call_id"]: call["call_id"] for call in calls.values()}


def test_single_namespaced_tool_returns_with_namespace_without_guessing_legacy_identity():
    tools = [
        {
            "type": "namespace",
            "name": "agentroute_collaboration",
            "tools": [_function("spawn_agent")],
        }
    ]
    declared, _, renames = collect_tools(tools)

    assert [tool["name"] for tool in declared] == ["agentroute_collaboration__spawn_agent"]
    assert renames == {"agentroute_collaboration__spawn_agent": "spawn_agent"}
    call = _emit_call(tools, declared[0]["name"], "toolu_1")
    assert call["namespace"] == "agentroute_collaboration"
    # Missing history identity is not guessed from current declarations. It stays
    # distinct until the native caller repairs it from its original evidence.
    legacy = {
        "type": "function_call",
        "call_id": "toolu_0",
        "name": "spawn_agent",
        "arguments": "{}",
    }
    payload, _, _ = translate_request(
        {"model": "claude-sonnet-5", "tools": tools, "input": [legacy]}
    )
    assert payload["messages"][0]["content"][0]["name"] == "spawn_agent"


def test_namespaced_freeform_tool_returns_a_namespaced_custom_call():
    grammar = {"type": "grammar", "syntax": "lark", "definition": "start: patch"}
    tools = [
        {
            "type": "namespace",
            "name": "edit",
            "tools": [{"type": "custom", "name": "apply_patch", "format": grammar}],
        },
        {"type": "custom", "name": "apply_patch", "format": grammar},
    ]
    declared, freeform, _ = collect_tools(tools)
    qualified = next(tool["name"] for tool in declared if tool["name"] != "apply_patch")
    stream = ResponsesStream("resp_c", "claude-sonnet-5", freeform, request_body={"tools": tools})
    events = stream.feed(
        "content_block_start",
        {"index": 0, "content_block": {"type": "tool_use", "id": "toolu_c", "name": qualified}},
    )
    events += stream.feed(
        "content_block_delta",
        {
            "index": 0,
            "delta": {
                "type": "input_json_delta",
                "partial_json": json.dumps({"input": "patch"}),
            },
        },
    )
    events += stream.feed("content_block_stop", {"index": 0})
    item = json.loads(events[1].decode().split("data: ", 1)[1])["item"]
    assert (item["type"], item["name"], item["namespace"], item["input"]) == (
        "custom_tool_call",
        "apply_patch",
        "edit",
        "patch",
    )


def test_long_namespaced_names_stay_valid_unique_and_stable():
    namespace = "n" * 70
    tools = [
        {"type": "namespace", "name": namespace + "a", "tools": [_function("t" * 40)]},
        {"type": "namespace", "name": namespace + "b", "tools": [_function("t" * 40)]},
        _function("t" * 40),
    ]
    first, _, _ = collect_tools(tools)
    second, _, _ = collect_tools(tools)

    names = [tool["name"] for tool in first]
    assert names == [tool["name"] for tool in second]
    assert len(set(names)) == 3
    assert all(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) for name in names)


def test_forced_tool_choice_resolves_the_namespaced_tool():
    tools = [
        {"type": "namespace", "name": "alpha", "tools": [_function("run", "alpha")]},
        _function("run", "default"),
    ]
    body = {
        "model": "claude-sonnet-5",
        "tools": tools,
        "input": [],
        "tool_choice": {"type": "function", "name": "run", "namespace": "alpha"},
    }
    payload, _, _ = translate_request(body)

    assert [tool["description"] for tool in payload["tools"]] == ["alpha"]
    assert payload["tool_choice"]["name"] == payload["tools"][0]["name"] != "run"


def test_undeclared_namespaced_history_call_does_not_alias_a_declared_tool():
    tools = [_function("run", "default")]
    call = {
        "type": "function_call",
        "call_id": "toolu_x",
        "name": "run",
        "namespace": "gone",
        "arguments": "{}",
    }
    payload, _, _ = translate_request(
        {"model": "claude-sonnet-5", "tools": tools, "input": [call]}
    )

    assert payload["messages"][0]["content"][0]["name"] != "run"



@pytest.mark.parametrize("namespace", [None, "", "functions"])
def test_default_namespace_history_does_not_alias_collaboration(namespace):
    tools = [
        {"type": "namespace", "name": "agentroute_collaboration", "tools": [_function("run")]},
        {"type": "namespace", "name": "functions", "tools": [_function("run")]},
    ]
    call = {"type": "function_call", "name": "run", "namespace": namespace,
            "call_id": "legacy", "arguments": "{}"}
    payload, _, _ = translate_request({"tools": tools, "input": [call]})
    assert payload["messages"][0]["content"][0]["name"] == "run"
    emitted = _emit_call(tools, "run", "new")
    assert emitted["namespace"] == "functions"


def test_removed_historical_tools_never_alias_current_or_each_other():
    calls = [
        {"type": "function_call", "name": "run", "namespace": ns,
         "call_id": ns, "arguments": "{}"}
        for ns in ("gone", "other")
    ]
    tools = [_function("run"), _function("gone__run")]
    body = {"tools": tools, "input": calls}
    original = copy.deepcopy(body)
    payload, _, _ = translate_request(body)
    names = [part["name"] for msg in payload["messages"] for part in msg["content"]
             if part.get("type") == "tool_use"]
    assert len(set(names)) == 2
    assert set(names).isdisjoint(tool["name"] for tool in payload["tools"])
    assert body == original
    without_tools, _, _ = translate_request({"input": calls})
    assert len({part["name"] for msg in without_tools["messages"] for part in msg["content"]
                if part.get("type") == "tool_use"}) == 2


@pytest.mark.parametrize("choice", [
    {"type": "function", "namespace": "gone", "name": "run"},
    {"type": "custom", "name": "run"},
])
def test_forced_tool_choice_rejects_undeclared_identity_or_wrong_kind(choice):
    with pytest.raises(ValueError, match="not in the available tool list"):
        translate_request({"tools": [_function("run"), _function("gone__run")],
                           "input": [], "tool_choice": choice})


def test_catalog_allocation_is_independent_of_declaration_order():
    from agentroute.claude_bridge import collect_tool_catalog
    tools = [
        {"type": "namespace", "name": ns, "tools": [_function("run")]}
        for ns in ("beta", "alpha", "functions")
    ]
    assert collect_tool_catalog(tools).names == collect_tool_catalog(list(reversed(tools))).names

def test_tool_choice_maps_to_anthropic_modes():
    base = {
        "model": "claude-haiku-4-5-20251001",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "hi"}],
            }
        ],
        "tools": [
            {
                "type": "function",
                "name": "t",
                "description": "",
                "parameters": {"type": "object", "properties": {}},
            }
        ],
    }
    assert translate_request({**base, "tool_choice": "none"})[0]["tool_choice"] == {"type": "none"}
    assert translate_request({**base, "tool_choice": "required"})[0]["tool_choice"] == {
        "type": "any"
    }
    assert translate_request({**base, "tool_choice": "auto"})[0]["tool_choice"] == {"type": "auto"}
    assert "tools" not in translate_request({**base, "tools": []})[0]


def test_tool_name_sanitizing_respects_anthropic_limits():
    assert anthropic_tool_name("weird.name") == "weird_name"
    assert anthropic_tool_name("nested/tool:name") == "nested_tool_name"
    assert len(anthropic_tool_name("x" * 80)) == 64
    assert anthropic_tool_name("") == "tool"


def test_long_context_beta_is_omitted_for_models_that_reject_it():
    sonnet = anthropic_headers("token", "claude-sonnet-5", "claude-code")["anthropic-beta"]
    haiku = anthropic_headers("token", "claude-haiku-4-5-20251001", "claude-code")["anthropic-beta"]

    assert LONG_CONTEXT_BETA in sonnet
    assert LONG_CONTEXT_BETA not in haiku
    assert "oauth-2025-04-20" in sonnet
    assert all(beta in sonnet for beta in CLAUDE_CODE_BETAS)


def test_api_key_mode_uses_api_key_header_and_plain_betas():
    headers = anthropic_headers("secret-key", "claude-sonnet-5", "api-key")

    assert headers["x-api-key"] == "secret-key"
    assert "authorization" not in headers
    assert headers["anthropic-beta"] == ",".join(API_KEY_BETAS)
    assert "You are Claude Code" not in json.dumps(headers)


def test_api_key_credential_rejects_empty_values():
    with pytest.raises(CredentialError):
        ApiKeyCredential("")


def test_fable_5_2_requests_drop_block_thinking_binding():
    for mode in ("claude-code", "api-key"):
        fable = anthropic_headers("token", "claude-fable-5-2", mode)["anthropic-beta"]
        opus = anthropic_headers("token", "claude-opus-5-5", mode)["anthropic-beta"]
        assert THINKING_BINDING_BETA in fable.split(",")
        assert THINKING_BINDING_BETA not in opus.split(",")
    payload, _, _ = translate_request({"model": "claude-fable-5-2", "input": []})
    assert payload["thinking"] == {
        "type": "adaptive",
        "display": "summarized",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    assert payload["max_tokens"] == 128000
    for model in ("claude-fable-5-1", "claude-opus-5-5"):
        payload, _, _ = translate_request({"model": model, "input": []})
        assert "block_binding" not in payload["thinking"]


def test_claude_code_version_mirrors_installed_cli_or_pinned_floor(tmp_path):
    from agentroute.claude_bridge import (
        CC_VERSION_FALLBACK,
        installed_claude_code_version,
    )

    newer = tmp_path / "versions" / "9.9.9"
    newer.parent.mkdir()
    newer.write_text("", encoding="utf-8")
    link = tmp_path / "claude"
    link.symlink_to(newer)
    assert installed_claude_code_version(environ={}, which=lambda _: str(link)) == "9.9.9"
    # Fable 5.2 needs at least the pinned floor; an older install never lowers it.
    older = tmp_path / "versions" / "2.1.283"
    older.write_text("", encoding="utf-8")
    assert (
        installed_claude_code_version(environ={}, which=lambda _: str(older))
        == CC_VERSION_FALLBACK
    )
    assert installed_claude_code_version(environ={}, which=lambda _: None) == CC_VERSION_FALLBACK
    assert (
        installed_claude_code_version(
            environ={"AGENTROUTE_CLAUDE_CODE_VERSION": "3.0.1"}, which=lambda _: None
        )
        == "3.0.1"
    )
    assert tuple(int(p) for p in CC_VERSION_FALLBACK.split(".")) >= (2, 1, 290)


def test_bridge_logs_upstream_input_transformations(bridge_server, monkeypatch):
    server, captured = bridge_server
    logs: list[str] = []
    monkeypatch.setattr(BridgeHandler, "logger", staticmethod(logs.append))
    captured["message_start"] = {
        "message": {
            "usage": {"input_tokens": 5},
            "input_transformations": [
                {"type": "prefix_binding_mismatch", "action": "drop_block", "index": 3}
            ],
        }
    }
    host, port = server.server_address[:2]
    body = json.dumps(
        {
            "model": "claude-sonnet-5",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
            "stream": True,
        }
    ).encode()
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/responses",
        data=body,
        headers={"content-type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        assert response.status == 200
        response.read()
    assert any("prefix_binding_mismatch" in line for line in logs)


def test_resolve_credential_prefers_api_key_and_honours_explicit_modes(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert resolve_credential("claude-code").mode == "claude-code"
    assert resolve_credential("auto").mode == "claude-code"
    assert resolve_credential("api-key", api_key="abc").mode == "api-key"
    assert resolve_credential("auto", api_key="abc").mode == "api-key"
    with pytest.raises(CredentialError):
        resolve_credential("banana")


def _keychain_payload(*, expires_in_ms: int, access: str = "old-access"):
    return {
        "claudeAiOauth": {
            "accessToken": access,
            "refreshToken": "old-refresh",
            "expiresAt": int(time.time() * 1000) + expires_in_ms,
        }
    }


class _FakeOAuthResponse:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeOAuthResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://platform.claude.com/v1/oauth/token", code, "error", None, io.BytesIO(body)
    )


def _credential(monkeypatch, payload, urlopen):
    credential = ClaudeCodeCredential(urlopen=urlopen, sleep=lambda _seconds: None)
    monkeypatch.setattr(credential, "_read_keychain", lambda: copy.deepcopy(payload))
    written: dict = {}
    monkeypatch.setattr(
        credential,
        "_write_keychain",
        lambda new_payload: written.setdefault("payload", copy.deepcopy(new_payload)),
    )
    return credential, written


def test_refresh_sends_claude_cli_user_agent_and_persists_the_rotation(monkeypatch):
    seen: list[dict] = []

    def urlopen(request, timeout=None):
        seen.append({key.lower(): value for key, value in request.headers.items()})
        return _FakeOAuthResponse(
            {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600}
        )

    credential, written = _credential(monkeypatch, _keychain_payload(expires_in_ms=-1000), urlopen)

    assert credential.token() == "new-access"
    # `claude-code/<version>` is answered with 429 and an unknown agent with
    # Cloudflare 403 Error 1010, so only the claude-cli form reaches the handler.
    assert seen[0]["user-agent"] == CLAUDE_CODE_USER_AGENT
    assert seen[0]["user-agent"].startswith("claude-cli/")
    assert "claude-code/" not in seen[0]["user-agent"]
    oauth = written["payload"]["claudeAiOauth"]
    assert oauth["accessToken"] == "new-access"
    assert oauth["refreshToken"] == "new-refresh"
    assert oauth["expiresAt"] > time.time() * 1000


def test_refresh_retries_a_rate_limited_attempt(monkeypatch):
    attempts: list[int] = []
    slept: list[float] = []

    def urlopen(request, timeout=None):
        attempts.append(1)
        if len(attempts) == 1:
            raise _http_error(429, b'{"error": {"type": "rate_limit_error"}}')
        return _FakeOAuthResponse({"access_token": "new-access", "expires_in": 3600})

    credential = ClaudeCodeCredential(urlopen=urlopen, sleep=slept.append)
    monkeypatch.setattr(
        credential, "_read_keychain", lambda: _keychain_payload(expires_in_ms=-1000)
    )
    monkeypatch.setattr(credential, "_write_keychain", lambda payload: None)

    assert credential.token() == "new-access"
    assert len(attempts) == 2
    assert slept == [2.0]


def test_refresh_reports_dead_and_blocked_credentials_clearly(monkeypatch):
    def dead(request, timeout=None):
        raise _http_error(400, b'{"error": "invalid_grant"}')

    credential, written = _credential(monkeypatch, _keychain_payload(expires_in_ms=-1000), dead)
    with pytest.raises(CredentialError, match="run `claude` and /login"):
        credential.token()
    assert written == {}

    def blocked(request, timeout=None):
        raise _http_error(403, b'{"title": "Error 1010: Access denied"}')

    credential, _ = _credential(monkeypatch, _keychain_payload(expires_in_ms=-1000), blocked)
    with pytest.raises(CredentialError, match="Cloudflare"):
        credential.token()


def test_failed_refresh_does_not_hammer_the_endpoint(monkeypatch):
    attempts: list[int] = []

    def urlopen(request, timeout=None):
        attempts.append(1)
        raise _http_error(429, b'{"error": {"type": "rate_limit_error"}}')

    credential = ClaudeCodeCredential(urlopen=urlopen, sleep=lambda _seconds: None)
    monkeypatch.setattr(
        credential, "_read_keychain", lambda: _keychain_payload(expires_in_ms=-1000)
    )
    monkeypatch.setattr(credential, "_write_keychain", lambda payload: None)

    with pytest.raises(CredentialError):
        credential.token()
    first_round = len(attempts)
    assert first_round == 3
    with pytest.raises(CredentialError, match="rate limiting"):
        credential.token()
    assert len(attempts) == first_round, "the cooldown should stop further attempts"
    assert REFRESH_FAILURE_COOLDOWN_SECONDS > 0


def test_still_valid_token_is_used_when_the_refresh_fails(monkeypatch):
    def urlopen(request, timeout=None):
        raise _http_error(429, b'{"error": {"type": "rate_limit_error"}}')

    payload = _keychain_payload(expires_in_ms=60_000, access="still-good")
    remaining = int(payload["claudeAiOauth"]["expiresAt"]) - time.time() * 1000
    assert remaining < CREDENTIAL_EXPIRY_SKEW_MS
    credential, _ = _credential(monkeypatch, payload, urlopen)

    assert credential.token() == "still-good"


def test_catalog_follows_backend_tiers_without_duplicates():
    config = default_config()
    config.backends["claude"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="agentroute-claude",
        display_name="Claude",
        base_url="http://127.0.0.1:8090/v1",
        tiers={
            "fast": ModelTarget(model="claude-haiku-4-5-20251001"),
            "normal": ModelTarget(model="claude-sonnet-5"),
            "smart": ModelTarget(model="claude-sonnet-5"),
            "max": ModelTarget(model="claude-opus-5-5"),
        },
    )

    assert catalog_from_config(config) == [
        ("claude-haiku-4-5-20251001", 200_000),
        ("claude-sonnet-5", 200_000),
        ("claude-opus-5-5", 1_000_000),
    ]


def test_model_catalog_exposes_codex_descriptor_fields():
    payload = model_catalog([("claude-sonnet-5", 200_000)])

    assert payload["object"] == "list"
    assert payload["data"] == [{"id": "claude-sonnet-5"}]
    descriptor = payload["models"][0]
    assert descriptor["slug"] == "claude-sonnet-5"
    assert descriptor["apply_patch_tool_type"] == "freeform"
    assert descriptor["shell_type"] == "unified_exec"
    assert descriptor["context_window"] == 200_000
    # Codex refuses view_image and strips attachments unless the descriptor
    # advertises image input.
    assert descriptor["input_modalities"] == ["text", "image"]
    assert descriptor["model_messages"]["instructions_template"] == ""


def test_bridge_removes_codex_identity_from_forwarded_instructions():
    guidance = (
        "You are Codex, an agent based on GPT-6. You and the user share one workspace.\n"
        "\n# Personality\nAs Codex, you are curious and careful.\n"
        "Use the `codex_apps` MCP when needed.\n"
    )
    neutral = neutralize_codex_identity(guidance)
    assert neutral == (
        "You and the user share one workspace.\n\n# Personality\n"
        "You are curious and careful.\nUse the `codex_apps` MCP when needed.\n"
    )
    assert neutralize_codex_identity("You are ChatGPT, a large language model. Be helpful.\n") == (
        "Be helpful.\n"
    )
    payload, _, _ = translate_request(
        {"model": DEFAULT_MODEL, "instructions": guidance, "input": []},
        mode="claude-code",
    )
    assert payload["system"][-1]["text"] == neutral
    assert payload["system"][1]["text"].startswith("You are Claude Code,")


def test_bridge_neutralizes_model_switch_guidance_without_rewriting_user_text():
    switch = (
        "The user was previously using a different model. Please continue the conversation "
        "according to the following instructions:\n\n"
        "You are Codex, an agent based on GPT-6. Follow the user's task."
    )
    payload, _, _ = translate_request(
        {
            "model": DEFAULT_MODEL,
            "input": [
                {
                    "type": "message",
                    "role": "developer",
                    "content": [
                        {"type": "input_text", "text": switch},
                    ],
                },
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "The file says You are Codex."},
                    ],
                },
            ],
        },
        mode="api-key",
    )
    assert "You are Codex" not in payload["messages"][0]["content"][0]["text"]
    assert "Follow the user's task." in payload["messages"][0]["content"][0]["text"]
    assert payload["messages"][1]["content"][0]["text"] == "The file says You are Codex."


def test_tool_result_keeps_an_image_returned_by_view_image():
    payload, _, _ = translate_request(
        {
            "model": DEFAULT_MODEL,
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "look at this"}],
                },
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "toolu_1",
                    "name": "view_image",
                    "arguments": '{"path": "/tmp/shot.png"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "toolu_1",
                    "output": [
                        {
                            "type": "input_image",
                            "image_url": "data:image/png;base64,QUJD",
                        }
                    ],
                },
            ],
        },
        mode="claude-code",
    )

    tool_result = payload["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result"
    assert tool_result["content"] == [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
        }
    ]


def _image_url(size, image_format="PNG", mode="RGB"):
    buffer = io.BytesIO()
    Image.new(mode, size).save(buffer, format=image_format)
    media = {"PNG": "png", "JPEG": "jpeg", "WEBP": "webp", "GIF": "gif"}[image_format]
    return f"data:image/{media};base64,{base64.b64encode(buffer.getvalue()).decode()}"


@pytest.mark.parametrize("count,expected", [(20, (2048, 1024)), (21, (2000, 1000))])
def test_many_image_limit_counts_history_and_nested_tool_results(count, expected):
    small = {"type": "input_image", "image_url": _image_url((8, 8))}
    large = {"type": "input_image", "image_url": _image_url((2048, 1024))}
    portrait = {"type": "input_image", "image_url": _image_url((1024, 2048))}
    body = {
        "input": [
            {"type": "message", "role": "user", "content": [large, *[small] * (count - 2)]},
            {"type": "function_call", "call_id": "shot", "name": "view_image", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "shot", "output": [portrait]},
        ],
    }
    original = copy.deepcopy(body)
    payload, _, _ = translate_request(body)
    prompt_source = payload["messages"][0]["content"][0]["source"]
    tool_source = payload["messages"][-1]["content"][0]["content"][0]["source"]
    with Image.open(io.BytesIO(base64.b64decode(prompt_source["data"]))) as img:
        assert img.size == expected
    with Image.open(io.BytesIO(base64.b64decode(tool_source["data"]))) as img:
        assert img.size == expected[::-1]
    assert len(payload["messages"][0]["content"]) + 1 == count
    assert (
        payload["messages"][0]["content"][1]["source"]["data"] == small["image_url"].split(",")[1]
    )
    assert body == original
    if count == 20:
        assert prompt_source["data"] == large["image_url"].split(",")[1]


@pytest.mark.parametrize(
    "image_format,mode", [("PNG", "RGBA"), ("JPEG", "RGB"), ("WEBP", "RGB"), ("GIF", "P")]
)
def test_many_image_resize_keeps_supported_formats(image_format, mode):
    url = _image_url((2001, 400), image_format, mode)
    payload, _, _ = translate_request(
        {
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": url}] * 21,
                }
            ]
        }
    )
    source = payload["messages"][0]["content"][0]["source"]
    with Image.open(io.BytesIO(base64.b64decode(source["data"]))) as img:
        assert img.size == (2000, 400)
        assert source["media_type"] == Image.MIME[img.format]
        if mode == "RGBA":
            assert img.mode == "RGBA"


def test_single_image_is_clamped_to_anthropic_absolute_dimension_limit():
    payload, _, _ = translate_request(
        {
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": _image_url((8001, 8))}],
                }
            ]
        }
    )
    source = payload["messages"][0]["content"][0]["source"]
    with Image.open(io.BytesIO(base64.b64decode(source["data"]))) as img:
        assert img.size == (8000, 8)


def test_tool_result_stays_text_when_no_image_is_present():
    payload, _, _ = translate_request(
        {
            "model": DEFAULT_MODEL,
            "input": [
                {"type": "function_call", "call_id": "toolu_1", "name": "read"},
                {
                    "type": "function_call_output",
                    "call_id": "toolu_1",
                    "output": [{"type": "input_text", "text": "hello"}],
                }
            ],
        },
        mode="claude-code",
    )

    assert payload["messages"][-1]["content"][0]["content"] == "hello"


def test_stream_emits_text_deltas_then_completed():
    stream = ResponsesStream("resp_1", "claude-sonnet-5")
    events = []
    events += stream.feed("message_start", {"message": {"usage": {"input_tokens": 11}}})
    events += stream.feed("content_block_start", {"index": 0, "content_block": {"type": "text"}})
    events += stream.feed(
        "content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "He"}}
    )
    events += stream.feed(
        "content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "llo"}}
    )
    events += stream.feed("content_block_stop", {"index": 0})
    events += stream.feed(
        "message_delta", {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}}
    )
    events += stream.feed("message_stop", {})

    kinds = [json.loads(chunk.decode().split("data: ", 1)[1])["type"] for chunk in events]
    assert kinds == [
        "response.created",
        "response.output_item.added",
        "response.output_text.delta",
        "response.output_text.delta",
        "response.output_item.done",
        "response.completed",
    ]
    # Codex panics on a text delta that arrives before its item is announced.
    announced = json.loads(events[1].decode().split("data: ", 1)[1])
    assert announced["item"] == {
        "type": "message",
        "id": f"msg_{stream.item_scope}_1",
        "role": "assistant",
        "content": [{"type": "output_text", "text": ""}],
    }
    deltas = [
        json.loads(chunk.decode().split("data: ", 1)[1])["delta"]
        for chunk in events
        if b"output_text.delta" in chunk
    ]
    assert deltas == ["He", "llo"]
    completed = json.loads(events[-1].decode().split("data: ", 1)[1])
    assert completed["response"]["usage"]["input_tokens"] == 11
    assert completed["response"]["usage"]["total_tokens"] == 13
    assert completed["response"]["output"][0]["content"] == [
        {"type": "output_text", "text": "Hello"}
    ]
    assert completed["response"]["output"][0]["phase"] == "final_answer"


def test_stream_skips_empty_text_blocks():
    stream = ResponsesStream("resp_empty", "claude-sonnet-5")
    events = []
    events += stream.feed("message_start", {"message": {"usage": {"input_tokens": 1}}})
    events += stream.feed("content_block_start", {"index": 0, "content_block": {"type": "text"}})
    events += stream.feed("content_block_stop", {"index": 0})
    events += stream.feed("message_stop", {})

    kinds = [json.loads(chunk.decode().split("data: ", 1)[1])["type"] for chunk in events]
    # An empty assistant message would otherwise be replayed into the transcript.
    assert kinds == ["response.created", "response.completed"]


def test_stream_maps_function_calls_to_responses_items():
    stream = ResponsesStream("resp_2", "claude-sonnet-5")
    events = []
    events += stream.feed(
        "content_block_start",
        {"index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "get_weather"}},
    )
    events += stream.feed(
        "content_block_delta",
        {"index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"city":'}},
    )
    events += stream.feed(
        "content_block_delta",
        {"index": 0, "delta": {"type": "input_json_delta", "partial_json": '"BP"}'}},
    )
    events += stream.feed("content_block_stop", {"index": 0})
    events += stream.feed("message_stop", {})

    added = json.loads(events[0].decode().split("data: ", 1)[1])
    assert added["type"] == "response.output_item.added"
    assert added["item"] == {
        "type": "function_call",
        "id": f"fc_{stream.item_scope}_1",
        "call_id": "toolu_1",
        "name": "get_weather",
        "arguments": '{"city": "BP"}',
    }


def test_stream_emits_freeform_custom_tool_input():
    stream = ResponsesStream("resp_3", "claude-sonnet-5", freeform={"apply_patch"})
    events = []
    events += stream.feed(
        "content_block_start",
        {"index": 0, "content_block": {"type": "tool_use", "id": "toolu_2", "name": "apply_patch"}},
    )
    events += stream.feed(
        "content_block_delta",
        {
            "index": 0,
            "delta": {
                "type": "input_json_delta",
                "partial_json": json.dumps({"input": "*** Begin Patch\n*** End Patch"}),
            },
        },
    )
    events += stream.feed("content_block_stop", {"index": 0})

    delta = json.loads(events[0].decode().split("data: ", 1)[1])
    assert delta["type"] == "response.custom_tool_call_input.delta"
    assert delta["delta"] == "*** Begin Patch\n*** End Patch"
    item = json.loads(events[1].decode().split("data: ", 1)[1])["item"]
    assert item["type"] == "custom_tool_call"
    assert item["name"] == "apply_patch"
    assert item["input"] == "*** Begin Patch\n*** End Patch"


def test_stream_restores_renamed_tool_names():
    stream = ResponsesStream("resp_4", "claude-sonnet-5", renames={"weird_name": "weird.name"})
    events = []
    events += stream.feed(
        "content_block_start",
        {"index": 0, "content_block": {"type": "tool_use", "id": "t1", "name": "weird_name"}},
    )
    events += stream.feed(
        "content_block_delta",
        {"index": 0, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
    )
    events += stream.feed("content_block_stop", {"index": 0})

    item = json.loads(events[0].decode().split("data: ", 1)[1])["item"]
    assert item["name"] == "weird.name"


def test_stream_reports_upstream_errors_as_response_failed():
    stream = ResponsesStream("resp_5", "claude-sonnet-5")
    events = stream.feed("error", {"error": {"type": "rate_limit_error", "message": "slow down"}})

    failed = json.loads(events[0].decode().split("data: ", 1)[1])
    assert failed["type"] == "response.failed"
    assert failed["response"]["error"] == {
        "code": "rate_limit_error",
        "message": "slow down",
    }


def test_stream_completes_text_item_before_the_following_tool_call():
    """Codex records items in arrival order, so the preamble must close first."""
    stream = ResponsesStream("resp_order", "claude-sonnet-5")
    events = []
    events += stream.feed("message_start", {"message": {"usage": {"input_tokens": 1}}})
    events += stream.feed("content_block_start", {"index": 0, "content_block": {"type": "text"}})
    events += stream.feed(
        "content_block_delta",
        {"index": 0, "delta": {"type": "text_delta", "text": "Checking the repo."}},
    )
    events += stream.feed("content_block_stop", {"index": 0})
    events += stream.feed(
        "content_block_start",
        {"index": 1, "content_block": {"type": "tool_use", "id": "toolu_a", "name": "exec"}},
    )
    events += stream.feed(
        "content_block_delta",
        {"index": 1, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
    )
    events += stream.feed("content_block_stop", {"index": 1})
    events += stream.feed("message_stop", {})

    payloads = [json.loads(chunk.decode().split("data: ", 1)[1]) for chunk in events]
    kinds = [payload["type"] for payload in payloads]
    assert kinds == [
        "response.created",
        "response.output_item.added",
        "response.output_text.delta",
        "response.output_item.done",
        "response.output_item.added",
        "response.output_item.done",
        "response.completed",
    ]
    done = payloads[3]
    assert done["item"]["type"] == "message"
    assert done["item"]["phase"] == "commentary"
    assert done["item"]["content"] == [{"type": "output_text", "text": "Checking the repo."}]
    # The message item is emitted once, ahead of the tool call, with its own index.
    assert [payload["output_index"] for payload in payloads if "output_index" in payload] == [
        0,
        0,
        0,
        1,
        1,
    ]
    completed = payloads[-1]["response"]["output"]
    assert [item["type"] for item in completed] == ["message", "function_call"]


def test_stream_item_ids_are_unique_across_requests():
    first = ResponsesStream("resp_alpha", "claude-sonnet-5")
    second = ResponsesStream("resp_beta", "claude-sonnet-5")
    for stream in (first, second):
        stream.feed("content_block_start", {"index": 0, "content_block": {"type": "text"}})
        stream.feed(
            "content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "hi"}}
        )
        stream.feed("content_block_stop", {"index": 0})
        stream.feed("message_delta", {"delta": {"stop_reason": "end_turn"}})
        stream.feed("message_stop", {})

    assert first.items[0]["id"] != second.items[0]["id"]


def test_trailing_assistant_turn_is_repaired_for_anthropic():
    payload, _, _ = translate_request(
        {
            "model": DEFAULT_MODEL,
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "ship it"}],
                },
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "toolu_1",
                    "name": "exec_command",
                    "arguments": '{"cmd": "ls"}',
                },
            ],
        },
        mode="claude-code",
    )

    assert [message["role"] for message in payload["messages"]] == ["user", "assistant", "user"]
    recovered = payload["messages"][-1]["content"]
    assert recovered == [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_1",
            "content": "Tool output unavailable: the previous turn was interrupted.",
            "is_error": True,
        }
    ]


def test_trailing_assistant_text_gets_a_continuation_turn():
    payload, _, _ = translate_request(
        {
            "model": DEFAULT_MODEL,
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "ship it"}],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Reading the files next."}],
                },
            ],
        },
        mode="claude-code",
    )

    assert [message["role"] for message in payload["messages"]] == ["user", "assistant", "user"]
    assert payload["messages"][-1]["content"] == [{"type": "text", "text": "Continue."}]


_UNIFIED_HEADERS = {
    "anthropic-ratelimit-unified-status": "allowed",
    "anthropic-ratelimit-unified-representative-claim": "five_hour",
    "anthropic-ratelimit-unified-5h-status": "allowed",
    "anthropic-ratelimit-unified-5h-utilization": "0.74",
    "anthropic-ratelimit-unified-5h-reset": "1790460000",
    "anthropic-ratelimit-unified-7d-status": "allowed",
    "anthropic-ratelimit-unified-7d-utilization": "0.08",
    "anthropic-ratelimit-unified-7d-reset": "1790942400",
}


def test_unified_rate_limits_become_codex_limit_headers():
    """Anthropic fractions must reach Codex as percentages and unix seconds."""
    snapshot = parse_unified_rate_limits(_UNIFIED_HEADERS)

    assert snapshot is not None
    assert snapshot["windows"]["five_hour"] == {
        "used_percent": 74.0,
        "window_minutes": 300,
        "resets_at": 1790460000,
        "status": "allowed",
    }
    assert snapshot["windows"]["seven_day"]["used_percent"] == 8.0
    assert snapshot["windows"]["seven_day"]["window_minutes"] == 10080

    assert codex_rate_limit_headers(snapshot) == {
        "x-claude-limit-name": "Claude",
        "x-claude-primary-used-percent": "74",
        "x-claude-primary-window-minutes": "300",
        "x-claude-primary-reset-at": "1790460000",
        "x-claude-secondary-used-percent": "8",
        "x-claude-secondary-window-minutes": "10080",
        "x-claude-secondary-reset-at": "1790942400",
    }
    assert describe_usage(snapshot) == "5h 74%; 7d 8%"


def test_unified_rate_limits_accept_percentages_and_partial_windows():
    """A value above 1 is already a percentage, and a missing window is omitted."""
    snapshot = parse_unified_rate_limits({"anthropic-ratelimit-unified-5h-utilization": "83.5"})

    assert snapshot is not None
    assert snapshot["windows"]["five_hour"]["used_percent"] == 83.5
    assert "seven_day" not in snapshot["windows"]
    headers = codex_rate_limit_headers(snapshot)
    assert headers["x-claude-primary-used-percent"] == "83.5"
    # A single window must not claim an empty secondary slot.
    assert "x-claude-secondary-used-percent" not in headers
    assert parse_unified_rate_limits({}) is None
    assert codex_rate_limit_headers(None) == {}


def test_usage_snapshots_are_recorded_and_read_back(tmp_path):
    path = tmp_path / "claude-usage.json"
    snapshot = parse_unified_rate_limits(_UNIFIED_HEADERS)
    assert snapshot is not None

    assert record_usage_snapshot(snapshot, path) == path
    state = read_usage_state(path)
    assert state["snapshot"] == snapshot
    assert state["history"][-1]["five_hour"] == 74.0
    assert state["history"][-1]["seven_day"] == 8.0

    record_usage_snapshot({"windows": {"five_hour": {"used_percent": 79.0}}}, path)
    state = read_usage_state(path)
    assert [sample["five_hour"] for sample in state["history"]] == [74.0, 79.0]
    # Tracking must never raise into a turn, even when the parent directory is new.
    assert record_usage_snapshot({"windows": {}}, tmp_path / "nested" / "state.json") is not None
    assert read_usage_state(tmp_path / "absent.json") == {}


def test_subscription_usage_rows_cover_weekly_and_scoped_limits():
    payload = {
        "limits": [
            {
                "kind": "session",
                "group": "session",
                "percent": 79,
                "severity": "warning",
                "resets_at": "2026-09-26T22:00:00Z",
                "is_active": True,
            },
            {
                "kind": "weekly_all",
                "group": "weekly",
                "percent": 9,
                "severity": "normal",
                "resets_at": "2026-10-02T12:00:00Z",
                "is_active": False,
            },
            {
                "kind": "weekly_scoped",
                "group": "weekly",
                "percent": 0,
                "severity": "normal",
                "resets_at": "2026-10-02T12:00:00Z",
                "is_active": False,
                "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
            },
        ]
    }

    rows = summarize_subscription_usage(payload)

    assert [row["label"] for row in rows] == [
        "5h session",
        "weekly (all models)",
        "weekly (Fable)",
    ]
    assert rows[0]["percent"] == 79.0
    assert rows[0]["is_active"] is True
    assert summarize_subscription_usage({"five_hour": {"utilization": 12}})[0]["percent"] == 12.0


def test_subscription_usage_needs_the_subscription_credential():
    class _KeyCredential:
        mode = "api-key"

        def token(self):
            return "fake-key"

        def invalidate(self):
            return

    with pytest.raises(CredentialError):
        fetch_subscription_usage(_KeyCredential())


def test_subscription_usage_can_use_the_current_token_without_refresh(monkeypatch):
    credential = ClaudeCodeCredential()
    monkeypatch.setattr(credential, "current_token", lambda: "current-token")
    monkeypatch.setattr(credential, "token", lambda: pytest.fail("unexpected token refresh"))

    class _Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    requests = []

    def urlopen(request, timeout):
        requests.append((request, timeout))
        return _Response(b'{"limits": []}')

    payload = fetch_subscription_usage(credential, refresh=False, urlopen=urlopen)

    assert payload == {"limits": []}
    request, timeout = requests[0]
    assert request.get_header("Authorization") == "Bearer current-token"
    assert timeout == 30


class _FakeCredential:
    mode = "api-key"

    def token(self):
        return "fake-key"

    def invalidate(self):
        return


def test_anthropic_stream_surfaces_ping_events_and_sse_comments():
    response = io.BytesIO(
        b'event: ping\r\ndata: {"type":"ping"}\r\n\r\n'
        b": upstream keepalive\r\n\r\n"
        b'event: message_stop\r\ndata: {"type":"message_stop"}\r\n\r\n'
    )

    events = list(
        anthropic_stream(
            _FakeCredential(),
            {"model": "claude-sonnet-5"},
            urlopen=lambda _request, timeout: response,
        )
    )

    assert events == [
        ("ping", {"type": "ping"}),
        ("ping", {}),
        ("message_stop", {"type": "message_stop"}),
    ]


@pytest.fixture
def bridge_server(tmp_path, monkeypatch):
    """A live bridge with a stubbed stream and isolated capture/account state."""
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    monkeypatch.setenv("AGENTROUTE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("AGENTROUTE_PROFILE_CAPTURE", raising=False)
    previous = {
        "stream_factory": BridgeHandler.stream_factory,
        "credentials": getattr(BridgeHandler, "credentials", None),
        "models": BridgeHandler.models,
        "default_model": BridgeHandler.default_model,
    }
    captured = {}

    def fake_stream(credentials, payload):
        captured["credentials"] = credentials
        captured["payload"] = payload
        if captured.get("rate_limits") is not None:
            yield RATE_LIMIT_EVENT, captured["rate_limits"]
        if captured.get("upstream_ping"):
            yield "ping", {"type": "ping"}
        yield (
            "message_start",
            captured.get("message_start") or {"message": {"usage": {"input_tokens": 5}}},
        )
        yield "content_block_start", {"index": 0, "content_block": {"type": "text"}}
        yield (
            "content_block_delta",
            {
                "index": 0,
                "delta": {"type": "text_delta", "text": "ok"},
            },
        )
        yield "message_delta", {"usage": {"output_tokens": 1}}
        yield "message_stop", {}

    BridgeHandler.stream_factory = staticmethod(fake_stream)
    BridgeHandler.credentials = _FakeCredential()
    BridgeHandler.models = [("claude-sonnet-5", 200_000)]
    BridgeHandler.default_model = "claude-sonnet-5"
    server = BridgeServer(("127.0.0.1", 0), BridgeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, captured
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        BridgeHandler.stream_factory = previous["stream_factory"]
        if previous["credentials"] is not None:
            BridgeHandler.credentials = previous["credentials"]
        BridgeHandler.models = previous["models"]
        BridgeHandler.default_model = previous["default_model"]


def test_http_bridge_streams_responses_events(bridge_server):
    server, captured = bridge_server
    host, port = server.server_address[:2]
    body = json.dumps(
        {
            "model": "claude-sonnet-5",
            "instructions": "Be terse.",
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hi"}],
                }
            ],
            "tools": [],
        }
    ).encode()
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/responses",
        data=body,
        headers={"content-type": "application/json"},
        method="POST",
    )

    with urllib.request.urlopen(request, timeout=30) as response:
        payload = response.read().decode()

    assert response.status == 200
    assert "event: response.created" in payload
    assert '"delta": "ok"' in payload
    assert "event: response.completed" in payload
    # The handler must call the stream factory with exactly (credentials, payload);
    # a bound-method call would have passed the handler as a third argument.
    assert captured["payload"]["model"] == "claude-sonnet-5"
    assert captured["payload"]["system"] == [
        {"type": "text", "text": "Be terse.", "cache_control": {"type": "ephemeral", "ttl": "5m"}}
    ]
    assert captured["credentials"].mode == "api-key"


def test_http_bridge_maps_codex_approval_reviewer_to_claude_reviewer(bridge_server):
    from agentroute.providers import CLAUDE_BRIDGE_TIERS

    server, captured = bridge_server
    host, port = server.server_address[:2]
    body = json.dumps(
        {
            "model": "codex-auto-review",
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "review this"}],
                }
            ],
            "tools": [],
        }
    ).encode()
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/responses",
        data=body,
        headers={"content-type": "application/json"},
        method="POST",
    )

    with urllib.request.urlopen(request, timeout=30) as response:
        response.read()

    assert response.status == 200
    assert captured["payload"]["model"] == CLAUDE_BRIDGE_TIERS["fast"]


def test_http_bridge_uses_configured_reviewer_and_keeps_account_selector(
    bridge_server, monkeypatch,
):
    from agentroute.config import default_config
    from agentroute.providers import ensure_claude_bridge_backend

    server, captured = bridge_server
    config = default_config()
    ensure_claude_bridge_backend(config, 8090)
    config.backends["claude"].review_model = "claude-sonnet-5"
    monkeypatch.setattr("agentroute.claude_bridge.agentroute_config.load_config", lambda: config)
    selected = {}

    class Credentials:
        def select(self, body, headers):
            selected["model"] = body["model"]
            return _FakeCredential()

    BridgeHandler.credentials = Credentials()
    host, port = server.server_address[:2]
    body = json.dumps({
        "model": "codex-auto-review@agentroute-profile-second",
        "input": [{"role": "user", "content": "review this"}],
        "tools": [],
    }).encode()
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/responses", data=body,
        headers={"content-type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        response.read()
    assert response.status == 200
    assert selected["model"] == "codex-auto-review@agentroute-profile-second"
    assert captured["payload"]["model"] == "claude-sonnet-5"


def test_http_bridge_forwards_upstream_pings_as_sse_heartbeats(bridge_server):
    server, captured = bridge_server
    captured["upstream_ping"] = True
    host, port = server.server_address[:2]
    body = json.dumps(
        {
            "model": "claude-sonnet-5",
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hi"}],
                }
            ],
            "tools": [],
        }
    ).encode()
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/responses",
        data=body,
        headers={"content-type": "application/json"},
        method="POST",
    )

    with urllib.request.urlopen(request, timeout=30) as response:
        payload = response.read().decode()

    assert response.status == 200
    assert 'event: ping\ndata: {"type":"ping"}\n\n' in payload
    assert "event: response.created" in payload
    assert payload.index("event: ping") < payload.index("event: response.created")
    assert "event: response.completed" in payload


@pytest.mark.parametrize("failure", [TimeoutError("timed out"), None])
def test_http_bridge_reports_stalled_or_truncated_stream(bridge_server, monkeypatch, failure):
    server, _ = bridge_server

    def broken_stream(credentials, payload):
        yield "message_start", {"message": {}}
        if failure is not None:
            raise failure

    monkeypatch.setattr(BridgeHandler, "stream_factory", staticmethod(broken_stream))
    host, port = server.server_address[:2]
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/responses",
        data=json.dumps(
            {
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hi"}],
                    }
                ]
            }
        ).encode(),
        headers={"content-type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        payload = response.read().decode()
    assert "event: response.failed" in payload
    assert "Retry this turn." in payload
    assert "event: response.completed" not in payload


def test_http_bridge_keeps_stream_alive_after_reasoning_preview_is_full(bridge_server, monkeypatch):
    import agentroute.claude_bridge as bridge_module

    server, _ = bridge_server
    now = [0.0]
    fake_time = SimpleNamespace(**vars(time))
    fake_time.monotonic = lambda: now[0]
    monkeypatch.setattr(bridge_module, "time", fake_time)

    def thinking_stream(credentials, payload):
        yield "message_start", {"message": {}}
        yield "content_block_start", {"index": 0, "content_block": {"type": "thinking"}}
        yield (
            "content_block_delta",
            {
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "x" * 512},
            },
        )
        now[0] = 11
        yield (
            "content_block_delta",
            {
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "more reasoning"},
            },
        )
        yield "content_block_stop", {"index": 0}
        yield "message_stop", {}

    monkeypatch.setattr(BridgeHandler, "stream_factory", staticmethod(thinking_stream))
    host, port = server.server_address[:2]
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/responses",
        data=(
            b'{"input": [{"type":"message","role":"user",'
            b'"content":[{"type":"input_text","text":"hi"}]}]}'
        ),
        headers={"content-type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        payload = response.read().decode()
    assert 'event: ping\ndata: {"type":"ping"}\n\n' in payload
    assert payload.index("response.reasoning_summary_text.delta") < payload.index("event: ping")
    assert payload.index("event: ping") < payload.index("response.reasoning_summary_text.done")
    assert "event: response.completed" in payload


def test_http_bridge_replays_large_thinking_through_tool_continuation(bridge_server, monkeypatch):
    server, _ = bridge_server
    host, port = server.server_address[:2]
    block = {"type": "thinking", "thinking": "analysis " * 2_000, "signature": "signed" * 2_000}
    forwarded = []

    def upstream(_credentials, payload):
        forwarded.append(payload)
        yield "message_start", {"message": {"usage": {"input_tokens": 1}}}
        if len(forwarded) == 1:
            yield "content_block_start", {"index": 0, "content_block": block}
            yield "content_block_stop", {"index": 0}
            yield (
                "content_block_start",
                {
                    "index": 1,
                    "content_block": {
                        "type": "tool_use",
                        "id": "read-1",
                        "name": "read",
                        "input": {},
                    },
                },
            )
            yield "content_block_stop", {"index": 1}
        else:
            yield "content_block_start", {"index": 0, "content_block": {"type": "text"}}
            yield (
                "content_block_delta",
                {
                    "index": 0,
                    "delta": {
                        "type": "text_delta",
                        "text": "done",
                    },
                },
            )
            yield "content_block_stop", {"index": 0}
        yield "message_stop", {}

    monkeypatch.setattr(BridgeHandler, "stream_factory", staticmethod(upstream))
    body = {"input": [{"type": "message", "role": "user", "content": "inspect"}]}

    def post(request_body):
        request = urllib.request.Request(
            f"http://{host}:{port}/v1/responses",
            data=json.dumps(request_body).encode(),
            headers={"content-type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            events = [
                json.loads(line[6:])
                for line in response.read().decode().splitlines()
                if line.startswith("data: ")
            ]
        return next(event["response"] for event in events if event["type"] == "response.completed")

    first = post(body)
    assert [item["type"] for item in first["output"]] == ["reasoning", "function_call"]
    assert len(json.dumps(first["output"][0])) < 1_000
    resumed = {
        **body,
        "input": [
            *body["input"],
            *first["output"],
            {
                "type": "function_call_output",
                "call_id": "read-1",
                "output": "contents",
            },
        ],
    }
    second = post(resumed)
    assert forwarded[1]["messages"][1]["content"][0] == block
    assert second["output"][0]["content"][0]["text"] == "done"


def test_http_bridge_selects_a_profile_and_records_its_usage(bridge_server, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    server, captured = bridge_server
    config = default_config()
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir=str(tmp_path / "claude-accounts" / "second"),
        auth_generation="login-1",
        priority=1,
    )
    config.claude_subscriptions.active_profile = "default"
    monkeypatch.setattr("agentroute.config.load_config", lambda: config)
    monkeypatch.setattr("agentroute.claude_profile_pool.load_config", lambda: config)

    def account_identity(profile):
        return f"account-{Path(profile.config_dir).name if profile.config_dir else 'default'}"

    monkeypatch.setattr(
        "agentroute.claude_profiles.profile_account_identity",
        account_identity,
    )
    monkeypatch.setattr("agentroute.claude_profile_pool.profile_account_identity", account_identity)

    def saved_credential(name, profile):
        identity = account_identity(profile)
        return SimpleNamespace(
            mode="claude-code",
            profile_name=name,
            profile_scope=profile_scope(name, profile),
            account_identity=identity,
            usage_path=profile_usage_path(name, identity),
            _read_keychain=lambda: {"claudeAiOauth": {"refreshToken": "available"}},
        )

    monkeypatch.setattr("agentroute.claude_profiles.ProfileCredential", saved_credential)
    monkeypatch.setattr("agentroute.claude_profile_pool.ProfileCredential", saved_credential)

    BridgeHandler.credentials = ClaudeProfilePool()
    captured["rate_limits"] = parse_unified_rate_limits(_UNIFIED_HEADERS)
    streams = []

    def fake_stream(credentials, payload):
        streams.append((credentials, payload))
        if captured.get("rate_limits") is not None:
            yield RATE_LIMIT_EVENT, captured["rate_limits"]
        yield "message_start", {"message": {"usage": {"input_tokens": 5}}}
        yield (
            "content_block_start",
            {
                "index": 0,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            },
        )
        yield (
            "content_block_delta",
            {
                "index": 0,
                "delta": {
                    "type": "signature_delta", "signature": f"sig-{credentials.profile_name}"
                },
            },
        )
        yield "content_block_stop", {"index": 0}
        yield "content_block_start", {"index": 1, "content_block": {"type": "text"}}
        yield (
            "content_block_delta",
            {
                "index": 1,
                "delta": {"type": "text_delta", "text": "ok"},
            },
        )
        yield "content_block_stop", {"index": 1}
        yield "message_delta", {"usage": {"output_tokens": 1}}
        yield "message_stop", {}

    BridgeHandler.stream_factory = staticmethod(fake_stream)
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/v1/responses"

    def post(body):
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            headers={"content-type": "application/json", "thread-id": "thread-2"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode()

    first_body = {
        "model": "claude-haiku-5-5@agentroute-profile-second",
        "instructions": "Be concise.",
        "tools": [],
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "first"}],
            }
        ],
    }
    first_payload = post(first_body)
    affinity = json.loads((tmp_path / "state" / "claude-profile-affinity.json").read_text())
    assert affinity["version"] == 2
    assert affinity["threads"][0][3] is True
    first_events = [
        json.loads(line[6:]) for line in first_payload.splitlines() if line.startswith("data: ")
    ]
    reasoning = next(
        event["item"]
        for event in first_events
        if event.get("type") == "response.output_item.done"
        and event["item"].get("type") == "reasoning"
    )
    second_body = {
        **first_body,
        "input": [
            *first_body["input"],
            reasoning,
            {
                "type": "function_call", "call_id": "checkpoint-1", "name": "checkpoint",
                "arguments": "{}",
            },
            {
                "type": "function_call_output", "call_id": "checkpoint-1",
                "output": "checkpoint saved",
            },
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "continue"}],
            },
        ],
    }
    second_payload = post(second_body)
    usage_request = urllib.request.Request(url.rsplit("/", 1)[0] + "/usage?profile=second")
    with urllib.request.urlopen(usage_request, timeout=5) as response:
        usage_payload = json.loads(response.read())

    assert "event: response.completed" in first_payload
    assert "event: response.completed" in second_payload
    assert [credential.profile_name for credential, _payload in streams] == ["second", "second"]
    assert [payload["model"] for _credential, payload in streams] == [
        "claude-haiku-5-5",
        "claude-haiku-5-5",
    ]
    replayed_content = [
        block for message in streams[1][1]["messages"] for block in message["content"]
    ]
    assert any(block["type"] == "thinking" for block in replayed_content)
    assert (
        next(block for block in replayed_content if block["type"] == "thinking")["signature"]
        == "sig-second"
    )
    second_config_dir = config.claude_subscriptions.profiles["second"].config_dir
    state_path = profile_usage_path("second", f"account-{Path(second_config_dir).name}")
    assert state_path.exists()
    state = json.loads(state_path.read_text())
    assert state["snapshot"]["windows"]["five_hour"]["used_percent"] == 74.0
    assert usage_payload["profile"] == "second"
    assert usage_payload["snapshot"]["windows"]["five_hour"]["used_percent"] == 74.0
    from agentroute.claude_cache_usage import cache_usage_report

    groups = cache_usage_report()["groups"]
    assert [(group["profile"], group["model"], group["requests"]) for group in groups] == [
        ("second", "claude-haiku-5-5", 2)
    ]

    # Switch accounts inside the same thread, retaining the full visible history.
    third_body = {**second_body, "model": "claude-haiku-5-5@agentroute-profile-default"}
    third_payload = post(third_body)
    assert "event: response.completed" in third_payload
    blocks = [block for msg in streams[-1][1]["messages"] for block in msg["content"]]
    assert not any(block["type"] == "thinking" for block in blocks)
    assert any(block.get("text") == "first" for block in blocks)
    assert any(block.get("text") == "continue" for block in blocks)
    assert any(block.get("type") == "tool_use" for block in blocks)
    assert any(block.get("type") == "tool_result" for block in blocks)
    default_reasoning = next(
        event["item"]
        for line in third_payload.splitlines() if line.startswith("data: ")
        for event in [json.loads(line[6:])]
        if event.get("type") == "response.output_item.done"
        and event["item"].get("type") == "reasoning"
    )
    # A restart must accept mixed-account history and replay only the current account.
    BridgeHandler.credentials = ClaudeProfilePool()
    fourth_body = {
        **third_body, "model": "claude-haiku-5-5",
        "input": [
            *third_body["input"], default_reasoning,
            {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "resume"}],
            },
        ],
    }
    assert "event: response.completed" in post(fourth_body)
    assert streams[-1][0].profile_name == "default"
    blocks = [block for msg in streams[-1][1]["messages"] for block in msg["content"]]
    assert [block["signature"] for block in blocks if block["type"] == "thinking"] == [
        "sig-default"
    ]

    # Reauthentication changes the scope even when the account UUID is unchanged.
    config.claude_subscriptions.profiles["second"].auth_generation = "login-2"
    renewed_body = {
        **fourth_body, "model": "claude-haiku-5-5@agentroute-profile-second",
    }
    assert "event: response.completed" in post(renewed_body)
    assert streams[-1][0].profile_name == "second"
    blocks = [block for msg in streams[-1][1]["messages"] for block in msg["content"]]
    assert not any(block["type"] == "thinking" for block in blocks)
    assert any(block.get("text") == "first" for block in blocks)
    assert any(block.get("text") == "resume" for block in blocks)
    assert any(block.get("type") == "tool_use" for block in blocks)
    assert any(block.get("type") == "tool_result" for block in blocks)
    assert "event: response.completed" in post(fourth_body)
    assert streams[-1][0].profile_name == "second"


@pytest.mark.parametrize("ping", [False, True])
@pytest.mark.parametrize("existing_thread", [False, True])
@pytest.mark.parametrize("failure", ["quota", "no_windows", "all_limited", "after_start"])
def test_http_bridge_retries_first_thread_on_another_profile_after_quota_limit(
    bridge_server, tmp_path, monkeypatch, ping, failure, existing_thread
):
    server, _captured = bridge_server
    config = default_config()
    second = ClaudeSubscriptionProfile(
        config_dir=str(tmp_path / "claude-accounts" / "second"),
        auth_generation="login-1",
        priority=1,
    )
    config.claude_subscriptions.profiles["second"] = second
    monkeypatch.setattr("agentroute.config.load_config", lambda: config)
    monkeypatch.setattr("agentroute.claude_profile_pool.load_config", lambda: config)

    def account_identity(profile):
        return f"account-{Path(profile.config_dir).name if profile.config_dir else 'default'}"

    monkeypatch.setattr("agentroute.claude_profiles.profile_account_identity", account_identity)
    monkeypatch.setattr("agentroute.claude_profile_pool.profile_account_identity", account_identity)

    def saved_credential(name, profile):
        identity = account_identity(profile)
        return SimpleNamespace(
            mode="claude-code",
            profile_name=name,
            profile_scope=profile_scope(name, profile),
            account_identity=identity,
            allow_legacy_profile_scope=name == "default",
            usage_path=profile_usage_path(name, identity, profile.auth_generation),
            _read_keychain=lambda: {"claudeAiOauth": {"refreshToken": "available"}},
        )

    monkeypatch.setattr("agentroute.claude_profiles.ProfileCredential", saved_credential)
    monkeypatch.setattr("agentroute.claude_profile_pool.ProfileCredential", saved_credential)
    BridgeHandler.credentials = ClaudeProfilePool()
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/v1/responses"
    calls = []
    snapshot = {
        "captured_at": time.time(),
        "windows": {
            "five_hour": {"used_percent": 100, "resets_at": time.time() + 3600},
        },
    }

    def fake_stream(credentials, _payload):
        calls.append(credentials.profile_name)
        if ping:
            yield "ping", {"type": "ping"}
        if failure == "after_start":
            yield "message_start", {"message": {"usage": {"input_tokens": 5}}}
        if len(calls) == 1 or failure == "all_limited":
            raise UpstreamRateLimitError(
                "subscription exhausted", None if failure == "no_windows" else snapshot
            )
        yield "message_start", {"message": {"usage": {"input_tokens": 5}}}
        yield "message_stop", {}

    BridgeHandler.stream_factory = staticmethod(fake_stream)
    body = {
        "model": "claude-haiku-5-5",
        "tools": [],
        "input": [{"type": "message", "role": "user", "content": "try this"}],
    }
    if existing_thread:
        headers = {"thread-id": "thread-first-429"}
        pool = BridgeHandler.credentials
        pool.mark_started(body, headers, pool.select(body, headers))
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"content-type": "application/json", "thread-id": "thread-first-429"},
        method="POST",
    )
    if failure == "all_limited" and not ping:
        with pytest.raises(urllib.error.HTTPError) as rejected:
            urllib.request.urlopen(request, timeout=30)
        assert rejected.value.code == 429
    else:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read().decode()
        assert response.status == 200
        if failure in {"all_limited", "after_start"}:
            assert "event: response.failed" in payload
        else:
            assert "event: response.completed" in payload
    assert calls == (["default"] if failure == "after_start" else ["default", "second"])


def test_guardian_review_uses_the_issuing_response_account(bridge_server, tmp_path, monkeypatch):
    server, _ = bridge_server
    config = default_config()
    config.claude_subscriptions.auto_select = True
    config.claude_subscriptions.active_profile = "default"
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir=str(tmp_path / "second"), auth_generation="login-1"
    )
    second = config.claude_subscriptions.profiles["second"]
    identities = {"default": "account-1", "second": "account-2"}
    monkeypatch.setattr("agentroute.config.load_config", lambda: config)
    monkeypatch.setattr("agentroute.claude_profile_pool.load_config", lambda: config)

    def identity(profile):
        return identities["second" if profile.config_dir else "default"]

    monkeypatch.setattr("agentroute.claude_profile_pool.profile_account_identity", identity)

    def credential(name, profile):
        account = identity(profile)
        return SimpleNamespace(
            mode="claude-code",
            profile_name=name,
            profile_scope=profile_scope(name, profile, account),
            account_identity=account,
            auth_generation=profile.auth_generation,
            usage_path=profile_usage_path(name, account, profile.auth_generation),
            token=lambda: account,
            _read_keychain=lambda: {"claudeAiOauth": {"refreshToken": "available"}},
        )

    monkeypatch.setattr("agentroute.claude_profile_pool.ProfileCredential", credential)
    BridgeHandler.credentials = ClaudeProfilePool()
    calls = []
    upstream = "normal"
    finish_actor = threading.Event()
    failure_frame_ready = threading.Event()
    write_failure_frame = threading.Event()
    original_chunk = BridgeHandler._chunk

    def gate_failure_frame(handler, chunk):
        if (
            upstream == "actor-open"
            and handler.path == "/v1/responses"
            and chunk.startswith(b"event: response.failed\n")
        ):
            failure_frame_ready.set()
            assert write_failure_frame.wait(timeout=10)
        return original_chunk(handler, chunk)

    monkeypatch.setattr(BridgeHandler, "_chunk", gate_failure_frame)

    def fake_stream(credentials, payload):
        calls.append((credentials.profile_name, credentials.token(), payload["model"]))
        if upstream == "quota" and credentials.profile_name == "default":
            raise UpstreamRateLimitError("quota", None)
        if upstream == "review-quota":
            raise UpstreamRateLimitError("quota", None)
        yield "message_start", {"message": {"usage": {"input_tokens": 5}}}
        if upstream == "actor-open" and payload["model"] == actor_model:
            assert finish_actor.wait(timeout=10)
            yield "error", {"error": {"type": "actor_failed"}}
            return
        if upstream == "login-in-progress":
            with profile_login_lock(second, login=True):
                yield "message_stop", {}
            return
        if upstream == "change-during-review":
            second.auth_generation = "login-2"
        yield "message_stop", {}

    BridgeHandler.stream_factory = staticmethod(fake_stream)
    host, port = server.server_address[:2]

    def request(path, model, headers=None):
        return urllib.request.Request(
            f"http://{host}:{port}/v1/{path}",
            data=json.dumps({
                "model": model,
                "input": [{"type": "message", "role": "user", "content": "review evidence"}],
            }).encode(),
            headers={
                "content-type": "application/json",
                "thread-id": "reviewer" if path == "guardian/review" else "actor",
                **({"x-openai-subagent": "guardian"} if path == "guardian/review" else {}),
                **(headers or {}),
            },
            method="POST",
        )

    def post(path, model, headers=None):
        with urllib.request.urlopen(request(path, model, headers), timeout=10) as response:
            return [
                json.loads(line.removeprefix("data: "))
                for line in response.read().decode().splitlines() if line.startswith("data: ")
            ]

    def receipt(events):
        return next(e["response"]["id"] for e in events if e["type"] == "response.completed")

    def headers(response_id, thread="actor"):
        return {
            GUARDIAN_PARENT_RESPONSE_HEADER: response_id,
            GUARDIAN_PARENT_THREAD_HEADER: thread,
        }

    def verify(binding, data=b""):
        request = urllib.request.Request(
            f"http://{host}:{port}/v1/guardian/review/verify",
            data=data,
            headers={"x-openai-subagent": "guardian", **binding},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            assert (response.status, response.read()) == (204, b"")

    actor_model = "claude-haiku-5-5"
    reviewer_model = "claude-sonnet-5-5"
    pinned = receipt(post("responses", model_for_profile(actor_model, "second")))
    receipt(post("responses", model_for_profile(actor_model, "default")))
    upstream = "quota"
    failover = receipt(post("responses", actor_model))
    assert calls == [
        ("second", "account-2", actor_model),
        ("default", "account-1", actor_model),
        ("default", "account-1", actor_model),
        ("second", "account-2", actor_model),
    ]

    upstream = "normal"
    receipt(post("responses", model_for_profile(actor_model, "default")))
    for parent in (pinned, failover):
        assert receipt(post("guardian/review", reviewer_model, headers(parent)))
        assert calls[-1] == ("second", "account-2", reviewer_model)
    dispatched = len(calls)
    verify(headers(pinned))
    for rejected_binding, data in (
        ({}, b""),
        (headers(pinned, "different-thread"), b""),
        ({**headers(pinned), "x-openai-subagent": "review"}, b""),
        (headers(pinned), b"{}"),
    ):
        with pytest.raises(urllib.error.HTTPError) as rejected:
            verify(rejected_binding, data)
        assert rejected.value.code == 400
        assert json.load(rejected.value)["error"]["code"] == "guardian_binding_unavailable"
    for path, invalid_headers in (
        ("guardian/review", {}),
        ("guardian/review", {GUARDIAN_PARENT_RESPONSE_HEADER: pinned}),
        ("guardian/review", headers("invalid")),
        ("guardian/review", headers("resp_" + "0" * 24)),
        ("guardian/review", headers(pinned, "different-thread")),
        ("guardian/review", {**headers(pinned), "x-openai-subagent": "review"}),
        ("responses", headers(pinned)),
    ):
        with pytest.raises(urllib.error.HTTPError) as rejected:
            post(path, reviewer_model, invalid_headers)
        assert rejected.value.code == 400
        assert json.load(rejected.value)["error"]["code"] == "guardian_binding_unavailable"
    assert len(calls) == dispatched
    with pytest.raises(urllib.error.HTTPError) as rejected:
        post("guardian/review", model_for_profile(reviewer_model, "default"), headers(pinned))
    assert json.load(rejected.value)["error"]["code"] == "guardian_binding_unavailable"
    assert len(calls) == dispatched

    upstream = "actor-open"
    try:
        with urllib.request.urlopen(
            request("responses", model_for_profile(actor_model, "second")), timeout=10
        ) as actor_response:
            assert actor_response.readline() == b"event: response.created\n"
            created = json.loads(actor_response.readline().removeprefix(b"data: "))
            parent_id = created["response"]["id"]
            assert receipt(post("guardian/review", reviewer_model, headers(parent_id)))
            assert calls[-1] == ("second", identities["second"], reviewer_model)
            verify(headers(parent_id))
            finish_actor.set()
            assert failure_frame_ready.wait(timeout=10)
            dispatched = len(calls)
            with pytest.raises(urllib.error.HTTPError) as rejected:
                verify(headers(parent_id))
            assert rejected.value.code == 400
            assert json.load(rejected.value)["error"]["code"] == "guardian_binding_unavailable"
            assert len(calls) == dispatched
            write_failure_frame.set()
            assert b"event: response.failed" in actor_response.read()
    finally:
        finish_actor.set()
        write_failure_frame.set()
    dispatched = len(calls)
    with pytest.raises(urllib.error.HTTPError) as rejected:
        post("guardian/review", reviewer_model, headers(parent_id))
    assert json.load(rejected.value)["error"]["code"] == "guardian_binding_unavailable"
    assert len(calls) == dispatched

    upstream = "review-quota"
    with pytest.raises(urllib.error.HTTPError) as rejected:
        post("guardian/review", reviewer_model, headers(pinned))
    assert rejected.value.code == 429
    assert calls[dispatched:] == [("second", "account-2", reviewer_model)]

    for upstream in ("login-in-progress", "change-during-review"):
        if upstream == "login-in-progress" and os.name == "nt":
            continue
        events = post("guardian/review", reviewer_model, headers(pinned))
        assert not any(e["type"] == "response.completed" for e in events)
        failure = next(e["response"]["error"] for e in events if e["type"] == "response.failed")
        assert failure["code"] == "guardian_binding_unavailable"

    upstream = "normal"
    dispatched = len(calls)
    # Even signing back into the same account under the same profile invalidates older receipts.
    with pytest.raises(urllib.error.HTTPError) as rejected:
        post("guardian/review", reviewer_model, headers(failover))
    assert json.load(rejected.value)["error"]["code"] == "guardian_binding_unavailable"
    with pytest.raises(urllib.error.HTTPError) as rejected:
        verify(headers(pinned))
    assert rejected.value.code == 400
    assert json.load(rejected.value)["error"]["code"] == "guardian_binding_unavailable"
    assert len(calls) == dispatched

    replacement = receipt(post("responses", model_for_profile(actor_model, "second")))
    BridgeHandler.credentials = ClaudeProfilePool()
    dispatched = len(calls)
    with pytest.raises(urllib.error.HTTPError) as rejected:
        post("guardian/review", reviewer_model, headers(replacement))
    assert json.load(rejected.value)["error"]["code"] == "guardian_binding_unavailable"
    assert len(calls) == dispatched

    replacement = receipt(post("responses", model_for_profile(actor_model, "second")))
    identities["second"] = "account-3"
    dispatched = len(calls)
    with pytest.raises(urllib.error.HTTPError) as rejected:
        post("guardian/review", reviewer_model, headers(replacement))
    assert json.load(rejected.value)["error"]["code"] == "guardian_binding_unavailable"
    assert len(calls) == dispatched


def test_guardian_review_binds_the_outbound_api_key_and_requires_loopback(
    bridge_server, monkeypatch
):
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib

    from agentroute.providers import _provider_block, ensure_claude_bridge_backend

    server, _ = bridge_server
    _, port = server.server_address[:2]
    monkeypatch.setenv("AGENTROUTE_RUNTIME_BUILD_ID", "test-provider-routing-v81")
    config = default_config()
    ensure_claude_bridge_backend(config, port)
    rendered = _provider_block(config, preserve_reasoning_compatibility=True)
    provider = tomllib.loads(rendered)["model_providers"]["agentroute-claude"]
    assert provider["http_headers"] == {"X-AgentRoute-Guardian-Bridge": "1"}
    BridgeHandler.credentials = resolve_credential("api-key", api_key="fixed-key")

    managed_key = None
    monkeypatch.setattr(
        "agentroute.fleet.managed_file", lambda _: "managed" if managed_key else None
    )
    monkeypatch.setattr("agentroute.fleet.managed_api_key", lambda _: managed_key)
    actual_calls = []
    rotate_after_dispatch = None

    def fake_stream(credentials, payload):
        nonlocal managed_key
        actual_calls.append((credentials.token(), payload["model"]))
        if rotate_after_dispatch is not None and payload["model"] == actor_model:
            managed_key = rotate_after_dispatch
        yield "message_start", {"message": {"usage": {"input_tokens": 1}}}
        if rotate_after_dispatch is not None:
            managed_key = rotate_after_dispatch
        yield "message_stop", {}

    BridgeHandler.stream_factory = staticmethod(fake_stream)
    actor_model = config.backends["claude"].tiers["normal"].model
    reviewer_model = provider["approval_review_model"]

    def request(path, binding=None):
        headers = {"thread-id": "actor", **provider["http_headers"]}
        if binding:
            headers.update({
                "thread-id": "reviewer",
                "x-openai-subagent": "guardian",
                GUARDIAN_PARENT_THREAD_HEADER: "actor",
                GUARDIAN_PARENT_RESPONSE_HEADER: binding,
            })
        if path.endswith("/verify"):
            data = b""
        else:
            headers["content-type"] = "application/json"
            data = json.dumps({
                "model": reviewer_model if binding else actor_model,
                "input": [{"type": "message", "role": "user", "content": "API key review"}],
            }).encode()
        return urllib.request.Request(
            f"{provider['base_url']}/{path}", data=data, headers=headers, method="POST",
        )

    def post(path, binding=None):
        with urllib.request.urlopen(request(path, binding), timeout=10) as response:
            return response.status, [
                json.loads(line.removeprefix("data: "))
                for line in response.read().decode().splitlines() if line.startswith("data: ")
            ]

    def actor_receipt():
        _, events = post("responses")
        return next(e["response"]["id"] for e in events if e["type"] == "response.completed")

    def rejected(path, binding):
        with pytest.raises(urllib.error.HTTPError) as error:
            post(path, binding)
        assert error.value.code == 400
        result = json.load(error.value)["error"]
        assert result["code"] == "guardian_binding_unavailable"
        return result["message"]

    fixed = actor_receipt()
    assert post("guardian/review/verify", fixed) == (204, [])
    assert any(e["type"] == "response.completed" for e in post("guardian/review", fixed)[1])
    assert actual_calls == [("fixed-key", actor_model), ("fixed-key", reviewer_model)]

    # Rotation after token selection but before acceptance must not recast the actor
    # as using the replacement key when its receipt is recorded.
    managed_key = "managed-key-one"
    rotate_after_dispatch = "managed-key-two"
    stale = actor_receipt()
    rotate_after_dispatch = None
    dispatched = len(actual_calls)
    assert actual_calls[-1] == ("managed-key-one", actor_model)
    rejected("guardian/review/verify", stale)
    rejected("guardian/review", fixed)
    assert len(actual_calls) == dispatched

    current = actor_receipt()
    rotate_after_dispatch = "managed-key-three"
    _, events = post("guardian/review", current)
    rotate_after_dispatch = None
    assert actual_calls[-1] == ("managed-key-two", reviewer_model)
    assert not any(e["type"] == "response.completed" for e in events)
    failed = next(e["response"]["error"] for e in events if e["type"] == "response.failed")
    assert failed["code"] == "guardian_binding_unavailable"
    rejected("guardian/review/verify", current)
    managed_key = "managed-key-two"
    rejected("guardian/review/verify", current)

    original_chunk = BridgeHandler._chunk

    def disconnect_before_completion(handler, chunk):
        if handler.path == "/v1/responses" and chunk.startswith(b"event: response.completed\n"):
            return False
        return original_chunk(handler, chunk)

    with monkeypatch.context() as patch:
        patch.setattr(BridgeHandler, "_chunk", disconnect_before_completion)
        _, events = post("responses")
    disconnected = next(e["response"]["id"] for e in events if e["type"] == "response.created")
    rejected("guardian/review/verify", disconnected)

    current = actor_receipt()
    assert post("guardian/review/verify", current) == (204, [])
    dispatched = len(actual_calls)
    original_finish_request = server.finish_request

    def deliver_as_remote_peer(sock, _address):
        original_finish_request(sock, ("192.0.2.18", 4321))

    monkeypatch.setattr(server, "finish_request", deliver_as_remote_peer)
    for path in ("guardian/review", "guardian/review/verify"):
        assert "loopback" in rejected(path, current)
    assert len(actual_calls) == dispatched


def test_http_bridge_serves_models_and_health(bridge_server, monkeypatch):
    from agentroute.claude_bridge import __version__

    # A package update on disk must not relabel code already loaded by the service.
    monkeypatch.setattr("importlib.metadata.version", lambda _: "new-package-on-disk")
    server, _ = bridge_server
    host, port = server.server_address[:2]

    with urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=30) as response:
        health = json.loads(response.read())
    assert health["status"] == "ok"
    assert health["prompt_cache"] == {"mode": "auto", "ttl": "5m"}
    assert health["thinking_replay"] == "local-reference-v1"
    assert health["version"] == __version__

    with urllib.request.urlopen(f"http://{host}:{port}/v1/models", timeout=30) as response:
        catalog = json.loads(response.read())
    assert catalog["data"] == [{"id": "claude-sonnet-5"}]
    assert catalog["models"][0]["slug"] == "claude-sonnet-5"


def test_http_bridge_emits_and_records_claude_limits(bridge_server, tmp_path, monkeypatch):
    """Codex reads the limit family off the stream, so the bridge must send it there."""
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    server, captured = bridge_server
    host, port = server.server_address[:2]
    captured["rate_limits"] = parse_unified_rate_limits(_UNIFIED_HEADERS)
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/responses",
        data=json.dumps({"model": "claude-sonnet-5", "input": []}).encode(),
        headers={"content-type": "application/json"},
        method="POST",
    )

    with urllib.request.urlopen(request, timeout=30) as response:
        payload = response.read().decode()
        headers = response.headers

    assert response.status == 200
    assert "event: response.completed" in payload
    assert headers["x-claude-limit-name"] == "Claude"
    assert headers["x-claude-primary-used-percent"] == "74"
    assert headers["x-claude-primary-window-minutes"] == "300"
    assert headers["x-claude-primary-reset-at"] == "1790460000"
    assert headers["x-claude-secondary-used-percent"] == "8"
    assert headers["x-claude-secondary-window-minutes"] == "10080"

    state = json.loads((tmp_path / "state" / "claude-usage.json").read_text())
    assert state["snapshot"]["windows"]["five_hour"]["used_percent"] == 74.0

    with urllib.request.urlopen(f"http://{host}:{port}/v1/usage", timeout=30) as response:
        reported = json.loads(response.read())
    assert reported["snapshot"]["windows"]["seven_day"]["used_percent"] == 8.0
    assert reported["history"][-1]["five_hour"] == 74.0


def test_http_bridge_omits_limit_headers_without_usage(bridge_server, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    server, _ = bridge_server
    host, port = server.server_address[:2]
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/responses",
        data=json.dumps({"model": "claude-sonnet-5", "input": []}).encode(),
        headers={"content-type": "application/json"},
        method="POST",
    )

    with urllib.request.urlopen(request, timeout=30) as response:
        response.read()
        headers = response.headers

    assert "x-claude-primary-used-percent" not in headers
    assert not (tmp_path / "state" / "claude-usage.json").exists()


def test_anthropic_429_keeps_upstream_limit_headers():
    error = urllib.error.HTTPError(
        "https://api.anthropic.com/v1/messages",
        429,
        "rate limited",
        {
            "anthropic-ratelimit-unified-5h-utilization": "1",
            "anthropic-ratelimit-unified-5h-reset": "1790501400",
        },
        io.BytesIO(b'{"type":"error","error":{"type":"rate_limit_error"}}'),
    )

    def rejected(_request, timeout):
        assert timeout == 120
        raise error

    with pytest.raises(UpstreamRateLimitError) as raised:
        next(anthropic_stream(_FakeCredential(), {"model": "claude-sonnet-5"}, urlopen=rejected))
    assert raised.value.snapshot["windows"]["five_hour"]["used_percent"] == 100


def test_http_bridge_subscription_limit_is_terminal(bridge_server, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    server, _ = bridge_server
    host, port = server.server_address[:2]
    monkeypatch.setattr(_FakeCredential, "mode", "claude-code")
    snapshot = {
        "windows": {
            "five_hour": {"used_percent": 100, "window_minutes": 300, "resets_at": 1790501400},
            "seven_day": {"used_percent": 19, "window_minutes": 10080, "resets_at": 1790942400},
        }
    }

    def rejected(_credentials, _payload):
        raise UpstreamRateLimitError("anthropic 429", snapshot)
        yield  # pragma: no cover - keep this a generator like the real stream

    BridgeHandler.stream_factory = staticmethod(rejected)
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/responses",
        data=json.dumps({"model": "claude-sonnet-5", "input": []}).encode(),
        headers={"content-type": "application/json"},
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as raised:
        urllib.request.urlopen(request, timeout=30)

    assert raised.value.code == 429
    assert raised.value.headers["x-codex-active-limit"] == "claude"
    assert raised.value.headers["x-claude-primary-used-percent"] == "100"
    assert json.load(raised.value)["error"]["type"] == "usage_limit_reached"
    assert read_usage_state()["snapshot"] == snapshot


def test_http_bridge_subscription_429_without_windows_still_stops(bridge_server, monkeypatch):
    monkeypatch.setattr(_FakeCredential, "mode", "claude-code")
    server, _ = bridge_server
    host, port = server.server_address[:2]

    def rejected(_credentials, _payload):
        raise UpstreamRateLimitError("anthropic 429", None)
        yield  # pragma: no cover

    BridgeHandler.stream_factory = staticmethod(rejected)
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/responses",
        data=b'{"model":"claude-sonnet-5","input":[]}',
        headers={"content-type": "application/json"},
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as raised:
        urllib.request.urlopen(request, timeout=30)
    assert raised.value.code == 429
    assert raised.value.headers["x-codex-active-limit"] == "claude"
    assert raised.value.headers["x-claude-limit-name"] == "Claude"
    assert json.load(raised.value)["error"] == {"type": "usage_limit_reached"}


def test_http_bridge_reports_translation_and_routing_errors(bridge_server):
    server, _ = bridge_server
    host, port = server.server_address[:2]

    with pytest.raises(urllib.error.HTTPError) as unknown_path:
        urllib.request.urlopen(
            urllib.request.Request(
                f"http://{host}:{port}/v1/chat/completions",
                data=b"{}",
                headers={"content-type": "application/json"},
                method="POST",
            ),
            timeout=30,
        )
    assert unknown_path.value.code == 404

    with pytest.raises(urllib.error.HTTPError) as bad_json:
        urllib.request.urlopen(
            urllib.request.Request(
                f"http://{host}:{port}/v1/responses",
                data=b"{not json",
                headers={"content-type": "application/json"},
                method="POST",
            ),
            timeout=30,
        )
    assert bad_json.value.code == 400


def test_stream_preserves_cache_receipts_and_cumulative_usage():
    stream = ResponsesStream("resp_cache", "claude-opus-5-5")
    stream.feed(
        "message_start",
        {
            "message": {
                "model": "claude-opus-5-5",
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 100,
                    "cache_creation_input_tokens": 20,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 15,
                        "ephemeral_1h_input_tokens": 5,
                    },
                },
            }
        },
    )
    stream.feed("message_delta", {"usage": {"output_tokens": 3}})
    stream.feed("message_delta", {"usage": {"output_tokens": 8}})
    events = stream.feed("message_stop", {})
    usage = json.loads(events[-1].decode().split("data: ", 1)[1])["response"]["usage"]
    assert usage == {
        "input_tokens": 130,
        "input_tokens_details": {"cached_tokens": 100, "cache_write_tokens": 20},
        "output_tokens": 8,
        "output_tokens_details": None,
        "total_tokens": 138,
    }
    assert stream.usage["cache_write_1h_input_tokens"] == 5
    assert stream.actual_model == "claude-opus-5-5"


def test_http_bridge_profiles_translated_request_without_prompt_text(
    bridge_server, tmp_path, monkeypatch
):
    from agentroute.profiling import read_profiles, set_capture

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    monkeypatch.setenv("AGENTROUTE_STATE_DIR", str(tmp_path / "state"))
    set_capture(True)
    server, captured = bridge_server
    host, port = server.server_address[:2]
    body = {
        "model": "claude-sonnet-5",
        "instructions": "private instruction",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "private user message"}],
            }
        ],
        "tools": [],
    }
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/responses",
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "session-id": "s",
            "x-codex-inference-call-id": "i1",
        },
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        response.read()
    # The handler records before closing the response's chunked stream.
    rows, errors = read_profiles(tmp_path / "profiling")
    assert errors == 0 and len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "completed"
    assert 0 <= row["time_to_first_token_ms"] < row["duration_ms"]
    assert row["usage"]["input_tokens"] == 5
    assert row["usage"]["output_tokens"] == 1
    assert row["inference_call_id"] == "i1"
    assert row["context"]["components"]["user_messages"]["bytes"] > 0
    assert row["harness_context"]["components"]["base_instructions"]["bytes"] > 0
    assert "private instruction" not in json.dumps(rows)
    assert "private user message" not in json.dumps(rows)


@pytest.mark.parametrize(
    "model",
    [
        "claude-sonnet-5-5", "claude-opus-5-5", "claude-sonnet-5-6", "claude-opus-5-6",
        "claude-fable-5-1", "claude-fable-5-2",
    ],
)
@pytest.mark.parametrize(
    "effort,expected",
    [
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("ultra", "max"),
        ("persistent", "max"),
        ("none", "low"),
    ],
)
def test_modern_claude_effort_and_adaptive_thinking(model, effort, expected):
    payload, _, _ = translate_request({"model": model, "reasoning": {"effort": effort}})
    assert payload["output_config"] == {"effort": expected}
    assert payload["thinking"]["type"] == "adaptive"
    assert payload["thinking"]["display"] == "summarized"
    assert payload["max_tokens"] == 128000


def test_explicit_output_cap_and_haiku_effort():
    payload, _, _ = translate_request({"model": "claude-sonnet-5-5", "max_output_tokens": 4096})
    assert payload["max_tokens"] == 4096
    haiku, _, _ = translate_request(
        {"model": "claude-haiku-4-5-20251001", "reasoning": {"effort": "low"}}
    )
    assert "output_config" not in haiku
    assert "thinking" not in haiku


@pytest.mark.parametrize(
    "model", ["claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-1", "claude-fable-5-2"]
)
@pytest.mark.parametrize("choice", ["required", {"type": "function", "name": "read.file"}])
def test_modern_claude_uses_auto_for_required_tools(model, choice):
    body = {
        "model": model,
        "tool_choice": choice,
        "tools": [
            {"type": "function", "name": "read.file", "parameters": {"type": "object"}},
            {"type": "function", "name": "other", "parameters": {"type": "object"}},
        ],
    }
    before = copy.deepcopy(body)
    payload, _, _ = translate_request(body)
    assert payload["tool_choice"] == {"type": "auto"}
    assert "must call" in payload["system"][-1]["text"]
    if isinstance(choice, dict):
        assert [tool["name"] for tool in payload["tools"]] == ["read_file"]
    assert body == before


def test_effort_catalog_and_opt_in_fable():
    from agentroute.providers import ensure_claude_bridge_backend

    config = default_config()
    ensure_claude_bridge_backend(config, 8090)
    models = catalog_from_config(config)
    assert ("claude-fable-5-2", 1000000) in models
    assert "claude-fable-5-1" not in dict(models)
    descriptors = {entry["slug"]: entry for entry in model_catalog(models)["models"]}
    assert all(entry["node_repl_auto_review_required"] for entry in descriptors.values())
    assert descriptors["claude-fable-5-2"]["default_reasoning_level"] == "high"
    for name in ["claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6", "claude-fable-5-2"]:
        assert descriptors[name]["supports_reasoning_effort_updates"] is True
        assert [level["effort"] for level in descriptors[name]["supported_reasoning_levels"]] == [
            "low",
            "medium",
            "high",
            "xhigh",
            "ultra",
        ]
    assert descriptors["claude-haiku-5-5"]["context_window"] == 1_000_000


def test_http_bridge_cache_settings_apply_without_restart(bridge_server):
    from agentroute.claude_cache_usage import cache_usage_report
    from agentroute.config import load_config, save_config

    server, captured = bridge_server
    host, port = server.server_address[:2]
    body = {
        "model": "claude-sonnet-5",
        "instructions": "stable rules",
        "input": [],
        "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
    }
    replies = []
    for mode, ttl in (("auto", "5m"), ("auto", "1h"), ("off", "5m")):
        config = load_config()
        config.claude_cache.mode, config.claude_cache.ttl = mode, ttl
        save_config(config)
        request = urllib.request.Request(
            f"http://{host}:{port}/v1/responses",
            data=json.dumps(body).encode(),
            headers={"content-type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            replies.append(response.read())
        if mode == "off":
            assert "cache_control" not in json.dumps(captured["payload"])
        else:
            marker = {"type": "ephemeral", "ttl": ttl}
            assert captured["payload"]["cache_control"] == marker
            assert captured["payload"]["tools"][-1]["cache_control"] == marker
            assert captured["payload"]["system"][-1]["cache_control"] == marker
    assert all(b"response.completed" in reply for reply in replies)
    # End-of-stream records are written before the terminating HTTP chunk.
    group = cache_usage_report()["groups"][0]
    assert (group["profile"], group["requests"], group["measured_requests"]) == ("api-key", 3, 3)


def test_bare_tool_choice_resolves_a_unique_namespaced_tool():
    tools = [{"type": "namespace", "name": "alpha", "tools": [_function("run", "alpha")]}]
    payload, _, _ = translate_request(
        {"model": "claude-sonnet-5", "tools": tools, "input": [],
             "tool_choice": {"type": "function", "name": "run"}}
    )
    assert payload["tool_choice"]["name"] == payload["tools"][0]["name"] == "alpha__run"


def test_bare_tool_choice_rejects_an_ambiguous_namespaced_name():
    tools = [
        {"type": "namespace", "name": ns, "tools": [_function("run")]} for ns in ("alpha", "beta")
    ]
    with pytest.raises(ValueError, match="not in the available tool list"):
        translate_request(
            {"model": "claude-sonnet-5", "tools": tools, "input": [],
             "tool_choice": {"type": "function", "name": "run"}}
        )


def test_exact_tool_name_is_not_displaced_by_a_sanitized_look_alike():
    from agentroute.claude_bridge import collect_tool_catalog

    catalog = collect_tool_catalog([_function("foo.bar"), _function("foo_bar")])
    assert catalog.names[(None, "foo_bar")] == "foo_bar"
    assert catalog.names[(None, "foo.bar")] != "foo_bar"


def test_history_only_identity_never_renames_a_declared_tool():
    from agentroute.claude_bridge import collect_tool_catalog

    tools = [{"type": "namespace", "name": "alpha", "tools": [_function("run")]}]
    history = [{"type": "function_call", "name": "alpha__run", "call_id": "c", "arguments": "{}"}]
    without = collect_tool_catalog(tools)
    with_history = collect_tool_catalog(tools, history)
    assert with_history.tools == without.tools
    assert with_history.names[(None, "alpha__run")] != "alpha__run"


def test_text_blocks_share_final_message_and_keep_streaming():
    stream = ResponsesStream("resp_multitext", "claude-sonnet-5")
    events = []
    for index, text in enumerate(("First ", "second")):
        events += stream.feed(
            "content_block_start", {"index": index, "content_block": {"type": "text"}}
        )
        events += stream.feed(
            "content_block_delta", {"index": index, "delta": {"type": "text_delta", "text": text}}
        )
        events += stream.feed("content_block_stop", {"index": index})
    events += stream.feed("message_delta", {"delta": {"stop_reason": "end_turn"}})
    events += stream.feed("message_stop", {})
    payloads = [json.loads(chunk.decode().split("data: ", 1)[1]) for chunk in events]
    messages = [p["item"] for p in payloads if p["type"] == "response.output_item.done"]
    assert len(messages) == 1
    assert messages[0]["phase"] == "final_answer"
    assert messages[0]["content"][0]["text"] == "First second"
    assert [p["delta"] for p in payloads if p["type"] == "response.output_text.delta"] == [
        "First ",
        "second",
    ]


def test_incomplete_text_is_not_marked_final():
    stream = ResponsesStream("resp_incomplete", "claude-sonnet-5")
    stream.feed(
        "content_block_start", {"index": 0, "content_block": {"type": "text", "text": "partial"}}
    )
    stream.feed("content_block_stop", {"index": 0})
    stream.feed("message_delta", {"delta": {"stop_reason": "max_tokens"}})
    events = stream.feed("message_stop", {})
    done = [
        json.loads(chunk.decode().split("data: ", 1)[1])
        for chunk in events
        if b"response.output_item.done" in chunk
    ]
    assert done[0]["item"]["phase"] == "commentary"
    assert done[1]["item"]["phase"] == "commentary"


def test_progress_guidance_applies_to_tool_capable_requests_only():
    body = {
        "model": DEFAULT_MODEL,
        "instructions": "Be useful.",
        "input": [],
        "tools": [
            {
                "type": "function",
                "name": "check",
                "parameters": {"type": "object", "properties": {}},
            }
        ],
    }
    with_tools, _, _ = translate_request(body)
    without_tools, _, _ = translate_request({**body, "tools": []})
    assert CLAUDE_PROGRESS_GUIDANCE in with_tools["system"][0]["text"]
    assert CLAUDE_PROGRESS_GUIDANCE not in without_tools["system"][0]["text"]


def test_missing_text_block_stop_preserves_final_output():
    stream = ResponsesStream("resp_missing_stop", "claude-sonnet-5")
    events = stream.feed("content_block_start", {"index": 0, "content_block": {"type": "text"}})
    events += stream.feed(
        "content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "first "}}
    )
    events += stream.feed("content_block_start", {"index": 1, "content_block": {"type": "text"}})
    events += stream.feed(
        "content_block_delta", {"index": 1, "delta": {"type": "text_delta", "text": "second"}}
    )
    events += stream.feed("content_block_stop", {"index": 1})
    events += stream.feed("message_delta", {"delta": {"stop_reason": "end_turn"}})
    events += stream.feed("message_stop", {})
    payloads = [json.loads(chunk.decode().split("data: ", 1)[1]) for chunk in events]
    added = [p for p in payloads if p["type"] == "response.output_item.added"]
    done = [p for p in payloads if p["type"] == "response.output_item.done"]
    assert len(added) == len(done) == 1
    assert done[0]["item"]["phase"] == "final_answer"
    assert done[0]["item"]["content"][0]["text"] == "first second"


@pytest.mark.parametrize("model", ["claude-sonnet-5-6", "claude-opus-5-6", "claude-fable-5-2"])
def test_prefix_bound_models_ask_to_drop_mismatched_thinking(model):
    payload, _, _ = translate_request({"model": model, "input": "hello"})
    assert payload["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}
