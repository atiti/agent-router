from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentroute.capacity import CapacityState
from agentroute.config import SubscriptionProfileConfig, default_config
from agentroute.profiles import ProfileStatus, account_hash, profile_account_hash
from agentroute.quota_recovery import QuotaFailure, latest_quota_failure, select_recovery_profile

THREAD = "01a228f8-c3d0-7d91-9029-048e142f92de"
TURN = "01a228f8-c3dc-73e1-ba79-fe2d5787c832"
OTHER = "01a228f8-c3dc-73e1-ba79-fe2d5787c833"
MODEL = "gpt-6.2-sol"


def event(kind, **payload):
    return {"type": "event_msg", "payload": {"type": kind, **payload}}


def write_auth(home, account, user):
    claims = {"https://api.openai.com/auth": {"chatgpt_user_id": user}}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    (home / "auth.json").write_text(
        json.dumps({"tokens": {"account_id": account, "id_token": f"header.{payload}.sig"}})
    )


@pytest.fixture
def rollout(tmp_path):
    records = [
        {"type": "session_meta", "payload": {"id": THREAD, "session_id": THREAD, "source": "exec"}},
        event(
            "task_started",
            turn_id=TURN,
            turn_attribution={
                "turn_id": TURN,
                "root_turn_id": TURN,
                "turn_trigger": "exec",
            },
        ),
        {"type": "response_item", "payload": {"type": "message", "role": "user"}},
        event("item_completed", item={"type": "UserMessage"}),
        {"type": "turn_context", "payload": {"turn_id": TURN, "model": MODEL, "effort": "high"}},
        event(
            "task_complete",
            turn_id=TURN,
            completed_at=1000,
            error={"codex_error_info": "usage_limit_exceeded"},
        ),
    ]
    path = tmp_path / "rollout.jsonl"

    def write():
        path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
        return path

    return records, write


def test_latest_exact_exhaustion_receipt_preserves_earlier_tool_results(rollout):
    records, write = rollout
    records.insert(1, {"type": "response_item", "payload": {"type": "function_call_output"}})
    records.insert(-1, {"type": "response_item", "payload": {"type": "configuration_update"}})
    assert latest_quota_failure(write(), session_id=THREAD, turn_id=TURN) == (
        QuotaFailure(THREAD, TURN, 1000, MODEL, "high"),
        "verified",
    )


@pytest.mark.parametrize("code", ["rate_limit_exceeded", "session_budget_exceeded", None])
def test_other_failures_do_not_qualify(rollout, code):
    records, write = rollout
    records[-1]["payload"]["error"]["codex_error_info"] = code
    assert latest_quota_failure(write(), session_id=THREAD)[0] is None


@pytest.mark.parametrize(
    "event_record",
    [
        event("exec_approval_request"),
        event("item_started", item={"type": "CommandExecution"}),
        {"type": "response_item", "payload": {"type": "function_call"}},
        {"type": "compacted", "payload": {}},
    ],
)
def test_hold_or_side_effect_in_failed_turn_disqualifies(rollout, event_record):
    records, write = rollout
    records.insert(-1, event_record)
    result, reason = latest_quota_failure(write(), session_id=THREAD)
    assert result is None
    assert "hold" in reason


def test_newer_start_and_recovery_ancestry_are_excluded(rollout):
    records, write = rollout
    records.append(event("task_started", turn_id=OTHER))
    assert latest_quota_failure(write(), session_id=THREAD, turn_id=TURN)[0] is None
    records.pop()
    records[1]["payload"]["turn_attribution"]["turn_trigger"] = f"agentroute_quota_continue:{OTHER}"
    assert latest_quota_failure(write(), session_id=THREAD, turn_id=TURN)[0] is None


def test_manual_goal_change_during_admission_gap_disqualifies(rollout):
    records, write = rollout
    records.append(event("thread_goal_updated", goal={"status": "paused"}))
    assert latest_quota_failure(write(), session_id=THREAD)[0] is None


def test_bad_or_unowned_rollout_is_held(rollout):
    _, write = rollout
    path = write()
    assert latest_quota_failure(path, session_id=OTHER)[0] is None
    with path.open("a") as out:
        out.write('{"type":')
    assert latest_quota_failure(path, session_id=THREAD)[0] is None


@pytest.fixture
def routing(tmp_path):
    config = default_config()
    config.enabled = config.capacity.enabled = True
    failed = account_hash("failed-account")
    config.capacity.profiles = {}
    for priority, (name, account, model) in enumerate(
        [
            ("source", "failed-account", MODEL),
            ("same_identity", "failed-account", MODEL),
            ("wrong_model", "different-account", "gpt-6.2-astra"),
            ("unknown_capacity", "unknown-account", MODEL),
            ("healthy", "healthy-account", MODEL),
        ]
    ):
        home = tmp_path / name
        home.mkdir()
        write_auth(home, account, "verified-user")
        (home / "models_cache.json").write_text(
            json.dumps(
                {
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "models": [{"slug": model}],
                }
            )
        )
        config.capacity.profiles[name] = SubscriptionProfileConfig(
            credential_home=str(home),
            priority=priority,
        )
    route = {
        "session_id": THREAD,
        "turn_id": TURN,
        "route_scope": "root",
        "provider": "codex",
        "backend": "gpt",
        "model_provider": "openai",
        "sticky_backend": "gpt",
        "model": MODEL,
        "selected_tier": "smart",
        "reasoning_effort": "high",
        "capacity_account_id": failed,
        "route_application_state": "pending",
        "selection_receipt": json.dumps(
            {
                "version": "selection-v1",
                "selected": {
                    "tier": "smart",
                    "model": MODEL,
                    "backend": "gpt",
                    "model_provider": "openai",
                    "reasoning_effort": "high",
                },
                "chatgpt_account": {"name": "source", "account_hash": failed},
            }
        ),
    }
    return config, route, failed


def test_account_selection_preserves_model_and_effort_and_skips_unverified_profiles(routing):
    config, route, failed = routing
    consulted = []

    def probe(name, profile, _config, *, timeout):
        consulted.append(name)
        identity = profile_account_hash(name, profile)
        capacity = "unknown" if name == "unknown_capacity" else "healthy"
        return ProfileStatus(
            name,
            profile.credential_home,
            profile.priority,
            True,
            True,
            identity,
            CapacityState("gpt", capacity, capacity),
        )

    result, reason = select_recovery_profile(
        config,
        route,
        QuotaFailure(THREAD, TURN, 1000),
        failed_account_hash=failed,
        probe=probe,
    )
    assert reason == "verified"
    assert result is not None
    assert (result.name, result.model, result.reasoning_effort) == ("healthy", MODEL, "high")
    assert consulted == ["unknown_capacity", "healthy"]


@pytest.mark.parametrize(
    "change",
    [
        {"capacity_account_id": "0011223344556677"},
        {"actual_model_provider": "agentroute-claude"},
        {"turn_id": OTHER},
        {"selected_tier": "yolo"},
        {"route_application_state": "mismatch"},
    ],
)
def test_unproven_route_never_probes_destination(routing, change):
    config, route, failed = routing

    def uncalled(*_args, **_kwargs):
        pytest.fail("ineligible route must never probe a replacement account")

    assert (
        select_recovery_profile(
            config,
            {**route, **change},
            QuotaFailure(THREAD, TURN, 1000),
            failed_account_hash=failed,
            probe=uncalled,
        )[0]
        is None
    )


def test_quota_probe_identity_must_match_current_destination_credentials(routing):
    config, route, failed = routing

    def wrong_identity(name, profile, _config, *, timeout):
        return ProfileStatus(
            name,
            profile.credential_home,
            profile.priority,
            True,
            True,
            failed,
            CapacityState("gpt", "healthy", "fresh"),
        )

    assert (
        select_recovery_profile(
            config,
            route,
            QuotaFailure(THREAD, TURN, 1000),
            failed_account_hash=failed,
            probe=wrong_identity,
        )[0]
        is None
    )


def test_quota_probe_rejects_a_login_change_within_the_same_workspace(routing):
    config, route, failed = routing

    def switched_login(name, profile, _config, *, timeout):
        workspace = profile_account_hash(name, profile)
        home = Path(profile.credential_home)
        account = json.loads((home / "auth.json").read_text())["tokens"]["account_id"]
        write_auth(home, account, "different-user")
        return ProfileStatus(
            name,
            profile.credential_home,
            profile.priority,
            True,
            True,
            workspace,
            CapacityState("gpt", "healthy", "fresh"),
        )

    replacement, _ = select_recovery_profile(
        config,
        route,
        QuotaFailure(THREAD, TURN, 1000),
        failed_account_hash=failed,
        probe=switched_login,
    )
    assert replacement is None


def test_mismatching_persisted_model_settings_hold_without_probing(routing):
    config, route, failed = routing

    def uncalled(*_args, **_kwargs):
        pytest.fail("receipt mismatch must not probe a replacement")

    target, reason = select_recovery_profile(
        config,
        route,
        QuotaFailure(THREAD, TURN, 1000, MODEL, "low"),
        failed_account_hash=failed,
        probe=uncalled,
    )
    assert target is None
    assert reason == "failed route cannot be preserved"


def test_applied_account_proof_is_private_and_bound_to_exact_turn(tmp_path, monkeypatch):
    from agentroute.quota_recovery import failed_account_fingerprint

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    failure = QuotaFailure(THREAD, TURN, 1000)
    path = tmp_path / "agentroute-quota-failures" / THREAD / f"{TURN}.json"
    path.parent.mkdir(parents=True)
    receipt = {
        "version": 1,
        "thread_id": THREAD,
        "turn_id": TURN,
        "account_fingerprint": "0123456789abcdef",
    }
    assert failed_account_fingerprint(failure) is None
    path.write_text(json.dumps(receipt))
    path.chmod(0o644)
    assert failed_account_fingerprint(failure) is None
    path.chmod(0o600)
    assert failed_account_fingerprint(failure) == receipt["account_fingerprint"]
    path.write_text(json.dumps(dict(receipt, turn_id=OTHER)))
    assert failed_account_fingerprint(failure) is None
