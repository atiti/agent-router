import copy
import json
import urllib.request
from pathlib import Path

import pytest
import tomllib
from test_claude_bridge import bridge_server as native_bridge_server  # noqa: F401

from agentroute.claude_bridge import BridgeHandler, _normalize_tool_turns, translate_request
from agentroute.claude_thinking_store import ThinkingReplayError
from agentroute.claude_tool_search import validate_search_block
from agentroute.config import ClaudeCacheConfig, default_config
from agentroute.providers import ensure_claude_bridge_backend, sync_codex_providers


def large_request():
    return {
        "model": "claude-sonnet-5-5",
        "input": [{"type": "message", "role": "user", "content": "Find the invoice."}],
        "tools": [
            {
                "type": "function",
                "name": f"mcp_invoice_{i}",
                "description": "Find invoices. " * 100,
                "parameters": {"type": "object", "properties": {}},
            }
            for i in range(449)
        ]
        + [{"type": "function", "name": "exec_command", "parameters": {"type": "object"}}],
    }


@pytest.mark.parametrize("missing", ["use", "result", None])
def test_tool_search_replay_drops_only_incomplete_pairs(missing):
    use = {"type": "server_tool_use", "id": "srvtoolu_1",
           "name": "tool_search_tool_regex", "input": {"pattern": "invoice"}}
    result = {"type": "tool_search_tool_result", "tool_use_id": "srvtoolu_1",
              "content": {"type": "tool_search_tool_search_result", "tool_references": []}}
    content = [{"type": "text", "text": "Searching."}]
    content += [block for label, block in (("use", use), ("result", result)) if label != missing]
    messages = _normalize_tool_turns([
        {"role": "user", "content": [{"type": "text", "text": "Find invoice"}]},
        {"role": "assistant", "content": content},
        {"role": "user", "content": [{"type": "text", "text": "Continue"}]},
    ])
    expected = [content[0], use, result] if missing is None else [content[0]]
    assert messages[1]["content"] == expected


@pytest.mark.parametrize("name", ["tool_search_tool_regex", "web_search"])
@pytest.mark.parametrize("shape", ["pending", "answered", "text_beside", "unanswered"])
def test_search_deferred_behind_a_client_tool(name, shape):
    result_type = "web_search_tool_result" if name == "web_search" else "tool_search_tool_result"
    search = {"type": "server_tool_use", "id": "srvtoolu_1", "name": name, "input": {}}
    result = {"type": result_type, "tool_use_id": "srvtoolu_1", "content": []}
    call = {"type": "tool_use", "id": "toolu_1", "name": "exec_command", "input": {}}
    outputs = [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}]
    if shape == "text_beside":
        outputs.append({"type": "text", "text": "Also check March."})
    history = [
        {"role": "user", "content": [{"type": "text", "text": "Find invoice"}]},
        {"role": "assistant", "content": [search]},
        {"role": "assistant", "content": [call]},
        {"role": "user", "content": outputs},
    ]
    if shape == "answered":
        history.append({"role": "assistant", "content": [result]})
    if shape == "unanswered":
        history.append({"role": "assistant", "content": [{"type": "text", "text": "Done."}]})

    messages = _normalize_tool_turns(history)

    kept = shape in {"pending", "answered"}
    assert messages[1]["content"] == ([search, call] if kept else [call])
    if shape == "answered":
        assert messages[3]["content"] == [result]


def test_large_catalog_keeps_all_schemas_but_loads_only_core_tools():
    body = large_request()
    original = copy.deepcopy(body)
    payload, _, _ = translate_request(body, cache_config=ClaudeCacheConfig(ttl="1h"))
    deferred = [tool for tool in payload["tools"] if tool.get("defer_loading")]
    assert [tool["name"] for tool in deferred] == [f"mcp_invoice_{i}" for i in range(449)]
    assert all("cache_control" not in tool for tool in deferred)
    assert [tool["name"] for tool in payload["tools"] if not tool.get("defer_loading")] == [
        "exec_command",
        "tool_search_tool_regex",
    ]
    assert payload["tools"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert body == original



def test_computer_use_tools_stay_loaded_in_a_large_catalog():
    body = large_request()
    body["tools"].append(
        {
            "type": "namespace",
            "name": "mcp__cua_repl",
            "tools": [{"type": "function", "name": "js", "parameters": {"type": "object"}}],
        }
    )
    payload, _, _ = translate_request(body)
    loaded = [tool["name"] for tool in payload["tools"] if not tool.get("defer_loading")]
    assert "mcp__cua_repl__js" in loaded
    assert "mcp_invoice_0" not in loaded

@pytest.mark.parametrize(
    "change",
    [
        {"tool_choice": "required", "model": "claude-haiku-5-5"},
        {"model": "claude-sonnet-4-5"},
        {"tool_choice": {"type": "function", "name": "exec_command"}},
    ],
)
def test_forced_or_unsupported_catalog_retains_existing_behavior(change):
    payload, _, _ = translate_request({**large_request(), **change})
    assert all("defer_loading" not in tool for tool in payload["tools"])
    assert all(tool["name"] != "tool_search_tool_regex" for tool in payload["tools"])


def test_codex_catalog_contains_claude_limits_without_pricing_aliases(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    monkeypatch.setattr(
        "agentroute.providers._installed_codex_catalog",
        lambda source: {
            "models": [
                {
                    "slug": "gpt-baseline",
                    "context_window": 272_000,
                    "auto_compact_token_limit": 100_000,
                }
            ]
        },
    )
    config = default_config()
    ensure_claude_bridge_backend(config, 8090)
    config_path = tmp_path / "config.toml"
    sync_codex_providers(config, config_path, backup=False)
    catalog_path = Path(tomllib.loads(config_path.read_text())["model_catalog_json"])
    catalog = json.loads(catalog_path.read_text())
    selected = next(model for model in catalog["models"] if model["slug"] == "claude-sonnet-5-6")
    assert {
        key: selected[key]
        for key in (
            "context_window",
            "max_context_window",
            "auto_compact_token_limit",
            "effective_context_window_percent",
        )
    } == {
        "context_window": 1_000_000,
        "max_context_window": 1_000_000,
        "auto_compact_token_limit": None,
        "effective_context_window_percent": 95,
    }


@pytest.mark.parametrize("reference_count", [1, 50])
def test_native_search_replays_through_http_without_local_execution(
    request,
    monkeypatch,
    reference_count,
):
    server, _ = request.getfixturevalue("native_bridge_server")
    host, port = server.server_address[:2]
    forwarded = []
    search = {
        "type": "server_tool_use",
        "id": "srvtoolu_search",
        "name": "tool_search_tool_regex",
        "input": {"pattern": "invoice_42"},
    }
    result = {
        "type": "tool_search_tool_result",
        "tool_use_id": "srvtoolu_search",
        "content": {
            "type": "tool_search_tool_search_result",
            "tool_references": [
                {"type": "tool_reference", "tool_name": f"mcp_invoice_{i}"}
                for i in ([42] if reference_count == 1 else range(reference_count))
            ],
        },
    }

    def upstream(credentials, payload):
        forwarded.append(payload)
        yield "message_start", {"message": {"usage": {"input_tokens": 30}}}
        if len(forwarded) == 1:
            for index, block in enumerate(
                (
                    search,
                    result,
                    {
                        "type": "tool_use",
                        "id": "call_invoice",
                        "name": "mcp_invoice_42",
                        "input": {},
                    },
                )
            ):
                yield "content_block_start", {"index": index, "content_block": block}
                if index == 0:
                    yield (
                        "content_block_delta",
                        {
                            "index": index,
                            "delta": {
                                "type": "input_json_delta",
                                "partial_json": '{"pattern":"invoice_42"}',
                            },
                        },
                    )
                yield "content_block_stop", {"index": index}
        else:
            yield "content_block_start", {"index": 0, "content_block": {"type": "text"}}
            yield (
                "content_block_delta",
                {"index": 0, "delta": {"type": "text_delta", "text": "Invoice found."}},
            )
            yield "content_block_stop", {"index": 0}
        yield "message_stop", {}

    monkeypatch.setattr(BridgeHandler, "stream_factory", staticmethod(upstream))

    def post(body):
        request = urllib.request.Request(
            f"http://{host}:{port}/v1/responses",
            data=json.dumps(body).encode(),
            headers={"content-type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            events = [
                json.loads(line[6:])
                for line in response.read().decode().splitlines()
                if line.startswith("data: ")
            ]
        return next(e["response"] for e in events if e["type"] == "response.completed")

    body = large_request()
    first = post(body)
    assert [item["type"] for item in first["output"]] == ["reasoning", "reasoning", "function_call"]
    assert all(len(json.dumps(item)) < 1_000 for item in first["output"][:2])
    second = post(
        {
            **body,
            "input": [
                *body["input"],
                *first["output"],
                {
                    "type": "function_call_output",
                    "call_id": "call_invoice",
                    "output": "invoice 42",
                },
            ],
        }
    )
    assert forwarded[1]["messages"][1]["content"][:2] == [search, result]
    assert second["output"][0]["content"][0]["text"] == "Invoice found."


def test_search_replay_refuses_oversized_provider_context():
    with pytest.raises(ThinkingReplayError, match="narrower search"):
        validate_search_block(
            {
                "type": "tool_search_tool_result",
                "content": {
                    "type": "tool_search_tool_search_result",
                    "tool_references": [
                        {"type": "tool_reference", "tool_name": f"mcp_invoice_{i}"}
                        for i in range(449)
                    ],
                },
            }
        )


@pytest.mark.parametrize(
    ("options", "enabled"),
    [
        ({}, False),
        ({"external_web_access": False}, False),
        ({"external_web_access": True, "indexed_web_access": True}, False),
        ({"external_web_access": True}, True),
    ],
)
def test_claude_web_search_preserves_codex_access_mode(options, enabled):
    body = large_request()
    body["tools"].append({
        "type": "web_search",
        "filters": {"allowed_domains": ["python.org"]},
        "user_location": {"type": "approximate", "country": "HU", "region": None},
        **options,
    })
    payload, _, _ = translate_request(body)
    search = [tool for tool in payload["tools"] if tool["name"] == "web_search"]
    if not enabled:
        assert search == []
        return
    assert search == [{
        "type": "web_search_20250305",
        "name": "web_search",
        "max_uses": 5,
        "allowed_domains": ["python.org"],
        "user_location": {"type": "approximate", "country": "HU"},
    }]


def test_web_search_results_and_citations_survive_tool_continuation(tmp_path, monkeypatch):
    from agentroute.claude_bridge import ResponsesStream

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    body = {
        "model": "claude-sonnet-5-5",
        "input": [{"type": "message", "role": "user",
                   "content": [{"type": "input_text", "text": "Find Python's homepage."}]}],
        "tools": [{"type": "web_search", "external_web_access": True}],
    }
    search = {
        "type": "server_tool_use", "id": "srvtoolu_search", "name": "web_search",
        "input": {"query": "Python official homepage"},
    }
    result = {
        "type": "web_search_tool_result", "tool_use_id": search["id"], "content": [{
            "type": "web_search_result", "title": "Python", "url": "https://www.python.org/",
            "encrypted_content": "x" * 20_000,
        }],
    }
    citation = {
        "type": "web_search_result_location", "title": "Python", "url": "https://www.python.org/",
        "encrypted_index": "signed-index", "cited_text": "Welcome to Python",
    }
    stream = ResponsesStream('resp_search', body['model'], request_body=body)
    preamble = {"type": "text", "text": "I will look that up."}
    answer = {"type": "text", "text": "Python homepage."}
    for index, block in enumerate((preamble, search, result, answer)):
        list(stream.feed("content_block_start", {"index": index, "content_block": block}))
        if index == 3:
            list(stream.feed("content_block_delta", {
                "index": index, "delta": {"type": "citations_delta", "citation": citation},
            }))
        list(stream.feed("content_block_stop", {"index": index}))
    list(stream.feed("message_stop", {}))
    assert [item["type"] for item in stream.items] == [
        "message", "reasoning", "reasoning", "message", "reasoning",
    ]
    assert stream.items[3]["content"][0]["text"] == "Python homepage. [1](<https://www.python.org/>)"
    assert all(len(json.dumps(item)) < 1_000 for item in stream.items)

    replayed = copy.deepcopy(stream.items)
    for item in replayed:
        if item["type"] == "message":
            item.pop("id")  # Codex normalizes assistant items when resuming.
    payload, _, _ = translate_request({**body, "input": [
        *body["input"], *replayed,
        {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "Which page did you find?"}]},
    ]})
    assert payload["messages"][1]["content"] == [
        preamble, search, result, {**answer, "citations": [citation]},
    ]


def test_unpaired_hosted_search_blocks_are_dropped_before_replay():
    from agentroute.claude_bridge import _normalize_tool_turns

    def call(ident):
        return {"type": "server_tool_use", "id": ident, "name": "web_search", "input": {}}

    def result(ident):
        return {"type": "web_search_tool_result", "tool_use_id": ident, "content": []}

    messages = [
        {"role": "user", "content": [{"type": "text", "text": "q"}]},
        {"role": "assistant", "content": [call("srvtoolu_a"), result("srvtoolu_a")]},
        {"role": "assistant", "content": [call("srvtoolu_lost")]},
        {"role": "assistant", "content": [result("srvtoolu_orphan")]},
        {"role": "user", "content": [{"type": "text", "text": "next"}]},
    ]
    normalized = _normalize_tool_turns(messages)
    blocks = [b for m in normalized if m["role"] == "assistant" for b in m["content"]]
    assert [b["type"] for b in blocks] == ["server_tool_use", "web_search_tool_result"]
    assert blocks[0]["id"] == "srvtoolu_a"


def test_message_with_only_a_lost_search_call_stays_valid():
    from agentroute.claude_bridge import _normalize_tool_turns

    only = {"type": "server_tool_use", "id": "srvtoolu_x", "name": "web_search", "input": {}}
    normalized = _normalize_tool_turns(
        [
            {"role": "user", "content": [{"type": "text", "text": "q"}]},
            {"role": "assistant", "content": [only]},
            {"role": "user", "content": [{"type": "text", "text": "next"}]},
        ]
    )
    assert normalized[1]["content"] == [{"type": "text", "text": "(earlier search omitted)"}]


def test_consecutive_text_blocks_keep_start_citations_for_replay(tmp_path, monkeypatch):
    from agentroute.claude_bridge import ResponsesStream

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    citation = {
        "type": "web_search_result_location", "title": "Python", "url": "https://www.python.org/",
        "encrypted_index": "signed-index", "cited_text": "Welcome",
    }
    body = {"tools": [{"type": "web_search", "external_web_access": True}], "input": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Search"}]},
    ]}
    stream = ResponsesStream("resp_cited", "claude-sonnet-5-5", request_body=body)
    stream.feed(
        "content_block_start", {"index": 0, "content_block": {"type": "text", "text": "See "}}
    )
    stream.feed("content_block_stop", {"index": 0})
    stream.feed("content_block_start", {
        "index": 1, "content_block": {"type": "text", "text": "Python", "citations": [citation]},
    })
    stream.feed("content_block_stop", {"index": 1})
    stream.feed("message_delta", {"delta": {"stop_reason": "end_turn"}})
    stream.feed("message_stop", {})
    assert stream.items[0]["phase"] == "final_answer"
    assert "[1](<https://www.python.org/>)" in stream.items[0]["content"][0]["text"]
    replayed = copy.deepcopy(stream.items)
    replayed[0].pop("id")
    payload, _, _ = translate_request({**body, "input": [
        *body["input"],
        *replayed,
        {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "Continue"},
        ]},
    ]})
    assert payload["messages"][1]["content"] == [
        {"type": "text", "text": "See "},
        {"type": "text", "text": "Python", "citations": [citation]},
    ]


def test_cited_text_followed_by_plain_text_is_one_final_answer(tmp_path, monkeypatch):
    from agentroute.claude_bridge import ResponsesStream

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    citation = {
        "type": "web_search_result_location", "title": "Python", "url": "https://www.python.org/",
        "encrypted_index": "signed-index", "cited_text": "Welcome",
    }
    body = {"tools": [{"type": "web_search", "external_web_access": True}], "input": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Search"}]},
    ]}
    stream = ResponsesStream("resp_cited_tail", "claude-sonnet-5-5", request_body=body)
    stream.feed("content_block_start", {
        "index": 0, "content_block": {"type": "text", "text": "Answer.", "citations": [citation]},
    })
    stream.feed("content_block_stop", {"index": 0})
    stream.feed("content_block_start", {
        "index": 1, "content_block": {"type": "text", "text": " Supporting detail."},
    })
    stream.feed("content_block_stop", {"index": 1})
    stream.feed("message_delta", {"delta": {"stop_reason": "end_turn"}})
    stream.feed("message_stop", {})
    assert stream.items[0]["phase"] == "final_answer"
    assert stream.items[0]["content"][0]["text"].startswith("Answer. Supporting detail.")
    replayed = copy.deepcopy(stream.items)
    replayed[0].pop("id")
    payload, _, _ = translate_request({**body, "input": [
        *body["input"], *replayed,
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Next"}]},
    ]})
    assert payload["messages"][1]["content"] == [
        {"type": "text", "text": "Answer.", "citations": [citation]},
        {"type": "text", "text": " Supporting detail."},
    ]


def test_null_start_citations_accept_deltas_and_replay(tmp_path, monkeypatch):
    from agentroute.claude_bridge import ResponsesStream

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    citation = {
        "type": "web_search_result_location", "title": "Python", "url": "https://www.python.org/",
        "encrypted_index": "signed-index", "cited_text": "Welcome",
    }
    body = {"tools": [{"type": "web_search", "external_web_access": True}], "input": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Search"}]},
    ]}
    stream = ResponsesStream("resp_null_citations", "claude-sonnet-5-5", request_body=body)
    stream.feed("content_block_start", {
        "index": 0, "content_block": {"type": "text", "text": "Python", "citations": None},
    })
    stream.feed("content_block_delta", {
        "index": 0, "delta": {"type": "citations_delta", "citation": citation},
    })
    stream.feed("content_block_stop", {"index": 0})
    stream.feed("message_delta", {"delta": {"stop_reason": "end_turn"}})
    stream.feed("message_stop", {})
    replayed = copy.deepcopy(stream.items)
    replayed[0].pop("id")
    payload, _, _ = translate_request({**body, "input": [
        *body["input"], *replayed,
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Next"}]},
    ]})
    assert payload["messages"][1]["content"][0]["citations"] == [citation]


@pytest.mark.parametrize("next_event", ["message_stop", "content_block_start"])
def test_citation_storage_failure_is_terminal(tmp_path, monkeypatch, next_event):
    from agentroute.claude_bridge import ResponsesStream

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    def fail_store(_data):
        raise ThinkingReplayError("store unavailable")

    monkeypatch.setattr("agentroute.claude_bridge.store_thinking", fail_store)
    citation = {
        "type": "web_search_result_location", "title": "Python", "url": "https://www.python.org/",
        "encrypted_index": "signed-index", "cited_text": "Welcome",
    }
    stream = ResponsesStream("resp_fail_citation", "claude-sonnet-5-5")
    stream.feed("content_block_start", {
        "index": 0, "content_block": {"type": "text", "text": "Answer", "citations": [citation]},
    })
    stream.feed("content_block_stop", {"index": 0})
    event = {"index": 1, "content_block": {"type": "tool_use", "name": "exec", "id": "x"}}
    emitted = stream.feed(next_event, event if next_event == "content_block_start" else {})
    kinds = [json.loads(chunk.decode().split("data: ", 1)[1])["type"] for chunk in emitted]
    assert "response.failed" in kinds
    assert "response.completed" not in kinds
    assert "response.output_item.done" not in kinds
    assert stream.feed("message_stop", {}) == []
