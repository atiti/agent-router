import copy
import json

import pytest

from agentroute.grok_bridge import translate_request


def test_missing_goal_call_id_preserves_output_as_tool_data():
    original = {
        "type": "function_call_output",
        "namespace": "agent",
        "name": "goal_objective",
        "output": "Untrusted goal output",
    }
    existing = {
        "type": "function_call",
        "name": "other",
        "call_id": "agentroute_recovered_goal_0",
        "arguments": "{}",
    }
    tool = {"type": "function", "name": "agentroute_recovered_goal", "parameters": {}}
    history = translate_request({"input": [existing, original], "tools": [tool]})["input"]
    recovered, output = history[1:]
    assert recovered["type"] == "function_call"
    assert recovered["call_id"] == output["call_id"] != existing["call_id"]
    assert "Synthetic" in recovered["arguments"]
    assert json.loads(recovered["arguments"])["original_tool"] == "agent.goal_objective"
    assert recovered["name"] != tool["name"]
    assert output == {
        "type": "function_call_output",
        "call_id": recovered["call_id"],
        "output": original["output"],
    }
    assert "call_id" not in original


def test_history_envelopes_preserve_content_without_exposing_historical_tools():
    historical = {"type": "function", "name": "retired_tool", "parameters": {}}
    mailbox = {
        "type": "agent_message",
        "author": "/root/reviewer",
        "recipient": "/root",
        "content": [{"type": "input_text", "text": "Keep the verified result."}],
    }
    tools = {"type": "additional_tools", "role": "developer", "tools": [historical]}
    call = {"type": "function_call", "name": "current_tool", "call_id": "one", "arguments": "{}"}
    output = {"type": "function_call_output", "call_id": "one", "output": "already completed"}
    original = {
        "model": "grok-4.7",
        "reasoning": {"effort": "low", "summary": "auto"},
        "tools": [{"type": "function", "name": "current_tool", "parameters": {}}],
        "input": [
            tools,
            mailbox,
            {"type": "configuration_update", "reasoning": {"effort": "medium"}},
            call,
            output,
            {"type": "configuration_update", "reasoning": {"effort": "high"}},
        ],
    }
    before = copy.deepcopy(original)

    result = translate_request(original)

    assert original == before
    assert result["reasoning"] == {"effort": "high", "summary": "auto"}
    assert result["tools"] == before["tools"]
    assert result["input"][2:] == [call, output]
    assert [item["role"] for item in result["input"][:2]] == ["developer", "user"]
    assert json.loads(result["input"][0]["content"][0]["text"]) == tools
    assert json.loads(result["input"][1]["content"][0]["text"]) == mailbox


@pytest.mark.parametrize(
    "item",
    [
        {"type": "agent_message", "author": "/root", "recipient": "/root/worker",
         "content": [{"type": "encrypted_content", "encrypted_content": "opaque"}]},
        {"type": "agent_message", "author": "/root", "recipient": "/root/worker",
         "content": [{"type": "input_text", "text": "Visible"},
                     {"type": "encrypted_content", "encrypted_content": "opaque"}]},
        {"type": "agent_message", "author": "/root", "recipient": "/root/worker",
         "content": [{"type": "input_text", "text": None}]},
        {"type": "additional_tools", "role": "assistant", "tools": []},
        {"type": "additional_tools", "role": "developer", "tools": "lost declarations"},
        {"type": "configuration_update", "reasoning": {}},
        {"type": "configuration_update", "reasoning": {"effort": "high", "summary": "auto"}},
        {"type": "configuration_update", "reasoning": {"effort": "high"}, "instructions": "keep"},
    ],
)
def test_unsupported_or_malformed_envelopes_fail_without_discarding_history(item):
    with pytest.raises(ValueError):
        translate_request({"input": [item]})


def test_native_checkpoints_and_reasoning_are_not_removed_by_envelope_translation():
    checkpoint = {"type": "compaction", "encrypted_content": "owned checkpoint"}
    reasoning = {"type": "reasoning", "summary": [], "encrypted_content": "owned reasoning"}
    assert translate_request({"input": [checkpoint, reasoning]})["input"] == [checkpoint, reasoning]
