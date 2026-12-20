import base64
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentroute import claude_profiles, fleet_protocol, gateway_chatgpt, gemini_bridge
from agentroute import fleet_bundle as bundle
from agentroute.config import (
    ClaudeSubscriptionProfile,
    SubscriptionProfileConfig,
    default_config,
)
from agentroute.fleet_bundle import (
    SnapshotCollector,
    collect_snapshot,
    managed_backend_api_key,
    materialize_config,
    runtime_environment,
)

NOW = 1_900_000_000


def _jwt(expiry):
    claims = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
    return f"header.{claims}.signature"


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(value, str):
        value = json.dumps(value)
    path.write_text(value)
    path.chmod(0o600)


def _bundle_file(payload, name):
    return base64.b64decode(payload["files"][name])


def _bundle_json(payload, name):
    return json.loads(_bundle_file(payload, name))


def _install_files(payload, path):
    for name in payload["files"]:
        _write(path / name, _bundle_file(payload, name).decode())


@pytest.fixture
def homes(tmp_path, monkeypatch):
    master = tmp_path / "master-user"
    master.mkdir(mode=0o700)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: master))
    for name, path in {
        "AGENTROUTE_HOME": master / ".agentroute",
        "AGENTROUTE_CREDENTIALS_FILE": master / ".agentroute/backend-credentials.env",
        "CODEX_HOME": master / ".codex",
        "GROK_HOME": master / ".grok",
        "GROK_AUTH_PATH": master / ".grok/auth.json",
        "AGENTROUTE_GROK_API_CREDENTIALS_FILE": master / ".agentroute/grok-api-credentials.env",
        "AGENTROUTE_GEMINI_CREDENTIALS": master / ".agentroute/gemini-oauth.json",
        "AGENTROUTE_GEMINI_MODELS_CACHE": master / ".agentroute/gemini-models.json",
        "AGENTROUTE_GEMINI_TOKEN_FILE": master / ".gemini/oauth_creds.json",
    }.items():
        monkeypatch.setenv(name, str(path))
    for name in (
        "AZURE_OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "AGENTROUTE_GEMINI_ACCESS_TOKEN",
        "AGENTROUTE_GEMINI_ACCESS_TOKEN_EXPIRES_AT",
        "AGENTROUTE_GEMINI_TRANSPORT",
        "AGENTROUTE_GEMINI_VERTEX_LOCATION",
        "AGENTROUTE_GEMINI_VERTEX_PROJECT",
        "AGENTROUTE_GEMINI_MODELS",
        "AGENTROUTE_FLEET_ACCESS_ONLY",
    ):
        monkeypatch.delenv(name, raising=False)
    # Exercise the native file layout without consulting the test runner's Keychain.
    monkeypatch.setattr(claude_profiles.platform, "system", lambda: "Linux")
    return master, tmp_path / "worker-user"


def _codex_login(home, account, expires, *, mode="chatgpt"):
    _write(
        home / "auth.json",
        {
            "auth_mode": mode,
            "tokens": {
                "access_token": _jwt(expires),
                "id_token": _jwt(expires + 500),
                "account_id": account,
                "refresh_token": "fixture-codex-refresh",
            },
        },
    )


def test_snapshot_contains_supported_logins_and_preserves_identity(homes):
    master, _ = homes
    config = default_config()
    config.capacity.profiles["second"] = SubscriptionProfileConfig(
        codex_home=str(master / "legacy-slot"),
        priority=5,
    )
    _codex_login(master / ".codex", "workspace-1", NOW + 1000)
    _codex_login(master / "legacy-slot", "workspace-2", NOW + 2000)
    _write(master / "legacy-slot/models_cache.json", {"models": [{"slug": "model-fixture"}]})
    _write(master / ".codex/sessions/personal.jsonl", "private conversation fixture")
    _write(
        master / ".claude/.credentials.json",
        {
            "claudeAiOauth": {
                "accessToken": "fixture-claude-access",
                "refreshToken": "fixture-claude-refresh",
                "expiresAt": (NOW + 1000) * 1000,
                "scopes": ["user:inference"],
            }
        },
    )
    _write(
        master / ".claude.json",
        {
            "oauthAccount": {
                "accountUuid": "fixture-account",
                "organizationUuid": "fixture-org",
                "otherToken": "fixture-unrelated-claude-secret",
            },
            "projects": {str(master): {"history": ["private conversation fixture"]}},
        },
    )
    _write(
        master / ".grok/auth.json",
        {
            "https://auth.x.ai::fixture": {
                "key": "fixture-grok-access",
                "expires_at": _iso(NOW + 1000),
                "refresh_token": "fixture-grok-refresh",
                "user_id": "fixture-grok-user",
            },
            "https://example.test::other": {"key": "fixture-other-issuer"},
        },
    )
    _write(
        master / ".agentroute/gemini-oauth.json",
        {
            "access_token": "fixture-gemini-access",
            "expires_at": NOW + 1200,
            "refresh_token": "fixture-gemini-refresh",
            "client_secret": "fixture-client-secret",
        },
    )
    _write(master / ".agentroute/gemini-models.json", {"models": {"normal": "fixture-gemini"}})
    _write(
        master / ".agentroute/backend-credentials.env",
        (
            "export AZURE_OPENAI_API_KEY='fixture-azure-key'\n"
            "export ANTHROPIC_API_KEY='fixture-claude-api'\n"
            "export AGENTROUTE_GROK_BRIDGE_KEY='fixture-master-local-key'\n"
            "export UNRELATED_KEY='fixture-unrelated-api'\n"
            "echo 'fixture-do-not-execute'\n"
        ),
    )
    _write(master / ".agentroute/grok-api-credentials.env", "export XAI_API_KEY=fixture-xai-api\n")

    payload = collect_snapshot(config, now=NOW)

    assert payload["created_at"] == _iso(NOW)
    assert json.loads(json.dumps(payload)) == payload
    assert _bundle_json(payload, "codex/default/auth.json")["tokens"] == {
        "access_token": _jwt(NOW + 1000),
        "id_token": _jwt(NOW + 1500),
        "account_id": "workspace-1",
        "refresh_token": "",
    }
    assert _bundle_json(payload, "codex/default/auth.json")["auth_mode"] == "chatgptAuthTokens"
    assert _bundle_json(payload, "codex/second/auth.json")["tokens"]["account_id"] == "workspace-2"
    assert (
        _bundle_json(payload, "codex/second/models_cache.json")["models"][0]["slug"]
        == "model-fixture"
    )
    assert _bundle_json(payload, "claude/default/.claude.json") == {
        "oauthAccount": {
            "accountUuid": "fixture-account",
            "organizationUuid": "fixture-org",
        }
    }
    assert _bundle_json(payload, "grok/auth.json") == {
        "https://auth.x.ai::fixture": {
            "key": "fixture-grok-access",
            "expires_at": _iso(NOW + 1000),
            "user_id": "fixture-grok-user",
        }
    }
    assert _bundle_json(payload, "agentroute/gemini-oauth.json") == {
        "access_token": "fixture-gemini-access",
        "expires_at": NOW + 1200,
    }
    assert _bundle_file(payload, "agentroute/backend-credentials.env") == (
        b"export ANTHROPIC_API_KEY=fixture-claude-api\n"
        b"export AZURE_OPENAI_API_KEY=fixture-azure-key\n"
    )
    assert _bundle_file(payload, "agentroute/grok-api-credentials.env") == (
        b"export XAI_API_KEY=fixture-xai-api\n"
    )
    exposed = b" ".join(_bundle_file(payload, name) for name in payload["files"])
    for fragment in (
        b"-refresh",
        b"fixture-client-secret",
        b"conversation",
        b"other-issuer",
        b"unrelated",
        b"master-local",
        b"do-not-execute",
    ):
        assert fragment not in exposed
    assert str(master) not in json.dumps(payload["config"])
    assert "workspace-1" not in json.dumps(payload["accounts"])
    assert any(
        item["provider"] == "grok" and item["expires_at"] == _iso(NOW + 1000)
        for item in payload["accounts"]
        if item["status"] == "ready"
    )


def test_worker_config_has_local_service_settings_and_remapped_files(homes):
    master, worker = homes
    config = default_config()
    config.enabled = True
    config.launch_config = str(master / "launch")
    config.shared_server.enabled = True
    config.backends["azure"].base_url = "https://example.test/v1"
    config.backends["deepseek"].base_url = "http://[::1]:3010/v1"
    config.capacity.active_profile = "sandbox"
    config.capacity.profiles["sandbox"] = SubscriptionProfileConfig(
        credential_home=str(master / "sandbox-codex"),
        priority=95,
    )
    config.claude_subscriptions.profiles["default"] = ClaudeSubscriptionProfile(
        config_dir=str(master / "external-claude"),
    )
    config.context.related_cwds = [str(master / "project")]
    config.routing.classifier.endpoint = "http://127.0.0.2:9876/v1/chat/completions"
    config.routing.classifier.api_key_file = str(master / "key-file")
    config.routing.classifier.codex_binary = master / "codex-bin"
    config.zellij.namespaces["Markster"].project_roots = [str(master / "markster")]
    _write(master / "key-file", "fixture-classifier-key")
    _write(
        master / ".agentroute/backend-credentials.env",
        (
            "export DEEPSEEK_API_KEY='fixture key $(never-run)'\n"
            "export AGENTROUTE_GROK_BRIDGE_KEY=fixture-master-local-key\n"
        ),
    )
    payload = collect_snapshot(config, extras={"classifier-api-key": master / "key-file"}, now=NOW)

    local = default_config()
    local.enabled = False
    local.launch_config = str(worker / "launcher")
    local.audit.enabled = False
    local.backends["deepseek"].base_url = "http://127.0.0.1:4891/v1"
    local.routing.classifier.endpoint = "http://localhost:4892/v1/chat/completions"
    local.routing.classifier.codex_binary = worker / "codex-bin"
    local.context.related_cwds = [str(worker / "project")]
    local.zellij.namespaces["Markster"].project_roots = [str(worker / "markster")]
    root = worker / "current/files"
    _install_files(payload, root)

    materialized = materialize_config(payload, root, local)
    environment = runtime_environment(payload, root)

    assert materialized.enabled is True
    assert not materialized.shared_server.enabled
    assert not materialized.audit.enabled
    assert materialized.launch_config == local.launch_config
    assert materialized.backends["azure"].base_url == config.backends["azure"].base_url
    assert materialized.backends["deepseek"].base_url == local.backends["deepseek"].base_url
    assert materialized.capacity.active_profile == "sandbox"
    assert materialized.capacity.profiles["sandbox"].credential_home == str(root / "codex/sandbox")
    assert materialized.capacity.profiles["sandbox"].codex_home is None
    assert materialized.claude_subscriptions.profiles["default"].config_dir == str(
        root / "claude/default"
    )
    assert materialized.context.related_cwds == local.context.related_cwds
    assert materialized.routing.classifier.endpoint == local.routing.classifier.endpoint
    assert materialized.routing.classifier.codex_binary == worker / "codex-bin"
    assert materialized.routing.classifier.api_key_file == str(root / "extras/classifier-api-key")
    assert materialized.zellij.namespaces["Markster"] == local.zellij.namespaces["Markster"]
    assert str(master) not in json.dumps(payload["config"])
    assert environment["DEEPSEEK_API_KEY"] == "fixture key $(never-run)"
    assert managed_backend_api_key(root, "DEEPSEEK_API_KEY") == "fixture key $(never-run)"
    assert managed_backend_api_key(root, "AGENTROUTE_GROK_BRIDGE_KEY") is None
    assert environment["GROK_AUTH_PATH"] == str(root / "grok/auth.json")
    assert environment["AGENTROUTE_GEMINI_CREDENTIALS"] == str(
        root / "agentroute/gemini-oauth.json"
    )
    assert "AGENTROUTE_GROK_BRIDGE_KEY" not in environment
    assert "AGENTROUTE_CREDENTIALS_FILE" not in environment
    assert "CODEX_HOME" not in environment


def test_master_refreshes_codex_and_reuses_gemini_token(homes, monkeypatch):
    master, _ = homes
    _codex_login(master / ".codex", "workspace", NOW + 10)
    _write(
        master / ".agentroute/gemini-oauth.json",
        {
            "client_id": "fixture-client",
            "client_secret": "fixture-secret",
            "refresh_token": "fixture-refresh",
        },
    )
    codex_calls, google_calls = [], []

    def refresh_codex(home):
        codex_calls.append(home)
        _codex_login(home, "workspace", NOW + 1000)

    def refresh_google(self, data):
        google_calls.append(data["client_id"])
        return {"access_token": "fixture-fresh-access", "expires_in": 3600}

    monkeypatch.setattr(gateway_chatgpt, "current_login", refresh_codex)
    monkeypatch.setattr(gemini_bridge.GeminiCredential, "_refresh", refresh_google)
    monkeypatch.setattr(gemini_bridge.time, "time", lambda: NOW)
    collector = SnapshotCollector()
    first = collector.collect(default_config(), now=NOW, refresh=True)
    second = collector.collect(default_config(), now=NOW + 10, refresh=True)

    assert codex_calls == [master / ".codex"]
    assert google_calls == ["fixture-client"]
    assert first["files"] == second["files"]
    assert _bundle_json(first, "codex/default/auth.json")["tokens"]["access_token"] == _jwt(
        NOW + 1000
    )
    assert _bundle_json(first, "agentroute/gemini-oauth.json") == {
        "access_token": "fixture-fresh-access",
        "expires_at": NOW + 3600,
    }


def test_exports_still_live_token_when_refresh_fails_and_omits_expired(homes, monkeypatch):
    master, _ = homes
    _codex_login(master / ".codex", "workspace", NOW + 10)

    def fail(_):
        raise gateway_chatgpt.ChatGptLoginError("provider failure with private data")

    monkeypatch.setattr(gateway_chatgpt, "current_login", fail)
    first = collect_snapshot(default_config(), refresh=True, now=NOW)
    second = collect_snapshot(default_config(), refresh=True, now=NOW + 20)
    assert "codex/default/auth.json" in first["files"]
    assert "codex/default/auth.json" not in second["files"]
    ready = next(account for account in first["accounts"] if account["provider"] == "gpt")
    expired = next(account for account in second["accounts"] if account["provider"] == "gpt")
    assert (ready["status"], ready["detail"]) == ("ready", "master-refresh-failed")
    assert expired["status"] == "expired"
    assert "private data" not in json.dumps(first)


def test_vertex_file_and_claude_keychain_use_access_only_adapters(homes, monkeypatch):
    master, _ = homes
    monkeypatch.setenv("AGENTROUTE_GEMINI_TRANSPORT", "vertex")
    monkeypatch.setenv("AGENTROUTE_GEMINI_VERTEX_PROJECT", "fixture-project")
    _write(
        master / ".gemini/oauth_creds.json",
        {
            "access_token": "fixture-vertex-access",
            "expiry_date": (NOW + 3600) * 1000,
            "refresh_token": "fixture-vertex-refresh",
        },
    )
    _write(
        master / ".claude.json",
        {
            "oauthAccount": {
                "accountUuid": "fixture-account",
                "organizationUuid": "fixture-org",
            }
        },
    )
    monkeypatch.setattr(
        claude_profiles.ProfileCredential,
        "_read_keychain",
        lambda self: {
            "claudeAiOauth": {
                "accessToken": "fixture-keychain-access",
                "refreshToken": "fixture-keychain-refresh",
                "expiresAt": (NOW + 900) * 1000,
            },
        },
    )
    result = collect_snapshot(default_config(), now=NOW)
    assert _bundle_json(result, "gemini/oauth_creds.json") == {
        "access_token": "fixture-vertex-access",
        "expiry_date": (NOW + 3600) * 1000,
    }
    assert _bundle_json(result, "claude/default/.credentials.json") == {
        "claudeAiOauth": {
            "accessToken": "fixture-keychain-access",
            "expiresAt": (NOW + 900) * 1000,
        }
    }
    assert result["environment"]["AGENTROUTE_GEMINI_VERTEX_PROJECT"] == "fixture-project"


def test_explicit_extra_aliases_and_unsafe_credential_files(homes):
    master, _ = homes
    auth = master / ".codex/auth.json"
    configured_key = master / "classifier-key"
    _codex_login(auth.parent, "workspace", NOW + 1000)
    auth.chmod(0o644)
    _write(configured_key, "fixture-secret")
    with pytest.raises(ValueError, match="Unsupported fleet extra file alias"):
        collect_snapshot(default_config(), extras={"../../auth.json": auth}, now=NOW)
    symlink = master / "symlink"
    symlink.symlink_to(configured_key)
    with pytest.raises(ValueError, match="Fleet extra file classifier-api-key is unreadable"):
        collect_snapshot(default_config(), extras={"classifier-api-key": symlink}, now=NOW)
    sparse = collect_snapshot(default_config(), now=NOW)
    assert "codex/default/auth.json" not in sparse["files"]
    assert (
        next(item for item in sparse["accounts"] if item["provider"] == "gpt")["status"]
        == "unavailable"
    )


def test_snapshot_installs_and_gateway_uses_external_token_until_expiry(homes, monkeypatch):
    master, worker = homes
    _codex_login(master / ".codex", "workspace", NOW + 10)
    payload = collect_snapshot(default_config(), now=NOW)
    sender = fleet_protocol.create_identity(master / "signer.json", "master", "master-test")
    recipient = fleet_protocol.create_identity(worker / "identity.json", "worker", "worker-test")
    wire = fleet_protocol.seal_snapshot(
        payload,
        sender,
        fleet_protocol.public_identity(recipient),
        1,
    )
    decoded, metadata = fleet_protocol.open_snapshot(
        wire,
        recipient,
        fleet_protocol.public_identity(sender),
    )
    assert decoded == payload
    receipt = fleet_protocol.make_receipt(metadata, recipient)
    assert fleet_protocol.install_snapshot(worker, decoded, metadata, receipt=receipt)
    root = worker / "current/files"
    materialized = materialize_config(decoded, root)
    cred_path = Path(materialized.capacity.profiles["default"].credential_home)
    assert cred_path == root / "codex/default"
    monkeypatch.setenv("AGENTROUTE_FLEET_ACCESS_ONLY", "1")
    monkeypatch.setattr(gateway_chatgpt.time, "time", lambda: NOW + 9)
    assert gateway_chatgpt.current_login(cred_path).account_id == "workspace"
    monkeypatch.setattr(gateway_chatgpt.time, "time", lambda: NOW + 10)
    with pytest.raises(gateway_chatgpt.ChatGptLoginError):
        gateway_chatgpt.current_login(cred_path)


def test_explicit_setup_files_are_data_under_the_worker_extras_directory(homes):
    master, worker = homes
    source = master / "local" / "SKILL.md"
    _write(source, "# Fixture skill\n")
    source.chmod(0o644)
    payload = collect_snapshot(default_config(), extras={"skills/demo/SKILL.md": source}, now=NOW)
    relative = "extras/skills/demo/SKILL.md"
    assert _bundle_file(payload, relative) == b"# Fixture skill\n"
    assert str(source) not in json.dumps(payload)
    root = worker / "current/files"
    assert runtime_environment(payload, root)["AGENTROUTE_FLEET_EXTRAS_DIR"] == str(root / "extras")
    auth_file = master / ".codex/auth.json"
    _codex_login(auth_file.parent, "workspace", NOW + 100)
    with pytest.raises(ValueError, match="is a provider credential store"):
        collect_snapshot(default_config(), extras={"setup/login.json": auth_file}, now=NOW)
    for alias in ("/root/config", "../auth.json", "foo//bar", "win\\path", "classifier-tls-ca.pem"):
        with pytest.raises(ValueError, match="Unsupported fleet extra file alias"):
            bundle.extra_destination(alias)


def test_environment_api_keys_only_come_from_configured_backends_and_classifiers(
    homes, monkeypatch
):
    master, worker = homes
    config = default_config()
    config.routing.classifier.api_key_env = "EXAMPLE_CLASSIFIER_KEY"
    config.routing.classifier.jev_shadow.api_key_env = "EXAMPLE_JEV_KEY"
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "env-azure")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-deepseek")
    monkeypatch.setenv("EXAMPLE_CLASSIFIER_KEY", "env-classifier")
    monkeypatch.setenv("EXAMPLE_JEV_KEY", "env-jev")
    monkeypatch.setenv("AGENTROUTE_GROK_BRIDGE_KEY", "local-client-key")
    monkeypatch.setenv("UNCONFIGURED_KEY", "unconfigured")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "unconfigured-anthropic")
    _write(master / ".agentroute/backend-credentials.env", "export AZURE_OPENAI_API_KEY=stored\n")

    payload = collect_snapshot(config, now=NOW)
    root = worker / "current/files"
    _install_files(payload, root)
    assert _bundle_file(payload, "agentroute/backend-credentials.env") == (
        b"export AZURE_OPENAI_API_KEY=env-azure\n"
        b"export DEEPSEEK_API_KEY=env-deepseek\n"
        b"export EXAMPLE_CLASSIFIER_KEY=env-classifier\n"
        b"export EXAMPLE_JEV_KEY=env-jev\n"
    )
    assert managed_backend_api_key(root, "DEEPSEEK_API_KEY") == "env-deepseek"
    assert runtime_environment(payload, root)["EXAMPLE_CLASSIFIER_KEY"] == "env-classifier"


def test_vertex_env_access_requires_known_expiry_and_uses_earliest_bound(homes, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_GEMINI_TRANSPORT", "vertex")
    monkeypatch.setenv("AGENTROUTE_GEMINI_ACCESS_TOKEN", "opaque-fixture-token")
    unknown = collect_snapshot(default_config(), now=NOW)
    assert "gemini/oauth_creds.json" not in unknown["files"]
    assert {
        "provider": "gemini",
        "profile": "vertex",
        "status": "unsupported",
        "detail": "vertex-access-expiry-unknown",
    } in unknown["accounts"]
    monkeypatch.setenv("AGENTROUTE_GEMINI_ACCESS_TOKEN_EXPIRES_AT", _iso(NOW + 3600))
    bounded = collect_snapshot(default_config(), now=NOW)
    assert _bundle_json(bounded, "gemini/oauth_creds.json") == {
        "access_token": "opaque-fixture-token",
        "expiry_date": (NOW + 3600) * 1000,
    }
    assert "AGENTROUTE_GEMINI_ACCESS_TOKEN" not in bounded["environment"]
    monkeypatch.setenv("AGENTROUTE_GEMINI_ACCESS_TOKEN", _jwt(NOW + 500))
    jwt = collect_snapshot(default_config(), now=NOW)
    assert _bundle_json(jwt, "gemini/oauth_creds.json")["expiry_date"] == (NOW + 500) * 1000
    assert (
        "gemini/oauth_creds.json" not in collect_snapshot(default_config(), now=NOW + 500)["files"]
    )


def test_macos_direct_codex_keychain_uses_native_account_key_and_refresh(homes, monkeypatch):
    master, _ = homes
    home = master / ".codex"
    _write(home / "config.toml", 'cli_auth_credentials_store = "keyring"\n')
    _codex_login(home, "unused-file-workspace", NOW + 1000)
    monkeypatch.setattr(claude_profiles.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        claude_profiles, "profile_credential", lambda *_: pytest.fail("no identity")
    )
    config = default_config()
    config.claude_subscriptions.profiles["default"].enabled = False
    expected_account = "cli|" + hashlib.sha256(str(home.resolve()).encode()).hexdigest()[:16]
    refreshes = []

    def fake_run(command, **kwargs):
        assert command == [
            "/usr/bin/security",
            "find-generic-password",
            "-s",
            "Codex Auth",
            "-a",
            expected_account,
            "-w",
        ]
        assert kwargs["capture_output"] and kwargs["timeout"] == 5
        expiry = NOW + (1000 if refreshes else 20)
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "auth_mode": "chatgpt",
                    "tokens": {
                        "access_token": _jwt(expiry),
                        "id_token": _jwt(NOW + 2000),
                        "account_id": "keychain-workspace",
                        "refresh_token": "fixture-keychain-refresh",
                    },
                }
            ).encode(),
        )

    class FakeAppServer:
        def __init__(self, _binary, *, codex_home, model_provider):
            assert (codex_home, model_provider) == (home, "openai")

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def request(self, method, params):
            refreshes.append((method, params))

    monkeypatch.setattr(bundle.subprocess, "run", fake_run)
    monkeypatch.setattr(bundle, "_CodexAppServer", FakeAppServer)
    payload = collect_snapshot(config, now=NOW, refresh=True)
    login = _bundle_json(payload, "codex/default/auth.json")
    assert refreshes == [("account/read", {"refreshToken": True})]
    assert login["tokens"]["account_id"] == "keychain-workspace"
    assert login["tokens"]["access_token"] == _jwt(NOW + 1000)
    assert login["tokens"]["refresh_token"] == ""
