import hashlib
import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agentroute import __version__
from agentroute.audit import AuditStore
from agentroute.capacity import CapacityState, local_time_description
from agentroute.config import (
    ClaudeSubscriptionProfile,
    ExecutionBackendConfig,
    ModelTarget,
    SubscriptionProfileConfig,
    default_config,
)
from agentroute.hook import codex_interrupt, codex_stop, codex_user_prompt_submit
from agentroute.models import Tier
from agentroute.profiles import (
    ProfileStatus,
    TurnProfileSelection,
    account_hash,
    profile_has_daybreak_blue,
    reviewer_fallback_profiles,
    select_turn_profile,
)


class FakeClassifierResponse:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self):
        content = json.dumps(
            {
                "tier": "SMART",
                "reasoning_effort": "HIGH",
                "confidence": 0.87,
                "task_type": "implementation",
                "reason": "The task requires substantial implementation judgment.",
            }
        )
        return json.dumps(
            {
                "model": "classifier-fast",
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "total_tokens": 120,
                },
                "choices": [{"message": {"content": content}}],
            }
        ).encode()


def invoke(
    config,
    store,
    prompt,
    model="gpt-5.6-terra",
    transcript_path=None,
    subagent=None,
    model_provider="openai",
    flat_agent_id=None,
    flat_agent_type=None,
    account_id=None,
    rate_limits=None,
    ordinary_usage_allowed=None,
    inherited_model_provider=None,
    requested_backend=None,
    spawn_model_explicit=False,
    turn_id="turn-1",
    goal_id=None,
):
    if transcript_path is None:
        transcript_path = store.path.parent / "portable-hook-test-rollout.jsonl"
        transcript_path.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "same-thread"}}) + "\n"
        )
    source = io.StringIO(
        json.dumps(
            {
                "session_id": "same-thread",
                "goal_id": goal_id,
                "turn_id": turn_id,
                "model": model,
                "model_provider": model_provider,
                "inherited_model_provider": inherited_model_provider,
                "requested_backend": requested_backend,
                "spawn_model_explicit": spawn_model_explicit,
                "prompt": prompt,
                "subagent": subagent,
                "agent_id": flat_agent_id,
                "agent_type": flat_agent_type,
                "account_id": account_id,
                "rate_limits": rate_limits,
                "ordinary_usage_allowed": ordinary_usage_allowed,
                "transcript_path": str(transcript_path) if transcript_path else None,
            }
        )
    )
    sink = io.StringIO()
    assert codex_user_prompt_submit(source, sink, config=config, store=store) == 0
    return json.loads(sink.getvalue())


def test_direct_selection_keeps_requested_model_when_retried_after_audit_lock(tmp_path):
    config = default_config()
    config.enabled = True
    config.policy.max_tier = "yolo"
    store = AuditStore(tmp_path / "audit.db", timeout=0.02)
    with store.connection() as writer:
        writer.execute("BEGIN IMMEDIATE")
        blocked = invoke(config, store, "@yolo check status")
        assert blocked["continue"] is False
        assert "Retry the same selection" in blocked["stopReason"], blocked
        assert "reserving the audit writer" in blocked["systemMessage"]
        assert "hookSpecificOutput" not in blocked

    assert store.history("same-thread") == []
    resumed = invoke(config, store, "@yolo check status")
    assert resumed["continue"] is True, resumed
    row, = store.history("same-thread")
    assert row["selected_tier"] == "yolo"
    assert resumed["hookSpecificOutput"]["model"] == row["model"]


@pytest.mark.parametrize("prompt,expected_continue", [("@auto respond briefly", True),
                                                    ("@gpt respond briefly", False)])
@pytest.mark.parametrize("classifier_enabled", [False, True])
def test_probed_gpt_exhaustion_uses_only_allowed_backend_fallback(
    tmp_path, prompt, expected_continue, classifier_enabled
):
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.active_profile = "personal"
    config.routing.classifier.enabled = classifier_enabled
    config.routing.mode = "llm" if classifier_enabled else "heuristic"
    config.routing.classifier.endpoint = "http://127.0.0.1:11434/v1/chat/completions"
    home = tmp_path / "personal"
    home.mkdir()
    config.capacity.profiles = {"personal": SubscriptionProfileConfig(credential_home=str(home))}
    (home / "auth.json").write_text(json.dumps({"tokens": {"account_id": "personal-account"}}))
    (home / "models_cache.json").write_text(json.dumps({
        "fetched_at": "2999-01-01T00:00:00+00:00",
        "models": [{"slug": target.model} for target in config.backends["gpt"].tiers.values()],
    }))
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.com/v1"
    exhausted = ProfileStatus(
        "personal", str(home), 0, True, True, account_hash("personal-account"),
        CapacityState("gpt", "exhausted", "subscription exhausted", "subscription", 100),
    )
    store = AuditStore(tmp_path / "test.db")
    with (
        patch("agentroute.profiles.probe_profile", return_value=exhausted),
        patch("agentroute.router.backend_readiness", return_value=(True, [])),
        patch("agentroute.classifier.urllib.request.urlopen", return_value=FakeClassifierResponse())
        as classify,
    ):
        result = invoke(config, store, prompt, account_id="personal-account", rate_limits=None)
    assert result["continue"] is expected_continue
    assert classify.call_count == int(classifier_enabled)
    if expected_continue:
        assert result["hookSpecificOutput"]["modelProvider"] == "agentroute-azure"
        if classifier_enabled:
            usage = json.loads(store.latest("same-thread")["classifier_usage"])
            assert usage["total_tokens"] == 120

def test_explicit_gpt_model_reuses_one_account_selection(tmp_path):
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.active_profile = "personal"
    config.routing.classifier.enabled = False
    home = tmp_path / "personal"
    home.mkdir()
    config.capacity.profiles = {"personal": SubscriptionProfileConfig(credential_home=str(home))}
    current = ProfileStatus(
        "personal", str(home), 0, True, True, account_hash("personal-account"),
        CapacityState("gpt", "healthy", "available", "subscription", 10),
    )
    selection = TurnProfileSelection("personal", current, current, False, "session_affinity", False)
    with (
        patch("agentroute.hook.select_turn_profile", return_value=selection) as select,
        patch("agentroute.router.backend_readiness", return_value=(True, [])),
    ):
        result = invoke(config, AuditStore(tmp_path / "direct.db"),
                        "@gpt @model:gpt-6.2-sol hello", account_id="personal-account")
    assert result["continue"]
    assert result["hookSpecificOutput"]["model"] == "gpt-6.2-sol"
    assert select.call_count == 1

def test_daybreak_security_model_follows_selected_chatgpt_profile(tmp_path):
    default_home = tmp_path / "default"
    markster_home = tmp_path / "markster"
    default_home.mkdir()
    markster_home.mkdir()
    from datetime import datetime, timezone

    catalog = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "models": [{
            "slug": "gpt-daybreak-blue-latest",
            "visibility": "list",
            "available_access_programs": {"cyber": ["daybreak_blue"]},
        }],
    }
    (default_home / "models_cache.json").write_text(json.dumps(catalog), encoding="utf-8")
    (markster_home / "models_cache.json").write_text(
        json.dumps({"fetched_at": catalog["fetched_at"], "models": []}),
        encoding="utf-8",
    )
    config = default_config()
    config.enabled = True
    config.routing.security_daybreak_enabled = True
    config.capacity.profiles = {
        "default": SubscriptionProfileConfig(credential_home=str(default_home)),
        "markster": SubscriptionProfileConfig(credential_home=str(markster_home)),
    }

    def selected(name):
        status = ProfileStatus(
            name, str(default_home if name == "default" else markster_home),
            0, True, True, "account-hash",
            CapacityState("gpt", "healthy", "healthy"),
        )
        return TurnProfileSelection(name, status, status, False, "account_match", False)

    with patch("agentroute.hook.select_turn_profile", return_value=selected("default")):
        blue = invoke(
            config, AuditStore(tmp_path / "blue.db"), "Review this security vulnerability",
            model="gpt-6-sol", account_id="default-account",
        )
    with patch("agentroute.hook.select_turn_profile", return_value=selected("markster")):
        fallback = invoke(
            config, AuditStore(tmp_path / "markster.db"), "Review this security vulnerability",
            model="gpt-6-sol", account_id="markster-account",
        )
    with patch("agentroute.hook.select_turn_profile", return_value=selected("default")):
        explicit = invoke(
            config, AuditStore(tmp_path / "manual.db"),
            "@normal Review this security vulnerability",
            model="gpt-6-sol", account_id="default-account",
        )

    assert blue["hookSpecificOutput"]["model"] == "gpt-daybreak-blue-latest"
    assert "DAYBREAK BLUE MODEL" in blue["hookSpecificOutput"]["routeMessage"]
    assert fallback["hookSpecificOutput"]["model"] == "gpt-6.2-sol"
    assert "DAYBREAK UNAVAILABLE" in fallback["hookSpecificOutput"]["routeMessage"]
    assert explicit["hookSpecificOutput"]["model"] == "gpt-6-luna"
    assert profile_has_daybreak_blue("default", config.capacity.profiles["default"])
    assert not profile_has_daybreak_blue("markster", config.capacity.profiles["markster"])


def test_prompt_reasoning_effort_override_works_with_backend_and_tier(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    store = AuditStore(tmp_path / "audit.db")

    output = invoke(config, store, "@azure @ultra @smart review the policy boundary")

    specific = output["hookSpecificOutput"]
    assert specific["modelProvider"] == "agentroute-azure"
    assert specific["reasoningEffort"] == "ultra"
    assert specific["stripPromptPrefixBytes"] == len(b"@azure @ultra @smart ")
    assert "REASONING_EFFORT_OVERRIDE" in store.latest("same-thread")["reason_codes"]
    receipt = json.loads(store.latest("same-thread")["selection_receipt"])
    assert receipt["selected"]["reasoning_effort"] == "ultra"
    assert receipt["policy"]["reasoning_effort_override"] == "ultra"


def test_interrupted_turn_correction_keeps_effective_model_backend_and_effort(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["azure"].tiers["smart"] = ModelTarget(
        model="azure-special-smart", reasoning_effort="high"
    )
    config.routing.backend_by_tier["smart"] = "azure"
    store = AuditStore(tmp_path / "audit.db")

    first = invoke(config, store, "@smart @ultra implement the routing change")
    first_route = store.latest_route("same-thread")
    assert first_route is not None
    assert first_route["backend"] == "azure"
    assert first_route["model"] == "azure-special-smart"
    assert first["hookSpecificOutput"]["reasoningEffort"] == "ultra"
    request = {
        "model": first_route["model"],
        "provider": first_route["model_provider"],
        "reasoning_effort": first_route["reasoning_effort"],
    }
    interrupt_output = io.StringIO()
    assert codex_interrupt(
        io.StringIO(
            json.dumps(
                {
                    "session_id": "same-thread",
                    "turn_id": "turn-1",
                    "hook_event_name": "Interrupt",
                    "model": first_route["model"],
                }
            )
        ),
        interrupt_output,
        store=store,
    ) == 0
    assert interrupt_output.getvalue() == ""
    assert store.latest_route("same-thread")["turn_outcome"] == "interrupted"
    stop_output = io.StringIO()
    assert codex_stop(
        io.StringIO(
            json.dumps(
                {
                    "session_id": "same-thread",
                    "turn_id": "turn-1",
                    "hook_event_name": "Stop",
                    "model": first_route["model"],
                    "agentroute_application": {
                        "status": "applied",
                        "requested": request,
                        "actual": request,
                    },
                }
            )
        ),
        stop_output,
        store=store,
    ) == 0
    assert store.latest_route("same-thread")["turn_outcome"] == "interrupted"
    assert store.latest_route("same-thread")["actual_model"] == first_route["model"]
    store.record_completion(
        "same-thread", "turn-1", first_route["model"], outcome="completed"
    )
    completed_route = store.latest_route("same-thread")
    assert completed_route["turn_outcome"] == "interrupted"
    assert completed_route["completion_source"] == "interrupt_hook"
    assert completed_route["actual_model"] == first_route["model"]

    corrected = invoke(
        config,
        store,
        "rename the local variable and retry the focused test",
        model="gpt-6-luna",
        model_provider="agentroute-azure",
        turn_id="turn-2",
    )
    specific = corrected["hookSpecificOutput"]

    assert specific["model"] == "azure-special-smart"
    assert specific["modelProvider"] == "agentroute-azure"
    assert specific["reasoningEffort"] == "ultra"
    assert "INTERRUPTED TURN AFFINITY" in specific["routeMessage"]
    route = store.latest_route("same-thread")
    receipt = json.loads(route["selection_receipt"])
    assert route["classification_source"] == "interrupted_turn_affinity"
    assert receipt["interrupted_turn_affinity"]["model_preserved"] is True


def test_interrupted_turn_explicit_tags_override_only_their_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["azure"].tiers["smart"] = ModelTarget(
        model="azure-special-smart", reasoning_effort="high"
    )
    config.routing.backend_by_tier["smart"] = "azure"
    store = AuditStore(tmp_path / "audit.db")
    invoke(config, store, "@smart @ultra implement the routing change")
    first_route = store.latest_route("same-thread")
    request = {
        "model": first_route["model"],
        "provider": first_route["model_provider"],
        "reasoning_effort": first_route["reasoning_effort"],
    }
    store.record_completion(
        "same-thread",
        "turn-1",
        first_route["model"],
        outcome="interrupted",
        actual_backend="azure",
        application_receipt={
            "status": "applied",
            "requested": request,
            "actual": request,
        },
    )

    corrected = invoke(
        config,
        store,
        "@normal @low correct the route name",
        model="gpt-6-luna",
        model_provider="agentroute-azure",
        turn_id="turn-2",
    )
    specific = corrected["hookSpecificOutput"]

    assert specific["model"] == config.backends["azure"].tiers["normal"].model
    assert specific["modelProvider"] == "agentroute-azure"
    assert specific["reasoningEffort"] == "low"
    assert "INTERRUPTED TURN AFFINITY" in specific["routeMessage"]


def test_manual_tier_override_offers_nonjudgmental_route_feedback(tmp_path):
    config = default_config()
    config.enabled = True
    store = AuditStore(tmp_path / "audit.db")

    invoke(config, store, "routine work")
    previous = store.latest("same-thread")
    output = invoke(config, store, "@normal continue")

    assert previous is not None
    message = output["hookSpecificOutput"]["routeMessage"]
    assert f"previous #{previous['id']}" in message
    assert "too-low|too-high|changed-task|correct" in message


def write_profile_auth(home, account_id):
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text(
        json.dumps({"tokens": {"account_id": account_id}}), encoding="utf-8"
    )


def test_healthy_gpt_turn_uses_account_matched_profile_model(tmp_path, monkeypatch):
    personal_home = tmp_path / "personal"
    work_home = tmp_path / "work"
    write_profile_auth(personal_home, "personal-account")
    write_profile_auth(work_home, "work-account")
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.profiles = {
        "personal": SubscriptionProfileConfig(
            codex_home=str(personal_home),
            priority=10,
            tiers={"max": {"model": "gpt-6-astra", "reasoning_effort": "high"}},
        ),
        "work": SubscriptionProfileConfig(
            codex_home=str(work_home),
            priority=20,
            tiers={"max": {"model": "gpt-5.6-sol", "reasoning_effort": "high"}},
        ),
    }

    monkeypatch.setenv("CODEX_HOME", str(personal_home))
    personal = invoke(
        config,
        AuditStore(tmp_path / "personal.db"),
        "@gpt @max hi",
        account_id="personal-account",
    )
    monkeypatch.setenv("CODEX_HOME", str(work_home))
    work_store = AuditStore(tmp_path / "work.db")
    work = invoke(
        config,
        work_store,
        "@gpt @max hi",
        account_id="work-account",
    )

    assert personal["hookSpecificOutput"]["model"] == "gpt-6-astra"
    assert work["hookSpecificOutput"]["model"] == "gpt-5.6-sol"
    assert "chatgptProfileHome" not in personal["hookSpecificOutput"]
    assert "chatgptProfileHome" not in work["hookSpecificOutput"]
    assert "stripProviderState" not in personal["hookSpecificOutput"]
    receipt = json.loads(work_store.latest("same-thread")["selection_receipt"])
    assert receipt["selected"]["model"] == "gpt-5.6-sol"
    assert receipt["chatgpt_account"]["source"] == "account_match"
    assert "work-account" not in json.dumps(receipt)


def test_codex_home_disambiguates_two_profiles_with_same_account(tmp_path, monkeypatch):
    personal_home = tmp_path / "personal"
    work_home = tmp_path / "work"
    write_profile_auth(personal_home, "same-account")
    write_profile_auth(work_home, "same-account")
    monkeypatch.setenv("CODEX_HOME", str(work_home))
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.profiles = {
        "personal": SubscriptionProfileConfig(
            codex_home=str(personal_home),
            priority=10,
            tiers={"max": {"model": "gpt-6-astra", "reasoning_effort": "high"}},
        ),
        "work": SubscriptionProfileConfig(
            codex_home=str(work_home),
            priority=20,
            tiers={"max": {"model": "gpt-5.6-sol", "reasoning_effort": "high"}},
        ),
    }

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "@gpt @max hi",
        account_id="same-account",
    )

    assert output["hookSpecificOutput"]["model"] == "gpt-5.6-sol"
    assert "ACCOUNT ROUTE · work · account match" in output["hookSpecificOutput"][
        "routeMessage"
    ]


def test_unmatched_gpt_account_keeps_global_model(tmp_path):
    personal_home = tmp_path / "personal"
    write_profile_auth(personal_home, "personal-account")
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.profiles["personal"] = SubscriptionProfileConfig(
        codex_home=str(personal_home),
        tiers={"max": {"model": "profile-only-max", "reasoning_effort": "high"}},
    )

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "@gpt @max hi",
        account_id="unknown-account",
    )

    assert output["hookSpecificOutput"]["model"] == "gpt-6.2-astra"
    assert "ACCOUNT ROUTE · default · account match" in output["hookSpecificOutput"][
        "routeMessage"
    ]


def test_profile_model_compatibility_does_not_require_capacity_failover(tmp_path, monkeypatch):
    work_home = tmp_path / "work"
    write_profile_auth(work_home, "work-account")
    monkeypatch.setenv("CODEX_HOME", str(work_home))
    config = default_config()
    config.enabled = True
    config.capacity.enabled = False
    config.capacity.profiles["work"] = SubscriptionProfileConfig(
        codex_home=str(work_home),
        tiers={"max": {"model": "gpt-5.6-sol", "reasoning_effort": "high"}},
    )

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "@gpt @max hi",
        account_id="work-account",
    )

    assert output["hookSpecificOutput"]["model"] == "gpt-5.6-sol"


def test_authoritative_subscription_lock_falls_back_with_visible_message(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.profiles = {}  # No alternate or refreshed account in this scenario.
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "check status",
        account_id="never-store-this-account-id",
        ordinary_usage_allowed=False,
    )

    specific = output["hookSpecificOutput"]
    assert output["continue"] is True
    assert specific["modelProvider"] == "agentroute-azure"
    assert specific["stripProviderState"] is True
    assert "CAPACITY FALLBACK" in specific["routeMessage"]
    assert "using azure" in specific["routeMessage"]


def test_explicit_subscription_lock_fails_closed_with_auto_guidance(tmp_path):
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.profiles = {}  # No alternate or refreshed account in this scenario.

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "@gpt check status",
        ordinary_usage_allowed=False,
    )

    assert output["continue"] is False
    assert "@auto" in output["systemMessage"]
    assert "Configure another signed-in ChatGPT profile" in output["systemMessage"]


def test_exhausted_subscription_fails_over_to_another_profile_in_place(tmp_path):
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.active_profile = "personal"
    config.capacity.profiles = {
        "personal": SubscriptionProfileConfig(codex_home=str(tmp_path / "personal"), priority=10),
        "work": SubscriptionProfileConfig(
            codex_home=str(tmp_path / "work"),
            priority=20,
            tiers={"normal": {"model": "work-compatible", "reasoning_effort": "medium"}},
        ),
    }
    statuses = (
        ProfileStatus(
            "personal",
            str(tmp_path / "personal"),
            10,
            True,
            True,
            "personal-hash",
            CapacityState("gpt", "exhausted", "subscription exhausted", "subscription"),
        ),
        ProfileStatus(
            "work",
            str(tmp_path / "work"),
            20,
            True,
            True,
            "work-hash",
            CapacityState(
                "gpt",
                "healthy",
                "subscription 20% used / 80% remaining",
                "subscription",
                20,
            ),
        ),
    )
    from datetime import datetime, timezone

    for profile in config.capacity.profiles.values():
        home = Path(profile.codex_home)
        home.mkdir(parents=True, exist_ok=True)
        slugs = {
            profile.target(Tier.parse(t), target).model
            for t, target in config.backends["gpt"].tiers.items()
        }
        (home / "models_cache.json").write_text(
            json.dumps(
                {
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "models": [{"slug": slug} for slug in slugs],
                }
            )
        )
    store = AuditStore(tmp_path / "audit.db")

    with patch("agentroute.profiles.probe_profiles", return_value=statuses):
        output = invoke(
            config,
            store,
            "continue",
            account_id="personal-account",
            ordinary_usage_allowed=False,
        )

    specific = output["hookSpecificOutput"]
    assert output["continue"] is True
    assert specific["modelProvider"] == "openai"
    assert specific["model"] == "work-compatible"
    assert specific["chatgptProfileHome"] == str(tmp_path / "work")
    assert specific["stripProviderState"] is True
    assert "◆ ACCOUNT FAILOVER · personal → work" in specific["routeMessage"]
    row = store.latest("same-thread")
    receipt = json.loads(row["selection_receipt"])
    assert receipt["chatgpt_account"] == {
        "account_hash": "work-hash",
        "name": "work",
        "source": "failover",
    }
    assert receipt["selected"]["model"] == "work-compatible"
    assert "personal-account" not in json.dumps(dict(row))


def test_selected_subscription_profile_stays_sticky_for_followup_turns(tmp_path):
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.active_profile = "personal"
    config.capacity.profiles = {
        "personal": SubscriptionProfileConfig(codex_home=str(tmp_path / "personal"), priority=10),
        "work": SubscriptionProfileConfig(codex_home=str(tmp_path / "work"), priority=20),
    }
    exhausted = ProfileStatus(
        "personal",
        str(tmp_path / "personal"),
        10,
        True,
        True,
        "personal-hash",
        CapacityState("gpt", "exhausted", "subscription exhausted", "subscription"),
    )
    work = ProfileStatus(
        "work",
        str(tmp_path / "work"),
        20,
        True,
        True,
        "work-hash",
        CapacityState(
            "gpt",
            "healthy",
            "subscription 20% used / 80% remaining",
            "subscription",
            20,
        ),
    )
    from datetime import datetime, timezone

    for profile in config.capacity.profiles.values():
        home = Path(profile.codex_home)
        home.mkdir(parents=True, exist_ok=True)
        slugs = {
            profile.target(Tier.parse(t), target).model
            for t, target in config.backends["gpt"].tiers.items()
        }
        (home / "models_cache.json").write_text(
            json.dumps(
                {
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "models": [{"slug": slug} for slug in slugs],
                }
            )
        )
    store = AuditStore(tmp_path / "audit.db")

    with patch("agentroute.profiles.probe_profiles", return_value=(exhausted, work)):
        invoke(
            config,
            store,
            "continue",
            account_id="personal-account",
            ordinary_usage_allowed=False,
        )
    with patch(
        "agentroute.profiles.probe_profile",
        side_effect=lambda name, *a, **kw: work if name == "work" else exhausted,
    ):
        followup = invoke(
            config,
            store,
            "status?",
            account_id="personal-account",
            ordinary_usage_allowed=False,
        )

    specific = followup["hookSpecificOutput"]
    assert followup["continue"] is True
    assert specific["chatgptProfileHome"] == str(tmp_path / "work")
    assert specific["stripProviderState"] is True
    assert "◆ ACCOUNT ROUTE · work · session affinity" in specific["routeMessage"]


def test_profile_failover_skips_another_home_for_the_same_account(tmp_path):
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.active_profile = "personal"
    config.capacity.profiles = {
        "personal": SubscriptionProfileConfig(codex_home=str(tmp_path / "personal"), priority=10),
        "duplicate": SubscriptionProfileConfig(codex_home=str(tmp_path / "duplicate"), priority=20),
        "work": SubscriptionProfileConfig(codex_home=str(tmp_path / "work"), priority=30),
    }
    statuses = (
        ProfileStatus(
            "personal",
            str(tmp_path / "personal"),
            10,
            True,
            True,
            "personal-hash",
            CapacityState("gpt", "exhausted", "subscription exhausted", "subscription"),
        ),
        ProfileStatus(
            "duplicate",
            str(tmp_path / "duplicate"),
            20,
            True,
            True,
            "personal-hash",
            CapacityState("gpt", "healthy", "subscription healthy", "subscription", 20),
        ),
        ProfileStatus(
            "work",
            str(tmp_path / "work"),
            30,
            True,
            True,
            "work-hash",
            CapacityState("gpt", "healthy", "subscription healthy", "subscription", 30),
        ),
    )

    from datetime import datetime, timezone

    for profile in config.capacity.profiles.values():
        home = Path(profile.codex_home)
        home.mkdir(parents=True, exist_ok=True)
        slugs = {
            profile.target(Tier.parse(t), target).model
            for t, target in config.backends["gpt"].tiers.items()
        }
        (home / "models_cache.json").write_text(
            json.dumps(
                {
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "models": [{"slug": slug} for slug in slugs],
                }
            )
        )
    with patch("agentroute.profiles.probe_profiles", return_value=statuses):
        output = invoke(
            config,
            AuditStore(tmp_path / "audit.db"),
            "continue",
            account_id="personal-account",
            ordinary_usage_allowed=False,
        )

    specific = output["hookSpecificOutput"]
    assert specific["chatgptProfileHome"] == str(tmp_path / "work")
    assert "◆ ACCOUNT FAILOVER · personal → work" in specific["routeMessage"]


def test_profile_failover_reports_unavailable_current_profile(tmp_path):
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.active_profile = "personal"
    config.capacity.profiles = {
        "personal": SubscriptionProfileConfig(codex_home=str(tmp_path / "personal"), priority=10),
        "work": SubscriptionProfileConfig(codex_home=str(tmp_path / "work"), priority=20),
    }
    statuses = (
        ProfileStatus(
            "personal",
            str(tmp_path / "personal"),
            10,
            True,
            False,
            "personal-hash",
            CapacityState("gpt", "unavailable", "profile is not signed in", "profile"),
        ),
        ProfileStatus(
            "work",
            str(tmp_path / "work"),
            20,
            True,
            True,
            "work-hash",
            CapacityState("gpt", "healthy", "subscription healthy", "subscription", 20),
        ),
    )

    from datetime import datetime, timezone

    for profile in config.capacity.profiles.values():
        home = Path(profile.codex_home)
        home.mkdir(parents=True, exist_ok=True)
        slugs = {
            profile.target(Tier.parse(t), target).model
            for t, target in config.backends["gpt"].tiers.items()
        }
        (home / "models_cache.json").write_text(
            json.dumps(
                {
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "models": [{"slug": slug} for slug in slugs],
                }
            )
        )
    with patch("agentroute.profiles.probe_profiles", return_value=statuses):
        output = invoke(
            config,
            AuditStore(tmp_path / "audit.db"),
            "continue",
            ordinary_usage_allowed=False,
        )

    assert "failover" in output["hookSpecificOutput"]["routeMessage"]


def test_unknown_subscription_telemetry_does_not_trigger_profile_switch(tmp_path):
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.active_profile = "personal"
    config.capacity.profiles = {
        "personal": SubscriptionProfileConfig(
            codex_home=str(tmp_path / "personal"), priority=10
        ),
        "work": SubscriptionProfileConfig(codex_home=str(tmp_path / "work"), priority=20),
    }

    with patch("agentroute.profiles.probe_profiles") as probe:
        output = invoke(config, AuditStore(tmp_path / "audit.db"), "continue")

    probe.assert_not_called()
    assert "chatgptProfileHome" not in output["hookSpecificOutput"]


def test_unknown_quota_new_thread_switches_only_after_confirmed_exhaustion(tmp_path):
    from datetime import datetime, timezone

    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.routing.classifier.enabled = False
    config.capacity.active_profile = "personal"
    config.capacity.profiles = {}
    for name in ("personal", "work"):
        home = tmp_path / name
        home.mkdir()
        config.capacity.profiles[name] = SubscriptionProfileConfig(credential_home=str(home))
        (home / "models_cache.json").write_text(json.dumps({
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "models": [{"slug": target.model} for target in config.backends["gpt"].tiers.values()],
        }))
    personal = ProfileStatus(
        "personal", str(tmp_path / "personal"), 0, True, True, account_hash("id-personal"),
        CapacityState("gpt", "exhausted", "rate limited", "subscription", 100),
    )
    work = ProfileStatus(
        "work", str(tmp_path / "work"), 1, True, True, account_hash("id-work"),
        CapacityState("gpt", "healthy", "available", "subscription", 20),
    )
    with (
        patch("agentroute.profiles.profile_name_for_home", return_value="personal"),
        patch("agentroute.profiles.profile_name_for_account", return_value="personal"),
        patch("agentroute.profiles.probe_profile",
              side_effect=lambda name, *a, **kw: personal if name == "personal" else work),
    ):
        output = invoke(
            config, AuditStore(tmp_path / "audit.db"), "@gpt @max Respond briefly",
            account_id="id-personal",
        )
    assert output["continue"]
    assert output["hookSpecificOutput"]["chatgptProfileHome"] == str(tmp_path / "work")
    assert "failover" in output["hookSpecificOutput"]["routeMessage"]


def test_reviewer_fallbacks_only_include_healthy_distinct_accounts(tmp_path):
    config = default_config()
    config.capacity.enabled = True
    config.capacity.profiles = {
        "current": SubscriptionProfileConfig(
            codex_home=str(tmp_path / "current"), priority=10
        ),
        "duplicate": SubscriptionProfileConfig(
            codex_home=str(tmp_path / "duplicate"), priority=20
        ),
        "healthy": SubscriptionProfileConfig(
            codex_home=str(tmp_path / "healthy"), priority=30
        ),
        "exhausted": SubscriptionProfileConfig(
            codex_home=str(tmp_path / "exhausted"), priority=40
        ),
    }
    current = ProfileStatus(
        "current",
        str(tmp_path / "current"),
        10,
        True,
        True,
        "current-account",
        CapacityState("gpt", "healthy", "healthy", "subscription", 10),
    )
    statuses = (
        current,
        ProfileStatus(
            "duplicate",
            str(tmp_path / "duplicate"),
            20,
            True,
            True,
            "current-account",
            CapacityState("gpt", "healthy", "healthy", "subscription", 10),
        ),
        ProfileStatus(
            "healthy",
            str(tmp_path / "healthy"),
            30,
            True,
            True,
            "other-account",
            CapacityState("gpt", "warning", "warning", "subscription", 90),
        ),
        ProfileStatus(
            "exhausted",
            str(tmp_path / "exhausted"),
            40,
            True,
            True,
            "third-account",
            CapacityState("gpt", "exhausted", "exhausted", "subscription", 100),
        ),
    )

    with patch("agentroute.profiles.probe_profiles", return_value=statuses):
        fallbacks = reviewer_fallback_profiles(config, current)

    assert [profile.name for profile in fallbacks] == ["healthy"]


def test_gpt_turn_emits_safe_reviewer_profile_fallback_metadata(tmp_path, monkeypatch):
    current_home = tmp_path / "current"
    fallback_home = tmp_path / "fallback"
    write_profile_auth(current_home, "current-account")
    write_profile_auth(fallback_home, "fallback-account")
    monkeypatch.setenv("CODEX_HOME", str(current_home))
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.capacity.profiles = {
        "current": SubscriptionProfileConfig(codex_home=str(current_home), priority=10),
        "fallback": SubscriptionProfileConfig(codex_home=str(fallback_home), priority=20),
    }
    statuses = (
        ProfileStatus(
            "current",
            str(current_home),
            10,
            True,
            True,
            "current-hash",
            CapacityState("gpt", "healthy", "healthy", "subscription", 10),
        ),
        ProfileStatus(
            "fallback",
            str(fallback_home),
            20,
            True,
            True,
            "fallback-hash",
            CapacityState("gpt", "healthy", "healthy", "subscription", 20),
        ),
    )

    with patch("agentroute.profiles.probe_profiles", return_value=statuses):
        output = invoke(
            config,
            AuditStore(tmp_path / "audit.db"),
            "check status",
            account_id="current-account",
            rate_limits={"primary": {"usedPercent": 10}},
        )

    specific = output["hookSpecificOutput"]
    assert specific["reviewerProfileName"] == "current"
    assert specific["reviewerFallbackProfiles"] == [
        {"name": "fallback", "codexHome": str(fallback_home)}
    ]
    assert "current-account" not in json.dumps(specific)
    assert "fallback-account" not in json.dumps(specific)


def test_non_gpt_turn_does_not_emit_reviewer_profile_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "@azure check status",
    )

    specific = output["hookSpecificOutput"]
    assert "reviewerProfileName" not in specific
    assert "reviewerFallbackProfiles" not in specific


def test_observe_mode_does_not_emit_override(tmp_path):
    config = default_config()
    output = invoke(config, AuditStore(tmp_path / "audit.db"), "@smart investigate")
    specific = output["hookSpecificOutput"]

    assert "Would select SMART" in specific["additionalContext"]
    assert "model" not in specific
    assert "reasoningEffort" not in specific


def test_enabled_mode_emits_native_override_and_keeps_session_history(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTROUTE_RUNTIME_BUILD_ID", raising=False)
    config = default_config()
    config.enabled = True
    store = AuditStore(tmp_path / "audit.db")

    first = invoke(config, store, "@smart investigate")
    second = invoke(config, store, "go ahead")

    assert first["hookSpecificOutput"]["model"] == "gpt-6.2-sol"
    assert first["hookSpecificOutput"]["reasoningEffort"] == "high"
    assert first["hookSpecificOutput"]["routeMessage"] == (
        "◆ ACCOUNT ROUTE · default · account match · model access unverified\n"
        "◆ MODEL ROUTE · SMART → gpt-6.2-sol · high reasoning "
        "· backend gpt/openai · scope root · source MANUAL "
        f"· rule confidence 100% · rule score -0.5 · AgentRoute v{__version__}"
    )
    assert second["hookSpecificOutput"]["model"] == "gpt-6.2-sol"
    assert len(store.history("same-thread")) == 2


@pytest.fixture
def tier_config(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.routing.mode = "heuristic"
    config.routing.classifier.enabled = False
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.invalid/v1"
    return config


@pytest.mark.parametrize("tier", ["smart", "max"])
def test_tier_retention_is_opt_in(tmp_path, tier_config, tier):
    store = AuditStore(tmp_path / "audit.db")
    invoke(tier_config, store, f"@azure @{tier} compare two palettes")
    invoke(tier_config, store, "blue")
    row = store.latest_route("same-thread")
    assert row["backend"] == "azure"
    assert row["selected_tier"] == "normal"


@pytest.mark.parametrize("tier", ["smart", "max"])
def test_retain_tier_during_steering_and_after_resume(tmp_path, tier_config, tier):
    tier_config.routing.keep_explicit_tier = True
    store = AuditStore(tmp_path / "audit.db")
    first = invoke(tier_config, store, f"@azure @{tier} compare two palettes")
    # A steer can arrive before the current turn has a completion receipt.
    steer = invoke(tier_config, store, "blue")
    assert steer["hookSpecificOutput"]["model"] == first["hookSpecificOutput"]["model"]
    assert "stripPromptPrefixBytes" not in steer["hookSpecificOutput"]
    row = store.latest_route("same-thread")
    assert row["selected_tier"] == tier
    assert row["inherited"] and not row["manual_override"]
    assert row["classifier_status"] == "skipped"
    assert "TIER_AFFINITY" in json.loads(row["reason_codes"])
    assert row["prompt_hash"] == hashlib.sha256(b"blue").hexdigest()
    with store.connection() as db:
        db.execute(
            "UPDATE routing_decisions SET route_application_state='applied', "
            "actual_backend='azure', turn_outcome='completed' WHERE id=?", (row["id"],)
        )
    store = AuditStore(store.path)
    invoke(tier_config, store, "Use the lighter shade.", turn_id="turn-2")
    resumed = store.latest_route("same-thread")
    assert resumed["selected_tier"] == tier
    assert resumed["backend"] == "azure"


def test_retain_tier_replacement_and_reset(tmp_path, tier_config):
    tier_config.routing.keep_explicit_tier = True
    store = AuditStore(tmp_path / "audit.db")
    invoke(tier_config, store, "@azure @smart @high compare two palettes")
    invoke(tier_config, store, "blue")
    row = store.latest_route("same-thread")
    assert row["reasoning_effort"] == "high"
    assert row["reasoning_effort_source"] == "tier_affinity"
    assert json.loads(row["selection_receipt"])["policy"]["reasoning_effort_source"] == (
        "tier_affinity"
    )
    invoke(tier_config, store, "@max compare contrast")
    invoke(tier_config, store, "blue")
    row = store.latest_route("same-thread")
    assert row["selected_tier"] == "max" and row["backend"] == "azure"
    invoke(tier_config, store, "@auto start over")
    assert store.route_preference("same-thread") is None
    invoke(tier_config, store, "blue")
    assert "TIER_AFFINITY" not in store.latest_route("same-thread")["reason_codes"]


@pytest.mark.parametrize("change", ["@gpt compare", "@azure @model:gpt-6.2-sol compare"])
def test_retain_tier_respects_new_provider_or_model(tmp_path, tier_config, change):
    tier_config.routing.keep_explicit_tier = True
    tier_config.backends["azure"].tiers["smart"].model = "gpt-6.2-sol"
    store = AuditStore(tmp_path / "audit.db")
    invoke(tier_config, store, "@azure @max compare two palettes")
    invoke(tier_config, store, change)
    row = store.latest_route("same-thread")
    assert "TIER_AFFINITY" not in row["reason_codes"]
    assert row["sticky_backend"] == change.split()[0][1:]
    if "@model:" in change:
        assert row["model"] == "gpt-6.2-sol"


@pytest.mark.parametrize(
    ("first", "turn", "state"),
    [
        ("@azure compare", "turn-1", "pending"),
        ("@azure @max compare", "different-turn", "pending"),
        ("@azure @max compare", "turn-1", "rejected"),
        ("@azure @max compare", "turn-1", "not_requested"),
    ],
)
def test_retain_tier_requires_eligible_choice(tmp_path, tier_config, first, turn, state):
    tier_config.routing.keep_explicit_tier = True
    store = AuditStore(tmp_path / "audit.db")
    invoke(tier_config, store, first)
    with store.connection() as db:
        db.execute("UPDATE routing_decisions SET route_application_state=?", (state,))
    invoke(tier_config, store, "blue", turn_id=turn)
    assert "TIER_AFFINITY" not in store.latest_route("same-thread")["reason_codes"]


def test_retain_tier_keeps_policy_cap(tmp_path, tier_config):
    tier_config.routing.keep_explicit_tier = True
    store = AuditStore(tmp_path / "audit.db")
    invoke(tier_config, store, "@azure @max compare two palettes")
    tier_config.policy.max_tier = "smart"
    invoke(tier_config, store, "blue")
    assert store.latest_route("same-thread")["selected_tier"] == "smart"


def test_retain_tier_keeps_budget_checks(tmp_path, tier_config):
    tier_config.routing.keep_explicit_tier = True
    store = AuditStore(tmp_path / "audit.db")
    invoke(tier_config, store, "@azure @smart compare two palettes")
    tier_config.capacity.enabled = True
    tier_config.backends["azure"].daily_budget_usd = 1
    with patch("agentroute.hook.backend_spend", return_value=({"azure": 1.5}, {})):
        output = invoke(tier_config, store, "blue")
    assert output["continue"] is False
    assert "daily budget" in output["stopReason"]


def test_subscription_classifier_respects_root_and_child_pins_until_reset(tmp_path, tier_config):
    tier_config.routing.keep_explicit_provider = True
    tier_config.routing.mode = "llm"
    classifier = tier_config.routing.classifier
    classifier.enabled = True
    classifier.transport = "codex_subscription"
    classifier.respect_provider_pin = True
    store = AuditStore(tmp_path / "audit.db")
    with patch(
        "agentroute.router.SubscriptionClassifier.classify", side_effect=TimeoutError
    ) as call:
        invoke(tier_config, store, "@azure @smart compare two palettes")
        invoke(tier_config, store, "Describe a new color scheme", turn_id="second")
        root = store.latest_route("same-thread")
        assert root["backend"] == "azure"
        assert "SUBSCRIPTION_CLASSIFIER_SKIPPED" in root["reason_codes"]
        _, child = spawn(tier_config, store, turn_id="child")
        assert child["backend"] == "azure"
        assert "SUBSCRIPTION_CLASSIFIER_SKIPPED" in child["reason_codes"]
        call.assert_not_called()
        invoke(tier_config, store, "@auto Describe a new color scheme", turn_id="reset")
        call.assert_called_once()
        assert store.route_preference("same-thread") is None


def test_explicit_backend_is_sticky_and_directive_is_hidden_from_model(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    store = AuditStore(tmp_path / "audit.db")

    first = invoke(config, store, "@azure check status and eta")
    second = invoke(config, store, "I wanted you to check the status of the CRM sync")

    assert first["hookSpecificOutput"]["modelProvider"] == "agentroute-azure"
    assert first["hookSpecificOutput"]["stripProviderState"] is True
    assert first["hookSpecificOutput"]["stripPromptPrefixBytes"] == len("@azure ")
    assert second["hookSpecificOutput"]["modelProvider"] == "agentroute-azure"
    assert second["hookSpecificOutput"]["model"] == first["hookSpecificOutput"]["model"]
    assert second["hookSpecificOutput"]["stripProviderState"] is True
    assert "stripPromptPrefixBytes" not in second["hookSpecificOutput"]
    assert "SESSION_AFFINITY" in store.latest("same-thread")["reason_codes"]


def test_custom_backend_prefix_is_sticky_and_hidden_from_model(tmp_path):
    config = default_config()
    config.enabled = True
    config.backends["ollama"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="agentroute-ollama",
        display_name="Local Ollama",
        base_url="http://127.0.0.1:11434/v1",
        tool_compatibility="functions_and_apply_patch",
        tiers={
            tier: ModelTarget(model="qwen3-coder")
            for tier in ("fast", "normal", "smart", "max")
        },
    )
    store = AuditStore(tmp_path / "audit.db")

    first = invoke(config, store, "@ollama check status and eta")
    second = invoke(config, store, "continue with the check")

    assert first["hookSpecificOutput"]["modelProvider"] == "agentroute-ollama"
    assert first["hookSpecificOutput"]["stripPromptPrefixBytes"] == len("@ollama ")
    assert second["hookSpecificOutput"]["modelProvider"] == "agentroute-ollama"


def test_auto_clears_explicit_backend_affinity(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    store = AuditStore(tmp_path / "audit.db")

    invoke(config, store, "@azure say hi")
    cleared = invoke(config, store, "@auto say hi")
    followup = invoke(config, store, "say hi again")

    assert cleared["hookSpecificOutput"]["modelProvider"] == "openai"
    assert followup["hookSpecificOutput"]["modelProvider"] == "openai"


def test_backend_affinity_is_scoped_away_from_subagents(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    store = AuditStore(tmp_path / "audit.db")

    invoke(config, store, "@azure say hi")
    child = invoke(
        config,
        store,
        "say hi",
        subagent={"agent_id": "/root/worker", "agent_type": "worker"},
    )

    assert child["hookSpecificOutput"]["modelProvider"] == "openai"


def test_route_message_identifies_managed_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "AGENTROUTE_RUNTIME_BUILD_ID",
        "upstream-commit-provider-routing-v8",
    )
    config = default_config()
    config.enabled = True

    output = invoke(config, AuditStore(tmp_path / "audit.db"), "@fast say hi")

    assert output["hookSpecificOutput"]["routeMessage"].endswith(
        f" · AgentRoute v{__version__} · runtime v8"
    )


@pytest.mark.parametrize("backend", ["claude", "fable"])
def test_claude_subscription_route_shows_recorded_limits(tmp_path, monkeypatch, backend):
    from agentroute.claude_profiles import profile_account_identity, profile_usage_path
    from agentroute.providers import ensure_claude_bridge_backend

    config = default_config()
    config.enabled = True
    ensure_claude_bridge_backend(config, 8090)
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    config.claude_subscriptions.profiles["default"].config_dir = str(
        tmp_path / "claude-accounts" / "default"
    )
    monkeypatch.setattr("agentroute.hook.service_credential", lambda: "claude-code")
    monkeypatch.setattr("agentroute.hook.load_config", lambda: config)
    profile = config.claude_subscriptions.profiles["default"]
    state = profile_usage_path(
        "default", profile_account_identity(profile), profile.auth_generation
    )
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({
        "updated_at": "2026-09-27T05:45:25Z",
        "snapshot": {"windows": {
            "five_hour": {"used_percent": 99, "resets_at": 1790501400},
            "seven_day": {"used_percent": 18, "resets_at": 1790942400},
        }},
    }))

    output = invoke(config, AuditStore(tmp_path / "audit.db"), f"@{backend} @max continue")
    route = output["hookSpecificOutput"]["routeMessage"]
    assert "Claude limits 5h 99% used" in route
    assert "weekly 18% used" in route
    assert f"recorded {local_time_description('2026-09-27T05:45:25Z')}" in route
    assert "capacity today $" not in route


def test_claude_api_key_route_keeps_budget_not_subscription_limits(tmp_path, monkeypatch):
    from agentroute.providers import ensure_claude_bridge_backend

    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    ensure_claude_bridge_backend(config, 8090)
    monkeypatch.setattr("agentroute.hook.service_credential", lambda: "api-key")
    output = invoke(config, AuditStore(tmp_path / "audit.db"), "@claude @max continue")
    route = output["hookSpecificOutput"]["routeMessage"]
    assert "Claude limits" not in route
    assert "capacity today $" in route


def test_claude_subscription_route_without_a_sample_names_the_usage_command(
    tmp_path, monkeypatch
):
    from agentroute.providers import ensure_claude_bridge_backend

    config = default_config()
    config.enabled = True
    ensure_claude_bridge_backend(config, 8090)
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    monkeypatch.setattr("agentroute.hook.service_credential", lambda: "claude-code")

    output = invoke(config, AuditStore(tmp_path / "audit.db"), "@claude continue")
    route = output["hookSpecificOutput"]["routeMessage"]
    assert "Claude limits unavailable; run agentroute claude usage" in route
    assert "capacity today $" not in route


@pytest.mark.parametrize("outcome", ["interrupted", "completed"])
@pytest.mark.parametrize("selector", ["@claude:second", "@claude:second @smart"])
def test_named_profile_overrides_prior_provider_after_interrupt_or_resume(
    tmp_path, monkeypatch, outcome, selector
):
    from agentroute.providers import ensure_claude_bridge_backend

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    monkeypatch.setattr("agentroute.hook.service_credential", lambda: "claude-code")
    config = default_config()
    config.enabled = True
    ensure_claude_bridge_backend(config, 8090)
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir=str(tmp_path / "second")
    )
    store = AuditStore(tmp_path / "audit.db")
    invoke(config, store, "@gpt @smart implement the routing change")
    first = store.latest_route("same-thread")
    request = {
        "model": first["model"],
        "provider": first["model_provider"],
        "reasoning_effort": first["reasoning_effort"],
    }
    store.record_completion(
        "same-thread",
        "turn-1",
        first["model"],
        outcome=outcome,
        actual_backend="gpt",
        application_receipt={"status": "applied", "requested": request, "actual": request},
    )

    monkeypatch.setattr("agentroute.hook.load_config", lambda: config)

    # Reopen persisted routing state, as a resumed session does.
    store = AuditStore(tmp_path / "audit.db")
    output = invoke(config, store, f"{selector} continue", turn_id="turn-2")
    specific = output.get("hookSpecificOutput")
    assert specific is not None, output
    assert specific["modelProvider"] == "agentroute-claude"
    assert specific["requireAppliedRoute"] is True
    # A resumed Claude turn keeps the tier it had reached.
    expected = (
        "claude-sonnet-5-6"
        if outcome == "completed" and "@smart" not in selector
        else "claude-opus-5-6"
    )
    assert specific["model"] == f"{expected}@agentroute-profile-second"
    assert specific["stripPromptPrefixBytes"] == len(f"{selector} ".encode())
    assert "BACKEND_OVERRIDE" in store.latest_route("same-thread")["reason_codes"]
    assert store.route_preference("same-thread") == "claude"

    store.record_completion(
        "same-thread",
        "turn-2",
        expected,
        outcome=outcome,
        actual_backend="claude",
        application_receipt={
            "status": "applied",
            "requested": {
                "model": f"{expected}@agentroute-profile-second",
                "provider": "agentroute-claude",
            },
            "actual": {
                "model": f"{expected}@agentroute-profile-second",
                "provider": "agentroute-claude",
            },
        },
    )
    store = AuditStore(tmp_path / "audit.db")
    continued = invoke(
        config,
        store,
        "continue",
        turn_id="turn-3",
        model=expected,
        model_provider="agentroute-claude",
    )
    assert continued["hookSpecificOutput"]["modelProvider"] == "agentroute-claude"
    assert "@agentroute-profile-" not in continued["hookSpecificOutput"]["model"]
    assert store.latest_route("same-thread")["backend"] == "claude"


@pytest.mark.parametrize("current_profile", [None, "default", "second"])
def test_claude_account_switch_marks_state_boundary_before_compaction(
    tmp_path, monkeypatch, current_profile
):
    from agentroute.claude_profiles import model_for_profile
    from agentroute.providers import ensure_claude_bridge_backend

    config = default_config()
    config.enabled = True
    ensure_claude_bridge_backend(config, 8090)
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir=str(tmp_path / "second")
    )
    monkeypatch.setattr("agentroute.hook.load_config", lambda: config)
    monkeypatch.setattr("agentroute.hook.service_credential", lambda: "claude-code")
    model = "claude-haiku-5-5"
    if current_profile is not None:
        model = model_for_profile(model, current_profile)
    output = invoke(
        config, AuditStore(tmp_path / "audit.db"), "@claude:second @fast continue",
        model=model, model_provider="agentroute-claude",
    )
    specific = output["hookSpecificOutput"]
    assert specific["model"] == "claude-haiku-5-5@agentroute-profile-second"
    assert bool(specific.get("stripProviderState")) == (current_profile != "second")


def test_manual_claude_profile_routes_and_strips_the_profile_handle(tmp_path, monkeypatch):
    from agentroute.claude_profiles import profile_account_identity, profile_usage_path
    from agentroute.providers import ensure_claude_bridge_backend

    config = default_config()
    config.enabled = True
    ensure_claude_bridge_backend(config, 8090)
    config.claude_subscriptions.profiles["default"].config_dir = str(
        tmp_path / "claude-accounts" / "default"
    )
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir=str(tmp_path / "claude-accounts" / "second"),
        auth_generation="login-1",
        priority=1,
    )
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    monkeypatch.setattr("agentroute.hook.load_config", lambda: config)
    monkeypatch.setattr("agentroute.hook.service_credential", lambda: "claude-code")
    for name, used_percent in (("default", 99), ("second", 18)):
        profile = config.claude_subscriptions.profiles[name]
        usage_path = profile_usage_path(
            name, profile_account_identity(profile), profile.auth_generation
        )
        usage_path.parent.mkdir(parents=True, exist_ok=True)
        usage_path.write_text(
            json.dumps(
                {
                    "updated_at": "2026-09-27T05:45:25Z",
                    "snapshot": {
                        "windows": {
                            "five_hour": {
                                "used_percent": used_percent,
                                "resets_at": 1790501400,
                            },
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
    store = AuditStore(tmp_path / "audit.db")

    output = invoke(
        config,
        store,
        "@claude:second @max review the database migration",
    )

    specific = output["hookSpecificOutput"]
    assert specific["model"] == "claude-fable-5-2@agentroute-profile-second"
    assert specific["stripProviderState"] is True
    assert specific["modelProvider"] == "agentroute-claude"
    assert specific["stripPromptPrefixBytes"] == len(b"@claude:second @max ")
    assert "claude-fable-5-2" in specific["routeMessage"]
    assert "Claude profile second" in specific["routeMessage"]
    assert "Claude limits 5h 18% used" in specific["routeMessage"]
    assert "Claude limits 5h 99% used" not in specific["routeMessage"]
    assert store.latest("same-thread")["model"] == "claude-fable-5-2"

    receipt = {
        "status": "applied",
        "requested": {
            "model": "claude-fable-5-2@agentroute-profile-second",
            "provider": "agentroute-claude",
            "reasoning_effort": "high",
        },
        "actual": {
            "model": "claude-fable-5-2@agentroute-profile-second",
            "provider": "agentroute-claude",
            "reasoning_effort": "high",
        },
    }
    codex_stop(
        io.StringIO(
            json.dumps(
                {
                    "session_id": "same-thread",
                    "turn_id": "turn-1",
                    "model": "claude-fable-5-2@agentroute-profile-second",
                    "agentroute_application": receipt,
                }
            )
        ),
        io.StringIO(),
        store=store,
    )
    completed = store.latest("same-thread")
    assert completed["route_application_state"] == "applied"
    assert completed["answer_model"] == "claude-fable-5-2"
    assert completed["reported_answer_model"] == "claude-fable-5-2"
    assert completed["answer_model_mismatch"] == 0


    from agentroute import waits

    wait = {
        "id": "w-aabb0012", "thread_id": "same-thread", "kind": "external",
        "delivery": {"state": "queued"},
    }
    monkeypatch.setattr(waits, "find", lambda _: [wait])
    wake = invoke(
        config, store, waits.wake_text(wait), model="claude-fable-5-2",
        model_provider="agentroute-claude", turn_id="wake",
    )
    assert wake["continue"] is True
    assert wake["hookSpecificOutput"]["model"] == "claude-fable-5-2@agentroute-profile-second"


def _queued_wake(client_message_id="exact"):
    from agentroute import waits

    wait = waits.register("12345678", "external", {}, fired_payload="ready")
    def queue(current):
        current["thread_id"] = "same-thread"
        current["delivery"].update(state="queued", client_message_id=client_message_id)

    return waits.update(wait["id"], queue)


@pytest.mark.parametrize(
    "application,explicit_model,message_id,expected",
    [
        ("applied", False, "exact", None),
        ("rejected", False, "exact", None),
        ("pending", False, "exact", "application is unverified"),
        ("applied", True, "exact", "explicit model or account"),
        ("applied", False, None, "could not be bound"),
    ],
)
def test_wait_uses_current_tier_model_only_for_an_admitted_replacement(
    tmp_path, application, explicit_model, message_id, expected
):
    from agentroute import waits

    config = default_config()
    config.enabled = True
    config.routing.mode = "heuristic"
    config.capacity.enabled = False
    normal = config.backends["gpt"].tiers["normal"]
    retired = normal.model
    store = AuditStore(tmp_path / "audit.db")
    prompt = f"@gpt @normal {'@model:' + retired if explicit_model else ''} implement feature"
    assert invoke(config, store, prompt)["continue"]
    previous = store.latest_route("same-thread")
    with store.connection() as conn:
        conn.execute(
            "UPDATE routing_decisions SET route_application_state = ? WHERE id = ?",
            (application, previous["id"]),
        )
    for name, target in config.backends["gpt"].tiers.items():
        if target.model == retired:
            config.backends["gpt"].tiers[name] = target.model_copy(
                update={"model": "replacement-terra"}
            )
    wait = _queued_wake(message_id)
    result = invoke(config, store, waits.wake_text(wait), model=retired, turn_id="wake")
    current = waits.lookup(wait["id"])
    assert current["recipient_read"] is None
    assert current["disposition"] is None
    if expected:
        assert result["continue"] is False
        assert expected in result["stopReason"]
        assert current["state"] == "undeliverable"
        assert store.latest_route("same-thread")["id"] == previous["id"]
    else:
        assert result["continue"]
        specific = result["hookSpecificOutput"]
        assert specific["model"] == "replacement-terra"
        assert specific["modelProvider"] == "openai"
        assert specific["reasoningEffort"] == normal.reasoning_effort
        assert specific["requireAppliedRoute"] is True
        assert "POLICY FALLBACK" in specific["routeMessage"]
        receipt = json.loads(store.latest_route("same-thread")["selection_receipt"])
        assert receipt["wait_resume"] == {
            "wait_id": wait["id"], "previous_route_id": previous["id"],
            "fallback": "policy_selected",
        }
        assert current["state"] == "fired"
        assert current["delivery"]["hook_turn_id"] == "wake"
        duplicate = invoke(
            config, store, waits.wake_text(wait), model=retired, turn_id="different-turn"
        )
        assert duplicate["continue"] is False
        assert waits.lookup(wait["id"])["state"] == "fired"


@pytest.mark.parametrize("pinned", [False, True])
def test_wait_crosses_provider_only_via_an_unlocked_configured_fallback(tmp_path, pinned):
    from agentroute import waits

    config = default_config()
    config.enabled = True
    config.routing.mode = "heuristic"
    config.routing.backend_by_tier["normal"] = "azure"
    config.capacity.enabled = True
    gpt = config.backends["gpt"]
    azure = config.backends["azure"]
    azure.enabled = True
    azure.api_key_env = None
    azure.base_url = "https://example.invalid"
    azure.fallback_backend = "gpt"
    azure.tiers["normal"] = azure.tiers["normal"].model_copy(
        update={"reasoning_effort": gpt.tiers["normal"].reasoning_effort}
    )
    store = AuditStore(tmp_path / "audit.db")
    prompt = "@azure @normal set up the project" if pinned else "@normal set up the project"
    first = invoke(config, store, prompt)
    assert first["hookSpecificOutput"]["modelProvider"] == azure.codex_provider
    with store.connection() as conn:
        conn.execute("UPDATE routing_decisions SET route_application_state = 'applied'")
    azure.enabled = False
    wait = _queued_wake()
    result = invoke(
        config, store, waits.wake_text(wait), turn_id="wake",
        model=azure.tiers["normal"].model, model_provider=azure.codex_provider,
    )
    if pinned:
        assert result["continue"] is False
        assert waits.lookup(wait["id"])["state"] == "undeliverable"
    else:
        assert result["continue"] is True
        assert result["hookSpecificOutput"]["modelProvider"] == gpt.codex_provider
        assert result["hookSpecificOutput"]["stripProviderState"] is True


def test_wait_reports_unverifiable_audit_without_exposing_exception_text(tmp_path, monkeypatch):
    from agentroute import waits
    from agentroute.audit import AuditDatabaseBusy

    config = default_config()
    config.enabled = True
    store = AuditStore(tmp_path / "audit.db")
    wait = _queued_wake()
    def busy(*args):
        raise AuditDatabaseBusy("private exception text")

    monkeypatch.setattr(store, "latest_route", busy)
    result = invoke(config, store, waits.wake_text(wait), turn_id="wake")
    assert result["continue"] is False
    current = waits.lookup(wait["id"])
    assert current["state"] == "undeliverable"
    assert "reading the prior route (routing audit is busy)" in current["delivery"]["last_error"]
    assert "private exception text" not in json.dumps(result)


@pytest.mark.parametrize(
    "actual_model",
    [
        "claude-fable-5-2@agentroute-profile-default",
        "claude-fable-5-2",
    ],
)
def test_manual_claude_profile_receipt_rejects_a_different_or_missing_profile(
    tmp_path, monkeypatch, actual_model
):
    from agentroute.providers import ensure_claude_bridge_backend

    config = default_config()
    config.enabled = True
    ensure_claude_bridge_backend(config, 8090)
    config.claude_subscriptions.profiles["second"] = ClaudeSubscriptionProfile(
        config_dir=str(tmp_path / "claude-accounts" / "second"),
        auth_generation="login-1",
        priority=1,
    )
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    monkeypatch.setattr("agentroute.hook.service_credential", lambda: "claude-code")
    store = AuditStore(tmp_path / "audit.db")
    invoke(
        config,
        store,
        "@claude:second @max explain the issue",
    )

    codex_stop(
        io.StringIO(
            json.dumps(
                {
                    "session_id": "same-thread",
                    "turn_id": "turn-1",
                    "model": actual_model,
                    "agentroute_application": {
                        "status": "applied",
                        "requested": {
                            "model": "claude-fable-5-2@agentroute-profile-second",
                            "provider": "agentroute-claude",
                            "reasoning_effort": "high",
                        },
                        "actual": {
                            "model": actual_model,
                            "provider": "agentroute-claude",
                            "reasoning_effort": "high",
                        },
                    },
                }
            )
        ),
        io.StringIO(),
        store=store,
    )

    completed = store.latest("same-thread")
    assert completed["route_application_state"] == "mismatch"
    assert completed["answer_model"] == "claude-fable-5-2"


@pytest.mark.parametrize(
    "prompt",
    [
        "@claude:missing explain this",
        "@claude:default @azure explain this",
        "@claude:default @auto explain this",
    ],
)
def test_manual_claude_profile_rejects_invalid_or_conflicting_routes(tmp_path, prompt):
    from agentroute.providers import ensure_claude_bridge_backend

    config = default_config()
    config.enabled = True
    ensure_claude_bridge_backend(config, 8090)
    output = invoke(config, AuditStore(tmp_path / "audit.db"), prompt)

    assert output["continue"] is False
    assert output["stopReason"]


def test_subagent_task_is_independently_routed_and_audited(tmp_path):
    config = default_config()
    config.enabled = True
    store = AuditStore(tmp_path / "audit.db")

    output = invoke(
        config,
        store,
        "Rename the internal label and fix the typo",
        subagent={"agent_id": "/root/mechanical", "agent_type": "worker"},
    )
    row = store.latest("same-thread")

    assert output["hookSpecificOutput"]["model"] == "gpt-6-luna"
    assert output["hookSpecificOutput"]["modelProvider"] == "openai"
    assert "scope subagent" in output["hookSpecificOutput"]["routeMessage"]
    assert row["route_scope"] == "subagent"
    assert row["agent_id"] == "/root/mechanical"


def test_first_subagent_turn_inherits_azure_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    store = AuditStore(tmp_path / "audit.db")

    output = invoke(
        config,
        store,
        "Investigate the allocator state machine",
        model="dev-gpt-5.6-sol",
        model_provider="agentroute-azure",
        flat_agent_id="child-azure",
    )
    row = store.latest("same-thread")

    assert output["hookSpecificOutput"]["modelProvider"] == "agentroute-azure"
    assert row["backend"] == "azure"
    assert row["sticky_backend"] is None
    assert "PROVIDER_INHERITANCE" in row["reason_codes"]


def test_first_subagent_turn_inherits_openai_provider(tmp_path):
    config = default_config()
    config.enabled = True
    store = AuditStore(tmp_path / "audit.db")

    output = invoke(
        config,
        store,
        "Investigate the allocator state machine",
        model_provider="openai",
        flat_agent_id="child-gpt",
    )
    row = store.latest("same-thread")

    assert output["hookSpecificOutput"]["modelProvider"] == "openai"
    assert row["backend"] == "gpt"
    assert "PROVIDER_INHERITANCE" in row["reason_codes"]


def test_subagent_explicit_override_can_cross_provider_without_changing_parent(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["deepseek"].enabled = True
    store = AuditStore(tmp_path / "audit.db")

    invoke(config, store, "@azure investigate this", model_provider="openai")
    child_a = invoke(
        config,
        store,
        "@deepseek investigate this",
        model_provider="agentroute-azure",
        flat_agent_id="child-a",
    )
    child_b = invoke(
        config,
        store,
        "investigate this",
        model="gpt-5",
        model_provider="agentroute-azure",
        flat_agent_id="child-b",
    )

    assert child_a["hookSpecificOutput"]["modelProvider"] == "agentroute-deepseek"
    assert child_b["hookSpecificOutput"]["modelProvider"] == "agentroute-azure"
    assert store.route_preference("same-thread", "subagent", "child-a") == "deepseek"
    assert store.route_preference("same-thread", "subagent", "child-b") is None
    assert store.route_preference("same-thread", "root", None) == "azure"


def test_existing_child_affinity_wins_over_inherited_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["deepseek"].enabled = True
    store = AuditStore(tmp_path / "audit.db")

    invoke(
        config,
        store,
        "@deepseek investigate this",
        model_provider="agentroute-azure",
        flat_agent_id="child-a",
    )
    followup = invoke(
        config,
        store,
        "continue investigating",
        model_provider="agentroute-azure",
        flat_agent_id="child-a",
    )

    assert followup["hookSpecificOutput"]["modelProvider"] == "agentroute-deepseek"


def test_explicit_subagent_model_uses_its_uniquely_configured_backend(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "Investigate this implementation",
        model="gpt-6.2-astra",
        model_provider="agentroute-azure",
        spawn_model_explicit=True,
        flat_agent_id="child-a",
    )

    assert output["hookSpecificOutput"]["modelProvider"] == "openai"
    assert output["hookSpecificOutput"]["model"] == "gpt-6.2-astra"


def test_explicit_subagent_model_can_cross_from_inherited_azure_to_gpt(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "Review the implementation",
        model="gpt-6.2-sol",
        model_provider="agentroute-azure",
        spawn_model_explicit=True,
        flat_agent_id="child-gpt",
    )

    assert output["hookSpecificOutput"]["modelProvider"] == "openai"
    assert output["hookSpecificOutput"]["model"] == "gpt-6.2-sol"


@pytest.mark.parametrize("requested_backend", [None, "gpt"])
@pytest.mark.parametrize("model", ["profile-only", "unknown-model"])
def test_explicit_child_resolves_selected_profile_before_model_validation(
    tmp_path, monkeypatch, requested_backend, model
):
    home = tmp_path / "work"
    write_profile_auth(home, "work-account")
    monkeypatch.setenv("CODEX_HOME", str(home))
    config = default_config()
    config.enabled = True
    config.capacity.profiles["work"] = SubscriptionProfileConfig(
        codex_home=str(home),
        tiers={"smart": {"model": "profile-only", "reasoning_effort": "high"}},
    )
    output = invoke(
        config, AuditStore(tmp_path / "audit.db"), "Review the implementation",
        model=model, model_provider="openai", spawn_model_explicit=True,
        flat_agent_id="child-profile", requested_backend=requested_backend,
        account_id="work-account",
    )
    if model == "profile-only":
        assert output.get("continue", True) is True
        assert output["hookSpecificOutput"]["model"] == model
        assert output["hookSpecificOutput"]["modelProvider"] == "openai"
    else:
        assert output["continue"] is False
        assert model in output["stopReason"]


def test_ambiguous_subagent_model_preserves_inherited_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["azure"].tiers["smart"] = ModelTarget(
        model="gpt-5.6-sol", reasoning_effort="high"
    )

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "Review the implementation",
        model="gpt-5.6-sol",
        model_provider="agentroute-azure",
        spawn_model_explicit=True,
        flat_agent_id="child-azure",
    )

    assert output["hookSpecificOutput"]["modelProvider"] == "agentroute-azure"


def test_subagent_uses_explicit_inherited_provider_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "Review the implementation",
        model="gpt-5.6-sol",
        model_provider="openai",
        inherited_model_provider="agentroute-azure",
        flat_agent_id="child-azure",
    )

    assert output["hookSpecificOutput"]["modelProvider"] == "agentroute-azure"


def test_subagent_explicit_backend_crosses_provider_and_becomes_sticky(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["deepseek"].enabled = True
    store = AuditStore(tmp_path / "audit.db")

    first = invoke(
        config,
        store,
        "Review the implementation",
        model="dev-gpt-5.6-sol",
        model_provider="agentroute-azure",
        inherited_model_provider="agentroute-azure",
        requested_backend="deepseek",
        flat_agent_id="child-deepseek",
    )
    followup = invoke(
        config,
        store,
        "Continue",
        model_provider="agentroute-azure",
        inherited_model_provider="agentroute-azure",
        flat_agent_id="child-deepseek",
    )

    assert first["hookSpecificOutput"]["modelProvider"] == "agentroute-deepseek"
    assert followup["hookSpecificOutput"]["modelProvider"] == "agentroute-deepseek"
    assert store.route_preference("same-thread", "subagent", "child-deepseek") == "deepseek"
    assert "SPAWN_BACKEND_OVERRIDE" in store.rows_since()[0]["reason_codes"]


def test_inherited_model_is_not_mistaken_for_explicit_provider_jump(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "Review the implementation",
        model="gpt-5.6-sol",
        model_provider="openai",
        inherited_model_provider="agentroute-azure",
        spawn_model_explicit=False,
        flat_agent_id="child-azure",
    )

    assert output["hookSpecificOutput"]["modelProvider"] == "agentroute-azure"


def test_unknown_spawn_backend_is_blocked_without_silent_gpt_fallback(tmp_path):
    config = default_config()
    config.enabled = True

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "Review the implementation",
        requested_backend="missing-provider",
        flat_agent_id="child-invalid",
    )

    assert output["continue"] is False
    assert "explicit child backend missing-provider is unavailable" in output["stopReason"]


def test_explicit_spawn_model_must_exist_on_requested_backend(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["deepseek"].enabled = True

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "Review the implementation",
        model="gpt-6-astra",
        model_provider="agentroute-azure",
        inherited_model_provider="agentroute-azure",
        requested_backend="deepseek",
        spawn_model_explicit=True,
        flat_agent_id="child-invalid-model",
    )

    assert output["continue"] is False
    assert "explicit child model gpt-6-astra is not configured for backend deepseek" in output[
        "stopReason"
    ]


def test_root_turn_ignores_spawn_only_backend_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.backends["deepseek"].enabled = True

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "Review the implementation",
        requested_backend="deepseek",
    )

    assert output["hookSpecificOutput"]["modelProvider"] == "openai"


def test_flat_codex_subagent_fields_are_routed_and_audited(tmp_path):
    config = default_config()
    config.enabled = True
    store = AuditStore(tmp_path / "audit.db")

    output = invoke(
        config,
        store,
        "Design a zero-downtime database migration",
        flat_agent_id="0199-child",
        flat_agent_type="worker",
    )
    row = store.latest("same-thread")

    assert "scope subagent" in output["hookSpecificOutput"]["routeMessage"]
    assert row["route_scope"] == "subagent"
    assert row["agent_id"] == "0199-child"


def test_opaque_subagent_followup_inherits_its_own_route(tmp_path):
    config = default_config()
    config.enabled = True
    store = AuditStore(tmp_path / "audit.db")

    invoke(config, store, "@smart architecture review", flat_agent_id="child-a")
    invoke(config, store, "@fast rename a label", flat_agent_id="child-b")
    child_a_followup = invoke(
        config,
        store,
        "",
        model="gpt-5.6-sol",
        flat_agent_id="child-a",
    )
    child_b_followup = invoke(
        config,
        store,
        "",
        model="gpt-5.6-luna",
        flat_agent_id="child-b",
    )

    assert child_a_followup["hookSpecificOutput"]["model"] == "gpt-6.2-sol"
    assert child_b_followup["hookSpecificOutput"]["model"] == "gpt-6-luna"
    child_rows = [row for row in store.history("same-thread") if row["agent_id"]]
    assert child_rows[0]["classification_source"] == "session_affinity"
    assert child_rows[1]["classification_source"] == "session_affinity"
    assert child_rows[0]["agent_id"] == "child-b"
    assert child_rows[1]["agent_id"] == "child-a"


def test_confirmation_uses_previous_assistant_task_definition(tmp_path):
    transcript = tmp_path / "rollout.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final_answer",
                    "content": [
                        {
                            "type": "output_text",
                            "text": (
                                "Redesign the authentication architecture and perform a "
                                "zero-downtime database migration across the services."
                            ),
                        }
                    ],
                },
            }
        )
        + "\n"
    )
    transcript.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "same-thread"}})
        + "\n" + transcript.read_text()
    )
    config = default_config()
    config.enabled = True
    store = AuditStore(tmp_path / "audit.db")

    output = invoke(config, store, "ok do it", transcript_path=transcript)
    row = store.latest("same-thread")

    assert output["hookSpecificOutput"]["model"] == "gpt-6.2-sol"
    assert "MAX→SMART SAFETY FALLBACK" in output["hookSpecificOutput"]["routeMessage"]
    assert row is not None
    assert row["task_context_used"] == 1
    assert "TASK_DEFINITION_INHERITANCE" in row["reason_codes"]


def test_credential_route_notice_is_visible(tmp_path):
    config = default_config()
    config.enabled = True

    output = invoke(
        config,
        AuditStore(tmp_path / "audit.db"),
        "service api key: abcdefghijklmnop1234",
    )

    assert output["hookSpecificOutput"]["model"] == "gpt-6.2-sol"
    assert "CREDENTIAL RISK" in output["hookSpecificOutput"]["routeMessage"]


def test_hook_surfaces_llm_classifier_confidence_and_audits_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agentroute.classifier.urllib.request.urlopen",
        lambda request, timeout: FakeClassifierResponse(),
    )
    config = default_config()
    config.enabled = True
    config.routing.classifier.enabled = True
    config.routing.classifier.endpoint = "http://127.0.0.1:11434/v1/chat/completions"
    store = AuditStore(tmp_path / "audit.db")

    output = invoke(config, store, "Please handle this")
    row = store.latest("same-thread")

    assert output["hookSpecificOutput"]["model"] == "gpt-6.2-sol"
    assert "classifier confidence 87%" in output["hookSpecificOutput"]["routeMessage"]
    assert "rule score -0.5" in output["hookSpecificOutput"]["routeMessage"]
    assert "implementation" in output["hookSpecificOutput"]["routeMessage"]
    assert row is not None
    assert row["classification_source"] == "local_llm"
    assert row["classifier_task_type"] == "implementation"
    assert row["classifier_reasoning_effort"] == "high"
    assert row["reasoning_effort_source"] == "classifier"
    assert len(row["classifier_reason_hash"]) == 64
    assert "substantial implementation" not in str(dict(row)).lower()
    assert row["classifier_latency_ms"] is not None
    assert len(row["classifier_request_hash"]) == 64
    assert json.loads(row["classifier_usage"])["total_tokens"] == 120


def test_jev_shadow_is_audited_but_cannot_change_a_live_route(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agentroute.classifier.urllib.request.urlopen",
        lambda request, timeout: FakeClassifierResponse()
        if request.full_url.endswith("/chat/completions")
        else type("JevResponse", (), {
            "__enter__": lambda self: self,
            "__exit__": lambda self, *args: None,
            "read": lambda self: json.dumps({
                "model": "nli-deberta-large",
                "answers": {
                    "tier": {"noul": 0.95},
                    "requires_smart": {"noul": 0.05},
                    "requires_max": {"noul": 0.01},
                    "reasoning_effort": {"choice": "low", "confidence": 0.9},
                    "task_type": {"choice": "formatting", "confidence": 0.9},
                },
            }).encode(),
        })(),
    )
    config = default_config()
    config.enabled = True
    config.routing.classifier.enabled = True
    config.routing.classifier.endpoint = "http://127.0.0.1:11434/v1/chat/completions"
    config.routing.classifier.jev_shadow.enabled = True
    store = AuditStore(tmp_path / "audit.db")

    output = invoke(config, store, "Please handle this")
    receipt = json.loads(store.latest("same-thread")["selection_receipt"])

    assert output["hookSpecificOutput"]["model"] == "gpt-6.2-sol"
    assert receipt["shadow_jev"]["status"] == "succeeded"
    assert receipt["shadow_jev"]["tier"] == "fast"
    assert receipt["shadow_jev"]["agreement"]["selected_tier"] is False


def test_llm_context_telemetry_distinguishes_sent_from_inherited(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agentroute.classifier.urllib.request.urlopen",
        lambda request, timeout: FakeClassifierResponse(),
    )
    transcript = tmp_path / "rollout.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final_answer",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "Verify the production records against the source system.",
                        }
                    ],
                },
            }
        )
        + "\n"
    )
    config = default_config()
    config.enabled = True
    config.routing.classifier.enabled = True
    config.routing.classifier.endpoint = "http://127.0.0.1:11434/v1/chat/completions"
    store = AuditStore(tmp_path / "audit.db")

    transcript.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "same-thread"}})
        + "\n" + transcript.read_text()
    )
    invoke(config, store, "ok check?", transcript_path=transcript)
    row = store.latest("same-thread")
    receipt = json.loads(row["selection_receipt"])

    assert row["previous_context_sent"] == 1
    assert row["resolved_task_inherited"] == 0
    assert row["task_context_used"] == 1
    assert receipt["context"] == {
        "previous_context_sent": True,
        "resolved_task_inherited": False,
    }
    assert receipt["classifier"]["request_hash"] == row["classifier_request_hash"]


@pytest.mark.parametrize("prompt,selection", [
    ("ok do it", "agent_request"),
    ("approve model upgrade", "agent_request"),
    ("@smart you can flash it", "manual_override"),
    ("you can flash it", None),
    ("do not approve model upgrade", None),
])
def test_explicit_confirmation_approves_agent_request(tmp_path, prompt, selection):
    transcript = tmp_path / "rollout.jsonl"
    assistant_text = (
        "This needs a stronger review.\n\n"
        "MODEL_REQUEST: SMART\n"
        "MODEL_REQUEST_REASON: The production failure spans several services."
    )
    transcript.write_text(
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": assistant_text}],
                },
            }
        )
        + "\n"
    )
    transcript.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "same-thread"}})
        + "\n" + transcript.read_text()
    )
    config = default_config()
    config.enabled = True
    store = AuditStore(tmp_path / "audit.db")

    output = invoke(config, store, prompt, transcript_path=transcript)
    row = store.latest("same-thread")

    assert "approve model upgrade" in output["hookSpecificOutput"]["additionalContext"]
    if selection != "agent_request":
        assert row["agent_requested_tier"] is None
        assert "AGENT REQUEST APPROVED" not in output["hookSpecificOutput"]["routeMessage"]
        if selection == "manual_override":
            assert output["hookSpecificOutput"]["model"] == "gpt-6.2-sol"
            assert output["hookSpecificOutput"]["stripPromptPrefixBytes"] == len("@smart ")
        return
    assert "AGENT REQUEST APPROVED" in output["hookSpecificOutput"]["routeMessage"]
    assert output["hookSpecificOutput"]["model"] == "gpt-6.2-sol"
    assert row is not None
    assert row["agent_requested_tier"] == "smart"
    assert len(row["agent_request_reason_hash"]) == 64
    assert "production failure" not in str(dict(row)).lower()


def test_hook_fails_open_on_invalid_input(tmp_path):
    sink = io.StringIO()

    assert codex_user_prompt_submit(io.StringIO("{}"), sink) == 0
    assert json.loads(sink.getvalue())["continue"] is True


def test_classifier_fallback_is_visible_in_model_line(tmp_path, monkeypatch):
    def unavailable(request, timeout):
        raise TimeoutError("classifier timed out")

    monkeypatch.setattr("agentroute.classifier.urllib.request.urlopen", unavailable)
    config = default_config()
    config.enabled = True
    config.routing.classifier.enabled = True
    config.routing.classifier.endpoint = "http://127.0.0.1:11434/v1/chat/completions"

    output = invoke(config, AuditStore(tmp_path / "audit.db"), "Please handle this")

    assert "CLASSIFIER FALLBACK" in output["hookSpecificOutput"]["routeMessage"]


def test_stop_hook_records_exact_turn_usage(tmp_path):
    transcript = tmp_path / "rollout.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "token_usage_record",
                "payload": {
                    "turn_id": "turn-1",
                    "turn_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 800,
                        "cache_write_input_tokens": 0,
                        "output_tokens": 50,
                        "reasoning_output_tokens": 10,
                        "total_tokens": 1050,
                    },
                },
            }
        )
        + "\n"
    )
    config = default_config()
    store = AuditStore(tmp_path / "audit.db")
    invoke(config, store, "show status")
    sink = io.StringIO()
    payload = {
        "session_id": "same-thread",
        "turn_id": "turn-1",
        "model": "gpt-6-luna",
        "transcript_path": str(transcript),
    }

    assert codex_stop(io.StringIO(json.dumps(payload)), sink, store=store) == 0
    row = store.latest("same-thread")

    assert json.loads(sink.getvalue()) == {"continue": True, "suppressOutput": True}
    assert row["answer_model"] == "gpt-6-luna"
    assert row["answer_input_tokens"] == 1000
    assert row["answer_cached_input_tokens"] == 800
    assert row["answer_output_tokens"] == 50


def test_stop_hook_records_codex_route_application_receipt(tmp_path):
    config = default_config()
    store = AuditStore(tmp_path / "audit.db")
    invoke(config, store, "show status")
    decision = store.latest("same-thread")
    assert decision is not None
    receipt = {
        "status": "rejected",
        "requested": {
            "model": "gpt-6-astra",
            "provider": "agentroute-azure",
            "reasoning_effort": "xhigh",
        },
        "actual": {
            "model": "gpt-6-luna",
            "provider": "openai",
            "reasoning_effort": "high",
        },
        "reason": "destination changes admitted node REPL review requirement",
    }
    with store.connection() as connection:
        connection.execute(
            "UPDATE routing_decisions SET backend = ?, model_provider = ?, model = ?, "
            "reasoning_effort = ? WHERE id = ?",
            ("azure", "agentroute-azure", "gpt-6-astra", "xhigh", decision["id"]),
        )

    sink = io.StringIO()
    payload = {
        "session_id": "same-thread",
        "turn_id": "turn-1",
        "model": "gpt-6-luna",
        "transcript_path": str(tmp_path / "missing.jsonl"),
        "agentroute_application": receipt,
    }
    assert codex_stop(io.StringIO(json.dumps(payload)), sink, store=store) == 0
    row = store.latest("same-thread")

    assert row["route_application_state"] == "rejected"
    assert row["answer_model"] == "gpt-6-luna"
    assert row["answer_backend"] == "gpt"
    assert row["actual_model_provider"] == "openai"
    assert "admitted node REPL" in row["route_application_reason"]


def test_stop_hook_records_completion_when_usage_is_missing(tmp_path):
    config = default_config()
    store = AuditStore(tmp_path / "audit.db")
    invoke(config, store, "show status")
    sink = io.StringIO()
    payload = {
        "session_id": "same-thread",
        "turn_id": "turn-1",
        "model": "gpt-5.6-luna",
        "transcript_path": str(tmp_path / "missing.jsonl"),
    }

    assert codex_stop(io.StringIO(json.dumps(payload)), sink, store=store) == 0
    row = store.latest("same-thread")

    assert row["turn_completed_at"] is not None
    assert row["turn_duration_ms"] >= 0
    assert row["usage_recorded_at"] is None


def test_subagent_stop_records_completion_for_flat_codex_fields(tmp_path):
    config = default_config()
    store = AuditStore(tmp_path / "audit.db")
    invoke(
        config,
        store,
        "Design a zero-downtime database migration",
        flat_agent_id="0199-child",
        flat_agent_type="worker",
    )
    sink = io.StringIO()
    payload = {
        "session_id": "same-thread",
        "turn_id": "turn-1",
        "model": "gpt-5.6-luna",
        "agent_id": "0199-child",
        "agent_type": "worker",
        "agent_transcript_path": str(tmp_path / "missing-child.jsonl"),
    }

    assert codex_stop(io.StringIO(json.dumps(payload)), sink, store=store) == 0
    row = store.latest("same-thread")

    assert row["route_scope"] == "subagent"
    assert row["agent_id"] == "0199-child"
    assert row["turn_outcome"] == "completed"
    assert row["usage_status"] == "missing"


def test_subagent_stop_reads_usage_from_child_transcript(tmp_path):
    parent_transcript = tmp_path / "parent.jsonl"
    child_transcript = tmp_path / "child.jsonl"
    parent_transcript.write_text(
        json.dumps(
            {
                "type": "token_usage_record",
                "payload": {
                    "turn_id": "turn-1",
                    "turn_token_usage": {"input_tokens": 9999, "total_tokens": 9999},
                },
            }
        )
        + "\n"
    )
    child_transcript.write_text(
        json.dumps(
            {
                "type": "token_usage_record",
                "payload": {
                    "turn_id": "turn-1",
                    "turn_token_usage": {
                        "input_tokens": 321,
                        "cached_input_tokens": 123,
                        "output_tokens": 45,
                        "reasoning_output_tokens": 6,
                        "total_tokens": 366,
                    },
                },
            }
        )
        + "\n"
    )
    config = default_config()
    store = AuditStore(tmp_path / "audit.db")
    invoke(
        config,
        store,
        "Investigate the distributed-system failure",
        flat_agent_id="0199-child",
        flat_agent_type="worker",
    )
    sink = io.StringIO()
    payload = {
        "session_id": "same-thread",
        "turn_id": "turn-1",
        "model": "gpt-5.6-sol",
        "agent_id": "0199-child",
        "agent_type": "worker",
        "transcript_path": str(parent_transcript),
        "agent_transcript_path": str(child_transcript),
    }

    assert codex_stop(io.StringIO(json.dumps(payload)), sink, store=store) == 0
    row = store.latest("same-thread")

    assert row["route_scope"] == "subagent"
    assert row["agent_id"] == "0199-child"
    assert row["answer_input_tokens"] == 321
    assert row["answer_cached_input_tokens"] == 123
    assert row["answer_output_tokens"] == 45
    assert row["answer_reasoning_output_tokens"] == 6
    assert row["usage_status"] == "recorded"


@pytest.mark.parametrize("prompt", ["@gpt continue", "@auto continue"])
def test_claude_exhaustion_does_not_block_switch_to_gpt(tmp_path, prompt):
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.backends["gpt"].fallback_backend = None
    store = AuditStore(tmp_path / "audit.db")

    output = invoke(
        config, store, prompt,
        model="claude-opus-5-5", model_provider="agentroute-claude",
        rate_limits={"limit_id": "claude", "primary": {"used_percent": 100}},
    )

    assert output["continue"] is True
    specific = output["hookSpecificOutput"]
    assert specific["modelProvider"] == "openai"
    assert specific["stripProviderState"] is True
    assert "CAPACITY BLOCKED" not in specific["routeMessage"]


def test_fresh_current_account_capacity_recovers_stale_session_lock(tmp_path):
    config = default_config()
    config.capacity.enabled = True
    config.capacity.active_profile = "personal"
    config.capacity.profiles = {
        "personal": SubscriptionProfileConfig(codex_home=str(tmp_path / "personal")),
    }
    healthy = ProfileStatus(
        "personal", str(tmp_path / "personal"), 100, True, True, "personal-hash",
        CapacityState("gpt", "healthy", "subscription 43% used / 57% remaining",
                      "subscription", 43),
    )
    with patch("agentroute.profiles.profile_name_for_home", return_value="personal"), patch(
        "agentroute.profiles.probe_profiles", return_value=(healthy,),
    ):
        selection = select_turn_profile(
            config, CapacityState("gpt", "exhausted", "stale session lock", "subscription"),
        )

    assert selection.selected == healthy
    assert selection.switched is False
    assert selection.source == "quota_refresh"


@pytest.mark.parametrize("status", ["unknown", "exhausted", "unavailable"])
def test_account_refresh_without_known_capacity_keeps_session_lock(tmp_path, status):
    config = default_config()
    config.capacity.enabled = True
    config.capacity.active_profile = "personal"
    config.capacity.profiles = {
        "personal": SubscriptionProfileConfig(codex_home=str(tmp_path / "personal")),
    }
    current = ProfileStatus(
        "personal", str(tmp_path / "personal"), 100, True, status != "unavailable",
        "personal-hash", CapacityState("gpt", status, "no known capacity"),
    )
    with patch("agentroute.profiles.profile_name_for_home", return_value="personal"), patch(
        "agentroute.profiles.probe_profiles", return_value=(current,),
    ):
        selection = select_turn_profile(
            config, CapacityState("gpt", "exhausted", "account lock", "subscription"),
        )

    assert selection.selected is None


def test_goal_classifies_once_and_reuses_route_after_restart(tmp_path):
    config = default_config()
    config.enabled = True
    config.routing.classifier.enabled = True
    config.routing.classifier.endpoint = "http://127.0.0.1:11434/v1/chat/completions"
    config.routing.mode = "llm"
    config.capacity.enabled = False
    store = AuditStore(tmp_path / "audit.sqlite")
    with patch(
        "agentroute.classifier.urllib.request.urlopen", return_value=FakeClassifierResponse()
    ) as call:
        first = invoke(config, store, "Implement objective", goal_id="goal-1")
        second = invoke(
            config,
            AuditStore(store.path),
            "Implement objective",
            goal_id="goal-1",
            turn_id="turn-2",
        )
    assert call.call_count == 1
    assert second["hookSpecificOutput"]["model"] == first["hookSpecificOutput"]["model"]
    assert json.loads(store.latest()["selection_receipt"])["goal_routing"]["mode"] == "continuation"


def test_goal_edit_and_replacement_reclassify(tmp_path):
    config = default_config()
    config.enabled = True
    config.routing.classifier.enabled = True
    config.routing.classifier.endpoint = "http://127.0.0.1:11434/v1/chat/completions"
    config.routing.mode = "llm"
    config.capacity.enabled = False
    store = AuditStore(tmp_path / "audit.sqlite")
    with patch(
        "agentroute.classifier.urllib.request.urlopen", return_value=FakeClassifierResponse()
    ) as call:
        invoke(config, store, "Implement objective", goal_id="goal-1")
        invoke(config, store, "Implement changed objective", goal_id="goal-1", turn_id="turn-2")
        invoke(config, store, "Implement changed objective", goal_id="goal-2", turn_id="turn-3")
    assert call.call_count == 3


def test_goal_continuation_respects_later_manual_tier(tmp_path):
    config = default_config()
    config.enabled = True
    config.routing.classifier.enabled = False
    config.capacity.enabled = False
    config.backends["gpt"].tiers["normal"].model = "gpt-6-sol"  # Avoid Luna's xhigh floor.
    store = AuditStore(tmp_path / "audit.sqlite")
    invoke(config, store, "@max @high Implement objective", goal_id="goal-1")
    manual = invoke(config, store, "@normal @medium continue", turn_id="turn-2")
    continuation = invoke(
        config, store, "@max @high Implement objective", goal_id="goal-1", turn_id="turn-3"
    )
    assert continuation["hookSpecificOutput"]["model"] == manual["hookSpecificOutput"]["model"]
    assert continuation["hookSpecificOutput"]["reasoningEffort"] == "medium"
    assert store.latest()["selected_tier"] == "normal"


def test_goal_new_objective_does_not_inherit_interrupted_route(tmp_path):
    config = default_config()
    config.enabled = True
    config.routing.classifier.enabled = False
    config.capacity.enabled = False
    store = AuditStore(tmp_path / "audit.sqlite")
    invoke(config, store, "@max prior task")
    codex_interrupt(
        io.StringIO(json.dumps({"session_id": "same-thread", "turn_id": "turn-1"})),
        io.StringIO(),
        store=store,
    )
    invoke(config, store, "hello", goal_id="new-goal", turn_id="turn-2")
    assert store.latest()["selected_tier"] != "max"
    assert store.latest()["classification_source"] != "interrupted_turn_affinity"


def test_routing_skips_spend_history_when_capacity_is_disabled(tmp_path):
    config = default_config()
    config.enabled = True
    config.routing.classifier.enabled = False
    config.capacity.enabled = False
    store = AuditStore(tmp_path / "audit.sqlite")

    with patch.object(store, "spend_rows", side_effect=AssertionError("unneeded audit scan")):
        output = invoke(config, store, "@normal check status")

    assert output["continue"] is True
    assert store.latest()["capacity_status"] == "disabled"


def test_routing_still_enforces_configured_api_budget(tmp_path, monkeypatch):
    config = default_config()
    config.enabled = True
    config.routing.classifier.enabled = False
    config.capacity.enabled = True
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["azure"].daily_budget_usd = 1
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    store = AuditStore(tmp_path / "audit.sqlite")

    with patch("agentroute.hook.backend_spend", return_value=({"azure": 1.5}, {})) as spend:
        output = invoke(config, store, "@azure @normal check status")

    assert output["continue"] is False
    assert "daily budget" in output["stopReason"]
    spend.assert_called_once()


def test_goal_continuation_still_checks_capacity(tmp_path):
    config = default_config()
    config.enabled = True
    config.routing.classifier.enabled = False
    config.capacity.enabled = False
    store = AuditStore(tmp_path / "audit.sqlite")
    invoke(config, store, "@smart Implement objective", goal_id="goal-1")
    config.capacity.enabled = True
    config.capacity.profiles = {}
    with patch(
        "agentroute.router.backend_state",
        return_value=CapacityState("gpt", "exhausted", "5h quota exhausted", "subscription"),
    ):
        output = invoke(
            config, store, "@smart Implement objective", goal_id="goal-1", turn_id="turn-2"
        )
    assert output["continue"] is False
    assert "5h quota exhausted" in output["stopReason"]
    assert json.loads(store.latest()["selection_receipt"])["goal_routing"]["mode"] == "continuation"


def test_goal_continuation_records_opted_in_task_summary(tmp_path):
    config = default_config()
    config.enabled = True
    config.routing.classifier.enabled = False
    config.capacity.enabled = False
    config.audit.store_task_summary = True
    store = AuditStore(tmp_path / "audit.sqlite")
    invoke(config, store, "Implement the complete feature", goal_id="goal-1")
    invoke(config, store, "Implement the complete feature", goal_id="goal-1", turn_id="turn-2")
    row = store.latest()
    assert row["task_summary"] == "Implement the complete feature"
    assert json.loads(row["selection_receipt"])["current_tier_attribution"]["source"]


def _goal_transcript_with_request(tmp_path, tier="SMART"):
    transcript = tmp_path / "rollout.jsonl"
    text = (
        "Needs a stronger model.\n\n"
        f"MODEL_REQUEST: {tier}\n"
        "MODEL_REQUEST_REASON: Cross-service failure."
    )
    transcript.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "same-thread"}})
        + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": text}],
                },
            }
        )
        + "\n"
    )
    return transcript


def _goal_pair(tmp_path, *, auto, tier="SMART", max_tier="smart"):
    config = default_config()
    config.enabled = True
    config.routing.agent_requests.auto_approve = auto
    config.routing.agent_requests.max_tier = max_tier
    store = AuditStore(tmp_path / "audit.db")
    invoke(config, store, "Implement objective", goal_id="goal-1")
    transcript = _goal_transcript_with_request(tmp_path, tier)
    invoke(
        config, store, "Implement objective", goal_id="goal-1", turn_id="turn-2",
        transcript_path=transcript,
    )
    return store.latest("same-thread")


def test_agent_request_waits_for_the_user_by_default_on_goal_continuations(tmp_path):
    row = _goal_pair(tmp_path, auto=False)
    assert row["agent_requested_tier"] is None


def test_agent_request_is_auto_approved_on_goal_continuation_when_enabled(tmp_path):
    row = _goal_pair(tmp_path, auto=True)
    assert row["agent_requested_tier"] == "smart"
    assert row["classification_source"] == "agent_request"


def test_auto_approval_respects_the_tier_ceiling(tmp_path):
    row = _goal_pair(tmp_path, auto=True, tier="MAX", max_tier="smart")
    assert row["agent_requested_tier"] is None


def test_auto_approval_stops_after_the_per_session_limit(tmp_path):
    config = default_config()
    config.enabled = True
    config.routing.agent_requests.auto_approve = True
    config.routing.agent_requests.max_per_session = 1
    store = AuditStore(tmp_path / "audit.db")
    invoke(config, store, "Implement objective", goal_id="goal-1")
    transcript = _goal_transcript_with_request(tmp_path)
    for turn in ("turn-2", "turn-3"):
        invoke(
            config, store, "Implement objective", goal_id="goal-1", turn_id=turn,
            transcript_path=transcript,
        )
    rows = [r for r in store.rows_since(session_id="same-thread")
            if r["classification_source"] == "agent_request"]
    assert len(rows) == 1


def _interrupt_turn(store, turn_id="turn-1"):
    payload = {"session_id": "same-thread", "turn_id": turn_id, "hook_event_name": "Interrupt"}
    codex_interrupt(io.StringIO(json.dumps(payload)), io.StringIO(), store=store)


def _failover_config(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.capacity.enabled = True
    config.routing.classifier.enabled = False
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["azure"].fallback_backend = "gpt"
    config.routing.backend_by_tier = {name: "azure" for name in config.routing.backend_by_tier}
    return config


def test_retry_after_a_failed_turn_leaves_the_provider_that_failed(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "home"))
    config = _failover_config(monkeypatch)
    store = AuditStore(tmp_path / "audit.db")
    invoke(config, store, "check status")
    assert store.latest_route("same-thread")["backend"] == "azure"
    _interrupt_turn(store)
    from agentroute.provider_failures import record

    record("azure", 422, "invalid_request")

    retry = invoke(config, store, "check status", turn_id="turn-2")

    assert retry["continue"] is True
    assert store.latest_route("same-thread")["backend"] == "gpt"


def test_retry_after_a_plain_interrupt_stays_on_the_same_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "home"))
    config = _failover_config(monkeypatch)
    store = AuditStore(tmp_path / "audit.db")
    invoke(config, store, "check status")
    _interrupt_turn(store)

    invoke(config, store, "check status", turn_id="turn-2")

    assert store.latest_route("same-thread")["backend"] == "azure"


def test_explicit_provider_config_failure_does_not_run_previous_model(monkeypatch, tmp_path):
    def fail_config():
        raise ValueError("bad config")

    monkeypatch.setattr("agentroute.hook.load_config", fail_config)
    sink = io.StringIO()
    payload = {"session_id": "same-thread", "prompt": "@claude:second @smart continue"}
    codex_user_prompt_submit(io.StringIO(json.dumps(payload)), sink)
    assert json.loads(sink.getvalue())["continue"] is False


def test_explicit_provider_without_transcript_does_not_run_previous_model(tmp_path):
    config = default_config()
    config.enabled = True
    sink = io.StringIO()
    payload = {"session_id": "same-thread", "prompt": "@claude:second @smart continue"}
    codex_user_prompt_submit(io.StringIO(json.dumps(payload)), sink, config=config)
    assert json.loads(sink.getvalue())["continue"] is False


def test_custom_backend_without_transcript_does_not_run_previous_model(tmp_path):
    config = default_config()
    config.enabled = True
    config.backends["ollama"] = ExecutionBackendConfig(
        enabled=True, codex_provider="agentroute-ollama", base_url="http://127.0.0.1:11434",
        display_name="Ollama", tiers={},
    )
    sink = io.StringIO()
    payload = {"session_id": "same-thread", "prompt": "@ollama continue"}
    codex_user_prompt_submit(io.StringIO(json.dumps(payload)), sink, config=config)
    assert json.loads(sink.getvalue())["continue"] is False


@pytest.fixture
def adaptive_config(tier_config):
    tier_config.routing.provider_selection.mode = "adaptive"
    tier_config.routing.provider_selection.candidates = ["gpt", "azure"]
    tier_config.routing.keep_explicit_provider = True
    return tier_config


def spawn(config, store, **kwargs):
    kwargs.setdefault("model_provider", "agentroute-azure")
    kwargs.setdefault("inherited_model_provider", "agentroute-azure")
    output = invoke(
        config, store, kwargs.pop("prompt", "Review the retry tests"),
        flat_agent_id=kwargs.pop("agent", "child-1"), flat_agent_type="worker", **kwargs,
    )
    return output, store.latest_route("same-thread", "subagent", "child-1")


@pytest.mark.parametrize("enabled", [True, False])
def test_child_keeps_typed_provider_only_when_enabled(tmp_path, adaptive_config, enabled):
    adaptive_config.routing.keep_explicit_provider = enabled
    store = AuditStore(tmp_path / "audit.db")
    invoke(adaptive_config, store, "@azure @smart compare two palettes")
    for turn in ("child-turn-1", "child-turn-2"):
        output, row = spawn(adaptive_config, store, turn_id=turn)
        assert ("PROVIDER_AFFINITY" in row["reason_codes"]) is enabled
        if enabled:
            assert row["backend"] == "azure" and row["sticky_backend"] is None
            assert output["hookSpecificOutput"]["requireAppliedRoute"] is True


def test_child_choice_survives_untagged_replies_and_auto_releases_it(tmp_path, adaptive_config):
    store = AuditStore(tmp_path / "audit.db")
    invoke(adaptive_config, store, "@azure compare two palettes")
    invoke(adaptive_config, store, "blue")
    assert spawn(adaptive_config, store)[1]["backend"] == "azure"
    invoke(adaptive_config, store, "@auto start over")
    assert "PROVIDER_AFFINITY" not in spawn(adaptive_config, store)[1]["reason_codes"]


@pytest.mark.parametrize("child", [
    {"requested_backend": "gpt"},
    {"prompt": "@gpt review"},
    {"spawn_model_explicit": True},
    {"model_provider": "openai", "inherited_model_provider": "openai"},
])
def test_child_own_choice_or_other_sender_is_not_bound(tmp_path, adaptive_config, child):
    store = AuditStore(tmp_path / "audit.db")
    invoke(adaptive_config, store, "@azure compare two palettes")
    assert "PROVIDER_AFFINITY" not in spawn(adaptive_config, store, **child)[1]["reason_codes"]


def test_automatic_parent_selection_does_not_bind_child(tmp_path, adaptive_config):
    store = AuditStore(tmp_path / "audit.db")
    invoke(adaptive_config, store, "compare two palettes")
    _, row = spawn(
        adaptive_config, store, model_provider="openai", inherited_model_provider="openai"
    )
    assert "PROVIDER_AFFINITY" not in row["reason_codes"]


def test_bound_child_reports_unavailable_provider(tmp_path, adaptive_config, monkeypatch):
    store = AuditStore(tmp_path / "audit.db")
    invoke(adaptive_config, store, "@azure compare two palettes")
    monkeypatch.delenv("AZURE_OPENAI_API_KEY")
    output, row = spawn(adaptive_config, store)
    assert output["continue"] is False and "chosen for this task" in output["stopReason"]
    assert row["capacity_blocked"]


def test_child_with_own_qualified_model_is_not_moved_on_followup(
    tmp_path, adaptive_config, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    adaptive_config.backends["deepseek"].enabled = True
    model = adaptive_config.backends["deepseek"].tiers["fast"].model
    store = AuditStore(tmp_path / "audit.db")
    invoke(adaptive_config, store, "@azure compare two palettes")
    _, first = spawn(
        adaptive_config, store, model=model, spawn_model_explicit=True,
        model_provider="agentroute-deepseek",
    )
    assert first["backend"] == "deepseek"
    _, followup = spawn(
        adaptive_config, store, turn_id="child-turn-2", model_provider="agentroute-deepseek"
    )
    assert "PROVIDER_AFFINITY" not in followup["reason_codes"]


@pytest.fixture
def worker_config(adaptive_config):
    cfg = adaptive_config
    cfg.routing.keep_worker_settings = True
    cfg.backends["azure"].tiers["smart"] = ModelTarget(
        model="sample-smart", reasoning_effort="high",
    )
    return cfg


def complete_worker_turn(store, row, root_turn):
    requested = {"model": row["model"], "provider": row["model_provider"],
                 "reasoning_effort": row["reasoning_effort"]}
    actual = dict(requested, reasoning_effort=row["reasoning_effort"] or "xhigh")
    store.record_execution(
        row["session_id"], row["turn_id"], {"root_turn_id": root_turn},
        row["route_scope"], row["agent_id"],
    )
    assert store.record_completion(
        row["session_id"], row["turn_id"], row["model"], route_scope=row["route_scope"],
        agent_id=row["agent_id"], actual_backend=row["backend"],
        application_receipt={"requested": requested, "actual": actual, "status": "applied"},
    )


@pytest.mark.parametrize("backend", ["azure", "example"])
def test_worker_retains_native_settings_across_parent_turns(tmp_path, worker_config, backend):
    cfg = worker_config
    target = cfg.backends.pop("azure")
    target.codex_provider = f"agentroute-{backend}"
    cfg.backends[backend] = target
    cfg.routing.provider_selection.candidates = ["gpt", backend]
    store = AuditStore(tmp_path / "audit.db")
    for i in range(3):
        invoke(cfg, store, f"@{backend} @smart inspect" if not i else "Next", turn_id=f"p{i}")
        output, row = spawn(
            cfg, store, model="sample-smart", model_provider=target.codex_provider,
            inherited_model_provider=target.codex_provider if not i else None, turn_id=f"w{i}",
        )
        specific = output["hookSpecificOutput"]
        assert specific["model"] == "sample-smart"
        assert specific["modelProvider"] == target.codex_provider
        assert specific["requireAppliedRoute"]
        assert "reasoningEffort" not in specific
        assert row["reasoning_effort"] is None and not row["manual_override"]
        assert row["classifier_status"] == "skipped"
        assert "WORKER_SETTINGS" in json.loads(row["reason_codes"])
        complete_worker_turn(store, row, "p0")
        completed = store.latest_route("same-thread", "subagent", "child-1")
        assert completed["actual_reasoning_effort"] == "xhigh"
        assert completed["route_application_state"] == "applied"
        complete_worker_turn(store, store.latest_route("same-thread"), f"p{i}")


@pytest.mark.parametrize("change", ["@auto reset", "@gpt switch", "other worker", "child reset"])
def test_worker_binding_ends_at_boundary(tmp_path, worker_config, change):
    cfg = worker_config
    store = AuditStore(tmp_path / "audit.db")
    invoke(cfg, store, "@azure @smart inspect", turn_id="first")
    _, row = spawn(cfg, store, model="sample-smart")
    complete_worker_turn(store, row, "first")
    assert "WORKER_SETTINGS" in row["reason_codes"]
    if change == "child reset":
        _, reset = spawn(cfg, store, prompt="@auto reset", turn_id="clear")
        complete_worker_turn(store, reset, "first")
    elif change != "other worker":
        invoke(cfg, store, change, turn_id="change")
        invoke(cfg, store, "@azure @smart inspect", turn_id="next")
    agent = "sibling" if change == "other worker" else "child-1"
    spawn(cfg, store, model="sample-smart", inherited_model_provider=None,
          agent=agent, turn_id="later")
    final = store.latest_route("same-thread", "subagent", agent)
    assert "WORKER_SETTINGS" not in final["reason_codes"]


@pytest.mark.parametrize("override", [
    {"prompt": "@fast inspect"}, {"prompt": "@auto inspect"}, {"prompt": "@high inspect"},
    {"requested_backend": "gpt"}, {"spawn_model_explicit": True}, {"model": "unmapped"},
    {"model_provider": "openai"}, {"inherited_model_provider": "openai"},
])
def test_worker_retention_requires_matching_unqualified_spawn(tmp_path, worker_config, override):
    store = AuditStore(tmp_path / "audit.db")
    invoke(worker_config, store, "@azure @smart inspect")
    _, row = spawn(worker_config, store, **{"model": "sample-smart", **override})
    assert "WORKER_SETTINGS" not in row["reason_codes"]


def test_worker_settings_respect_policy_and_budget(tmp_path, worker_config):
    cfg = worker_config
    store = AuditStore(tmp_path / "audit.db")
    invoke(cfg, store, "@azure @smart inspect")
    cfg.policy.max_tier = "normal"
    output, row = spawn(cfg, store, model="sample-smart")
    assert row["selected_tier"] == "normal"
    assert output["hookSpecificOutput"]["model"] != "sample-smart"
    cfg.capacity.enabled = True
    cfg.backends["azure"].daily_budget_usd = 1
    with patch("agentroute.hook.backend_spend", return_value=({"azure": 1.5}, {})):
        output, _ = spawn(cfg, store, agent="other", model="sample-smart")
    assert output["continue"] is False
    assert "daily budget" in output["stopReason"]


@pytest.mark.parametrize("break_at", [
    None, "unknown parent", "manual", "unknown receipt", "budget", "reset", "other model",
])
def test_worker_recovery_needs_continuous_evidence(tmp_path, worker_config, break_at):
    cfg = worker_config
    store = AuditStore(tmp_path / "audit.db")
    invoke(cfg, store, "@azure @smart inspect", turn_id="original")
    complete_worker_turn(store, store.latest_route("same-thread"), "original")
    _, row = spawn(cfg, store, model="sample-smart", turn_id="first")
    complete_worker_turn(store, row, "original")
    # Simulate an older worker that lost its spawn metadata under adaptive routing.
    cfg.routing.keep_explicit_provider = False
    _, drift = spawn(cfg, store, model="sample-smart", turn_id="drift",
                     inherited_model_provider=None)
    assert drift["backend"] == "gpt"
    complete_worker_turn(store, drift, "missing" if break_at == "unknown parent" else "original")
    with store.connection() as db:
        if break_at == "manual":
            db.execute("UPDATE routing_decisions SET manual_override=1 WHERE id=?", (drift["id"],))
        if break_at == "unknown receipt":
            db.execute("UPDATE routing_decisions SET execution_receipt='[]' WHERE id=?",
                       (drift["id"],))
        if break_at == "budget":
            db.execute("UPDATE routing_decisions SET capacity_blocked=1 WHERE id=?", (drift["id"],))
    cfg.routing.keep_explicit_provider = True
    if break_at == "reset":
        invoke(cfg, store, "@auto reset", turn_id="reset")
    invoke(cfg, store, "@azure @smart inspect", turn_id="next")
    output, final = spawn(
        cfg, store, model="gpt-5" if break_at == "other model" else "sample-smart",
        inherited_model_provider=None, turn_id="resume",
    )
    if break_at is None:
        assert final["backend"] == "azure"
        assert output["hookSpecificOutput"]["model"] == "sample-smart"
        assert "reasoningEffort" not in output["hookSpecificOutput"]
    else:
        assert "WORKER_SETTINGS" not in final["reason_codes"]


def test_bound_worker_preserves_model_floor(tmp_path, worker_config):
    cfg = worker_config
    store = AuditStore(tmp_path / "audit.db")
    cfg.backends["azure"].tiers["smart"].model = "gpt-6-luna"
    invoke(cfg, store, "@azure @smart inspect")
    output, row = spawn(cfg, store, model="gpt-6-luna")
    assert output["hookSpecificOutput"]["reasoningEffort"] == "xhigh"
    assert row["reasoning_effort"] == "xhigh"


def test_worker_retention_alone_does_not_pin_provider(tmp_path, worker_config):
    worker_config.routing.keep_explicit_provider = False
    store = AuditStore(tmp_path / "audit.db")
    invoke(worker_config, store, "@azure @smart inspect")
    _, row = spawn(worker_config, store, model="sample-smart")
    assert "WORKER_SETTINGS" not in row["reason_codes"]
    assert row["backend"] == "gpt"


def test_worker_preserves_availability_checks(tmp_path, worker_config, monkeypatch):
    store = AuditStore(tmp_path / "audit.db")
    invoke(worker_config, store, "@azure @smart inspect")
    monkeypatch.delenv("AZURE_OPENAI_API_KEY")
    output, row = spawn(worker_config, store, model="sample-smart")
    assert not output["continue"]
    assert row["capacity_blocked"]


def test_worker_settings_are_opt_in(tmp_path, adaptive_config):
    store = AuditStore(tmp_path / "audit.db")
    invoke(adaptive_config, store, "@azure @smart inspect")
    output, row = spawn(adaptive_config, store, model="gpt-5")
    assert "WORKER_SETTINGS" not in row["reason_codes"]
    assert output["hookSpecificOutput"]["reasoningEffort"]
