import base64
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentroute.claude_bridge import (
    MAX_REASONING_ITEM_CHARS,
    REASONING_ITEM_PREFIX,
    CredentialError,
    ProfileIdentityChangedError,
    ResponsesStream,
    translate_request,
)
from agentroute.claude_profile_pool import ClaudeProfilePool
from agentroute.claude_profiles import model_for_profile, profile_scope
from agentroute.config import ClaudeSubscriptionProfile, default_config


def _pool(monkeypatch, config, tmp_path, snapshots=None):
    monkeypatch.setattr("agentroute.claude_profile_pool.load_config", lambda: config)

    def identity(profile):
        return f"account-{Path(profile.config_dir).name if profile.config_dir else 'default'}"

    monkeypatch.setattr("agentroute.claude_profiles.profile_account_identity", identity)
    monkeypatch.setattr("agentroute.claude_profile_pool.profile_account_identity", identity)
    if snapshots is not None:
        monkeypatch.setattr(
            "agentroute.claude_profile_pool.profile_usage_path",
            lambda name, account=None, generation=None: Path(
                f"/{name}/{account or 'unverified-' + (generation or 'unknown')}/usage.json"
            ),
        )
        monkeypatch.setattr(
            "agentroute.claude_profile_pool.read_usage_state",
            lambda path: snapshots.get(
                f"{path.parent.parent.name}:{path.parent.name}",
                snapshots.get(path.parent.parent.name, {}),
            ),
        )
    monkeypatch.setattr(
        "agentroute.claude_profile_pool.ProfileCredential",
        lambda name, profile: SimpleNamespace(
            profile_name=name,
            profile_scope=profile_scope(name, profile),
            account_identity=identity(profile),
            mode="claude-code",
            _read_keychain=lambda: {"claudeAiOauth": {"refreshToken": "present"}},
        ),
    )
    return ClaudeProfilePool(affinity_path=tmp_path / "affinity.json")


def _snapshot(percent, *, captured_at=None, resets_at=None):
    captured = captured_at if captured_at is not None else time.time()
    reset = resets_at if resets_at is not None else time.time() + 3600
    return {
        "snapshot": {
            "captured_at": captured,
            "windows": {"five_hour": {"used_percent": percent, "resets_at": reset}},
        }
    }


def test_pool_rejects_unverified_active_profile(monkeypatch, tmp_path):
    config = default_config()
    pool = _pool(monkeypatch, config, tmp_path)

    def missing_identity(_profile):
        return None

    monkeypatch.setattr("agentroute.claude_profiles.profile_account_identity", missing_identity)
    monkeypatch.setattr("agentroute.claude_profile_pool.profile_account_identity", missing_identity)

    with pytest.raises(CredentialError, match="identity is unverified"):
        pool.select({"client_metadata": {"thread_id": "unverified-thread"}}, {})


def test_pool_keeps_thread_sticky_when_active_profile_changes(monkeypatch, tmp_path):
    config = default_config()
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir="/tmp/second-claude", auth_generation="login-1", priority=1
    )
    config.claude_subscriptions.active_profile = "second"
    pool = _pool(monkeypatch, config, tmp_path)
    body = {"client_metadata": {"thread_id": "thread-1"}}
    assert pool.select(body, {}).profile_name == "second"
    pool.mark_started(body, {}, pool.select(body, {}))

    config.claude_subscriptions.active_profile = "default"
    restarted = _pool(monkeypatch, config, tmp_path)
    assert restarted.select(body, {}).profile_name == "second"


def test_pool_commits_new_identity_only_after_acceptance(tmp_path, monkeypatch):
    config = default_config()
    directory = tmp_path / "second"
    directory.mkdir()
    metadata = directory / ".claude.json"

    def change_account(account):
        metadata.write_text(json.dumps({
            "oauthAccount": {"accountUuid": account, "organizationUuid": "org"}
        }))

    change_account("old")
    config.claude_subscriptions.active_profile = "second"
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir=str(directory), auth_generation="login-1", priority=1
    )
    monkeypatch.setattr("agentroute.claude_profile_pool.load_config", lambda: config)
    path = tmp_path / "affinity.json"
    pool = ClaudeProfilePool(affinity_path=path)
    body = {"client_metadata": {"thread_id": "thread-1"}}
    old = pool.select(body, {})
    pool.mark_started(body, {}, old)

    change_account("new")
    new = pool.select(body, {})
    assert new.profile_name == "second"
    assert new.account_identity != old.account_identity
    assert ClaudeProfilePool(affinity_path=path)._threads == pool._threads
    assert next(iter(pool._threads.values())) == ("second", old.account_identity, True)

    pool.mark_started(body, {}, new)
    pool.mark_started(body, {}, old)  # a late response from the superseded login
    assert next(iter(ClaudeProfilePool(affinity_path=path)._threads.values())) == (
        "second", new.account_identity, True
    )


def test_pool_follows_account_bound_reasoning_after_restart(monkeypatch, tmp_path):
    config = default_config()
    second = ClaudeSubscriptionProfile(
        config_dir="/tmp/second-claude", auth_generation="login-1", priority=1
    )
    config.claude_subscriptions.profiles["second"] = second
    pool = _pool(monkeypatch, config, tmp_path)
    scope = hashlib.sha256(profile_scope("second", second).encode()).hexdigest()[:16]
    encrypted = (
        REASONING_ITEM_PREFIX
        + base64.urlsafe_b64encode(
            json.dumps(
                {"profile": scope, "profile_name": "second", "prefix": "ignored", "block": {}}
            ).encode()
        ).decode()
    )

    selected = pool.select({"input": [{"type": "reasoning", "encrypted_content": encrypted}]}, {})

    assert selected.profile_name == "second"


@pytest.mark.parametrize(
    ("profile_name", "legacy_scope"),
    [("default", "claude-code"), ("second", "second")],
)
def test_legacy_name_only_reasoning_is_omitted(profile_name, legacy_scope):
    body = {
        "model": "claude-haiku-5-5",
        "instructions": "Be concise.",
        "tools": [],
        "input": [
            {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "Continue."}],
            },
        ],
    }
    envelope = {
        "profile": hashlib.sha256(legacy_scope.encode()).hexdigest()[:16],
        "prefix": hashlib.sha256(
            json.dumps(
                {key: body[key] for key in ("input", "instructions", "tools")},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest(),
        "block": {"type": "thinking", "thinking": "legacy context", "signature": "old"},
    }
    body["input"].append(
        {
            "type": "reasoning",
            "encrypted_content": REASONING_ITEM_PREFIX
            + base64.urlsafe_b64encode(json.dumps(envelope).encode()).decode(),
        }
    )

    payload, _, _ = translate_request(
        body,
        mode="claude-code",
        profile_scope=f"{profile_name}:current-generation:directory:account",
    )
    replayed = [
        block
        for message in payload["messages"]
        for block in message["content"]
        if block.get("type") == "thinking"
    ]

    assert replayed == []
    assert payload["messages"][0]["content"] == [{"type": "text", "text": "Continue."}]


def test_pool_marks_thread_affinity_only_after_upstream_starts(monkeypatch, tmp_path):
    config = default_config()
    pool = _pool(monkeypatch, config, tmp_path)
    body = {"client_metadata": {"thread_id": "thread-pending"}}
    selected = pool.select(body, {})
    thread_key = hashlib.sha256(b"thread-pending").hexdigest()

    assert thread_key not in pool._threads

    pool.mark_started(body, {}, selected)

    assert pool._threads[thread_key] == ("default", "account-default", True)


def test_pool_discards_unstarted_affinity_records_from_earlier_versions(tmp_path):
    path = tmp_path / "affinity.json"
    path.write_text(
        json.dumps({"version": 2, "threads": [["thread-hash", "default", "account", False]]})
    )

    pool = ClaudeProfilePool(affinity_path=path)

    assert not pool._threads


def test_pool_never_evicts_existing_thread_affinity(monkeypatch, tmp_path):
    monkeypatch.setattr("agentroute.claude_profile_pool.MAX_THREAD_AFFINITY", 1)
    config = default_config()
    pool = _pool(monkeypatch, config, tmp_path)
    first = {"client_metadata": {"thread_id": "old-thread"}}
    pool.select(first, {})
    pool.mark_started(first, {}, pool.select(first, {}))

    with pytest.raises(CredentialError, match="unrecorded thread cannot be assigned safely"):
        pool.select({"client_metadata": {"thread_id": "new-thread"}}, {})

    config.claude_subscriptions.active_profile = "missing"
    restarted = _pool(monkeypatch, config, tmp_path)
    assert restarted.select(first, {}).profile_name == "default"


@pytest.mark.parametrize("profile_state", ["removed", "disabled"])
def test_pool_ignores_history_from_unavailable_profile(monkeypatch, tmp_path, profile_state):
    config = default_config()
    second = ClaudeSubscriptionProfile(
        config_dir="/tmp/second-claude", auth_generation="login-1", priority=1
    )
    if profile_state == "disabled":
        second.enabled = False
        config.claude_subscriptions.profiles["second"] = second
    pool = _pool(monkeypatch, config, tmp_path)
    scope = hashlib.sha256(profile_scope("second", second).encode()).hexdigest()[:16]
    item = {
        "type": "reasoning",
        "encrypted_content": REASONING_ITEM_PREFIX
        + base64.urlsafe_b64encode(
            json.dumps({"profile": scope, "profile_name": "second"}).encode()
        ).decode(),
    }

    assert pool.select({"input": [item]}, {}).profile_name == "default"
    expected = "unavailable" if profile_state == "removed" else "disabled"
    with pytest.raises(ProfileIdentityChangedError, match=expected):
        pool.select({"model": model_for_profile("claude-haiku-5-5", "second"), "input": [item]}, {})


def test_pool_ignores_oversized_reasoning_item(monkeypatch, tmp_path):
    config = default_config()
    pool = _pool(monkeypatch, config, tmp_path)
    item = {
        "type": "reasoning",
        "encrypted_content": REASONING_ITEM_PREFIX + "x" * MAX_REASONING_ITEM_CHARS,
    }

    assert pool.select({"input": [item]}, {}).profile_name == "default"


def test_multiple_thinking_blocks_replay_with_each_prior_response_item():
    request = {
        "model": "claude-haiku-5-5",
        "instructions": "Be concise.",
        "tools": [],
        "input": [{"type": "message", "role": "user", "content": "Think."}],
    }
    stream = ResponsesStream(
        "resp_multi_thought",
        request["model"],
        request_body=request,
        profile_scope="second",
        profile_name="second",
    )
    emitted = []
    for index, signature in enumerate(("sig-one", "sig-two")):
        stream.feed(
            "content_block_start",
            {
                "index": index,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            },
        )
        stream.feed(
            "content_block_delta",
            {"index": index, "delta": {"type": "signature_delta", "signature": signature}},
        )
        events = stream.feed("content_block_stop", {"index": index})
        emitted.append(json.loads(events[-1].split(b"data: ", 1)[1])["item"])

    continuation = {**request, "input": [*request["input"], *emitted]}
    payload, _, _ = translate_request(continuation, mode="claude-code", profile_scope="second")
    replayed = [
        block
        for message in payload["messages"]
        for block in message["content"]
        if block.get("type") == "thinking"
    ]

    assert [block["signature"] for block in replayed] == ["sig-one", "sig-two"]


def test_profile_reasoning_item_stays_below_context_item_limit():
    stream = ResponsesStream(
        "resp_bounded_thought",
        "claude-haiku-5-5",
        profile_scope="second:login-1:directory:account",
        profile_name="second",
    )
    stream.feed(
        "content_block_start",
        {"index": 0, "content_block": {"type": "thinking", "thinking": "x" * 5_000}},
    )

    events = stream.feed("content_block_stop", {"index": 0})
    item = json.loads(events[-1].split(b"data: ", 1)[1])["item"]

    assert len(item["encrypted_content"]) < 10_000
    assert len(json.dumps(item)) < 10_000


def test_pool_routes_new_threads_away_from_exhausted_profile(monkeypatch, tmp_path):
    config = default_config()
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir="/tmp/second-claude", auth_generation="login-1", priority=1
    )
    config.claude_subscriptions.profiles["third"] = ClaudeSubscriptionProfile(
        config_dir="/tmp/third-claude", auth_generation="login-2", priority=2
    )
    snapshots = {"default": _snapshot(100), "second": _snapshot(40), "third": _snapshot(20)}
    pool = _pool(monkeypatch, config, tmp_path, snapshots)

    selected = pool.select({"client_metadata": {"thread_id": "thread-rotation"}}, {})

    assert selected.profile_name == "second"
    pool.mark_started({"client_metadata": {"thread_id": "thread-rotation"}}, {}, selected)
    snapshots["second"] = _snapshot(100)
    assert (
        pool.select({"client_metadata": {"thread_id": "thread-rotation"}}, {}).profile_name
        == "third"
    )


def test_pool_honors_manual_profile_without_failover_and_keeps_it_thread_sticky(
    monkeypatch, tmp_path
):
    config = default_config()
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir="/tmp/second-claude", auth_generation="login-1", priority=1
    )
    snapshots = {"default": _snapshot(10), "second": _snapshot(100)}
    pool = _pool(monkeypatch, config, tmp_path, snapshots)
    body = {
        "model": model_for_profile("claude-haiku-5-5", "second"),
        "client_metadata": {"thread_id": "thread-manual-profile"},
    }

    selected = pool.select(body, {})

    assert selected.profile_name == "second"
    pool.mark_started(body, {}, selected)
    assert pool.select(body, {}).profile_name == "second"

    other_profile = {
        **body,
        "model": model_for_profile("claude-haiku-5-5", "default"),
    }
    switched = pool.select(other_profile, {})
    assert switched.profile_name == "default"
    # An unsuccessful attempt must not change the saved account.
    assert pool.select(body, {}).profile_name == "second"
    pool.mark_started(other_profile, {}, switched)
    resumed = _pool(monkeypatch, config, tmp_path, snapshots)
    assert resumed.select(
        {"client_metadata": body["client_metadata"]}, {}
    ).profile_name == "default"


def test_late_accepted_request_cannot_undo_a_newer_profile_switch(monkeypatch, tmp_path):
    config = default_config()
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir="/tmp/second-claude", auth_generation="login-1", priority=1
    )
    pool = _pool(monkeypatch, config, tmp_path)
    body = {"client_metadata": {"thread_id": "out-of-order"}}
    original = pool.select(body, {})
    switched = {**body, "model": model_for_profile("claude-haiku-5-5", "second")}
    latest = pool.select(switched, {})

    pool.mark_started(switched, {}, latest, order=2)
    pool.mark_started(body, {}, original, order=1)

    assert pool.select(body, {}).profile_name == "second"


def test_pool_can_rotate_a_pending_thread_after_first_request_is_rate_limited(
    monkeypatch, tmp_path
):
    config = default_config()
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir="/tmp/second-claude", auth_generation="login-1", priority=1
    )
    snapshots = {"default": _snapshot(40), "second": _snapshot(20)}
    pool = _pool(monkeypatch, config, tmp_path, snapshots)
    body = {"client_metadata": {"thread_id": "thread-first-429"}}

    assert pool.select(body, {}).profile_name == "default"
    snapshots["default"] = _snapshot(100)

    assert pool.select(body, {}).profile_name == "second"


def test_pool_skips_unsigned_profiles_during_exhaustion_fallback(monkeypatch, tmp_path):
    config = default_config()
    config.claude_subscriptions.profiles["unlogged"] = ClaudeSubscriptionProfile(
        config_dir="/tmp/unlogged-claude", auth_generation="login-1", priority=1
    )
    config.claude_subscriptions.profiles["signed-in"] = ClaudeSubscriptionProfile(
        config_dir="/tmp/signed-in-claude", auth_generation="login-2", priority=2
    )
    pool = _pool(monkeypatch, config, tmp_path, {"default": _snapshot(100)})
    monkeypatch.setattr(pool, "_signed_in", lambda name, _profile: name != "unlogged")

    selected = pool.select({"client_metadata": {"thread_id": "thread-signed-in"}}, {})

    assert selected.profile_name == "signed-in"


def test_pool_ignores_quota_saved_for_another_account(monkeypatch, tmp_path):
    config = default_config()
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir="/tmp/second-claude", auth_generation="login-1", priority=1
    )
    pool = _pool(monkeypatch, config, tmp_path, {"default:account-old": _snapshot(100)})

    selected = pool.select({"client_metadata": {"thread_id": "thread-new-account"}}, {})

    assert selected.profile_name == "default"


@pytest.mark.parametrize(
    ("auto_select", "sample_age", "reset_delta"),
    [(False, 0, 3600), (True, 3601, 3600), (True, -1, 3600), (True, 0, -1)],
)
def test_pool_keeps_profile_when_exhaustion_sample_is_not_actionable(
    monkeypatch, tmp_path, auto_select, sample_age, reset_delta
):
    config = default_config()
    config.claude_subscriptions.auto_select = auto_select
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir="/tmp/second-claude", auth_generation="login-1", priority=1
    )
    now = time.time()
    snapshots = {
        "default": _snapshot(100, captured_at=now - sample_age, resets_at=now + reset_delta),
        "second": _snapshot(40),
    }
    pool = _pool(monkeypatch, config, tmp_path, snapshots)

    selected = pool.select({"client_metadata": {"thread_id": "thread-guarded"}}, {})

    assert selected.profile_name == "default"


@pytest.mark.parametrize(
    ("oauth", "expected"),
    [
        ({"refreshToken": "expired", "refreshTokenExpiresAt": 1}, False),
        ({"accessToken": "expired", "expiresAt": 1}, False),
        ({"accessToken": "live", "expiresAt": 4_000_000_000_000}, True),
        ({"refreshToken": "live"}, True),
    ],
)
def test_pool_only_rotates_into_profiles_with_live_oauth(monkeypatch, tmp_path, oauth, expected):
    config = default_config()
    pool = _pool(monkeypatch, config, tmp_path)
    monkeypatch.setattr(
        pool,
        "_credential",
        lambda _name, _profile: SimpleNamespace(_read_keychain=lambda: {"claudeAiOauth": oauth}),
    )

    assert pool._signed_in("default", config.claude_subscriptions.profiles["default"]) is expected
