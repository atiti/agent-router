import json
import plistlib

import pytest

from agentroute.bridge_service import BridgeHealth
from agentroute.config import (
    ExecutionBackendConfig,
    ModelCapabilities,
    ModelTarget,
    default_config,
    save_config,
)
from agentroute.doctor import (
    EXPECTED_RUNTIME_REVISION,
    _account_models_check,
    _context_windows_check,
    _desktop_check,
    _effective_model_catalog,
    run_doctor,
)
from agentroute.install import hook_command
from agentroute.providers import ensure_claude_bridge_backend


def test_doctor_validates_local_runtime_hooks_and_audit(tmp_path, monkeypatch):
    home = tmp_path / ".agentroute"
    codex_home = tmp_path / ".codex"
    (home / "bin").mkdir(parents=True)
    codex_home.mkdir()
    binary = home / "bin" / "codex-bin"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    (home / "build-id").write_text(f"commit-{EXPECTED_RUNTIME_REVISION}\n", encoding="utf-8")
    monkeypatch.setenv("AGENTROUTE_HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr("agentroute.doctor.Path.home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("agentroute.doctor.platform.system", lambda: "Linux")
    config = default_config()
    config.enabled = True
    save_config(config)
    hooks = {
        "hooks": {
            "UserPromptSubmit": [
                {"hooks": [{"command": hook_command("user-prompt-submit")}]}
            ],
            "Stop": [{"hooks": [{"command": hook_command("stop")}]}],
            "SubagentStop": [{"hooks": [{"command": hook_command("stop")}]}],
            "Interrupt": [{"hooks": [{"command": hook_command("interrupt")}]}],
        }
    }
    (codex_home / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")

    checks = run_doctor(config)
    by_name = {check.name: check for check in checks}

    assert by_name["runtime"].status == "pass"
    assert by_name["hooks"].status == "pass"
    assert by_name["audit-db"].status == "pass"
    assert not [check for check in checks if check.status == "fail"]


def test_doctor_requires_commands_under_each_exact_hook_event(tmp_path, monkeypatch):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr("agentroute.doctor.Path.home", classmethod(lambda cls: tmp_path))
    hooks = {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {"command": hook_command("user-prompt-submit")},
                        {"command": hook_command("stop")},
                    ]
                }
            ],
            "Stop": [{"hooks": [{"command": hook_command("stop")}]}],
            "Interrupt": [{"hooks": [{"command": hook_command("interrupt")}]}],
        }
    }
    (codex_home / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")

    from agentroute.doctor import _hooks_check

    check = _hooks_check()

    assert check.status == "fail"
    assert check.detail == "missing events: SubagentStop"


def test_doctor_warns_when_desktop_embeds_an_old_runtime(tmp_path, monkeypatch):
    destination = tmp_path / "ChatGPT-Routed.app"
    resources = destination / "Contents" / "Resources"
    resources.mkdir(parents=True)
    (resources / "codex-bin").write_text("old", encoding="utf-8")
    with (destination / "Contents" / "Info.plist").open("wb") as handle:
        plistlib.dump({"AgentRouteDesktopBuild": "provider-routing-v21"}, handle)

    check = _desktop_check(destination, "provider-routing-v26")

    assert check.status == "warn"
    assert "provider-routing-v21" in check.detail
    assert "provider-routing-v26" in check.detail


def _context_catalog(tmp_path, monkeypatch, models):
    catalog_path = tmp_path / "effective-models.json"
    catalog_path.write_text(json.dumps({"models": models}), encoding="utf-8")
    monkeypatch.setattr("agentroute.doctor.refresh_launch_catalog", lambda _config: catalog_path)


def _qwen_context_config():
    config = default_config()
    for backend in config.backends.values():
        backend.enabled = False
    model = "mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit"
    config.backends["qwen"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="agentroute-qwen",
        display_name="Qwen Local",
        base_url="http://127.0.0.1:8080/v1",
        tool_compatibility="full",
        tiers={"normal": ModelTarget(model=model)},
    )
    config.capabilities.models[model] = ModelCapabilities(
        context_window=32_768, tool_calling="full", reasoning=False, vision=False
    )
    return config, model


@pytest.mark.parametrize("maximum,expected_status", [(32_768, "warn"), (16_384, "fail")])
def test_doctor_uses_written_provider_window_and_preserves_catalog_maximum(
    tmp_path, monkeypatch, maximum, expected_status
):
    from agentroute.config import codex_home

    config, model = _qwen_context_config()
    _context_catalog(tmp_path, monkeypatch, [
        {"slug": model, "context_window": 16_384, "max_context_window": maximum},
    ])
    path = codex_home() / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[model_providers.agentroute-qwen]\n'
        f'capabilities = {{ context_windows = {{ "{model}" = 32768 }} }}\n'
    )
    check = _context_windows_check(config, {"qwen": True})
    assert check.status == expected_status
    assert "current 32,768" in check.detail
    assert "does not match configured" not in check.detail


def test_doctor_reports_configured_context_and_warns_when_backend_config_is_incomplete(
    tmp_path, monkeypatch
):
    config, model = _qwen_context_config()
    _context_catalog(
        tmp_path,
        monkeypatch,
        [{"slug": model, "context_window": 32_768, "max_context_window": 32_768}],
    )

    check = _context_windows_check(config, {"qwen": False})

    assert check.status == "warn"
    assert "32,768" in check.detail
    assert "backend configuration incomplete" in check.detail


def test_doctor_does_not_treat_external_provider_context_as_verified_when_online(
    tmp_path, monkeypatch
):
    config, model = _qwen_context_config()
    _context_catalog(
        tmp_path,
        monkeypatch,
        [{"slug": model, "context_window": 32_768, "max_context_window": 32_768}],
    )

    check = _context_windows_check(config, {"qwen": True})

    assert check.status == "warn"
    assert "configured locally, provider limit unverified" in check.detail


def test_doctor_fails_when_configured_context_exceeds_codex_model_maximum(tmp_path, monkeypatch):
    config = default_config()
    for name, backend in config.backends.items():
        backend.enabled = name == "gpt"
    model = "gpt-6.2-sol"
    config.capabilities.models[model].context_window = 1_050_000
    _context_catalog(
        tmp_path,
        monkeypatch,
        [{"slug": model, "context_window": 272_000, "max_context_window": 872_000}],
    )

    check = _context_windows_check(config)

    assert check.status == "fail"
    assert "configured 1,050,000 exceeds Codex maximum 872,000" in check.detail


def test_doctor_fails_when_routed_context_is_not_applied_to_launch_catalog(
    tmp_path, monkeypatch
):
    config = default_config()
    for name, backend in config.backends.items():
        backend.enabled = name == "azure"
    model = "dev-gpt-6.1-sol"
    config.backends["azure"].tiers["fast"].model = model
    config.pricing.aliases[model] = "gpt-6.1-sol"
    _context_catalog(
        tmp_path,
        monkeypatch,
        [{"slug": model, "context_window": 272_000, "max_context_window": 872_000}],
    )

    check = _context_windows_check(config)

    assert check.status == "fail"
    assert "effective Codex context 272,000 does not match configured 872,000" in check.detail


def test_doctor_fails_when_configured_model_is_missing_from_effective_catalog(
    tmp_path, monkeypatch
):
    config, model = _qwen_context_config()
    _context_catalog(tmp_path, monkeypatch, [])

    check = _context_windows_check(config)

    assert check.status == "fail"
    assert "configured 32,768 tokens, missing from effective Codex catalog" in check.detail


@pytest.mark.parametrize("applied,expected", [(16_384, "warn"), (32_768, "fail")])
def test_doctor_compares_target_override_with_independently_applied_window(
    tmp_path, monkeypatch, applied, expected
):
    from agentroute.config import codex_home

    config, model = _qwen_context_config()
    config.backends["qwen"].tiers["normal"].context_window = 16_384
    _context_catalog(tmp_path, monkeypatch, [
        {"slug": model, "context_window": 32_768, "max_context_window": 32_768},
    ])
    path = codex_home() / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[model_providers.agentroute-qwen]\n'
        f'capabilities = {{ context_windows = {{ "{model}" = {applied} }} }}\n'
    )

    check = _context_windows_check(config)

    assert check.status == expected
    assert "configured 16,384" in check.detail
    assert ("does not match configured" in check.detail) == (applied != 16_384)


def test_doctor_keeps_shared_account_maximum_out_of_external_provider_limits(
    tmp_path, monkeypatch
):
    from agentroute.config import codex_home

    config = default_config()
    model = "gpt-6.1-sol"
    for name, backend in config.backends.items():
        backend.enabled = name in {"gpt", "azure"}
    config.backends["gpt"].tiers = {"normal": ModelTarget(model=model)}
    config.backends["gpt"].models = {
        model: ModelTarget(model=model, context_window=872_000),
    }
    config.backends["gpt"].review_model = None
    config.capacity.active_profile = None
    config.backends["azure"].tiers = {
        "normal": ModelTarget(model=model, context_window=922_000),
    }
    config.backends["azure"].review_model = model
    config.capabilities.models[model].context_window = 922_000
    _context_catalog(tmp_path, monkeypatch, [
        {"slug": model, "context_window": 272_000, "max_context_window": 872_000},
    ])
    monkeypatch.setattr("agentroute.doctor._installed_codex_catalog", lambda: {
        "models": [{"slug": model, "context_window": 272_000, "max_context_window": 872_000}],
    })
    path = codex_home() / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[model_providers.agentroute-azure]\n'
        f'capabilities = {{ context_windows = {{ "{model}" = 922000 }} }}\n'
    )

    check = _context_windows_check(config)

    assert check.status == "warn"
    assert "exceeds" not in check.detail
    assert "gpt/gpt-6.1-sol: current 272,000, maximum 872,000, configured 872,000" in check.detail
    assert "azure/gpt-6.1-sol: current 922,000, maximum unknown" in check.detail
    assert "provider limit unverified" in check.detail


def test_doctor_checks_direct_only_models_and_active_account_overrides(tmp_path, monkeypatch):
    config = default_config()
    model = "gpt-6.1-sol"
    for name, backend in config.backends.items():
        backend.enabled = name == "gpt"
    config.backends["gpt"].tiers = {"normal": ModelTarget(model=model)}
    config.backends["gpt"].models = {
        model: ModelTarget(model=model, context_window=872_000),
    }
    config.backends["gpt"].review_model = None
    config.capacity.active_profile = "default"
    config.capacity.profiles["default"].models = {
        model: ModelTarget(model=model, context_window=500_000),
        "direct-only": ModelTarget(model="direct-only", context_window=64_000),
    }
    _context_catalog(tmp_path, monkeypatch, [
        {"slug": model, "context_window": 272_000, "max_context_window": 872_000},
        {"slug": "direct-only", "context_window": 32_000, "max_context_window": 32_000},
    ])

    check = _context_windows_check(config)

    assert check.status == "fail"
    assert "configured 64,000 exceeds Codex maximum 32,000" in check.detail
    assert "gpt/gpt-6.1-sol: current 272,000, maximum 872,000, configured 500,000" in check.detail


def test_doctor_keeps_subscription_and_api_windows_independent(tmp_path, monkeypatch):
    from agentroute.config import codex_home
    from agentroute.grok_bridge import ensure_backend
    from agentroute.providers import _provider_block

    config = default_config()
    for backend in config.backends.values():
        backend.enabled = False
    ensure_backend(config, credential_mode="api-key")
    ensure_backend(config, credential_mode="subscription")
    for name, window in (("grok", 256_000), ("grok-api", 500_000)):
        config.backends[name].review_model = "grok-4.7"
        config.backends[name].tiers = {
            "normal": ModelTarget(model="grok-4.7", context_window=window),
        }
    monkeypatch.setenv("AGENTROUTE_RUNTIME_BUILD_ID", "test-provider-routing-v63")
    _context_catalog(tmp_path, monkeypatch, [
        {"slug": "grok-4.7", "context_window": 500_000, "max_context_window": 500_000},
    ])
    path = codex_home() / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_provider_block(config, preserve_reasoning_compatibility=True))

    check = _context_windows_check(config)

    assert check.status == "warn"
    assert "grok/grok-4.7: current 256,000, maximum 500,000, configured 256,000" in check.detail
    assert "grok-api/grok-4.7: current 500,000, maximum 500,000, configured 500,000" in check.detail
    assert "does not match" not in check.detail


def test_doctor_reports_missing_review_only_limit_then_accepts_applied_limit(
    tmp_path, monkeypatch
):
    from agentroute.config import codex_home
    from agentroute.providers import _provider_block

    config, model = _qwen_context_config()
    config.backends["qwen"].review_model = "reviewer"
    config.capabilities.models["reviewer"] = ModelCapabilities(context_window=16_384)
    _context_catalog(tmp_path, monkeypatch, [
        {"slug": model, "context_window": 32_768, "max_context_window": 32_768},
        {"slug": "reviewer", "context_window": 32_768, "max_context_window": 32_768},
    ])

    assert _context_windows_check(config).status == "fail"
    assert "reviewer: effective Codex context 32,768 does not match configured 16,384" in (
        _context_windows_check(config).detail
    )

    monkeypatch.setenv("AGENTROUTE_RUNTIME_BUILD_ID", "test-provider-routing-v63")
    path = codex_home() / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_provider_block(config, preserve_reasoning_compatibility=True))

    assert _context_windows_check(config).status == "warn"


def test_doctor_rejects_conflicting_tier_contexts_for_one_model(tmp_path, monkeypatch):
    config, model = _qwen_context_config()
    config.backends["qwen"].tiers = {
        "fast": ModelTarget(model=model, context_window=16_384),
        "normal": ModelTarget(model=model, context_window=32_768),
    }
    _context_catalog(tmp_path, monkeypatch, [
        {"slug": model, "context_window": 32_768, "max_context_window": 32_768},
    ])

    check = _context_windows_check(config)

    assert check.status == "fail"
    assert "conflicting configured context windows 16,384, 32,768" in check.detail


@pytest.mark.parametrize("custom_catalog", [False, True])
def test_doctor_distinguishes_custom_catalog_maximum_from_admitted_account_maximum(
    tmp_path, monkeypatch, custom_catalog
):
    from agentroute.config import codex_home

    config, model = _qwen_context_config()
    payload = {
        "models": [{"slug": model, "context_window": 16_384, "max_context_window": 16_384}],
        "agentroute_account_models": [model],
    }
    catalog_path = tmp_path / "custom.json"
    catalog_path.write_text(json.dumps(payload))
    monkeypatch.setattr("agentroute.doctor.refresh_launch_catalog", lambda _config: catalog_path)
    monkeypatch.setattr("agentroute.doctor._installed_codex_catalog", lambda: {"models": []})
    config_file = codex_home() / "config.toml"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(
        (f'model_catalog_json = "{catalog_path}"\n' if custom_catalog else "")
        + '[model_providers.agentroute-qwen]\n'
        + f'capabilities = {{ context_windows = {{ "{model}" = 32768 }} }}\n'
    )

    check = _context_windows_check(config)

    assert check.status == ("fail" if custom_catalog else "warn")
    assert ("exceeds" in check.detail) == custom_catalog


def test_doctor_refreshes_catalog_when_config_points_at_another_runtime_sidecar(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    agentroute_home = tmp_path / "agentroute"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("AGENTROUTE_HOME", str(agentroute_home))
    old_path = codex_home / f"config.agentroute-models-{'1' * 12}-v57.json"
    new_path = codex_home / f"config.agentroute-models-{'2' * 12}-v57.json"
    (codex_home / "config.toml").write_text(
        f'model_catalog_json = "{old_path}"\n', encoding="utf-8"
    )
    new_path.write_text(json.dumps({"models": []}), encoding="utf-8")
    monkeypatch.setattr("agentroute.doctor.refresh_launch_catalog", lambda _config: new_path)

    catalog, source = _effective_model_catalog(default_config())

    assert catalog == {"models": []}
    assert str(new_path) in source


def _doctor_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / ".agentroute"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setattr("agentroute.doctor.Path.home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("agentroute.bridge_service.Path.home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("agentroute.doctor.platform.system", lambda: "Linux")
    return default_config()


def _config_with_claude_bridge(tmp_path, monkeypatch):
    config = _doctor_env(tmp_path, monkeypatch)
    ensure_claude_bridge_backend(config, 8090)
    return config


def test_doctor_fails_when_a_claude_backend_has_no_bridge_service(tmp_path, monkeypatch):
    config = _config_with_claude_bridge(tmp_path, monkeypatch)
    assert "claude" in config.backends

    checks = {check.name: check for check in run_doctor(config)}

    assert checks["bridge"].status == "fail"
    assert "agentroute claude install" in checks["bridge"].detail


def test_doctor_passes_when_the_bridge_answers(tmp_path, monkeypatch):
    config = _config_with_claude_bridge(tmp_path, monkeypatch)
    monkeypatch.setattr("agentroute.doctor.service_installed", lambda: True)
    monkeypatch.setattr("agentroute.doctor.service_port", lambda: 8090)
    monkeypatch.setattr(
        "agentroute.doctor.probe_health",
        lambda port: BridgeHealth("healthy", "responds on loopback"),
    )

    checks = {check.name: check for check in run_doctor(config)}

    assert checks["bridge"].status == "pass"
    assert "8090" in checks["bridge"].detail


def test_doctor_fails_when_the_bridge_is_installed_but_silent(tmp_path, monkeypatch):
    config = _config_with_claude_bridge(tmp_path, monkeypatch)
    monkeypatch.setattr("agentroute.doctor.service_installed", lambda: True)
    monkeypatch.setattr("agentroute.doctor.service_port", lambda: 8090)
    monkeypatch.setattr(
        "agentroute.doctor.probe_health",
        lambda port: BridgeHealth("unreachable", "no answer"),
    )

    checks = {check.name: check for check in run_doctor(config)}

    assert checks["bridge"].status == "fail"
    assert "not answering" in checks["bridge"].detail


def test_doctor_skips_the_bridge_when_no_claude_backend_is_configured(tmp_path, monkeypatch):
    config = _doctor_env(tmp_path, monkeypatch)

    checks = {check.name: check for check in run_doctor(config)}

    assert checks["bridge"].status == "pass"
    assert "not configured" in checks["bridge"].detail


def test_ensure_claude_bridge_backend_registers_tiers_and_is_idempotent(tmp_path, monkeypatch):
    config = _doctor_env(tmp_path, monkeypatch)

    assert ensure_claude_bridge_backend(config, 8090) is True
    backend = config.backends["claude"]
    assert backend.enabled is True
    assert backend.base_url == "http://127.0.0.1:8090/v1"
    assert backend.codex_provider == "agentroute-claude"
    assert backend.tiers["max"].model == "claude-fable-5-2"
    assert backend.review_model == "claude-haiku-5-5"

    # Re-running must not duplicate or discard the backend.
    config.backends["claude"].tiers["fast"].model = "claude-sonnet-5"
    assert ensure_claude_bridge_backend(config, 8091) is False
    assert config.backends["claude"].tiers["fast"].model == "claude-sonnet-5"
    assert config.backends["claude"].base_url == "http://127.0.0.1:8091/v1"



def test_doctor_reports_hosted_jev_instead_of_fallback_catalog(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    config = default_config()
    config.routing.classifier.enabled = True
    config.routing.classifier.engine = "jev"
    active = config.routing.classifier.jev_shadow
    active.endpoint = "https://api.typesafe.ai/v1/systemone"
    active.model = "jev-latest"
    active.allow_remote = True
    active.catalog_checked_at = datetime.now(timezone.utc).isoformat()
    active.catalog_models = ["jev-latest"]
    check = next(c for c in run_doctor(config) if c.name == "classifier")
    assert check.status == "pass"
    assert "jev-latest" in check.detail
    assert "typesafe.ai" in check.detail


def _account_catalog(home, slugs, *, fetched_at=None):
    from datetime import datetime, timezone

    home.mkdir(parents=True, exist_ok=True)
    stamp = (fetched_at or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z")
    (home / "models_cache.json").write_text(
        json.dumps({"fetched_at": stamp, "models": [{"slug": slug} for slug in slugs]}),
        encoding="utf-8",
    )


def test_doctor_flags_gpt_tier_targets_missing_from_an_account_catalog(tmp_path):
    config = default_config()
    config.capacity.enabled = True
    profile = config.capacity.profiles["default"]
    profile.credential_home = str(tmp_path / "markster")
    config.backends["gpt"].tiers["normal"] = ModelTarget(model="gpt-6.1-terra")
    _account_catalog(tmp_path / "markster", ["gpt-6-luna", "gpt-5.6-terra"])

    check = _account_models_check(config)

    assert check.status == "warn"
    assert "normal=gpt-6.1-terra" in check.detail
    assert "offers gpt-5.6-terra, gpt-6-luna" in check.detail
    assert "profile-model" in check.detail

    profile.tiers = {
        tier: ModelTarget(model="gpt-6-luna", reasoning_effort="xhigh")
        for tier in config.backends["gpt"].tiers
    }

    assert _account_models_check(config).status == "pass"


def test_doctor_treats_a_stale_account_catalog_as_unverified(tmp_path):
    from datetime import datetime, timedelta, timezone

    config = default_config()
    config.capacity.enabled = True
    profile = config.capacity.profiles["default"]
    profile.credential_home = str(tmp_path / "old")
    _account_catalog(
        tmp_path / "old", ["gpt-6-luna"], fetched_at=datetime.now(timezone.utc) - timedelta(days=3)
    )

    check = _account_models_check(config)

    assert check.status == "pass"
    assert "unverified" in check.detail


def test_state_access_check_reports_unwritable_state_and_the_fix(tmp_path, monkeypatch):
    from agentroute import doctor

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    assert doctor._state_access_check().status == "pass"

    monkeypatch.setattr(doctor.os, "access", lambda *_: False)
    check = doctor._state_access_check()
    assert check.status == "warn"
    assert str(tmp_path / "agentroute") in check.detail
    assert "writable_roots" in check.detail


@pytest.mark.parametrize("provider,expected", [("grok", "pass"), ("other", "fail")])
def test_grok_doctor_waits_for_activation_and_checks_identity(
    tmp_path, monkeypatch, provider, expected,
):
    from unittest.mock import Mock

    config = _doctor_env(tmp_path, monkeypatch)
    from agentroute.grok_bridge import ensure_backend
    ensure_backend(config, 8092)
    probe = Mock(side_effect=[
        BridgeHealth("unreachable", "warming up"),
        BridgeHealth("healthy", "ready", {"provider": provider}),
    ])
    monkeypatch.setattr("agentroute.bridge_service.probe_health", probe)
    monkeypatch.setattr("agentroute.doctor.probe_health", probe)
    checks = {item.name: item for item in run_doctor(config)}
    assert probe.call_count == 2
    assert probe.call_args_list[0].kwargs["response_timeout"] == 8
    assert checks["grok-bridge"].status == expected
    assert "grok install" not in checks["grok-bridge"].detail
