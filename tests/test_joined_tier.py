import hashlib

import pytest

from agentroute.config import default_config
from agentroute.model_selection import DirectModelError
from agentroute.models import ReasonCode, RouteContext, Tier
from agentroute.router import Router
from agentroute.signals import model_route_overrides, prompt_override


@pytest.mark.parametrize("tier", ["fast", "normal", "smart", "max"])
@pytest.mark.parametrize("question", ["is it ready?", "IS this valid", "Is that correct?"])
def test_joined_question_keeps_the_verb_and_other_selectors(tier, question):
    joined = f"@{tier.upper()}{question}"
    assert prompt_override(joined) == (tier, question)
    assert model_route_overrides(f" @high @azure {joined}", {"azure"}) == (
        tier, "azure", "high", None, None, question
    )


@pytest.mark.parametrize(
    "prompt",
    [
        "@smartish it works",
        "@smartis ready?",
        "@smartis item two",
        "@smartis it-support",
        "@smartis\nit works",
        "@maxis, is it ready?",
        "mention @smartis it ready?",
        "@yolois it ready?",
        "@autois that correct?",
        "@azureis this valid?",
    ],
)
def test_joined_question_does_not_relax_other_prefixes(prompt):
    assert prompt_override(prompt) == (None, prompt)
    assert model_route_overrides(prompt) == (None, None, None, None, None, prompt)


def test_configured_source_wins_over_joined_tier():
    assert model_route_overrides("@MAXIS it works", {"maxis"}) == (
        None, "maxis", None, None, None, "it works"
    )


def test_joined_question_still_rejects_duplicate_tiers():
    with pytest.raises(DirectModelError, match="one tier"):
        model_route_overrides("@normal @smartis this valid?")


def test_joined_question_uses_manual_routing_and_original_prompt_hash():
    prompt = "@smartis it ready?"
    config = default_config()
    config.routing.classifier.enabled = False
    decision = Router(config).route(RouteContext(session_id="example", latest_prompt=prompt))
    assert decision.tier == Tier.SMART
    assert decision.manual_override
    assert ReasonCode.MANUAL_OVERRIDE in decision.reason_codes
    assert decision.prompt_hash == hashlib.sha256(prompt.encode()).hexdigest()
