import json
from unittest.mock import patch

import pytest
from test_hook import invoke

from agentroute.audit import AuditStore
from agentroute.capacity import CapacityState
from agentroute.checkpoints import Checkpoint, latest_checkpoint
from agentroute.config import ModelTarget, default_config
from agentroute.profiles import ProfileStatus, TurnProfileSelection, account_hash


def write_checkpoint(path, provider="openai", *, portable=False, retained=()):
    items = (
        [{"type": "message", "role": "user", "content": []}]
        if portable
        else [{"type": "compaction", "id": "cmp_test"}]
    )
    items.extend(retained)
    path.write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {"type": "session_meta", "payload": {"id": "same-thread"}},
                {
                    "type": "compacted",
                    "timestamp": "2026-01-01T01:00:00Z",
                    "payload": {
                        "replacement_history": items,
                        "replacement_history_metadata": [
                            {"model_provider_id": provider} for _ in items
                        ],
                    },
                },
                {"type": "token_usage_record", "payload": {"response_id": "resp_verified"}},
            ]
        )
        + "\n"
    )


def assert_tag_not_applied(result, reason="opaque or unverifiable compaction checkpoint"):
    assert result["continue"] is False
    assert "cannot be verified" in result["stopReason"]


def setup_route(tmp_path):
    config = default_config()
    config.enabled = True
    config.routing.mode = "heuristic"
    config.capacity.enabled = False
    store = AuditStore(tmp_path / "audit.db")
    invoke(config, store, "@gpt @max explain this", account_id="test-account")
    with store.connection() as db:
        db.execute(
            "UPDATE routing_decisions SET created_at='2026-01-01T00:00:00+00:00', "
            "actual_model_provider='openai', route_application_state='applied', "
            "turn_outcome='completed', capacity_account_id=?",
            (account_hash("test-account"),),
        )
    path = tmp_path / "rollout.jsonl"
    write_checkpoint(path)
    status = ProfileStatus(
        "default",
        str(tmp_path),
        0,
        True,
        True,
        account_hash("test-account"),
        CapacityState("gpt", "healthy", "test"),
    )
    selection = TurnProfileSelection("default", status, status, False, "account_match", False)
    return config, store, path, selection


def test_opaque_history_reader_uses_latest_replacement_and_thread_identity(tmp_path):
    path = tmp_path / "rollout.jsonl"
    write_checkpoint(path)
    assert latest_checkpoint(str(path), "same-thread") == Checkpoint(
        "openai", "2026-01-01T01:00:00+00:00"
    )
    assert latest_checkpoint(str(path), "other-thread") == Checkpoint(None, "")
    with path.open("a") as f:
        f.write(
            json.dumps(
                {
                    "type": "compacted",
                    "timestamp": "2026-01-01T02:00:00Z",
                    "payload": {
                        "replacement_history": [{"type": "message", "role": "user", "content": []}]
                    },
                }
            )
            + "\n"
        )
    assert latest_checkpoint(str(path), "same-thread") is None


def test_mixed_checkpoint_defers_to_native_without_clearing_guard(tmp_path):
    config, store, path, selection = setup_route(tmp_path)
    # This is the observed legacy failure: the last attempted route latched stripping.
    with store.connection() as db:
        db.execute("UPDATE routing_decisions SET strip_provider_state=1")
    with patch("agentroute.hook.select_turn_profile", return_value=selection):
        result = invoke(
            config,
            store,
            "@gpt @max continue",
            transcript_path=path,
            account_id="test-account",
            model_provider="agentroute-azure",
        )
    assert_tag_not_applied(result)
    assert store.latest("same-thread")["strip_provider_state"] == 1


@pytest.mark.parametrize(
    "prompt",
    [
        "@azure @max continue",
        "@gpt @max continue",
        "@auto continue",
        "how can I work in there moving forward?",
        "@max continue",
        "@claude:unknown continue",
        "@model:unknown continue",
    ],
)
def test_opaque_checkpoint_keeps_native_without_switch_or_account_inference(tmp_path, prompt):
    config, store, path, selection = setup_route(tmp_path)
    before = store.latest("same-thread")["id"]
    with patch("agentroute.hook.select_turn_profile", return_value=selection):
        result = invoke(config, store, prompt, transcript_path=path, account_id="test-account")
    if prompt.startswith("@") and not prompt.startswith("@auto"):
        assert_tag_not_applied(result)
    elif prompt.startswith("@auto"):
        assert result["continue"] is True
    else:
        assert result == {"continue": True}
    assert store.latest("same-thread")["id"] == before
    assert "hookSpecificOutput" not in result


@pytest.mark.parametrize("prompt", ["continue", "fix the failing test", "email a@b.com"])
def test_opaque_checkpoint_plain_prompt_returns_only_continue(tmp_path, prompt):
    config, store, path, selection = setup_route(tmp_path)
    with patch("agentroute.hook.select_turn_profile", return_value=selection):
        result = invoke(config, store, prompt, transcript_path=path, account_id="test-account")
    assert result == {"continue": True}


def test_plaintext_replacement_releases_checkpoint_constraint(tmp_path):
    config, store, path, selection = setup_route(tmp_path)
    write_checkpoint(path, portable=True)
    with patch("agentroute.hook.select_turn_profile", return_value=selection):
        result = invoke(
            config, store, "@gpt @max continue", transcript_path=path, account_id="test-account"
        )
    assert result["continue"] is True
    assert "CHECKPOINT OWNER RETAINED" not in result["hookSpecificOutput"]["routeMessage"]


@pytest.mark.parametrize("portable", [True, False])
def test_checkpoint_with_retained_reasoning_obeys_native_route_boundary(
    tmp_path, monkeypatch, portable,
):
    config, store, path, _ = setup_route(tmp_path)
    write_checkpoint(path, "agentroute-azure", portable=portable, retained=[
        {
            "type": "reasoning",
            "id": "rs_fixture",
            "summary": [],
            "encrypted_content": "synthetic reasoning",
        },
    ])
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["azure"].tiers["smart"] = ModelTarget(
        model="gpt-6.2-sol", reasoning_effort="max",
    )
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")

    result = invoke(
        config, store, "@azure @sol continue", transcript_path=path,
        model_provider="openai", account_id="test-account",
    )

    if portable:
        assert result["continue"] is True, result
        specific = result["hookSpecificOutput"]
        assert specific["model"] == "gpt-6.2-sol"
        assert specific["modelProvider"] == "agentroute-azure"
        assert specific["requireAppliedRoute"] is True
        assert specific["stripProviderState"] is True
    else:
        assert_tag_not_applied(result)
        assert "hookSpecificOutput" not in result


def test_reader_ignores_partial_final_write(tmp_path):
    path = tmp_path / "rollout.jsonl"
    write_checkpoint(path)
    with path.open("a") as f:
        f.write('{"type": "event_msg", "payload":')
    assert latest_checkpoint(str(path), "same-thread") == Checkpoint(None, "")


def test_missing_or_malformed_history_is_unknown(tmp_path):
    missing = tmp_path / "missing.jsonl"
    assert latest_checkpoint(str(missing), "same-thread") == Checkpoint(None, "")
    path = tmp_path / "rollout.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {"type": "session_meta", "payload": {"id": "same-thread"}},
                {"type": "compacted", "timestamp": "2026-01-01T01:00:00Z", "payload": {}},
            ]
        )
        + "\n"
    )
    assert latest_checkpoint(str(path), "same-thread") == Checkpoint(None, "")


def test_bounded_scan_cannot_claim_older_checkpoint_absent(tmp_path, monkeypatch):
    path = tmp_path / "rollout.jsonl"
    write_checkpoint(path)
    with path.open("a") as f:
        f.write(json.dumps({"type": "event_msg", "payload": {"padding": "x" * 1024}}) + "\n")
    monkeypatch.setattr("agentroute.checkpoints.MAX_SCAN_BYTES", 128)
    assert latest_checkpoint(str(path), "same-thread") == Checkpoint(None, "")


@pytest.mark.parametrize("rolled_back", [False, True])
def test_explicit_azure_checks_long_portable_history(tmp_path, monkeypatch, rolled_back):
    config, store, path, _ = setup_route(tmp_path)
    portable = tmp_path / "portable.jsonl"
    write_checkpoint(portable, portable=True)
    _, checkpoint, _ = portable.read_text().splitlines()
    padding = "x" * (1024 * 1024)
    with path.open("a") as transcript:
        transcript.write(checkpoint + "\n")
        for _ in range(65):
            transcript.write(json.dumps({"type": "event_msg", "payload": padding}) + "\n")
        if rolled_back:
            transcript.write(
                json.dumps(
                    {"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 1}}
                )
                + "\n"
            )
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    result = invoke(
        config, store, "@azure @smart continue", transcript_path=path, account_id="test-account"
    )
    if rolled_back:
        assert_tag_not_applied(result)
    else:
        assert result["hookSpecificOutput"]["modelProvider"] == "agentroute-azure"


@pytest.mark.parametrize("portable", [True, False])
def test_checkpoint_spanning_scan_chunks(tmp_path, monkeypatch, portable):
    monkeypatch.setattr("agentroute.checkpoints.SCAN_CHUNK_BYTES", 37, raising=False)
    path = tmp_path / "checkpoint.jsonl"
    write_checkpoint(path, portable=portable)
    expected = None if portable else Checkpoint("openai", "2026-01-01T01:00:00+00:00")
    assert latest_checkpoint(str(path), "same-thread") == expected
    with path.open("a") as transcript:
        transcript.write("invalid json\n")
    assert latest_checkpoint(str(path), "same-thread") == Checkpoint(None, "")


def test_fresh_checkpoint_after_rollback_can_be_verified(tmp_path):
    path = tmp_path / "checkpoint.jsonl"
    write_checkpoint(path, portable=True)
    header, checkpoint, usage = path.read_text().splitlines()
    rollback = json.dumps(
        {"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 1}}
    )
    path.write_text("\n".join((header, rollback, checkpoint, usage)) + "\n")
    assert latest_checkpoint(str(path), "same-thread") is None


def test_oversized_session_header_does_not_authorize_portable_history(tmp_path, monkeypatch):
    path = tmp_path / "checkpoint.jsonl"
    write_checkpoint(path, portable=True)
    header, rest = path.read_bytes().split(b"\n", 1)
    path.write_bytes(header + b" " * 512 + b"\n" + rest)
    monkeypatch.setattr("agentroute.checkpoints.MAX_RECORD_BYTES", 512)
    assert latest_checkpoint(str(path), "same-thread") == Checkpoint(None, "")


def test_malformed_complete_record_and_replacement_are_unknown(tmp_path):
    path = tmp_path / "rollout.jsonl"
    write_checkpoint(path, portable=True)
    with path.open("a") as f:
        f.write("invalid json\n")
    assert latest_checkpoint(str(path), "same-thread") == Checkpoint(None, "")
    path.write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {"type": "session_meta", "payload": {"id": "same-thread"}},
                {
                    "type": "compacted",
                    "timestamp": "2026-01-01T01:00:00Z",
                    "payload": {"replacement_history": [{}]},
                },
            ]
        )
        + "\n"
    )
    assert latest_checkpoint(str(path), "same-thread") == Checkpoint(None, "")


def test_encrypted_portable_history_is_not_assumed_safe(tmp_path):
    path = tmp_path / "rollout.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {"type": "session_meta", "payload": {"id": "same-thread"}},
                {
                    "type": "compacted",
                    "timestamp": "2026-01-01T01:00:00Z",
                    "payload": {
                        "replacement_history": [{
                            "type": "message", "role": "user", "content": [],
                            "encrypted_content": "opaque",
                        }]
                    },
                },
            ]
        )
        + "\n"
    )
    assert latest_checkpoint(str(path), "same-thread") == Checkpoint(None, "")


def test_empty_and_malformed_message_history_is_unknown(tmp_path):
    path = tmp_path / "rollout.jsonl"
    for history in ([], [{"type": "message"}], [{"type": "reasoning"}]):
        path.write_text(
            "\n".join(
                json.dumps(x)
                for x in [
                    {"type": "session_meta", "payload": {"id": "same-thread"}},
                    {
                        "type": "compacted",
                        "timestamp": "2026-01-01T01:00:00Z",
                        "payload": {"replacement_history": history},
                    },
                ]
            )
            + "\n"
        )
        assert latest_checkpoint(str(path), "same-thread") == Checkpoint(None, "")


def test_subagent_uses_runtime_transcript_path_without_child_field(tmp_path):
    config, store, path, selection = setup_route(tmp_path)
    with patch("agentroute.hook.select_turn_profile", return_value=selection):
        result = invoke(
            config,
            store,
            "@gpt @max continue",
            transcript_path=path,
            account_id="test-account",
            flat_agent_id="child",
        )
    assert_tag_not_applied(result)


def test_child_transcript_binds_root_session_id(tmp_path):
    path = tmp_path / "child.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {"type": "session_meta", "payload": {"id": "child-id", "session_id": "root-id"}},
                {
                    "type": "compacted",
                    "timestamp": "2026-01-01T01:00:00Z",
                    "payload": {
                        "replacement_history": [{"type": "compaction", "id": "cmp_child"}],
                        "replacement_history_metadata": [{"model_provider_id": "openai"}],
                    },
                },
            ]
        )
        + "\n"
    )
    assert latest_checkpoint(str(path), "root-id").provider == "openai"
    assert latest_checkpoint(str(path), "unrelated") == Checkpoint(None, "")


def test_absent_transcript_keeps_native_route_and_no_overrides(tmp_path):
    import io

    from agentroute.hook import codex_user_prompt_submit

    config = default_config()
    config.enabled = True
    store = AuditStore(tmp_path / "missing.db")
    sink = io.StringIO()
    payload = {
        "session_id": "missing-path-session",
        "model": "gpt-6.1-sol",
        "model_provider": "openai",
        "prompt": "@azure continue",
        "transcript_path": None,
    }
    assert (
        codex_user_prompt_submit(io.StringIO(json.dumps(payload)), sink, config=config, store=store)
        == 0
    )
    assert_tag_not_applied(json.loads(sink.getvalue()), "no conversation transcript")
    assert store.latest("missing-path-session") is None
    sink = io.StringIO()
    payload["prompt"] = "continue"
    codex_user_prompt_submit(io.StringIO(json.dumps(payload)), sink, config=config, store=store)
    assert json.loads(sink.getvalue()) == {"continue": True}


@pytest.mark.parametrize("history_state", ["missing", "malformed", "wrong-thread"])
def test_uncertain_history_defers_to_native_without_route_mutations(tmp_path, history_state):
    config, store, path, _ = setup_route(tmp_path)
    before = store.latest("same-thread")
    if history_state == "missing":
        path.unlink()
    elif history_state == "malformed":
        path.write_text("invalid json\n")
    else:
        path.write_text(path.read_text().replace("same-thread", "another-thread"))
    with patch("agentroute.hook.select_turn_profile") as choose:
        result = invoke(config, store, "@azure continue", transcript_path=path)
    assert_tag_not_applied(result, "unverifiable compaction checkpoint")
    choose.assert_not_called()
    assert store.latest("same-thread") == before
