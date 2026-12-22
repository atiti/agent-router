import json
import subprocess
from pathlib import Path

import pytest
import tomllib

from agentroute.config import (
    ExecutionBackendConfig,
    ModelCapabilities,
    ModelTarget,
    default_config,
)
from agentroute.providers import (
    _installed_codex_catalog,
    refresh_launch_catalog,
    sync_codex_providers,
)


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def test_installed_catalog_aliases_exact_commit_and_keeps_root_config(tmp_path, monkeypatch):
    source = tmp_path / "codex"
    source.mkdir()
    git(source, "init")
    git(source, "config", "user.name", "Test")
    git(source, "config", "user.email", "test@example.test")
    models = source / "codex-rs/models-manager/models.json"
    models.parent.mkdir(parents=True)
    original = {
        "models": [
            {"slug": "gpt-6-luna", "context_window": 42, "capabilities": {"tools": True}},
            {"slug": "gpt-6-astra", "context_window": 99},
        ],
        "extra": "retained",
    }
    models.write_text(json.dumps(original))
    git(source, "add", ".")
    git(source, "commit", "-m", "first catalog")
    installed_commit = git(source, "rev-parse", "HEAD")
    models.write_text(json.dumps({"models": [{"slug": "gpt-6-luna", "context_window": 1}]}))
    git(source, "add", ".")
    git(source, "commit", "-m", "changed catalog")

    home = tmp_path / "agentroute"
    home.mkdir()
    (home / "build-id").write_text(f"{installed_commit}-provider-routing-v58\n")
    monkeypatch.setenv("AGENTROUTE_HOME", str(home))
    monkeypatch.delenv("AGENTROUTE_CODEX_SOURCE", raising=False)
    monkeypatch.delenv("AGENTROUTE_RUNTIME_BUILD_ID", raising=False)
    config = default_config()
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.test/openai/v1"
    config.backends["azure"].tiers["fast"].model = "dev-gpt-6-luna"
    config.pricing.aliases["dev-gpt-6-luna"] = "gpt-6-luna"
    path = tmp_path / "codex-config.toml"
    path.write_text('model = "gpt-6-luna"\n[features]\ngoals = true\n')
    sync_codex_providers(config, path, backup=False, codex_source=source)
    first = path.read_text()
    sync_codex_providers(config, path, backup=False, codex_source=source)
    assert path.read_text() == first
    parsed = tomllib.loads(first)
    catalog_path = Path(parsed["model_catalog_json"])
    assert parsed["features"]["goals"] is True
    assert parsed["model_providers"]["agentroute-azure"]["base_url"].endswith("/openai/v1")
    catalog = json.loads(catalog_path.read_text())
    assert catalog["extra"] == "retained"
    assert catalog["models"][:2] == original["models"]
    assert catalog["models"][2] == {
        **original["models"][0],
        "slug": "dev-gpt-6-luna",
        "display_name": "dev-gpt-6-luna",
        "auto_review_model_override": "dev-gpt-6-luna",
    }


def test_installed_catalog_uses_invoking_runtime_build_id(tmp_path, monkeypatch):
    source = tmp_path / "codex"
    source.mkdir()
    git(source, "init")
    git(source, "config", "user.name", "Test")
    git(source, "config", "user.email", "test@example.test")
    models = source / "codex-rs/models-manager/models.json"
    models.parent.mkdir(parents=True)
    original = {"models": [{"slug": "gpt-6-luna", "context_window": 42}]}
    models.write_text(json.dumps(original))
    git(source, "add", ".")
    git(source, "commit", "-m", "runtime catalog")
    runtime_commit = git(source, "rev-parse", "HEAD")
    models.write_text(json.dumps({"models": [{"slug": "gpt-6-luna", "context_window": 1}]}))
    git(source, "add", ".")
    git(source, "commit", "-m", "new cli catalog")
    cli_commit = git(source, "rev-parse", "HEAD")

    home = tmp_path / "agentroute"
    home.mkdir()
    (home / "build-id").write_text(f"{cli_commit}-provider-routing-v58\n")
    (home / "models").mkdir()
    (home / "models/native-catalog.json").write_text(json.dumps({
        "build_id": f"{cli_commit}-provider-routing-v58",
        "catalog": {"models": [{"slug": "wrong-running-revision"}]},
    }))
    monkeypatch.setenv("AGENTROUTE_HOME", str(home))
    monkeypatch.setenv("AGENTROUTE_RUNTIME_BUILD_ID", f"{runtime_commit}-provider-routing-v58")

    assert _installed_codex_catalog(source) == original


@pytest.mark.parametrize("payload", ["invalid JSON", "[]", '{"catalog": {"models": []}}'])
def test_invalid_bundled_catalog_does_not_supply_runtime_metadata(tmp_path, monkeypatch, payload):
    home = tmp_path / "agentroute"
    (home / "models").mkdir(parents=True)
    (home / "build-id").write_text("a" * 40 + "-provider-routing-v64\n")
    (home / "models/native-catalog.json").write_text(payload)
    monkeypatch.setenv("AGENTROUTE_HOME", str(home))
    assert _installed_codex_catalog() is None


def test_launch_catalog_sidecars_are_scoped_to_invoking_runtime(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    agentroute_home = tmp_path / "agentroute"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("AGENTROUTE_HOME", str(agentroute_home))
    monkeypatch.setattr(
        "agentroute.providers._installed_codex_catalog",
        lambda _source=None: {
            "models": [
                {"slug": "gpt-6.1-sol", "context_window": 272_000, "max_context_window": 872_000}
            ]
        },
    )
    config = default_config()
    config.backends["gpt"].tiers["fast"].model = "gpt-6.1-sol"

    first_commit = "1" * 40
    monkeypatch.setenv("AGENTROUTE_RUNTIME_BUILD_ID", f"{first_commit}-provider-routing-v58")
    first = refresh_launch_catalog(config)
    assert first is not None and first.exists()
    (codex_home / "config.toml").write_text(
        f"model_catalog_json = {json.dumps(str(first))}\n", encoding="utf-8"
    )

    second_commit = "2" * 40
    monkeypatch.setenv("AGENTROUTE_RUNTIME_BUILD_ID", f"{second_commit}-provider-routing-v58")
    second = refresh_launch_catalog(config)

    assert second is not None and second.exists()
    assert second != first
    assert first.exists()


def test_alias_fails_closed_without_installed_catalog(tmp_path, monkeypatch):
    home = tmp_path / "agentroute"
    home.mkdir()
    monkeypatch.setenv("AGENTROUTE_HOME", str(home))
    config = default_config()
    config.backends["azure"].enabled = True
    config.backends["azure"].tiers["fast"].model = "dev-gpt-6-luna"
    config.pricing.aliases["dev-gpt-6-luna"] = "gpt-6-luna"
    with pytest.raises(ValueError, match="installed Codex model catalog"):
        sync_codex_providers(config, tmp_path / "config.toml", backup=False)


def test_sync_other_config_cannot_replace_live_routed_catalog(tmp_path, monkeypatch):
    from agentroute.providers import ensure_claude_bridge_backend

    home = tmp_path / "agentroute"
    monkeypatch.setenv("AGENTROUTE_HOME", str(home))
    monkeypatch.setattr("agentroute.providers._installed_codex_catalog", lambda source: {
        "models": [{"slug": "gpt-6-luna", "context_window": 272_000,
                    "supports_search_tool": True}]
    })
    live = default_config()
    live.backends["azure"].enabled = True
    live.backends["azure"].tiers["fast"].model = "dev-gpt-6-luna"
    live.pricing.aliases["dev-gpt-6-luna"] = "gpt-6-luna"
    live_path = tmp_path / "live" / "config.toml"
    live_path.parent.mkdir()
    sync_codex_providers(live, live_path, backup=False)
    live_catalog = Path(tomllib.loads(live_path.read_text())["model_catalog_json"])
    original = live_catalog.read_bytes()

    fixture = default_config()
    ensure_claude_bridge_backend(fixture, 8090)
    other_path = tmp_path / "fixture" / "config.toml"
    other_path.parent.mkdir()
    sync_codex_providers(fixture, other_path, backup=False)

    assert live_catalog.read_bytes() == original
    other_catalog = Path(tomllib.loads(other_path.read_text())["model_catalog_json"])
    assert other_catalog != live_catalog
    assert next(m for m in json.loads(original)["models"]
                if m["slug"] == "dev-gpt-6-luna")["supports_search_tool"] is True


@pytest.mark.parametrize("age_hours,window,expected", [
    (1, 500_000, 500_000), (25, 500_000, 272_000),
    (1, 2_000_000, 272_000), (1, True, 272_000),
])
def test_backend_alias_and_gpt_use_configured_usable_context(
    tmp_path, monkeypatch, age_hours, window, expected
):
    from datetime import datetime, timedelta, timezone

    from agentroute.providers import refresh_launch_catalog

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr("agentroute.providers._installed_codex_catalog", lambda source: {
        "models": [{"slug": "gpt-6.1-sol", "context_window": 272_000,
                    "max_context_window": 872_000, "auto_compact_token_limit": 258_400,
                    "supports_search_tool": True, "guardian": {"required": True}}]
    })
    (tmp_path / "models_cache.json").write_text(json.dumps({
        "fetched_at": (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat(),
        "models": [{"slug": "gpt-6.1-sol", "context_window": window,
                    "auto_compact_token_limit": 200_000,
                    "supports_search_tool": False, "guardian": None}],
    }))
    config = default_config()
    config.backends["gpt"].tiers["smart"].model = "gpt-6.1-sol"
    config.backends["azure"].enabled = True
    config.backends["azure"].tiers["smart"].model = "dev-gpt-6.1-sol"
    config.pricing.aliases["dev-gpt-6.1-sol"] = "gpt-6.1-sol"
    import copy

    config.backends["azure-direct"] = copy.deepcopy(config.backends["azure"])
    config.backends["azure-direct"].codex_provider = "agentroute-azure-direct"
    for target in config.backends["azure-direct"].tiers.values():
        target.model = target.model.removeprefix("dev-")
    path = refresh_launch_catalog(config)
    models = {m["slug"]: m for m in json.loads(path.read_text())["models"]}
    assert models["gpt-6.1-sol"]["context_window"] == 872_000
    assert models["gpt-6.1-sol"]["context_window"] >= expected
    assert models["gpt-6.1-sol"]["max_context_window"] == 872_000
    assert models["gpt-6.1-sol"]["supports_search_tool"] is True
    assert models["gpt-6.1-sol"]["guardian"] == {"required": True}
    assert models["gpt-6.1-sol"]["auto_compact_token_limit"] is None
    assert models["dev-gpt-6.1-sol"]["auto_compact_token_limit"] is None
    assert models["dev-gpt-6.1-sol"]["context_window"] == 872_000
    assert models["dev-gpt-6.1-sol"]["max_context_window"] == 872_000
    assert models["dev-gpt-6.1-sol"]["supports_search_tool"] is True
    assert models["dev-gpt-6.1-sol"]["guardian"] == {"required": True}
    first = path.stat().st_mtime_ns
    refresh_launch_catalog(config)
    assert path.stat().st_mtime_ns == first
    path.write_text('{"models": []}')
    refresh_launch_catalog(config)
    assert json.loads(path.read_text())["models"]


def test_gpt_62_catalog_uses_configured_usable_window(tmp_path, monkeypatch):
    from agentroute.providers import refresh_launch_catalog

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr("agentroute.providers._installed_codex_catalog", lambda source: {
        "models": [
            {"slug": "gpt-6.2-sol", "context_window": 500_000,
             "max_context_window": 872_000, "auto_compact_token_limit": 450_000,
             "supports_search_tool": True},
            {"slug": "gpt-6.2-astra", "context_window": 272_000,
             "max_context_window": 872_000, "auto_compact_token_limit": 244_800,
             "supports_search_tool": True},
        ]
    })
    config = default_config()
    path = refresh_launch_catalog(config)
    models = {m["slug"]: m for m in json.loads(path.read_text())["models"]}
    for slug in ("gpt-6.2-sol", "gpt-6.2-astra"):
        assert models[slug]["context_window"] == 872_000
        assert models[slug]["max_context_window"] == 872_000
        assert models[slug]["auto_compact_token_limit"] is None
        assert models[slug]["supports_search_tool"] is True


def test_launch_preserves_custom_catalog(tmp_path, monkeypatch):
    from agentroute.providers import refresh_launch_catalog

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('model_catalog_json = "/custom/models.json"\n')
    monkeypatch.setattr("agentroute.providers._installed_codex_catalog", lambda source: pytest.fail(
        "custom catalog must not be regenerated"))
    assert refresh_launch_catalog(default_config()) is None


def test_routed_provider_models_use_configured_context_limits_and_tool_modes(
    tmp_path, monkeypatch
):
    from agentroute.providers import refresh_launch_catalog

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr("agentroute.providers._installed_codex_catalog", lambda source: {
        "models": [{"slug": "gpt-6-astra", "context_window": 272_000,
                    "max_context_window": 872_000}],
    })
    config = default_config()
    config.backends["deepseek"].enabled = True
    config.backends["deepseek"].tiers["smart"].model = "deepseek-v4-pro"
    config.backends["qwen"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="agentroute-qwen",
        display_name="Local Qwen",
        base_url="http://127.0.0.1:8080/v1",
        tool_compatibility="full",
        tiers={tier: ModelTarget(model="mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit")
               for tier in ("fast", "normal", "smart", "max")},
    )
    config.capabilities.models["mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit"] = (
        ModelCapabilities(
            tool_calling="full", reasoning=False, vision=False, context_window=32_768
        )
    )

    path = refresh_launch_catalog(config)
    catalog = json.loads(path.read_text())
    models = {model["slug"]: model for model in catalog["models"]}

    assert models["deepseek-flash"]["context_window"] == 1_048_576
    assert models["deepseek-flash"]["max_context_window"] == 1_048_576
    assert models["deepseek-flash"]["input_modalities"] == ["text", "image"]
    assert models["deepseek-flash"]["tool_mode"] == "direct"
    assert models["deepseek-flash"]["supports_search_tool"] is False
    assert models["deepseek-v4-pro"]["context_window"] == 1_048_576
    qwen = models["mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit"]
    assert qwen["context_window"] == 32_768
    assert qwen["tool_mode"] == "direct"
    assert qwen["supports_search_tool"] is False


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("backend_name", ["grok", "grok-api"])
def test_grok_catalog_keeps_client_code_mode_discovery(
    tmp_path, monkeypatch, existing, managed, backend_name
):
    from agentroute.grok_bridge import ensure_backend
    from agentroute.providers import refresh_launch_catalog

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    models = [{"slug": "gpt-6-astra", "context_window": 272_000,
               "max_context_window": 872_000, "tool_mode": "direct"}]
    if existing:
        models.append({"slug": "grok-4.7", "context_window": 256_000,
                       "max_context_window": 256_000, "tool_mode": "direct",
                       "supports_search_tool": False})
    monkeypatch.setattr("agentroute.providers._installed_codex_catalog", lambda source: {
        "models": models,
    })
    config = default_config()
    ensure_backend(
        config, credential_mode="api-key" if backend_name == "grok-api" else "subscription"
    )
    if not managed:
        config.backends[backend_name].codex_provider = "custom-grok"
    path = refresh_launch_catalog(config)
    generated = {model["slug"]: model for model in json.loads(path.read_text())["models"]}

    assert generated["grok-4.7"]["tool_mode"] == ("code_mode_only" if managed else "direct")
    assert generated["grok-4.7"]["supports_search_tool"] is managed
    assert generated["grok-4.7"]["context_window"] == (
        500_000 if backend_name == "grok-api" else 450_000
    )
    assert generated["gpt-6-astra"]["tool_mode"] == "direct"


@pytest.mark.parametrize("slug", ["qwen-local", "qwen3-4b-instruct-2507", "other-model"])
def test_unknown_custom_model_uses_conservative_wire_metadata(tmp_path, monkeypatch, slug):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    baseline = {
        "slug": "gpt-6-luna", "context_window": 272_000, "max_context_window": 872_000,
        "support_verbosity": True, "default_verbosity": "low", "use_responses_lite": True,
        "prefer_websockets": True, "supports_reasoning_summary_parameter": True,
        "guardian": {"required": True}, "node_repl_auto_review_required": True,
    }
    monkeypatch.setattr("agentroute.providers._installed_codex_catalog", lambda source: {
        "models": [baseline.copy()],
    })
    config = default_config()
    config.backends["ollama"] = ExecutionBackendConfig(
        enabled=True, codex_provider="agentroute-ollama", display_name="Local",
        base_url="http://127.0.0.1:11434/v1", tool_compatibility="functions_and_apply_patch",
        tiers={"fast": ModelTarget(model=slug, context_window=65_536)},
        models={"known": ModelTarget(model="gpt-6-luna")},
    )
    config.capabilities.models[slug] = ModelCapabilities(reasoning=False, context_window=65_536)
    path = refresh_launch_catalog(config)
    models = {model["slug"]: model for model in json.loads(path.read_text())["models"]}
    custom = models[slug]
    assert custom["support_verbosity"] is False
    assert custom["default_verbosity"] is None
    assert custom["use_responses_lite"] is False
    assert custom["prefer_websockets"] is False
    assert custom["supports_reasoning_summary_parameter"] is True
    assert custom["default_reasoning_level"] is None
    assert custom["supported_reasoning_levels"] == []
    assert custom["guardian"] == baseline["guardian"]
    assert custom["node_repl_auto_review_required"] is True
    assert models["gpt-6-luna"] == baseline


@pytest.mark.parametrize("backend_name", ["local", "claude"])
def test_review_only_model_has_catalog_and_provider_context(tmp_path, monkeypatch, backend_name):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("AGENTROUTE_RUNTIME_BUILD_ID", "test-provider-routing-v63")
    monkeypatch.setattr("agentroute.providers._installed_codex_catalog", lambda source: {
        "models": [{"slug": "gpt-6-luna", "context_window": 272_000,
                    "max_context_window": 872_000}],
    })
    config = default_config()
    config.backends[backend_name] = ExecutionBackendConfig(
        enabled=True, codex_provider="test-provider", display_name="Test provider",
        base_url="http://127.0.0.1:8080/v1", review_model="new-reviewer",
        tiers={"fast": ModelTarget(model="gpt-6-luna")},
    )
    config.capabilities.models["new-reviewer"] = ModelCapabilities(
        context_window=16_384, reasoning=False, tool_calling="apply_patch_only",
    )

    path, _ = sync_codex_providers(config)
    settings = tomllib.loads(path.read_text())
    catalog = json.loads(Path(settings["model_catalog_json"]).read_text())
    reviewer = next(model for model in catalog["models"] if model["slug"] == "new-reviewer")

    assert reviewer["context_window"] == (200_000 if backend_name == "claude" else 16_384)
    assert settings["model_providers"]["test-provider"]["capabilities"]["context_windows"][
        "new-reviewer"
    ] == 16_384


@pytest.mark.parametrize("age_hours", [1, 48])
def test_new_account_model_can_back_routed_alias_without_bundled_descriptor(
    tmp_path, monkeypatch, age_hours
):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr("agentroute.providers._installed_codex_catalog", lambda source: {
        "models": [{"slug": "gpt-6-luna", "context_window": 272_000,
                    "max_context_window": 872_000, "tool_mode": "direct"}]
    })
    terra = {"slug": "gpt-6.1-terra", "context_window": 500_000,
             "max_context_window": 872_000, "tool_mode": "code_mode_only",
             "supports_search_tool": True, "guardian": {"required": True}}
    (tmp_path / "models_cache.json").write_text(json.dumps({
        "fetched_at": (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat(),
        "models": [terra, {**terra, "slug": "unconfigured-model"}],
    }))
    config = default_config()
    from agentroute.config import ModelCapabilities

    config.capabilities.models["gpt-6.1-terra"] = ModelCapabilities(
        tool_calling="full", reasoning=True, vision=True, context_window=1_050_000
    )
    config.backends["gpt"].tiers["normal"].model = "gpt-6.1-terra"
    config.backends["azure"].enabled = True
    config.backends["azure"].tiers["normal"].model = "dev-gpt-6.1-terra"
    config.pricing.aliases["dev-gpt-6.1-terra"] = "gpt-6.1-terra"
    if age_hours > 24:
        with pytest.raises(ValueError, match="no metadata for dev-gpt-6.1-terra"):
            refresh_launch_catalog(config)
        return
    path = refresh_launch_catalog(config)
    models = {m["slug"]: m for m in json.loads(path.read_text())["models"]}
    raised = {**terra, "context_window": 872_000}
    assert models["gpt-6.1-terra"] == raised
    assert models["dev-gpt-6.1-terra"] == {
        **terra, "slug": "dev-gpt-6.1-terra", "display_name": "dev-gpt-6.1-terra",
        "context_window": 1_050_000, "max_context_window": 1_050_000,
        "auto_review_model_override": "gpt-5-mini",
        "auto_compact_token_limit": None,
    }
    assert "unconfigured-model" not in models
    assert models["gpt-6-luna"]["tool_mode"] == "direct"

    # Launches continue to work after the original discovery sample expires.
    (tmp_path / "models_cache.json").unlink()
    assert refresh_launch_catalog(config) == path
    persisted = {m["slug"]: m for m in json.loads(path.read_text())["models"]}
    assert persisted["gpt-6.1-terra"] == raised
    assert persisted["dev-gpt-6.1-terra"]["supports_search_tool"] is True


@pytest.mark.parametrize("revision", [79, 80, 81])
def test_routed_models_get_their_configured_reviewer(tmp_path, monkeypatch, revision):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("AGENTROUTE_RUNTIME_BUILD_ID", f"test-provider-routing-v{revision}")
    monkeypatch.setattr("agentroute.providers._installed_codex_catalog", lambda source: {
        "models": [
            {"slug": "gpt-6-luna", "context_window": 42, "max_context_window": 42},
            {"slug": "provider-model", "context_window": 42, "max_context_window": 42},
        ]
    })
    config = default_config()
    config.backends["azure"].enabled = True
    config.backends["azure"].tiers["fast"].model = "dev-gpt-6-luna"
    config.backends["azure"].review_model = "dev-gpt-6-luna"
    config.pricing.aliases["dev-gpt-6-luna"] = "gpt-6-luna"
    backend = config.backends["deepseek"]
    backend.enabled = True
    backend.review_model = "deepseek-v4-pro"
    path = refresh_launch_catalog(config)
    models = json.loads(path.read_text())["models"]
    by_slug = {m["slug"]: m for m in models}
    assert by_slug["gpt-6-luna"].get("auto_review_model_override") is None
    if revision < 81:
        assert by_slug["dev-gpt-6-luna"]["auto_review_model_override"] == "dev-gpt-6-luna"
        assert by_slug["deepseek-flash"]["auto_review_model_override"] == "deepseek-v4-pro"
    else:
        assert "auto_review_model_override" not in by_slug["dev-gpt-6-luna"]
        assert "auto_review_model_override" not in by_slug["deepseek-flash"]
        assert all("auto_review_model_override" not in model for model in models)


def test_provider_aware_catalog_preserves_explicit_alias_reviewer_without_template_leak(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("AGENTROUTE_RUNTIME_BUILD_ID", "test-provider-routing-v81")
    monkeypatch.setattr(
        "agentroute.providers._installed_codex_catalog",
        lambda source: {
            "models": [
                {
                    "slug": "canonical",
                    "context_window": 42000,
                    "max_context_window": 42000,
                    "auto_review_model_override": "explicit-reviewer",
                }
            ]
        },
    )
    config = default_config()
    config.backends["azure"].enabled = True
    config.backends["azure"].tiers["fast"].model = "dev-canonical"
    config.pricing.aliases["dev-canonical"] = "canonical"
    config.backends["deepseek"].enabled = True
    models = json.loads(refresh_launch_catalog(config).read_text())["models"]
    by_slug = {model["slug"]: model for model in models}
    assert by_slug["canonical"]["auto_review_model_override"] == "explicit-reviewer"
    assert by_slug["dev-canonical"]["auto_review_model_override"] == "explicit-reviewer"
    assert "auto_review_model_override" not in by_slug["deepseek-flash"]
