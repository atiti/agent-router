import io
import json
import uuid

import pytest
from test_hook import invoke

from agentroute.audit import AuditStore
from agentroute.capacity import CapacityState
from agentroute.config import ExecutionBackendConfig, ModelTarget, default_config
from agentroute.hook import codex_interrupt, codex_user_prompt_submit


@pytest.fixture
def routing(tmp_path, monkeypatch):
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.profiles = {}
    config.routing.classifier.enabled = False
    config.routing.mode = "heuristic"
    config.backends["gpt"].fallback_backend = "azure"
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.invalid/v1"
    monkeypatch.setattr("agentroute.router.backend_readiness", lambda *_: (True, []))
    monkeypatch.setattr("agentroute.hook.select_turn_profile", lambda *a, **kw: None)
    return config, AuditStore(tmp_path / "audit.db")


def recover(config, store, output, *, failed=None, **kwargs):
    route = output["hookSpecificOutput"]
    failed = failed or [{
        "model_provider": route["modelProvider"], "model": route["model"],
        "account_id": "account-a",
    }]
    if "quota_recovery_policy_id" not in kwargs:
        kwargs["quota_recovery_policy_id"] = latest_invocation(store)
    kwargs.setdefault("quota_recovery_active_reasoning_effort", route.get("reasoningEffort"))
    return invoke(
        config, store, "continue", model=route["model"],
        model_provider=route["modelProvider"], account_id="account-a",
        quota_recovery=failed, **kwargs,
    )


def latest_invocation(store):
    return json.loads(store.latest()["selection_receipt"])["routing_invocation_id"]


def test_quota_recovery_retains_tier_and_effort(routing):
    config, store = routing
    first = invoke(config, store, "@max @high implement the feature")
    second = recover(config, store, first)
    assert second["continue"]
    specific = second["hookSpecificOutput"]
    assert specific["modelProvider"] == config.backends["azure"].codex_provider
    assert specific["model"] == config.backends["azure"].tiers["max"].model
    assert specific["reasoningEffort"] == "high"
    assert specific["requireAppliedRoute"]
    receipt = json.loads(store.latest()["selection_receipt"])
    policy = receipt["quota_recovery_policy"]
    assert {key: policy[key] for key in ("tier", "backend", "model", "effort")} == {
        "tier": "max", "backend": None, "model": None, "effort": "high",
    }


@pytest.mark.parametrize("tags", ["@gpt @max", "@gpt @model:gpt-6.2-astra"])
def test_quota_recovery_preserves_explicit_provider_constraint(routing, tags):
    config, store = routing
    first = invoke(config, store, tags + " implement the feature")
    assert first["continue"]
    second = recover(config, store, first)
    assert not second["continue"]


def test_quota_recovery_rejects_stale_turn_and_missing_original_policy(routing):
    config, store = routing
    first = invoke(config, store, "@smart implement the feature")
    policy_id = latest_invocation(store)
    assert not recover(config, store, first, turn_id="different-turn")["continue"]
    with store.connection() as db:
        db.execute("UPDATE routing_decisions SET selection_receipt=?", (
            json.dumps({"routing_invocation_id": policy_id}),
        ))
    assert not recover(config, store, first, quota_recovery_policy_id=policy_id)["continue"]


def test_quota_recovery_rejects_unknown_destination_capacity(routing, monkeypatch):
    config, store = routing
    first = invoke(config, store, "@smart implement the feature")
    monkeypatch.setattr(
        "agentroute.quota_recovery.candidate_capacity",
        lambda *args: CapacityState("azure", "unknown", "no quota data"),
    )
    assert not recover(config, store, first)["continue"]


def test_quota_recovery_exhausted_destination_stops(routing):
    config, store = routing
    first = invoke(config, store, "@smart implement the feature")
    second = recover(config, store, first)
    assert second["continue"]
    failed = [{
        "model_provider": output["hookSpecificOutput"]["modelProvider"],
        "model": output["hookSpecificOutput"]["model"], "account_id": "account-a",
    } for output in (first, second)]
    assert not recover(config, store, second, failed=failed)["continue"]


def test_quota_recovery_ignores_same_model_rejected_steer(routing):
    config, store = routing
    first = invoke(config, store, "@max @high implement the feature")
    accepted_id = latest_invocation(store)
    rejected = invoke(config, store, "@gpt @max @high take over instead")
    assert rejected["hookSpecificOutput"]["model"] == first["hookSpecificOutput"]["model"]
    assert rejected["hookSpecificOutput"]["modelProvider"] == (
        first["hookSpecificOutput"]["modelProvider"]
    )
    assert store.latest()["sticky_backend"] == "gpt"
    assert latest_invocation(store) != accepted_id
    result = recover(config, store, first, quota_recovery_policy_id=accepted_id)
    assert result["continue"]
    assert result["hookSpecificOutput"]["modelProvider"] == "agentroute-azure"


def test_quota_recovery_checks_exact_accepted_invocation(routing):
    config, store = routing
    first = invoke(config, store, "@max @high implement the feature")
    accepted_id = latest_invocation(store)
    for kwargs in (
        {"routing_invocation_id": accepted_id},
        {"quota_recovery_policy_id": str(uuid.uuid4())},
        {"flat_agent_id": "not-the-root"},
        {"quota_recovery_active_reasoning_effort": "low"},
    ):
        assert not recover(config, store, first, **kwargs)["continue"]
    invoke(config, store, "@max @high same invocation", routing_invocation_id=accepted_id)
    assert not recover(config, store, first, quota_recovery_policy_id=accepted_id)["continue"]


@pytest.mark.parametrize("account_id", [None, "selected-chatgpt-account"])
def test_quota_recovery_binds_gpt_destination_and_uses_accepted_hops(
    routing, monkeypatch, tmp_path, account_id,
):
    from agentroute.config import SubscriptionProfileConfig
    from agentroute.profiles import ProfileStatus, TurnProfileSelection, account_hash

    config, store = routing
    config.routing.backend_by_tier["smart"] = "azure"
    config.backends["azure"].fallback_backend = "gpt"
    first = invoke(config, store, "@smart @high implement the feature")
    first_id = latest_invocation(store)
    first_route = first["hookSpecificOutput"]
    assert first_route["modelProvider"] == "agentroute-azure"
    home = str(tmp_path / "profile")
    config.capacity.profiles["selected"] = SubscriptionProfileConfig(credential_home=home)
    profile = ProfileStatus("selected", home, 0, True, True, account_hash(account_id),
                            CapacityState("gpt", "healthy", "available", account_id=account_id))
    monkeypatch.setattr(
        "agentroute.hook.select_turn_profile",
        lambda *a, **kw: TurnProfileSelection(
            None, None, profile, True, "probe", True,
        ) if account_id not in kw["excluded_account_ids"] else None,
    )
    failed_azure = {"model_provider": first_route["modelProvider"], "model": first_route["model"]}
    second = invoke(
        config, store, "continue", model=failed_azure["model"],
        model_provider=failed_azure["model_provider"], quota_recovery=[failed_azure],
        quota_recovery_policy_id=first_id,
        quota_recovery_active_reasoning_effort=first_route["reasoningEffort"],
    )
    if account_id is None:
        assert not second["continue"]
        assert "verified account identity" in second["systemMessage"]
        return

    assert second["continue"]
    second_route = second["hookSpecificOutput"]
    assert second_route["quotaRecoveryExpectedAccountId"] == account_id
    assert second_route["chatgptProfileHome"] == home
    assert account_id not in store.latest()["selection_receipt"]
    assert store.latest_route("same-thread")["backend"] == "azure"
    second_id = latest_invocation(store)
    assert second_id != first_id
    config.routing.backend_by_tier["smart"] = "gpt"

    def fail_selected(source_id, active_account):
        failed_gpt = {
            "model_provider": second_route["modelProvider"], "model": second_route["model"],
            "account_id": active_account,
        }
        return invoke(
            config, store, "continue", **failed_gpt, quota_recovery=[failed_azure, failed_gpt],
            quota_recovery_policy_id=source_id,
            quota_recovery_active_reasoning_effort=second_route["reasoningEffort"],
        )

    for source_id, active_account in ((first_id, account_id), (second_id, "changed-account")):
        assert not fail_selected(source_id, active_account)["continue"]
        assert store.latest()["route_application_state"] == "pending"
    assert not fail_selected(second_id, account_id)["continue"]
    assert store.latest_route("same-thread")["route_application_state"] == "applied"
    assert store.subscription_profile_affinity("same-thread") == "selected"
    rejected = invoke(config, store, "@azure @smart @high supersede the probe")
    assert rejected["continue"]
    assert rejected["hookSpecificOutput"]["modelProvider"] == "agentroute-azure"
    config.capacity.profiles["another"] = SubscriptionProfileConfig(
        credential_home=str(tmp_path / "another"),
    )
    next_profile = ProfileStatus(
        "another", str(tmp_path / "another"), 0, True, True, account_hash("another-account"),
        CapacityState("gpt", "healthy", "available", account_id="another-account"),
    )
    monkeypatch.setattr(
        "agentroute.hook.select_turn_profile",
        lambda *a, **kw: TurnProfileSelection(
            "selected", profile, next_profile, True, "probe", True,
        ),
    )
    # Select an admitted remaining backend on the next hop even after a rejected Azure steer.
    for source_id, accepted in ((first_id, False), (second_id, True)):
        third = fail_selected(source_id, account_id)
        assert third["continue"] is accepted
        if accepted:
            assert third["hookSpecificOutput"]["quotaRecoveryExpectedAccountId"] == (
                "another-account"
            )
            assert store.subscription_profile_affinity("same-thread") == "selected"


@pytest.mark.parametrize("status", ["pending", "rejected", "applied", "interrupted", "other_turn"])
def test_only_admitted_quota_routes_influence_normal_continuation(
    routing, monkeypatch, tmp_path, status,
):
    from agentroute.config import SubscriptionProfileConfig
    from agentroute.profiles import ProfileStatus, TurnProfileSelection, account_hash

    config, store = routing
    config.routing.backend_by_tier["smart"] = "azure"
    config.backends["azure"].fallback_backend = "gpt"
    first = invoke(
        config, store, "@smart continue the work",
        model_provider=config.backends["azure"].codex_provider,
        model=config.backends["azure"].tiers["smart"].model,
    )["hookSpecificOutput"]
    initial_id = latest_invocation(store)
    initial_row = store.latest_route("same-thread")
    active = {"model_provider": first["modelProvider"], "model": first["model"]}
    home = str(tmp_path / "profile")
    config.capacity.profiles["fallback"] = SubscriptionProfileConfig(credential_home=home)
    profile = ProfileStatus(
        "fallback", home, 0, True, True, account_hash("fixture-account"),
        CapacityState("gpt", "healthy", "available", account_id="fixture-account"),
    )
    monkeypatch.setattr(
        "agentroute.hook.select_turn_profile",
        lambda *a, **kw: TurnProfileSelection(None, None, profile, True, "probe", True),
    )
    monkeypatch.setattr("agentroute.hook.reviewer_fallback_profiles", lambda *a, **kw: [])
    proposed = invoke(
        config, store, "continue", **active, quota_recovery=[active],
        quota_recovery_policy_id=initial_id,
        quota_recovery_active_reasoning_effort=first["reasoningEffort"],
    )["hookSpecificOutput"]
    assert proposed["modelProvider"] == "openai"
    candidate_id = store.latest()["id"]
    applied = status == "applied"
    if status in {"interrupted", "other_turn"}:
        if status == "other_turn":
            with store.connection() as db:
                db.execute("UPDATE routing_decisions SET turn_id = 'other' WHERE id = ?",
                           (candidate_id,))
        interrupted_turn_id = "turn-1" if status == "interrupted" else "other"
        assert codex_interrupt(
            io.StringIO(json.dumps({"session_id": "same-thread", "turn_id": interrupted_turn_id})),
            io.StringIO(), store=store,
        ) == 0
        assert store.latest()["turn_outcome"] == "interrupted"
        previous = store.latest_route("same-thread")
        assert previous["id"] == initial_row["id"]
        assert previous["turn_outcome"] == "superseded"
        assert bool(previous["turn_interrupted"]) is (status == "interrupted")
    elif status != "pending":
        def endpoint(route):
            return {
                "model": route["model"], "provider": route["modelProvider"],
                "reasoning_effort": route["reasoningEffort"],
            }

        actual = endpoint(proposed if applied else first)
        assert store.record_completion(
            "same-thread", "turn-1", actual["model"], route_scope="root",
            application_receipt={
                "status": status, "requested": endpoint(proposed), "actual": actual,
            },
        )
    assert store.latest()["route_application_state"] == (
        "pending" if status in {"interrupted", "other_turn"} else status
    )
    assert (store.latest_route("same-thread")["id"] == candidate_id) is applied
    assert store.subscription_profile_affinity("same-thread") == ("fallback" if applied else None)
    assert store.provider_state_is_mixed("same-thread") is applied
    prompt = "continue the work" if status == "interrupted" else "@azure @smart continue the work"
    continuation = invoke(
        config, store, prompt, **active, turn_id="turn-2",
    )["hookSpecificOutput"]
    assert continuation["modelProvider"] == active["model_provider"]
    assert continuation.get("stripProviderState", False) is applied
    receipt = json.loads(store.latest()["selection_receipt"])
    assert ("interrupted_turn_affinity" in receipt) is (status == "interrupted")


def test_quota_recovery_refuses_opaque_checkpoint(routing, tmp_path):
    config, store = routing
    first = invoke(config, store, "@smart implement the feature")
    transcript = tmp_path / "checkpoint.jsonl"
    transcript.write_text(json.dumps({
        "type": "compacted", "payload": {"message": "", "replacement_history": [
            {"type": "compaction", "encrypted_content": "opaque"}
        ]}
    }) + "\n")
    assert not recover(config, store, first, transcript_path=transcript)["continue"]


def test_quota_recovery_excludes_failed_account_even_after_healthy_probe(tmp_path, monkeypatch):
    from agentroute.config import SubscriptionProfileConfig
    from agentroute.profiles import ProfileStatus, account_hash, select_turn_profile

    config = default_config()
    config.capacity.enabled = True
    config.capacity.auto_select_profile = True
    config.capacity.active_profile = "exhausted"
    config.capacity.profiles = {
        name: SubscriptionProfileConfig(credential_home=str(tmp_path / name), priority=priority)
        for name, priority in [("exhausted", 0), ("alias", 1), ("eligible", 2)]
    }
    identities = {"exhausted": "account-a", "alias": "account-a", "eligible": "account-b"}
    statuses = tuple(ProfileStatus(
        name, str(tmp_path / name), profile.priority, True, True, account_hash(identities[name]),
        CapacityState("gpt", "healthy", "stale healthy probe", used_percent=0),
    ) for name, profile in config.capacity.profiles.items())
    monkeypatch.setattr("agentroute.profiles.profile_name_for_home", lambda _: None)
    monkeypatch.setattr("agentroute.profiles.profile_name_for_account", lambda *_: "exhausted")
    monkeypatch.setattr(
        "agentroute.profiles.profile_account_hash", lambda name, _: account_hash(identities[name]),
    )
    monkeypatch.setattr("agentroute.profiles.profile_model_support", lambda *_: True)
    monkeypatch.setattr("agentroute.profiles.probe_profiles", lambda *a, **kw: statuses)
    monkeypatch.setattr(
        "agentroute.profiles.probe_profile",
        lambda name, *a, **kw: next(row for row in statuses if row.name == name),
    )
    result = select_turn_profile(
        config, CapacityState("gpt", "exhausted", "confirmed quota"),
        current_account_id="account-a", sticky_profile="exhausted",
        excluded_account_ids=frozenset({"account-a"}),
    )
    assert result.selected.name == "eligible"
    assert result.selected.account_hash == account_hash("account-b")


def test_failed_account_without_eligible_profile_still_uses_provider_fallback(
    routing, monkeypatch,
):
    from agentroute.profiles import ProfileStatus, TurnProfileSelection

    config, store = routing
    first = invoke(config, store, "@smart implement the feature")
    current = ProfileStatus(
        "failed", "/synthetic/account", 0, True, True, "hash",
        CapacityState("gpt", "exhausted", "confirmed quota"),
    )
    monkeypatch.setattr("agentroute.hook.select_turn_profile", lambda *a, **kw:
                        TurnProfileSelection("failed", current, None, False, "unavailable", False))
    assert recover(config, store, first)["hookSpecificOutput"]["modelProvider"] == (
        config.backends["azure"].codex_provider
    )


@pytest.mark.parametrize("supported,invocation", [
    (False, "new"), (True, None), (True, "invalid"), (True, "new"),
])
def test_recovery_capability_is_negotiated_for_older_native_schemas(routing, supported, invocation):
    config, store = routing
    result = invoke(config, store, "@smart implement", quota_recovery_supported=supported,
                    routing_invocation_id=invocation)
    assert ("recoverOnQuota" in result["hookSpecificOutput"]) is (supported and invocation == "new")


def test_explicit_child_model_keeps_its_resolved_provider_on_quota(routing, monkeypatch):
    from agentroute.config import ModelTarget

    config, store = routing
    config.backends["azure"].tiers["smart"] = ModelTarget(
        model="gpt-5.6-sol", reasoning_effort="high",
    )
    config.backends["azure"].fallback_backend = "deepseek"
    config.backends["deepseek"].enabled = True
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    first = invoke(
        config, store, "Review the implementation", model="gpt-5.6-sol",
        model_provider="agentroute-azure", spawn_model_explicit=True,
        flat_agent_id="child-azure",
    )
    assert first["continue"]
    assert not recover(config, store, first, flat_agent_id="child-azure")["continue"]


def test_automatic_task_retains_original_provider_risk_admission(routing, monkeypatch):
    config, store = routing
    config.routing.provider_selection.mode = "adaptive"
    config.routing.provider_selection.candidates = ["gpt", "deepseek"]
    config.backends["deepseek"].enabled = True
    config.policy.risk_floors["security"] = "smart"
    config.policy.backend_risk_floors["deepseek"] = {"security": "max"}
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr("agentroute.provider_selection.backend_readiness", lambda *_: (True, []))
    first = invoke(config, store, "Inspect a security bug", model="gpt-6.2-sol")
    assert first["continue"]
    assert store.latest()["selected_tier"] == "smart"
    second = recover(config, store, first)
    assert not second["continue"]
    receipt = json.loads(store.latest()["selection_receipt"])
    selection = receipt["provider_selection"]
    assert selection["task_type"] == "security"
    assert "backend_risk_floor:max" in next(
        row for row in selection["candidates"] if row["backend"] == "deepseek"
    )["exclusions"]


def test_non_gpt_failure_does_not_attribute_its_quota_to_gpt(routing, monkeypatch):
    config, store = routing
    config.routing.backend_by_tier["smart"] = "azure"
    config.backends["azure"].fallback_backend = "gpt"
    first = invoke(config, store, "@smart implement the feature")
    assert first["hookSpecificOutput"]["modelProvider"] == "agentroute-azure"
    observed = []

    def capture(_config, capacity, **kwargs):
        observed.append((capacity.status, kwargs["current_account_id"]))
        return None

    monkeypatch.setattr("agentroute.hook.select_turn_profile", capture)
    second = recover(config, store, first)
    assert not second["continue"]  # No independent GPT profile/capacity proof.
    assert all(status == "unknown" and account is None for status, account in observed)


def test_recovery_rejects_unknown_sticky_gpt_destination(routing, monkeypatch, tmp_path):
    from agentroute.config import SubscriptionProfileConfig
    from agentroute.profiles import ProfileStatus, TurnProfileSelection

    config, store = routing
    config.routing.backend_by_tier["smart"] = "azure"
    config.backends["azure"].fallback_backend = "gpt"
    first = invoke(config, store, "@smart implement the feature")
    config.capacity.profiles["p"] = SubscriptionProfileConfig(
        credential_home=str(tmp_path / "profile"),
    )
    profile = ProfileStatus("p", str(tmp_path / "profile"), 0, True, True, "account-b",
                            CapacityState("gpt", "unknown", "no telemetry"))
    monkeypatch.setattr(
        "agentroute.hook.select_turn_profile",
        lambda *a, **kw: TurnProfileSelection(
            "p", profile, profile, False, "session_affinity", True,
        ),
    )
    assert not recover(config, store, first)["continue"]


def test_previous_compactor_keeps_active_route_policy(routing):
    config, store = routing
    first = invoke(config, store, "@max @high implement the feature")
    active = first["hookSpecificOutput"]
    second = invoke(
        config, store, "continue", model="gpt-previous-compactor",
        model_provider=active["modelProvider"], account_id="account-a",
        quota_recovery_active_model=active["model"],
        quota_recovery_active_reasoning_effort=active.get("reasoningEffort"),
        quota_recovery_policy_id=latest_invocation(store),
        quota_recovery=[{"model_provider": active["modelProvider"],
                         "model": "gpt-previous-compactor", "account_id": "account-a"}],
    )
    assert second["continue"]
    assert second["hookSpecificOutput"]["modelProvider"] == config.backends["azure"].codex_provider
    assert second["hookSpecificOutput"]["reasoningEffort"] == "high"


def test_previous_compactor_cannot_spoof_active_route(routing):
    config, store = routing
    first = invoke(config, store, "@max implement the feature")
    active = first["hookSpecificOutput"]
    second = invoke(
        config, store, "continue", model="gpt-previous-compactor",
        model_provider=active["modelProvider"], account_id="account-a",
        quota_recovery_active_model="different-active-model",
        quota_recovery_active_reasoning_effort=active.get("reasoningEffort"),
        quota_recovery_policy_id=latest_invocation(store),
        quota_recovery=[{"model_provider": active["modelProvider"],
                         "model": "gpt-previous-compactor", "account_id": "account-a"}],
    )
    assert not second["continue"]


@pytest.mark.parametrize("pinned", [False, True])
def test_native_ownerless_compaction_preserves_claude_route_policy(routing, pinned):
    config, store = routing
    config.routing.backend_by_tier["max"] = "claude"
    config.backends["claude"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="agentroute-claude",
        display_name="Claude",
        fallback_backend="azure",
        tiers={"max": ModelTarget(model="claude-fable-5-2", reasoning_effort="high")},
    )
    prompt = "@claude @max @high continue the work" if pinned else "@max @high continue the work"
    original = invoke(config, store, prompt)
    assert original["continue"]
    route = original["hookSpecificOutput"]
    assert route["modelProvider"] == "agentroute-claude"
    assert route["recoverOnQuota"]

    # Codex omits unset account and routing fields in a recovery hook invocation.
    failed = {"model_provider": route["modelProvider"], "model": "claude-sonnet-5-5"}
    payload = {
        "session_id": "same-thread",
        "turn_id": "turn-1",
        "transcript_path": str(store.path.parent / "portable-hook-test-rollout.jsonl"),
        "cwd": str(store.path.parent),
        "hook_event_name": "UserPromptSubmit",
        **failed,
        "quota_recovery": [failed],
        "quota_recovery_active_model": route["model"],
        "quota_recovery_active_reasoning_effort": route["reasoningEffort"],
        "routing_invocation_id": str(uuid.uuid4()),
        "quota_recovery_policy_id": latest_invocation(store),
        "quota_recovery_supported": True,
        "permission_mode": "default",
        "prompt": "continue",
    }
    sink = io.StringIO()
    assert codex_user_prompt_submit(
        io.StringIO(json.dumps(payload)), sink, config=config, store=store
    ) == 0
    result = json.loads(sink.getvalue())

    assert result["continue"] is not pinned
    if not pinned:
        specific = result["hookSpecificOutput"]
        assert specific["modelProvider"] == config.backends["azure"].codex_provider
        assert specific["model"] == config.backends["azure"].tiers["max"].model
        assert specific["reasoningEffort"] == "high"
        assert specific["requireAppliedRoute"]
        assert specific["stripProviderState"]


def _throttled(route):
    return {
        "model_provider": route["modelProvider"], "model": route["model"],
        "account_id": "account-a", "cause": "rate_limit",
    }


@pytest.mark.parametrize("pin", ["@azure ", ""])
def test_deployment_throttle_uses_ordered_fallback_on_same_backend(routing, pin):
    from agentroute.config import ModelCapabilities

    config, store = routing
    config.routing.backend_by_tier["smart"] = "azure"
    azure = config.backends["azure"]
    current = "gpt-6.2-sol"
    previous = "gpt-6.1-sol"
    azure.tiers["smart"] = ModelTarget(
        model=current, reasoning_effort="max", context_window=100000,
    )
    azure.models = {
        model: ModelTarget(model=model, reasoning_effort="high", context_window=100000)
        for model in [previous, "alternative"]
    }
    for model in [current, *azure.models]:
        config.capabilities.models[model] = ModelCapabilities(
            tool_calling="full", reasoning=True, vision=True, context_window=100000,
        )
    azure.rate_limit_fallbacks = {current: ["missing", previous, "alternative"]}
    first = invoke(config, store, pin + "@smart implement a parser")
    assert first["continue"]
    failed = []
    for expected in [previous, "alternative"]:
        route = first["hookSpecificOutput"]
        failed.append(_throttled(route))
        first = recover(config, store, first, failed=failed)
        assert first["continue"], first
        assert first["hookSpecificOutput"]["stripProviderState"] is True
        assert first["hookSpecificOutput"]["model"] == expected
        assert first["hookSpecificOutput"]["reasoningEffort"] == "max"
        assert first["hookSpecificOutput"]["modelProvider"] == azure.codex_provider
    route = first["hookSpecificOutput"]
    failed.append(_throttled(route))
    assert not recover(config, store, first, failed=failed)["continue"]
    assert azure.tiers["smart"].model == current


@pytest.mark.parametrize(("tokens", "rejected", "expected"), [
    (90, [], "previous"), (100, [], "larger"),
    (80, ["previous"], "larger"), (120, [], None),
    (80, ["previous", "larger"], None),
])
def test_context_reproposal_preserves_azure_pin_and_order(routing, tokens, rejected, expected):
    from agentroute.config import ModelCapabilities

    config, store = routing
    azure = config.backends["azure"]
    azure.tiers["smart"] = ModelTarget(model="current", reasoning_effort="high", context_window=120)
    for name, window in [("previous", 100), ("larger", 120)]:
        azure.models[name] = ModelTarget(model=name, reasoning_effort="high", context_window=window)
    for name in ["current", "previous", "larger"]:
        config.capabilities.models[name] = ModelCapabilities(tool_calling="full", reasoning=True)
    azure.rate_limit_fallbacks = {"current": ["previous", "larger"]}
    first = invoke(config, store, "@azure @smart continue working")
    old_id = latest_invocation(store)
    # Old turn was larger. The native retry now knows the compacted size.
    row = store.latest()
    receipt = json.loads(row["selection_receipt"])
    receipt["quota_recovery_policy"]["previous_response_usage"] = {"input_tokens": 150}
    with store.connection() as db:
        db.execute("UPDATE routing_decisions SET selection_receipt=? WHERE id=?",
                   (json.dumps(receipt), row["id"]))
    next_route = recover(
        config, store, first, failed=[_throttled(first["hookSpecificOutput"])],
        quota_recovery_policy_id=old_id, quota_recovery_context_tokens=tokens,
        quota_recovery_context_rejections=[
            {"model_provider": azure.codex_provider, "model": name} for name in rejected
        ],
    )
    assert next_route["continue"] is (expected is not None)
    if expected:
        assert next_route["hookSpecificOutput"]["model"] == expected
        assert next_route["hookSpecificOutput"]["modelProvider"] == azure.codex_provider


@pytest.mark.parametrize("invalid", [
    {"quota_recovery_context_tokens": True}, {"quota_recovery_context_tokens": -1},
    {"quota_recovery_context_tokens": "10"}, {"quota_recovery_context_tokens": 2**64},
    {"quota_recovery_context_rejections": ["missing identity"]},
    {"quota_recovery_context_rejections": [{"model_provider": "openai"}]},
    {"quota_recovery_context_rejections": [{"model_provider": "openai", "model": "x"}] * 8},
])
def test_invalid_recovery_context_stops(routing, invalid):
    config, store = routing
    first = invoke(config, store, "@smart continue a task")
    assert not recover(config, store, first, **invalid)["continue"]


def test_throttling_preserves_an_exact_model_pin(routing):
    config, store = routing
    backend = config.backends["azure"]
    model = backend.tiers["smart"].model
    backend.rate_limit_fallbacks = {model: [backend.tiers["max"].model]}
    first = invoke(config, store, f"@azure @model:{model} implement a parser")
    assert first["continue"]
    failed = [_throttled(first["hookSpecificOutput"])]
    assert not recover(config, store, first, failed=failed)["continue"]


def test_quota_recovery_keeps_exact_model_when_family_mapping_changes(routing):
    config, store = routing
    azure = config.backends["azure"]
    original = ModelTarget(model="gpt-6.2-sol", reasoning_effort="max", context_window=100000)
    azure.tiers["smart"] = original
    first = invoke(config, store, "@azure @sol @smart continue the work")
    assert first["continue"]
    initial = json.loads(store.latest()["selection_receipt"])
    assert initial["explicit_model"]["requested"] == "sol"
    assert initial["quota_recovery_policy"]["model"] == "gpt-6.2-sol"
    azure.models[original.model] = original
    azure.tiers["smart"] = ModelTarget(
        model="gpt-6.1-sol", reasoning_effort="high", context_window=100000,
    )
    active = first["hookSpecificOutput"]
    failed = {"model_provider": active["modelProvider"], "model": "gpt-5.5",
              "cause": "rate_limit"}
    retry = invoke(
        config, store, "continue", model=failed["model"], model_provider=failed["model_provider"],
        quota_recovery=[failed], quota_recovery_active_model=active["model"],
        quota_recovery_policy_id=latest_invocation(store),
        quota_recovery_active_reasoning_effort=active["reasoningEffort"],
    )
    assert retry["continue"]
    assert retry["hookSpecificOutput"]["model"] == original.model
    assert retry["hookSpecificOutput"]["reasoningEffort"] == "max"
    assert not recover(config, store, retry, failed=[_throttled(active)])["continue"]


@pytest.mark.parametrize(("secondary_available", "live_tokens", "rejected", "expected"), [
    (True, None, [], "secondary"),
    (False, None, [], "primary"),
    (True, 95_000, [], "primary"),
    (True, 80_000, ["gpt-6.2-sol"], "primary"),
    (True, 80_000, ["gpt-6.2-sol", "gpt-6.1-sol"], "azure"),
])
def test_throttle_prefers_exact_model_across_eligible_gpt_profiles(
    routing, monkeypatch, tmp_path, secondary_available, live_tokens, rejected, expected,
):
    from agentroute.config import SubscriptionProfileConfig
    from agentroute.profiles import ProfileStatus, account_hash, select_turn_profile

    config, store = routing
    config.routing.backend_by_tier["smart"] = "azure"
    azure = config.backends["azure"]
    azure.fallback_backend = "gpt"
    active = ModelTarget(model="gpt-6.2-sol", reasoning_effort="high", context_window=100000)
    older = ModelTarget(model="gpt-6.1-sol", reasoning_effort="high", context_window=100000)
    azure.tiers["smart"] = active
    azure.models = {older.model: older}
    azure.rate_limit_fallbacks = {active.model: [older.model]}
    first = invoke(config, store, "@smart continue the work")
    assert first["continue"]
    config.routing.provider_selection.mode = "adaptive"
    config.routing.provider_selection.candidates = ["gpt", "azure"]
    config.capacity.active_profile = "primary"
    config.capacity.profiles = {
        name: SubscriptionProfileConfig(
            credential_home=str(tmp_path / name), priority=priority, tiers={"smart": target},
        )
        for name, target, priority in [
            ("primary", older, 0),
            ("secondary", active.model_copy(update={"context_window": 90_000}), 1),
        ]
    }
    statuses = tuple(
        ProfileStatus(name, profile.credential_home, profile.priority, True, True,
                      account_hash(f"test-account-{name}"), CapacityState(
                          "gpt", "healthy", "test capacity", account_id=f"test-account-{name}",
                      ))
        for name, profile in config.capacity.profiles.items()
    )
    monkeypatch.setattr("agentroute.hook.select_turn_profile", select_turn_profile)
    monkeypatch.setattr("agentroute.hook.reviewer_fallback_profiles", lambda *a, **kw: [])
    monkeypatch.setattr("agentroute.hook.profile_model_support", lambda *a, **kw: True)
    monkeypatch.setattr(
        "agentroute.profiles.probe_profiles",
        lambda cfg, **kw: tuple(item for item in statuses if item.name in cfg.capacity.profiles),
    )
    monkeypatch.setattr("agentroute.profiles.profile_name_for_home", lambda *a: None)
    monkeypatch.setattr(
        "agentroute.profiles.profile_model_support",
        lambda _config, name, *_: name == "primary" or secondary_available,
    )
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    failed = [_throttled(first["hookSpecificOutput"])]
    second = recover(
        config, store, first, failed=failed, quota_recovery_context_tokens=live_tokens,
        quota_recovery_context_rejections=[
            {"model_provider": "openai", "model": model} for model in rejected
        ],
    )
    assert second["continue"], second
    specific = second["hookSpecificOutput"]
    assert specific["model"] == (active.model if expected == "secondary" else older.model)
    if expected == "azure":
        assert specific["modelProvider"] == azure.codex_provider
        assert "quotaRecoveryExpectedAccountId" not in specific
    else:
        assert specific["modelProvider"] == "openai"
        assert specific["quotaRecoveryExpectedAccountId"] == f"test-account-{expected}"


@pytest.mark.parametrize("pin", ["", "@azure @model:gpt-6.2-sol "])
def test_previous_compactor_throttle_prefers_active_policy_model(routing, pin):
    config, store = routing
    config.routing.backend_by_tier["smart"] = "azure"
    config.backends["azure"].tiers["smart"] = ModelTarget(
        model="gpt-6.2-sol", reasoning_effort="max", context_window=100000,
    )
    first = invoke(config, store, f"{pin}@smart continue the work")
    assert first["continue"]
    active = first["hookSpecificOutput"]
    failed = {"model_provider": active["modelProvider"], "model": "gpt-6.1-sol",
              "cause": "rate_limit"}
    retried = invoke(
        config, store, "continue", model=failed["model"], model_provider=failed["model_provider"],
        quota_recovery=[failed], quota_recovery_active_model=active["model"],
        quota_recovery_policy_id=latest_invocation(store),
        quota_recovery_active_reasoning_effort=active["reasoningEffort"],
    )
    assert retried["continue"]
    assert retried["hookSpecificOutput"]["model"] == "gpt-6.2-sol"
    assert retried["hookSpecificOutput"]["stripProviderState"] is True
    receipt = json.loads(store.latest()["selection_receipt"])
    assert receipt["quota_recovery_policy"]["preferred_throttle_model"] == "gpt-6.2-sol"
