import pytest

from agentroute.classifier import ClassifierResult
from agentroute.config import ExecutionBackendConfig, ModelTarget, default_config
from agentroute.models import ORDINARY_TIERS, ReasonCode, RouteContext, Tier
from agentroute.router import Router, confidence_for


def route(prompt: str, **kwargs):
    return Router(default_config()).route(
        RouteContext(session_id="test-session", latest_prompt=prompt, **kwargs)
    )


class FakeClassifier:
    source = "cloud_llm"

    def __init__(
        self,
        tier=Tier.SMART,
        confidence=0.84,
        reasoning_effort="high",
        task_type="implementation",
        source="cloud_llm",
    ):
        self.source = source
        self.tier = tier
        self.confidence = confidence
        self.reasoning_effort = reasoning_effort
        self.task_type = task_type
        self.calls = 0

    def classify(self, context):
        self.calls += 1
        return ClassifierResult(
            tier=self.tier,
            reasoning_effort=self.reasoning_effort,
            confidence=self.confidence,
            task_type=self.task_type,
            reason="A stronger model is likely to improve task completion.",
        )


class BrokenClassifier:
    source = "cloud_llm"

    def classify(self, context):
        raise TimeoutError("classifier timed out")


def hybrid_route(prompt: str, classifier, **kwargs):
    config = default_config()
    config.routing.classifier.enabled = True
    return Router(config, classifier=classifier).route(
        RouteContext(session_id="test-session", latest_prompt=prompt, **kwargs)
    )


def test_public_classifier_default_is_gpt_luna():
    assert default_config().routing.classifier.model == "gpt-5.6-luna"


def test_luna_minimum_reasoning_is_xhigh_for_gpt_and_azure(monkeypatch):
    config = default_config()
    assert config.routing.classifier.reasoning_effort == "low"
    config.backends["gpt"].tiers["fast"].reasoning_effort = "low"
    gpt = Router(config).route(
        RouteContext(
            session_id="gpt-luna-floor",
            latest_prompt="@gpt @fast @low say hello",
            current_tier=Tier.NORMAL,
        )
    )

    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["azure"].tiers["fast"] = ModelTarget(
        model="dev-gpt-6-luna", reasoning_effort="low"
    )
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    azure = Router(config).route(
        RouteContext(
            session_id="azure-luna-floor",
            latest_prompt="@azure @fast @low say hello",
            current_tier=Tier.NORMAL,
        )
    )

    for decision in (gpt, azure):
        assert decision.reasoning_effort == "xhigh"
        assert decision.reasoning_effort_source == "model_floor"
        assert ReasonCode.MODEL_REASONING_FLOOR in decision.reason_codes
        assert decision.selection_receipt["policy"]["minimum_model_reasoning_effort"] == "xhigh"


def test_luna_reasoning_floor_does_not_change_other_models():
    config = default_config()
    config.backends["gpt"].tiers["fast"].model = "gpt-6-sol"
    config.backends["gpt"].tiers["fast"].reasoning_effort = "low"
    decision = Router(config).route(
        RouteContext(
            session_id="sol-no-luna-floor",
            latest_prompt="@gpt @fast @low say hello",
            current_tier=Tier.NORMAL,
        )
    )

    assert decision.model == "gpt-6-sol"
    assert decision.reasoning_effort == "low"
    assert decision.reasoning_effort_source == "manual"
    assert ReasonCode.MODEL_REASONING_FLOOR not in decision.reason_codes


def test_hybrid_uses_llm_for_ambiguous_prompt():
    classifier = FakeClassifier()
    decision = hybrid_route("Please handle this", classifier, current_tier=Tier.NORMAL)

    assert decision.tier is Tier.SMART
    assert decision.classification_source == "cloud_llm"
    assert decision.classifier_confidence == 0.84
    assert decision.classifier_task_type == "implementation"
    assert decision.classifier_reasoning_effort == "high"
    assert decision.reasoning_effort == "high"
    assert decision.reasoning_effort_source == "classifier"
    assert len(decision.classifier_reason_hash or "") == 64
    assert ReasonCode.LLM_CLASSIFIER in decision.reason_codes
    assert len(decision.selection_receipt_hash or "") == 64
    assert decision.selection_receipt["classifier"]["model"] == "gpt-5.6-luna"
    candidates = decision.selection_receipt["candidates"]
    assert next(item for item in candidates if item["tier"] == "max")["eligible"] is False


@pytest.mark.parametrize(
    ("tier", "target_effort", "classifier_effort"),
    [(Tier.FAST, "medium", "low"), (Tier.NORMAL, "xhigh", "low"),
     (Tier.SMART, "max", "high"), (Tier.MAX, "max", "xhigh")],
)
def test_tier_default_policy_preserves_operator_effort(
    tier, target_effort, classifier_effort, monkeypatch
):
    config = default_config()
    config.routing.reasoning_effort_policy = "tier_default"
    config.routing.mode = "llm"
    config.routing.classifier.enabled = True
    config.routing.fast_quality_floor = False
    config.routing.switching.upgrade_confidence = 0
    config.routing.switching.downgrade_confidence = 0
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["azure"].tiers[str(tier)] = ModelTarget(
        model="gpt-6.1-terra", reasoning_effort=target_effort
    )
    config.routing.backend_by_tier = {str(t): "azure" for t in Tier}
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    classifier = FakeClassifier(tier=tier, confidence=1, reasoning_effort=classifier_effort)
    decision = Router(config, classifier=classifier).route(
        RouteContext(session_id="tier-default", latest_prompt="Please handle this",
                     current_tier=tier)
    )
    assert decision.tier == tier
    assert decision.reasoning_effort == target_effort
    assert decision.reasoning_effort_source == "tier_default"
    assert decision.classifier_reasoning_effort == classifier_effort
    assert decision.selection_receipt["policy"]["reasoning_effort_policy"] == "tier_default"


def test_tier_default_policy_keeps_explicit_effort_and_model_minimum():
    config = default_config()
    config.routing.reasoning_effort_policy = "tier_default"
    config.backends["gpt"].tiers["normal"] = ModelTarget(
        model="gpt-6.1-sol", reasoning_effort="max"
    )
    explicit = Router(config).route(RouteContext(
        session_id="explicit", latest_prompt="@normal @low Please handle this"
    ))
    assert explicit.reasoning_effort == "low"
    assert explicit.reasoning_effort_source == "manual"
    config.backends["gpt"].tiers["normal"].model = "gpt-6-luna"
    floored = Router(config).route(RouteContext(
        session_id="minimum", latest_prompt="@normal @low Please handle this"
    ))
    assert floored.reasoning_effort == "xhigh"
    assert floored.reasoning_effort_source == "model_floor"


def test_max_effort_remains_stronger_than_xhigh_in_adaptive_inheritance():
    from agentroute.router import _stronger_reasoning_effort

    assert _stronger_reasoning_effort("max", "xhigh") == "max"


def test_hybrid_skips_llm_for_high_confidence_rule():
    classifier = FakeClassifier()
    decision = hybrid_route("any outstanding commits?", classifier, current_tier=Tier.NORMAL)

    assert decision.tier is Tier.FAST
    assert classifier.calls == 0
    assert decision.classification_source == "heuristic"


def test_hybrid_never_sends_credential_shaped_prompt_to_llm():
    classifier = FakeClassifier(tier=Tier.FAST)
    decision = hybrid_route(
        "service api key: abcdefghijklmnop1234", classifier, current_tier=Tier.NORMAL
    )

    assert decision.tier is Tier.SMART
    assert classifier.calls == 0
    assert decision.classification_source == "heuristic_sensitive"


def test_hybrid_never_sends_credential_from_assistant_context_to_llm():
    classifier = FakeClassifier(tier=Tier.FAST)
    decision = hybrid_route(
        "Please handle this",
        classifier,
        current_tier=Tier.NORMAL,
        task_definition="Use api key: abcdefghijklmnop1234 to finish the task.",
    )

    assert classifier.calls == 0
    assert decision.classification_source == "heuristic_sensitive"


def test_hybrid_fails_back_to_heuristic():
    classifier = BrokenClassifier()
    decision = hybrid_route("Please handle this", classifier, current_tier=Tier.NORMAL)

    assert decision.tier is Tier.NORMAL
    assert decision.classification_source == "heuristic_fallback"
    assert decision.classifier_status == "error"
    assert decision.classifier_error_type == "TimeoutError"
    assert decision.selection_receipt["classifier"]["model"] == "gpt-5.6-luna"
    assert ReasonCode.CLASSIFIER_FALLBACK in decision.reason_codes


@pytest.mark.parametrize("source", ["local_jev", "cloud_jev"])
def test_low_confidence_jev_uses_local_llm_fallback_and_audits_both_steps(source):
    config = default_config()
    config.routing.classifier.enabled = True
    config.routing.classifier.engine = "jev"
    config.routing.mode = "llm"
    config.routing.classifier.jev_shadow.acceptance_threshold = 0.55
    decision = Router(
        config,
        classifier=FakeClassifier(
            tier=Tier.SMART,
            confidence=0.20,
            reasoning_effort="high",
            task_type="debugging",
            source=source,
        ),
        fallback_classifier=FakeClassifier(
            tier=Tier.SMART,
            confidence=0.84,
            reasoning_effort="high",
            task_type="debugging",
            source="local_llm",
        ),
    ).route(RouteContext(session_id="test-session", latest_prompt="Please handle this"))

    assert decision.tier is Tier.SMART
    assert decision.reasoning_effort == "high"
    assert decision.reasoning_effort_source == "classifier"
    assert decision.classification_source == "local_llm_fallback"
    assert decision.classifier_confidence == 0.84
    assert decision.classifier_task_type == "debugging"
    assert ReasonCode.JEV_LOW_CONFIDENCE in decision.reason_codes
    assert ReasonCode.LLM_CLASSIFIER in decision.reason_codes
    assert decision.selection_receipt["classifier"]["status"] == "succeeded"
    assert decision.selection_receipt["jev_first_pass"]["tier_signals"] == {}


def test_high_confidence_fast_rule_bypasses_jev():
    config = default_config()
    config.routing.classifier.enabled = True
    config.routing.classifier.engine = "jev"
    config.routing.mode = "llm"
    classifier = FakeClassifier(source="local_jev")

    decision = Router(config, classifier=classifier).route(
        RouteContext(session_id="test-session", latest_prompt="is it working?")
    )

    assert decision.tier is Tier.FAST
    assert decision.classification_source == "heuristic"
    assert classifier.calls == 0


def test_confirmation_with_appended_question_uses_previous_task():
    decision = hybrid_route(
        "ok do it. should it run locally?",
        FakeClassifier(),
        current_tier=Tier.NORMAL,
        task_definition="Implement a multi-step model-routing architecture end to end.",
    )

    assert decision.tier is Tier.SMART
    assert decision.task_context_used
    assert ReasonCode.TASK_DEFINITION_INHERITANCE in decision.reason_codes


def test_mechanical_task_downgrades_to_fast():
    decision = route("Rename the label and fix the typo", current_tier=Tier.NORMAL)

    assert decision.tier is Tier.FAST
    assert decision.model == "gpt-6-luna"
    assert ReasonCode.MECHANICAL_TASK in decision.reason_codes


def test_reasoning_effort_prefix_preserves_tier_and_is_audited():
    decision = route("@ultra rename the label", current_tier=Tier.NORMAL)

    assert decision.tier is Tier.FAST
    assert decision.reasoning_effort == "ultra"
    assert decision.requested_reasoning_effort == "ultra"
    assert ReasonCode.REASONING_EFFORT_OVERRIDE in decision.reason_codes
    assert decision.selection_receipt["policy"]["reasoning_effort_override"] == "ultra"


def test_interrupted_turn_inherits_route_before_reclassifying_correction(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["azure"].tiers["max"] = ModelTarget(
        model="azure-special-max", reasoning_effort="high"
    )
    config.routing.backend_by_tier["max"] = "azure"

    decision = Router(config).route(
        RouteContext(
            session_id="interrupted-correction",
            latest_prompt="rename this variable",
            current_tier=Tier.FAST,
            previous_task_tier=Tier.MAX,
            previous_reasoning_effort="ultra",
            interrupted_turn_affinity=True,
            interrupted_backend="azure",
            interrupted_model="azure-special-max",
            interrupted_model_provider="agentroute-azure",
        )
    )

    assert decision.tier is Tier.MAX
    assert decision.backend == "azure"
    assert decision.reasoning_effort == "ultra"
    assert decision.classification_source == "interrupted_turn_affinity"
    assert ReasonCode.INTERRUPTED_TURN_AFFINITY in decision.reason_codes
    assert ReasonCode.MODEL_COMPATIBILITY_FALLBACK not in decision.reason_codes


def test_interrupted_turn_tags_override_only_named_settings(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"

    decision = Router(config).route(
        RouteContext(
            session_id="interrupted-manual-override",
            latest_prompt="@normal @low correct the route name",
            current_tier=Tier.SMART,
            previous_task_tier=Tier.SMART,
            previous_reasoning_effort="ultra",
            interrupted_turn_affinity=True,
            interrupted_backend="azure",
            interrupted_model="azure-special-smart",
            interrupted_model_provider="agentroute-azure",
        )
    )

    assert decision.tier is Tier.NORMAL
    assert decision.backend == "azure"
    assert decision.reasoning_effort == "low"
    assert decision.manual_override
    assert ReasonCode.INTERRUPTED_TURN_AFFINITY in decision.reason_codes


def test_auto_clears_interrupted_turn_affinity():
    decision = Router(default_config()).route(
        RouteContext(
            session_id="interrupted-auto-reset",
            latest_prompt="@auto rename this variable",
            current_tier=Tier.FAST,
            previous_task_tier=Tier.MAX,
            previous_reasoning_effort="ultra",
            interrupted_turn_affinity=True,
            interrupted_backend="azure",
            interrupted_model="azure-special-max",
            interrupted_model_provider="agentroute-azure",
        )
    )

    assert decision.tier is Tier.FAST
    assert decision.backend == "gpt"
    assert decision.reasoning_effort != "ultra"
    assert ReasonCode.INTERRUPTED_TURN_AFFINITY not in decision.reason_codes


def test_read_only_issue_comment_retrieval_routes_to_fast():
    decision = route(
        "pull the latest comment from the issue owner: "
        "https://github.com/example/project/issues/1226#issuecomment-5678199421",
        current_tier=Tier.FAST,
    )

    assert decision.tier is Tier.FAST
    assert decision.raw_score == -2
    assert ReasonCode.READ_ONLY_RETRIEVAL in decision.reason_codes


def test_simple_existing_context_question_routes_to_fast():
    decision = route("didn't we tell him how to do that already?", current_tier=Tier.NORMAL)

    assert decision.tier is Tier.FAST
    assert decision.raw_score == -1.5
    assert ReasonCode.SIMPLE_CONTEXT_QUESTION in decision.reason_codes


def test_read_only_status_routes_to_fast():
    decision = route("any outstanding commits?", current_tier=Tier.NORMAL)

    assert decision.tier is Tier.FAST
    assert decision.confidence >= 0.9
    assert ReasonCode.READ_ONLY_STATUS in decision.reason_codes


def test_resolved_status_question_routes_to_fast():
    decision = route("is the api key issue solved?", current_tier=Tier.NORMAL)

    assert decision.tier is Tier.FAST
    assert ReasonCode.READ_ONLY_STATUS in decision.reason_codes


def test_credential_value_has_smart_risk_floor():
    decision = route("service api key: abcdefghijklmnop1234", current_tier=Tier.FAST)

    assert decision.tier >= Tier.SMART
    assert decision.confidence >= 0.9
    assert ReasonCode.CREDENTIAL_EXPOSURE in decision.reason_codes


def test_operational_incident_has_smart_risk_floor():
    decision = route("why is the comms runtime still flapping?", current_tier=Tier.NORMAL)

    assert decision.tier >= Tier.SMART
    assert ReasonCode.OPERATIONAL_INCIDENT in decision.reason_codes


def test_retrieval_wording_does_not_lower_risky_analysis():
    decision = route(
        "Open this issue and redesign the authentication architecture",
        current_tier=Tier.NORMAL,
    )

    assert decision.tier >= Tier.SMART


def test_confidence_uses_the_actual_max_boundary():
    assert confidence_for(5.5, Tier.MAX, 1) == 0.62


def test_architecture_and_migration_proposes_max_with_safe_fallback():
    decision = route(
        "Redesign the architecture for a zero-downtime database migration",
        current_tier=Tier.NORMAL,
    )

    assert decision.proposed_tier is Tier.MAX
    assert decision.tier is Tier.SMART
    assert decision.model == "gpt-6.2-sol"


def test_security_has_smart_risk_floor():
    decision = route("Fix this authentication permission", current_tier=Tier.NORMAL)

    assert decision.tier >= Tier.SMART


def test_confirmation_inherits_previous_task_tier():
    decision = route(
        "go ahead",
        current_tier=Tier.NORMAL,
        previous_task_tier=Tier.SMART,
    )

    assert decision.tier is Tier.SMART
    assert decision.inherited
    assert ReasonCode.PREVIOUS_TASK_INHERITANCE in decision.reason_codes


def test_bounded_slack_reply_routes_normal_without_inheriting_completed_work():
    config = default_config()
    config.routing.classifier.enabled = True
    classifier = FakeClassifier(
        tier=Tier.NORMAL, confidence=0.95, reasoning_effort="medium", task_type="communication"
    )
    decision = Router(config, classifier=classifier).route(
        RouteContext(
            session_id="reply",
            latest_prompt="reply to the project owner in the Slack thread",
            current_tier=Tier.SMART,
            previous_task_tier=Tier.SMART,
            task_definition="Implemented and merged a complex cross-repository production fix.",
        )
    )

    assert decision.tier is Tier.NORMAL
    assert decision.reasoning_effort == "xhigh"
    assert decision.reasoning_effort_source == "model_floor"
    assert ReasonCode.MODEL_REASONING_FLOOR in decision.reason_codes
    assert classifier.calls == 1
    assert ReasonCode.BOUNDED_COMMUNICATION in decision.reason_codes


def test_classifier_fast_is_floored_for_judgment_work():
    decision = hybrid_route(
        "write the project update",
        FakeClassifier(tier=Tier.FAST, reasoning_effort="medium", task_type="communication"),
        current_tier=Tier.NORMAL,
    )

    assert decision.tier is Tier.NORMAL
    assert decision.reasoning_effort == "xhigh"
    assert decision.reasoning_effort_source == "model_floor"
    assert ReasonCode.MODEL_REASONING_FLOOR in decision.reason_codes
    assert ReasonCode.FAST_QUALITY_FLOOR in decision.reason_codes


def test_classifier_fast_remains_available_for_exact_retrieval():
    decision = hybrid_route(
        "find this exact identifier",
        FakeClassifier(
            tier=Tier.FAST, confidence=0.95, reasoning_effort="low", task_type="retrieval"
        ),
        current_tier=Tier.NORMAL,
    )

    assert decision.tier is Tier.FAST
    assert decision.reasoning_effort == "xhigh"
    assert decision.reasoning_effort_source == "model_floor"
    assert ReasonCode.FAST_QUALITY_FLOOR not in decision.reason_codes
    assert ReasonCode.MODEL_REASONING_FLOOR in decision.reason_codes


def test_continuation_preserves_previous_tier_floor():
    decision = hybrid_route(
        "continue",
        FakeClassifier(tier=Tier.FAST, reasoning_effort="low", task_type="acknowledgment"),
        current_tier=Tier.SMART,
        previous_task_tier=Tier.SMART,
        previous_reasoning_effort="xhigh",
        task_definition="Implement and verify the cross-provider routing architecture.",
    )

    assert decision.tier is Tier.SMART
    assert decision.reasoning_effort == "xhigh"
    assert ReasonCode.CONTINUATION_CAPABILITY_FLOOR in decision.reason_codes


def test_confirmation_uses_assistant_defined_task_scope():
    decision = route(
        "ok do it",
        current_tier=Tier.NORMAL,
        previous_task_tier=Tier.NORMAL,
        task_definition=(
            "Redesign the authentication architecture and execute a zero-downtime migration."
        ),
    )

    assert decision.proposed_tier is Tier.MAX
    assert decision.tier is Tier.SMART
    assert decision.task_context_used
    assert ReasonCode.TASK_DEFINITION_INHERITANCE in decision.reason_codes
    assert ReasonCode.MODEL_COMPATIBILITY_FALLBACK in decision.reason_codes


def test_user_confirmation_approves_agent_model_request():
    decision = route(
        "ok do it",
        current_tier=Tier.NORMAL,
        previous_task_tier=Tier.NORMAL,
        task_definition="This routine task needs a stronger review.",
        agent_requested_tier=Tier.SMART,
        agent_request_reason_hash="a" * 64,
    )

    assert decision.tier is Tier.SMART
    assert decision.confidence == 0.99
    assert decision.agent_requested_tier is Tier.SMART
    assert ReasonCode.AGENT_ESCALATION in decision.reason_codes


def test_risk_floor_can_override_approved_agent_downgrade():
    decision = route(
        "ok",
        current_tier=Tier.SMART,
        task_definition="service api key: abcdefghijklmnop1234",
        agent_requested_tier=Tier.FAST,
    )

    assert decision.tier is Tier.SMART
    assert decision.risk_floor_applied
    assert ReasonCode.AGENT_ESCALATION in decision.reason_codes


def test_manual_max_still_honors_explicit_escape_hatch():
    decision = route("@max do the task", current_tier=Tier.SMART)

    assert decision.tier is Tier.MAX
    assert ReasonCode.MODEL_COMPATIBILITY_FALLBACK not in decision.reason_codes


def test_switched_compares_with_previous_selected_route():
    decision = route(
        "debug why does this fail",
        current_tier=Tier.FAST,
        previous_task_tier=Tier.NORMAL,
    )

    assert decision.tier is Tier.NORMAL
    assert not decision.switched


def test_manual_override_bypasses_automatic_risk_floor():
    decision = route("@fast review this cryptography code", current_tier=Tier.MAX)

    assert decision.tier is Tier.FAST
    assert decision.confidence == 1
    assert decision.manual_override


def test_policy_max_tier_still_caps_manual_override():
    config = default_config()
    config.policy.max_tier = "smart"
    decision = Router(config).route(
        RouteContext(session_id="test-session", latest_prompt="@max do it")
    )

    assert decision.tier is Tier.SMART
    assert ReasonCode.QUOTA_LIMIT in decision.reason_codes


def test_explicit_deepseek_backend_selects_its_model_and_provider(monkeypatch):
    config = default_config()
    config.backends["deepseek"].enabled = True
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    decision = Router(config).route(
        RouteContext(
            session_id="test-session",
            latest_prompt="@deepseek @smart investigate this failure",
            current_tier=Tier.NORMAL,
        )
    )

    assert decision.backend == "deepseek"
    assert decision.model_provider == "agentroute-deepseek"
    assert decision.model == "deepseek-flash"
    assert ReasonCode.BACKEND_OVERRIDE in decision.reason_codes


def test_explicit_custom_backend_selects_its_model_and_provider():
    config = default_config()
    config.backends["ollama"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="agentroute-ollama",
        display_name="Local Ollama",
        base_url="http://127.0.0.1:11434/v1",
        tool_compatibility="functions_and_apply_patch",
        tiers={
            "fast": ModelTarget(model="qwen3-coder", reasoning_effort="low"),
            "normal": ModelTarget(model="qwen3-coder", reasoning_effort="medium"),
            "smart": ModelTarget(model="qwen3-coder", reasoning_effort="high"),
            "max": ModelTarget(model="qwen3-coder", reasoning_effort="high"),
        },
    )

    decision = Router(config).route(
        RouteContext(
            session_id="test-session",
            latest_prompt="@ollama @smart investigate this failure",
            current_tier=Tier.NORMAL,
        )
    )

    assert decision.backend == "ollama"
    assert decision.model_provider == "agentroute-ollama"
    assert decision.model == "qwen3-coder"
    assert ReasonCode.BACKEND_OVERRIDE in decision.reason_codes


def test_sticky_backend_keeps_provider_while_tier_can_change(monkeypatch):
    config = default_config()
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    decision = Router(config).route(
        RouteContext(
            session_id="test-session",
            latest_prompt="any outstanding commits?",
            sticky_backend="azure",
            current_tier=Tier.SMART,
        )
    )

    assert decision.tier is Tier.FAST
    assert decision.backend == "azure"
    assert decision.model_provider == "agentroute-azure"
    assert decision.sticky_backend == "azure"
    assert ReasonCode.SESSION_AFFINITY in decision.reason_codes


def test_disabled_backend_fails_visibly_to_gpt():
    decision = route("@azure rename the label", current_tier=Tier.NORMAL)

    assert decision.backend == "gpt"
    assert decision.model_provider == "openai"
    assert ReasonCode.BACKEND_FALLBACK in decision.reason_codes


def test_backend_missing_credential_fails_visibly_to_gpt(tmp_path, monkeypatch):
    config = default_config()
    config.backends["deepseek"].enabled = True
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("AGENTROUTE_CREDENTIALS_FILE", str(tmp_path / "missing-credentials.env"))

    decision = Router(config).route(
        RouteContext(
            session_id="test-session",
            latest_prompt="@deepseek @smart investigate this failure",
        )
    )

    assert decision.backend == "gpt"
    assert decision.model_provider == "openai"
    assert ReasonCode.BACKEND_FALLBACK in decision.reason_codes


def test_hosted_jev_route_records_source_latency_usage_and_reason():
    config = default_config()
    config.routing.classifier.enabled = True
    config.routing.classifier.engine = "jev"
    config.routing.mode = "llm"
    classifier = FakeClassifier(source="cloud_jev")
    classifier.last_latency_ms = 450.0
    classifier.last_usage = {"input_tokens": 736, "output_tokens": 254}
    decision = Router(config, classifier=classifier).route(
        RouteContext(
            session_id="hosted-test",
            latest_prompt="Implement a robust parser for nested records.",
        )
    )
    assert decision.classification_source == "cloud_jev"
    assert ReasonCode.JEV_CLASSIFIER in decision.reason_codes
    assert decision.classifier_latency_ms == 450.0
    assert decision.classifier_usage == {"input_tokens": 736, "output_tokens": 254}
    assert decision.selection_receipt["classifier"]["status"] == "succeeded"


def test_typesafe_key_in_prompt_stays_out_of_hosted_classifier():
    config = default_config()
    config.routing.classifier.engine = "jev"
    config.routing.classifier.enabled = True
    config.routing.mode = "llm"
    classifier = FakeClassifier(source="cloud_jev")
    key = "apikey_" + "a" * 32 + "_" + "b" * 64
    decision = Router(config, classifier=classifier).route(
        RouteContext(
            session_id="s",
            latest_prompt=f"Configure classification using {key}",
        )
    )
    assert classifier.calls == 0
    assert decision.classification_source == "heuristic_sensitive"


@pytest.mark.parametrize(
    "tag,model,effort",
    [
        ("@claude @fast", "claude-haiku-5-5", "low"),
        ("@claude @normal", "claude-sonnet-5-5", "medium"),
        ("@claude @smart", "claude-sonnet-5-5", "high"),
        ("@claude @max", "claude-fable-5-2", "high"),
        ("@fable @fast", "claude-fable-5-2", "high"),
        ("@fable @max", "claude-fable-5-2", "high"),
        ("@fable @max @ultra", "claude-fable-5-2", "ultra"),
        ("@claude @normal @none", "claude-sonnet-5-5", "low"),
    ],
)
def test_claude_updated_routes(tag, model, effort):
    from agentroute.providers import ensure_claude_bridge_backend

    config = default_config()
    ensure_claude_bridge_backend(config, 8090)
    decision = Router(config).route(
        RouteContext(session_id="claude-new", latest_prompt=f"{tag} hello")
    )
    assert decision.model == model
    assert decision.reasoning_effort == effort
    assert decision.backend == ("fable" if "@fable" in tag else "claude")


def test_fable_is_only_selected_from_the_automatic_max_tier():
    from agentroute.providers import ensure_claude_bridge_backend

    config = default_config()
    ensure_claude_bridge_backend(config, 8090)
    config.routing.backend_by_tier = {tier: "claude" for tier in ("fast", "normal", "smart", "max")}
    for tier in ORDINARY_TIERS:
        result = Router(config).route(
            RouteContext(session_id="automatic", latest_prompt=f"@{tier} hello")
        )
        assert result.backend == "claude"
        assert result.model != "claude-fable-5-1"
        if tier is Tier.MAX:
            assert result.model == "claude-fable-5-2"
        else:
            assert not result.model.startswith("claude-fable")


@pytest.mark.parametrize("risk", ["auth", "security", "database_migration", "production"])
def test_claude_risk_floor_uses_fable_without_changing_gpt(risk):
    from agentroute.providers import ensure_claude_bridge_backend

    config = default_config()
    ensure_claude_bridge_backend(config, 8090)
    config.routing.classifier.enabled = True
    for backend, expected in [("claude", Tier.MAX), ("gpt", Tier.SMART)]:
        result = Router(config, classifier=FakeClassifier(tier=Tier.NORMAL)).route(
            RouteContext(
                session_id="risk",
                latest_prompt=f"@{backend} implement this change",
                task_risk_flags=[risk],
            )
        )
        assert result.tier == expected
        if backend == "claude":
            assert result.model == "claude-fable-5-2"
    manual = Router(config).route(
        RouteContext(
            session_id="manual", latest_prompt="@claude @normal implement", task_risk_flags=[risk]
        )
    )
    assert manual.tier == Tier.NORMAL


def _bump_route(prompt, *, confidence, task_type, tier=Tier.NORMAL, enabled=True, **kwargs):
    config = default_config()
    config.routing.classifier.enabled = True
    config.routing.switching.upgrade_confidence = 0
    config.routing.uncertainty_bump.enabled = enabled
    classifier = FakeClassifier(tier=tier, confidence=confidence, task_type=task_type)
    return Router(config, classifier=classifier).route(
        RouteContext(
            session_id="uncertainty-bump", latest_prompt=prompt, current_tier=tier, **kwargs
        )
    )


def test_uncertainty_bump_is_off_by_default():
    assert default_config().routing.uncertainty_bump.enabled is False
    decision = _bump_route(
        "implement the change", confidence=0.6, task_type="implementation", enabled=False
    )
    assert decision.tier is Tier.NORMAL
    assert ReasonCode.UNCERTAINTY_BUMP not in decision.reason_codes


def test_uncertain_consequential_work_goes_one_tier_up():
    decision = _bump_route("implement the change", confidence=0.6, task_type="implementation")
    assert decision.tier is Tier.SMART
    assert ReasonCode.UNCERTAINTY_BUMP in decision.reason_codes


def test_confident_or_low_stakes_turns_are_not_bumped():
    confident = _bump_route("implement the change", confidence=0.9, task_type="implementation")
    assert confident.tier is Tier.NORMAL
    chat = _bump_route("what is the status", confidence=0.6, task_type="status")
    assert chat.tier is Tier.NORMAL
    assert ReasonCode.UNCERTAINTY_BUMP not in chat.reason_codes


def test_uncertainty_bump_never_exceeds_configured_ceiling():
    decision = _bump_route(
        "implement the change", confidence=0.6, task_type="implementation", tier=Tier.SMART
    )
    assert decision.tier is Tier.SMART
    assert ReasonCode.UNCERTAINTY_BUMP not in decision.reason_codes


def test_learned_floor_starts_a_repeatedly_corrected_task_type_higher():
    config = default_config()
    config.routing.classifier.enabled = True
    config.routing.switching.upgrade_confidence = 0
    classifier = FakeClassifier(tier=Tier.NORMAL, confidence=0.95, task_type="debugging")
    decision = Router(config, classifier=classifier).route(
        RouteContext(
            session_id="learned",
            latest_prompt="find why the job fails",
            current_tier=Tier.NORMAL,
            learned_task_floors={"debugging": "smart"},
        )
    )
    assert decision.tier is Tier.SMART
    assert ReasonCode.LEARNED_FLOOR in decision.reason_codes


def test_learned_floor_ignores_other_task_types_and_manual_choices():
    config = default_config()
    config.routing.classifier.enabled = True
    classifier = FakeClassifier(tier=Tier.NORMAL, confidence=0.95, task_type="communication")
    other = Router(config, classifier=classifier).route(
        RouteContext(
            session_id="learned-other",
            latest_prompt="write the update",
            current_tier=Tier.NORMAL,
            learned_task_floors={"debugging": "smart"},
        )
    )
    assert other.tier is Tier.NORMAL
    manual = Router(config).route(
        RouteContext(
            session_id="learned-manual",
            latest_prompt="@normal find why the job fails",
            learned_task_floors={"debugging": "smart"},
        )
    )
    assert manual.tier is Tier.NORMAL
