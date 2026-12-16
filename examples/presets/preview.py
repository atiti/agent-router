"""Run one fictional checkout incident through two local routing policies."""

from pathlib import Path

import yaml

from agentroute.config import SwitchingConfig, default_config
from agentroute.models import RouteContext
from agentroute.router import Router

BUG = "Debug the checkout race condition."
FOLLOW_UP = "Check the refund status. Draft a reply."


def compare(preset: str) -> None:
    path = Path(__file__).with_name(f"{preset}.yaml")
    overlay = yaml.safe_load(path.read_text(encoding="utf-8"))
    config = default_config()
    config.routing.mode = "heuristic"
    config.routing.classifier.enabled = False
    config.routing.switching = SwitchingConfig.model_validate(
        overlay["routing"]["switching"], extra="forbid"
    )
    router = Router(config)
    bug = router.route(RouteContext(session_id="checkout", latest_prompt=BUG))
    reply = router.route(
        RouteContext(session_id="checkout", latest_prompt=FOLLOW_UP, current_tier=bug.tier)
    )
    print(f"{preset.title():<14}{bug.tier.name:<14}{reply.tier.name}")


if __name__ == "__main__":
    print(f"1. {BUG}\n2. {FOLLOW_UP}\n")
    print("Preset        Debug         Status update")
    compare("developer")
    compare("business")
