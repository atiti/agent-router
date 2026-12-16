"""Check the two illustrated examples against the local router."""

import runpy
from pathlib import Path
from xml.etree import ElementTree

import yaml

from agentroute.config import ModelTarget, default_config
from agentroute.grok_bridge import ensure_backend as ensure_grok_backend
from agentroute.models import ReasonCode, RouteContext, Tier
from agentroute.providers import ensure_claude_bridge_backend
from agentroute.router import Router

ROOT = Path(__file__).resolve().parents[1]


def test_demo_matches_local_router(capsys):
    runpy.run_path(str(ROOT / "examples/presets/preview.py"), run_name="__main__")
    output = [line.split() for line in capsys.readouterr().out.splitlines() if line]

    image = ElementTree.parse(ROOT / "assets/terminal-demo.svg")
    lines = [
        "".join(node.itertext()).split()
        for node in image.iter("{http://www.w3.org/2000/svg}text")
    ]
    command = "uv run --locked examples/presets/preview.py".split()
    assert lines[lines.index(command) + 1:] == output
    assert output[-2:] == [["Developer", "SMART", "SMART"], ["Business", "SMART", "FAST"]]


def test_checkout_tiers_match_guide(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr("agentroute.provider_selection.local_bridge_ready", lambda *_: True)
    config = default_config()
    config.routing.classifier.enabled = False
    config.backends["deepseek"].enabled = True
    ensure_claude_bridge_backend(config, 8090)
    ensure_grok_backend(config)

    guide = (ROOT / "docs/routing.md").read_text(encoding="utf-8")
    example = guide.split("### Recreate the checkout example")[1].split("\n## ")[0]
    overrides = yaml.safe_load(example.split("```yaml\n")[1].split("```")[0])
    for name, backend in overrides["backends"].items():
        for tier, target in backend["tiers"].items():
            config.backends[name].tiers[tier] = ModelTarget.model_validate(target)

    chart = ElementTree.parse(ROOT / "assets/routing-tiers.svg")
    rows = chart.findall(".//{*}text[@class='prompt']/..")
    for tier, row in zip(Tier, rows, strict=True):
        assert row.findtext("{*}text[@class='tier']") == tier.name
        prompt = "".join(row.find("{*}text[@class='prompt']").itertext())
        assert f'agentroute test "{prompt}"' in example
        context = RouteContext(session_id="checkout", latest_prompt=prompt)
        if tier == Tier.YOLO:
            assert ReasonCode.YOLO_BLOCKED in Router(config).route(context).reason_codes
            config.policy.max_tier = "yolo"
        decision = Router(config).route(context)
        assert ReasonCode.YOLO_BLOCKED not in decision.reason_codes
        assert decision.tier == tier
        assert row.findtext("{*}text[@class='model']") == f"→ {decision.model}"
        assert f"`{decision.model}` | `{decision.reasoning_effort}`" in example
