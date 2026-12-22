import os

import pytest
import yaml

from agentroute.config import (
    ExecutionBackendConfig,
    ModelTarget,
    default_config,
    load_config,
    model_capabilities,
)
from agentroute.providers import (
    END_MARKER,
    START_MARKER,
    backend_readiness,
    effective_review_model,
    ensure_claude_bridge_backend,
    import_backend_credential,
    runtime_supports_provider_aware_reviewer,
    runtime_supports_signed_reasoning_compatibility,
    sync_codex_providers,
)


def test_sync_codex_providers_is_idempotent_and_never_writes_keys(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('model = "gpt-5.6-terra"\n', encoding="utf-8")
    config = default_config()
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    config.backends["deepseek"].enabled = True

    sync_codex_providers(config, path, backup=False)
    first = path.read_text(encoding="utf-8")
    sync_codex_providers(config, path, backup=False)
    second = path.read_text(encoding="utf-8")

    assert first == second
    assert first.count(START_MARKER) == 1
    assert first.count(END_MARKER) == 1
    assert "AZURE_OPENAI_API_KEY" in first
    assert "DEEPSEEK_API_KEY" in first
    assert "api-key" in first
    assert 'approval_review_model = "gpt-5-mini"' in first
    assert 'approval_review_model = "deepseek-flash"' in first
    assert 'tool_compatibility = "functions_and_apply_patch"' in first
    assert "secret" not in first.lower()


@pytest.mark.parametrize("revision,expected", [(58, None), (59, 1_048_576)])
def test_provider_context_window_requires_capable_runtime(
    tmp_path, monkeypatch, revision, expected
):
    from agentroute.providers import _provider_block

    try:
        import tomllib
    except ImportError:
        import tomli as tomllib

    monkeypatch.setenv("AGENTROUTE_RUNTIME_BUILD_ID", f"test-provider-routing-v{revision}")
    config = default_config()
    config.backends["deepseek"].enabled = True
    rendered = tomllib.loads(_provider_block(config, preserve_reasoning_compatibility=True))
    provider = rendered["model_providers"]["agentroute-deepseek"]
    assert provider.get("capabilities", {}).get("context_windows", {}).get(
        "deepseek-flash"
    ) == expected


@pytest.mark.parametrize(
    "runtime,expected", [(80, None), (81, {"X-AgentRoute-Guardian-Bridge": "1"})]
)
def test_guardian_bridge_marker_only_applies_to_capable_claude_routes(
    monkeypatch, runtime, expected
):
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib

    from agentroute.providers import _provider_block

    monkeypatch.setenv("AGENTROUTE_RUNTIME_BUILD_ID", f"test-provider-routing-v{runtime}")
    config = default_config()
    ensure_claude_bridge_backend(config, 8091)
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    rendered = _provider_block(config, preserve_reasoning_compatibility=True)
    providers = tomllib.loads(rendered)["model_providers"]
    assert providers["agentroute-claude"].get("http_headers") == expected
    assert providers["agentroute-claude-fable"].get("http_headers") == expected
    assert "http_headers" not in providers[config.backends["azure"].codex_provider]


def test_provider_applies_context_for_review_only_model_without_widening_worker(
    monkeypatch,
):
    import tomllib

    from agentroute.config import ModelCapabilities
    from agentroute.providers import _provider_block

    monkeypatch.setenv("AGENTROUTE_RUNTIME_BUILD_ID", "test-provider-routing-v63")
    config = default_config()
    config.backends["local"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="local",
        display_name="Local test backend",
        base_url="http://127.0.0.1:8080/v1",
        review_model="review-only",
        tiers={"normal": ModelTarget(model="worker", context_window=32_768)},
    )
    config.capabilities.models["worker"] = ModelCapabilities(context_window=65_536)
    config.capabilities.models["review-only"] = ModelCapabilities(context_window=16_384)

    rendered = tomllib.loads(_provider_block(config, preserve_reasoning_compatibility=True))
    provider = rendered["model_providers"]["local"]

    assert provider["approval_review_model"] == "review-only"
    assert provider["capabilities"]["context_windows"] == {
        "worker": 32_768,
        "review-only": 16_384,
    }

    config.backends["local"].review_model = "worker"
    rendered = tomllib.loads(_provider_block(config, preserve_reasoning_compatibility=True))
    assert rendered["model_providers"]["local"]["capabilities"]["context_windows"] == {
        "worker": 32_768,
    }


def test_sync_custom_provider_preserves_optional_auth_and_safe_tools(tmp_path):
    path = tmp_path / "config.toml"
    config = default_config()
    config.backends["ollama"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="agentroute-ollama",
        display_name="Local Ollama",
        base_url="http://127.0.0.1:11434/v1",
        tool_compatibility="functions_and_apply_patch",
        tiers={
            tier: ModelTarget(model="qwen3-coder") for tier in ("fast", "normal", "smart", "max")
        },
    )
    config.backends["gateway"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="agentroute-gateway",
        display_name="Private Gateway",
        base_url="https://models.example.test/v1",
        api_key_env="PRIVATE_GATEWAY_KEY",
        tiers={
            tier: ModelTarget(model="gateway-model") for tier in ("fast", "normal", "smart", "max")
        },
    )

    sync_codex_providers(config, path, backup=False)

    rendered = path.read_text(encoding="utf-8")
    assert "[model_providers.agentroute-ollama]" in rendered
    assert 'base_url = "http://127.0.0.1:11434/v1"' in rendered
    assert 'tool_compatibility = "functions_and_apply_patch"' in rendered
    assert "[model_providers.agentroute-gateway]" in rendered
    assert 'env_key = "PRIVATE_GATEWAY_KEY"' in rendered


def test_sync_codex_providers_uses_active_codex_home(tmp_path, monkeypatch):
    active_home = tmp_path / "codex-profile"
    monkeypatch.setenv("CODEX_HOME", str(active_home))

    written, _ = sync_codex_providers(default_config(), backup=False)

    assert written == active_home / "config.toml"


def test_sync_defers_signed_reasoning_compatibility_until_runtime_supports_it(
    tmp_path, monkeypatch
):
    home = tmp_path / "agentroute-home"
    build_id = home / "build-id"
    build_id.parent.mkdir()
    monkeypatch.setenv("AGENTROUTE_HOME", str(home))
    monkeypatch.delenv("AGENTROUTE_RUNTIME_BUILD_ID", raising=False)
    config = default_config()
    ensure_claude_bridge_backend(config, 8090)
    provider_path = tmp_path / "config.toml"

    build_id.write_text("codex-commit-provider-routing-v53\n", encoding="utf-8")
    sync_codex_providers(config, provider_path, backup=False)
    rendered = provider_path.read_text(encoding="utf-8")
    assert 'tool_compatibility = "functions_and_apply_patch"' in rendered
    assert "functions_and_apply_patch_preserve_reasoning" not in rendered
    assert not runtime_supports_signed_reasoning_compatibility()

    build_id.write_text("codex-commit-provider-routing-v54\n", encoding="utf-8")
    sync_codex_providers(config, provider_path, backup=False)
    rendered = provider_path.read_text(encoding="utf-8")
    assert "functions_and_apply_patch_preserve_reasoning" in rendered
    assert runtime_supports_signed_reasoning_compatibility()


def test_explicit_review_model_overrides_fast_default(tmp_path):
    path = tmp_path / "config.toml"
    config = default_config()
    config.backends["deepseek"].enabled = True
    config.backends["deepseek"].review_model = "validated-reviewer"

    sync_codex_providers(config, path, backup=False)

    rendered = path.read_text(encoding="utf-8")
    assert 'approval_review_model = "validated-reviewer"' in rendered
    assert rendered.count('approval_review_model = "validated-reviewer"') == 1


def test_effective_review_model_uses_managed_gpt_and_fast_api_defaults():
    config = default_config()

    assert effective_review_model(config, "gpt") == "codex-auto-review"
    assert effective_review_model(config, "azure") == "gpt-5-mini"
    assert effective_review_model(config, "deepseek") == "deepseek-flash"


def test_capability_registry_declares_agent_tool_safety_and_pricing():
    config = default_config()

    gpt = model_capabilities(config, "gpt", "gpt-5.6-terra")
    deepseek = model_capabilities(config, "deepseek", "deepseek-flash")

    assert gpt.tool_calling == "full"
    assert gpt.pricing_model == "gpt-5.6-terra"
    assert deepseek.tool_calling == "apply_patch_only"
    assert deepseek.context_window == 1_048_576
    assert deepseek.pricing_model == "deepseek-flash"


def test_custom_backend_capability_defaults_safe_and_can_be_explicitly_validated():
    config = default_config()
    config.backends["ollama"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="agentroute-ollama",
        display_name="Local Ollama",
        base_url="http://127.0.0.1:11434/v1",
        tool_compatibility="functions_and_apply_patch",
        tiers={
            tier: ModelTarget(model="qwen3-coder") for tier in ("fast", "normal", "smart", "max")
        },
    )

    assert model_capabilities(config, "ollama", "qwen3-coder").tool_calling == "apply_patch_only"

    config.backends["ollama"].tool_compatibility = "full"
    assert model_capabilities(config, "ollama", "qwen3-coder").tool_calling == "full"


def test_azure_deployment_prefix_resolves_capabilities_and_pricing_alias(tmp_path):
    path = tmp_path / "config.yaml"
    payload = default_config().model_dump(mode="json", exclude_none=True)
    payload["backends"]["azure"]["enabled"] = True
    payload["backends"]["azure"]["tiers"]["fast"]["model"] = "dev-gpt-5.6-luna"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    config = load_config(path)
    capabilities = model_capabilities(config, "azure", "dev-gpt-5.6-luna")

    assert capabilities.tool_calling == "full"
    assert capabilities.pricing_model == "gpt-5.6-luna"
    assert config.pricing.aliases["dev-gpt-5.6-luna"] == "gpt-5.6-luna"


def test_previous_bundled_deepseek_mapping_migrates_to_v41_flash(tmp_path):
    path = tmp_path / "config.yaml"
    payload = default_config().model_dump(mode="json", exclude_none=True)
    payload["backends"]["deepseek"]["tiers"] = {
        "fast": {"model": "deepseek-flash", "reasoning_effort": "low"},
        "normal": {"model": "deepseek-flash", "reasoning_effort": "low"},
        "smart": {"model": "deepseek-v4-pro", "reasoning_effort": "high"},
        "max": {"model": "deepseek-v4-pro", "reasoning_effort": "max"},
    }
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    loaded = load_config(path)

    assert {tier: target.model for tier, target in loaded.backends["deepseek"].tiers.items()} == {
        "fast": "deepseek-flash",
        "normal": "deepseek-flash",
        "smart": "deepseek-flash",
        "max": "deepseek-flash",
    }
    assert loaded.backends["deepseek"].tiers["normal"].reasoning_effort == "medium"
    assert loaded.pricing.models["deepseek-flash"].input_per_million == 0.30
    assert loaded.pricing.models["deepseek-flash"].output_per_million == 1.20
    assert loaded.pricing.models["deepseek-v4-pro"].input_per_million == 1.32
    assert loaded.pricing.models["deepseek-v4-pro"].output_per_million == 3.96


def test_custom_deepseek_mapping_is_not_migrated(tmp_path):
    path = tmp_path / "config.yaml"
    payload = default_config().model_dump(mode="json", exclude_none=True)
    payload["backends"]["deepseek"]["tiers"]["smart"]["model"] = "custom-smart"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    loaded = load_config(path)

    assert loaded.backends["deepseek"].tiers["smart"].model == "custom-smart"


def test_old_default_deepseek_context_metadata_migrates_but_custom_limit_survives(tmp_path):
    path = tmp_path / "config.yaml"
    payload = default_config().model_dump(mode="json", exclude_none=True)
    payload["capabilities"]["models"]["deepseek-flash"]["context_window"] = 128_000
    payload["capabilities"]["models"]["deepseek-flash"]["vision"] = False
    payload["capabilities"]["models"]["deepseek-v4-pro"].pop("context_window", None)
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    loaded = load_config(path)

    assert loaded.capabilities.models["deepseek-flash"].context_window == 1_048_576
    assert loaded.capabilities.models["deepseek-v4-pro"].context_window == 1_048_576

    payload["capabilities"]["models"]["deepseek-flash"]["context_window"] = 64_000
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    custom = load_config(path)
    assert custom.capabilities.models["deepseek-flash"].context_window == 64_000


def test_legacy_deepseek_backend_gains_safe_tool_compatibility(tmp_path):
    path = tmp_path / "config.yaml"
    payload = default_config().model_dump(mode="json", exclude_none=True)
    payload["backends"]["deepseek"].pop("tool_compatibility")
    payload["backends"]["deepseek"]["tiers"]["fast"]["reasoning_effort"] = "none"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    loaded = load_config(path)

    assert loaded.backends["deepseek"].tool_compatibility == "functions_and_apply_patch"
    assert loaded.backends["deepseek"].tiers["fast"].reasoning_effort == "low"


def test_imported_credential_is_owner_only_and_counts_as_ready(tmp_path, monkeypatch):
    path = tmp_path / "backend-credentials.env"
    config = default_config()
    config.backends["deepseek"].enabled = True
    monkeypatch.setenv("SOURCE_DEEPSEEK_KEY", "secret with a quote '")
    monkeypatch.setenv("AGENTROUTE_CREDENTIALS_FILE", str(path))

    written, target_env = import_backend_credential(config, "deepseek", "SOURCE_DEEPSEEK_KEY")

    assert written == path
    assert target_env == "DEEPSEEK_API_KEY"
    assert path.stat().st_mode & 0o777 == 0o600
    assert "SOURCE_DEEPSEEK_KEY" not in path.read_text(encoding="utf-8")
    assert backend_readiness(config, "deepseek") == (True, [])


def test_imported_credential_refuses_symlink(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.write_text("untouched\n", encoding="utf-8")
    path = tmp_path / "backend-credentials.env"
    os.symlink(target, path)
    config = default_config()
    monkeypatch.setenv("SOURCE_DEEPSEEK_KEY", "secret")

    with pytest.raises(ValueError, match="symlink"):
        import_backend_credential(config, "deepseek", "SOURCE_DEEPSEEK_KEY", path)

    assert target.read_text(encoding="utf-8") == "untouched\n"


def test_bridge_model_update_is_explicit_and_preserves_automatic_routes(tmp_path):
    config = default_config()
    routes = dict(config.routing.backend_by_tier)
    ensure_claude_bridge_backend(config, 8090)
    assert config.backends["claude"].tool_compatibility == (
        "functions_and_apply_patch_preserve_reasoning"
    )
    assert config.backends["fable"].tool_compatibility == (
        "functions_and_apply_patch_preserve_reasoning"
    )
    provider_path = tmp_path / "config.toml"
    sync_codex_providers(
        config, provider_path, backup=False, preserve_reasoning_compatibility=True
    )
    rendered = provider_path.read_text(encoding="utf-8")
    assert (
        'tool_compatibility = "functions_and_apply_patch_preserve_reasoning"'
        in rendered
    )
    config.backends["claude"].tiers["smart"] = ModelTarget(model="custom-model")
    config.backends["claude"].tool_compatibility = "functions_and_apply_patch"
    ensure_claude_bridge_backend(config, 8091)
    assert config.backends["claude"].tiers["smart"].model == "custom-model"
    assert config.backends["claude"].tool_compatibility == (
        "functions_and_apply_patch_preserve_reasoning"
    )
    config.backends["claude"].tool_compatibility = "full"
    ensure_claude_bridge_backend(config, 8091)
    assert config.backends["claude"].tool_compatibility == "full"
    config.backends["fable"].tool_compatibility = "functions_and_apply_patch"
    ensure_claude_bridge_backend(config, 8091)
    assert config.backends["fable"].tool_compatibility == (
        "functions_and_apply_patch_preserve_reasoning"
    )
    config.backends["fable"].tool_compatibility = "full"
    ensure_claude_bridge_backend(config, 8091)
    assert config.backends["fable"].tool_compatibility == "full"
    assert config.backends["fable"].base_url == "http://127.0.0.1:8091/v1"
    config.backends["fable"].tiers["max"] = ModelTarget(model="claude-fable-5-1")
    ensure_claude_bridge_backend(config, 8091)
    assert config.backends["fable"].tiers["max"].model == "claude-fable-5-1"
    config.backends["claude"].tiers["normal"] = ModelTarget(model="claude-sonnet-5-5")
    config.backends["claude"].tiers["fast"] = ModelTarget(model="claude-haiku-4-5-20251001")
    ensure_claude_bridge_backend(config, 8091, update_models=True)
    assert "claude-sonnet-5-5" in config.backends["claude"].models
    retained = config.backends["claude"].models
    assert retained["claude-sonnet-5-5"].context_window == 1_000_000
    assert retained["claude-haiku-4-5-20251001"].context_window == 200_000
    assert config.backends["claude"].tiers["smart"].model == "claude-opus-5-6"
    assert config.backends["claude"].tiers["max"].model == "claude-fable-5-2"
    assert all(
        target.model == "claude-fable-5-2" and target.reasoning_effort == "high"
        for tier, target in config.backends["fable"].tiers.items()
        if tier != "yolo"
    )
    assert config.backends["fable"].tiers["yolo"].reasoning_effort == "ultra"
    assert config.routing.backend_by_tier == routes
    assert config.backends["fable"].review_model == "claude-haiku-5-5"


def _rendered_capabilities(config, backend_name):
    import tomllib

    from agentroute.providers import _provider_block

    rendered = tomllib.loads(_provider_block(config, preserve_reasoning_compatibility=True))
    provider = config.backends[backend_name].codex_provider
    return rendered["model_providers"][provider].get("capabilities", {})


def test_azure_backends_cap_images_per_request_by_name_or_host():
    config = default_config()
    proxied = config.backends["azure"].model_copy(
        update={"enabled": True, "base_url": "http://127.0.0.1:4000/v1"}
    )
    config.backends["azure"] = proxied
    assert _rendered_capabilities(config, "azure")["max_input_images"] == 50
    hosted = ExecutionBackendConfig(
        enabled=True,
        codex_provider="team-deployments",
        display_name="Team deployments",
        base_url="https://example-resource.openai.azure.com/openai/v1",
        tiers={
            "fast": ModelTarget(model="deployment-a"),
            "normal": ModelTarget(model="deployment-a"),
        },
    )
    config.backends["team"] = hosted
    assert _rendered_capabilities(config, "team")["max_input_images"] == 50


def test_image_cap_is_explicit_or_absent_for_other_providers():
    config = default_config()
    config.backends["custom"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="custom-responses",
        display_name="Custom",
        base_url="https://llm.example.test/v1",
        tiers={"fast": ModelTarget(model="model-a"), "normal": ModelTarget(model="model-a")},
    )
    assert "max_input_images" not in _rendered_capabilities(config, "custom")
    config.backends["custom"].max_input_images = 0
    assert _rendered_capabilities(config, "custom")["max_input_images"] == 0
    azure = config.backends["azure"].model_copy(
        update={"enabled": True, "base_url": "http://127.0.0.1:4000/v1", "max_input_images": 80}
    )
    config.backends["azure"] = azure
    assert _rendered_capabilities(config, "azure")["max_input_images"] == 80


@pytest.mark.parametrize(
    "build_id,expected",
    [
        ("a" * 40 + "-provider-routing-v78", False),
        ("a" * 40 + "-provider-routing-v79", False),
        ("a" * 40 + "-provider-routing-v80", False),
        ("a" * 40 + "-provider-routing-v81", True),
        (None, False),
        ("unversioned", False),
    ],
)
def test_provider_aware_reviewer_requires_native_runtime_capability(build_id, expected):
    assert runtime_supports_provider_aware_reviewer(build_id) is expected
