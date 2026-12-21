import base64
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentroute import fleet
from agentroute.config import default_config, load_config
from agentroute.fleet_protocol import seal_snapshot


@pytest.fixture(autouse=True)
def isolate_worker_environment(monkeypatch):
    for name in (
        "AGENTROUTE_FLEET_ACCESS_ONLY",
        "AGENTROUTE_FLEET_EXTRAS_DIR",
        "GROK_AUTH_PATH",
        "AGENTROUTE_GROK_API_CREDENTIALS_FILE",
        "AGENTROUTE_GEMINI_CREDENTIALS",
        "AGENTROUTE_GEMINI_TOKEN_FILE",
        "AGENTROUTE_GEMINI_MODELS_CACHE",
    ):
        monkeypatch.setenv(name, os.environ.get(name, ""))
        monkeypatch.delenv(name, raising=False)


def snapshot(config=None, token=b"secret"):
    config = config or default_config()
    return {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "config": config.model_dump(mode="json"),
        "files": {"extras/test": base64.b64encode(token).decode()},
        "accounts": [],
        "environment": {},
    }


def setup_pair(tmp_path):
    master_home, worker_home = tmp_path / "master", tmp_path / "worker"
    master = fleet.initialize("master", "master", master_home)
    worker = fleet.initialize("worker", "worker", worker_home)
    fleet.trust_master(master, worker_home)
    fleet.enroll_worker("worker", worker, ["receiver"], master_home)
    return master_home, worker_home, master, worker


def test_push_is_outbound_and_verifies_signed_receipt(tmp_path, monkeypatch):
    master_home, worker_home, _, _ = setup_pair(tmp_path)
    monkeypatch.setattr(
        "agentroute.fleet_bundle.SnapshotCollector.collect", lambda *a, **k: snapshot()
    )
    calls = []

    def transport(argv, pending, timeout):
        envelope = pending.read_bytes()
        calls.append((argv, envelope))
        return json.dumps(fleet.receive(envelope, worker_home)).encode()

    monkeypatch.setattr(fleet, "_send_snapshot", transport)
    result = fleet.push(default_config(), home=master_home)
    assert result["workers"]["worker"]["state"] == "synced"
    assert calls[0][0] == ["receiver"]
    assert b"secret" not in calls[0][1]
    assert (worker_home / "current/files/extras/test").read_bytes() == b"secret"
    assert not (master_home / "pending/worker.json").exists()


def test_uncertain_delivery_retries_identical_packet(tmp_path, monkeypatch):
    master_home, worker_home, _, _ = setup_pair(tmp_path)
    monkeypatch.setattr(
        "agentroute.fleet_bundle.SnapshotCollector.collect", lambda *a, **k: snapshot()
    )
    packets = []

    def transport(argv, pending, timeout):
        envelope = pending.read_bytes()
        packets.append(envelope)
        receipt = fleet.receive(envelope, worker_home)
        if len(packets) == 1:
            raise subprocess.TimeoutExpired(argv, timeout)
        return json.dumps(receipt).encode()

    monkeypatch.setattr(fleet, "_send_snapshot", transport)
    assert fleet.push(default_config(), home=master_home)["workers"]["worker"]["state"] == "pending"
    status = fleet.read_private(master_home / "publish.json")
    assert status["workers"]["worker"]["reason"] == "TimeoutExpired"
    assert fleet.push(default_config(), home=master_home)["workers"]["worker"]["state"] == "synced"
    assert packets[0] == packets[1]


def test_transport_caps_receipt_without_capturing_stderr(tmp_path):
    pending = tmp_path / "pending"
    pending.write_bytes(b"envelope")
    result = fleet._send_snapshot(
        [
            sys.executable,
            "-c",
            "import sys; sys.stderr.buffer.write(b'x' * 1000000); "
            "sys.stdout.buffer.write(sys.stdin.buffer.read())",
        ],
        pending,
        5,
    )
    assert result == b"envelope"
    start = time.monotonic()
    with pytest.raises(fleet.FleetError, match="output exceeded"):
        fleet._send_snapshot(
            [sys.executable, "-c", "import os, time; os.write(1, b'x' * 1000000); time.sleep(20)"],
            pending,
            5,
        )
    assert time.monotonic() - start < 5


def test_transport_times_out_when_descendant_holds_receipt_pipe(tmp_path):
    pending = tmp_path / "pending"
    pending.write_bytes(b"envelope")
    should_not_exist = tmp_path / "child-survived"
    with pytest.raises(subprocess.TimeoutExpired):
        fleet._send_snapshot(
            [
                sys.executable,
                "-c",
                "import os, pathlib, sys, time\nif os.fork() == 0:\n"
                "    time.sleep(2)\n    pathlib.Path(sys.argv[1]).touch()\n",
                str(should_not_exist),
            ],
            pending,
            1,
        )
    time.sleep(1.2)
    assert not should_not_exist.exists()


def test_worker_overlay_pins_account_files_and_preserves_local_history(tmp_path, monkeypatch):
    master_home, worker_home, _, worker = setup_pair(tmp_path)
    monkeypatch.setenv("AGENTROUTE_HOME", str(worker_home.parent))
    # Worker home uses the installed fleet directory in this test.
    actual = worker_home.parent / "fleet"
    worker_home.rename(actual)
    config = default_config()
    config.routing.backend_by_tier["normal"] = "claude"
    master = fleet.read_private(master_home / "identity.json")
    envelope = seal_snapshot(snapshot(config), master, worker, 1)
    fleet.receive(envelope, actual)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "local-history"))
    loaded = load_config()
    assert loaded.routing.backend_by_tier["normal"] == "claude"
    assert Path(loaded.capacity.profiles["default"].credential_home).is_relative_to(actual)
    assert Path(__import__("os").environ["CODEX_HOME"]) == tmp_path / "local-history"
    assert __import__("os").environ["AGENTROUTE_FLEET_ACCESS_ONLY"] == "1"


def test_running_claude_reader_observes_new_push_without_local_refresh(tmp_path, monkeypatch):
    from agentroute.claude_profiles import profile_credential
    from agentroute.config import ClaudeSubscriptionProfile

    master_home, worker_home, _, worker = setup_pair(tmp_path)
    actual = worker_home.parent / "fleet"
    worker_home.rename(actual)
    monkeypatch.setenv("AGENTROUTE_HOME", str(actual.parent))
    monkeypatch.setenv("AGENTROUTE_FLEET_ACCESS_ONLY", "1")
    master = fleet.read_private(master_home / "identity.json")
    config = default_config()
    config.claude_subscriptions.profiles = {"default": ClaudeSubscriptionProfile()}

    def credential(value):
        body = snapshot(config)
        body["files"]["claude/default/.credentials.json"] = base64.b64encode(
            json.dumps(
                {"claudeAiOauth": {"accessToken": value, "expiresAt": 4102444800000}}
            ).encode()
        ).decode()
        return body

    fleet.receive(seal_snapshot(credential("first"), master, worker, 1), actual)
    source = profile_credential(load_config())
    assert source.token() == "first"
    fleet.receive(seal_snapshot(credential("second"), master, worker, 2), actual)
    assert source.token() == "second"


def test_multiple_worker_failures_do_not_block_other_workers(tmp_path, monkeypatch):
    master_home, _, master, _ = setup_pair(tmp_path)
    second_home = tmp_path / "second"
    second = fleet.initialize("worker", "second", second_home)
    fleet.trust_master(master, second_home)
    fleet.enroll_worker("second", second, ["second"], master_home)
    bundle = snapshot()
    bundle["accounts"] = [{"provider": "gpt", "profile": "default", "status": "ready"}]
    monkeypatch.setattr("agentroute.fleet_bundle.SnapshotCollector.collect", lambda *a, **k: bundle)

    def transport(argv, pending, timeout):
        if argv == ["receiver"]:
            return b"invalid-receipt-with-secret"
        return json.dumps(fleet.receive(pending.read_bytes(), second_home)).encode()

    monkeypatch.setattr(fleet, "_send_snapshot", transport)
    result = fleet.push(default_config(), home=master_home)
    assert result["workers"]["worker"]["state"] == "pending"
    assert result["workers"]["second"]["state"] == "synced"
    state_path = master_home / "publish.json"
    status = fleet.read_private(state_path)
    assert status["workers"] == result["workers"]
    assert status["accounts"] == bundle["accounts"]
    assert status["accounts_at"] == bundle["created_at"]
    assert "secret" not in state_path.read_text()

    last_synced = result["workers"]["second"]["generation"]
    monkeypatch.setattr(fleet, "_send_snapshot", lambda argv, pending, timeout: b"invalid")
    result = fleet.push(default_config(), worker="second", home=master_home)
    assert result["workers"]["second"]["state"] == "pending"
    assert result["workers"]["second"]["last_synced_generation"] == last_synced


def test_same_process_gateway_and_gemini_read_new_generation(tmp_path, monkeypatch):
    from agentroute.gateway import backend_api_key
    from agentroute.gemini_bridge import GeminiCredential

    master_home, worker_home, _, worker = setup_pair(tmp_path)
    actual = worker_home.parent / "fleet"
    worker_home.rename(actual)
    monkeypatch.setenv("AGENTROUTE_HOME", str(actual.parent))
    monkeypatch.setenv("AGENTROUTE_FLEET_ACCESS_ONLY", "1")
    master = fleet.read_private(master_home / "identity.json")
    config = default_config()
    config.backends["deepseek"].api_key_env = "DEEPSEEK_API_KEY"

    def bundle(value):
        body = snapshot(config)
        body["files"]["agentroute/backend-credentials.env"] = base64.b64encode(
            f"export DEEPSEEK_API_KEY={value}\n".encode()
        ).decode()
        body["files"]["agentroute/gemini-oauth.json"] = base64.b64encode(
            json.dumps({"access_token": value, "expires_at": 4102444800}).encode()
        ).decode()
        return body

    fleet.receive(seal_snapshot(bundle("first"), master, worker, 1), actual)
    source = GeminiCredential()
    assert source.token() == "first"
    assert backend_api_key(config, "deepseek") == "first"
    fleet.receive(seal_snapshot(bundle("second"), master, worker, 2), actual)
    assert source.token() == "second"
    assert backend_api_key(config, "deepseek") == "second"


def test_invalid_outbox_is_quarantined_without_stopping_other_workers(tmp_path, monkeypatch):
    master_home, _, _, _ = setup_pair(tmp_path)
    pending = master_home / "pending/worker.json"
    pending.parent.mkdir(mode=0o700)
    pending.write_bytes(b"partial")
    result = fleet.push(default_config(), home=master_home)
    assert result["workers"]["worker"]["state"] == "invalid_pending"
    assert pending.with_suffix(".invalid").read_bytes() == b"partial"
    assert fleet.read_private(master_home / "publish.json")["workers"] == result["workers"]


def test_invalid_worker_name_cannot_address_files_outside_outbox(tmp_path):
    master_home, _, _, worker = setup_pair(tmp_path)
    settings_path = master_home / "master.json"
    unsafe = {**worker, "id": "../master"}
    with pytest.raises(fleet.FleetError, match="identity"):
        fleet.enroll_worker("../master", unsafe, ["receiver"], master_home)

    settings = fleet.read_private(settings_path)
    settings["workers"]["../master"] = {"enrollment": unsafe, "transport": ["receiver"]}
    fleet.private_json(settings_path, settings)
    (master_home / "pending").mkdir(mode=0o700)
    result = fleet.push(default_config(), worker="../master", home=master_home)
    assert result["workers"]["../master"]["state"] == "invalid_enrollment"
    assert fleet.read_private(settings_path) == settings


def test_worker_local_overrides_are_applied_on_config_read(tmp_path, monkeypatch):
    master_home, worker_home, master, worker = setup_pair(tmp_path)
    actual = worker_home.parent / "fleet"
    worker_home.rename(actual)
    fleet.trust_master(
        master, actual, {"backends": {"deepseek": {"base_url": "http://127.0.0.1:7777/v1"}}}
    )
    monkeypatch.setenv("AGENTROUTE_HOME", str(actual.parent))
    identity = fleet.read_private(master_home / "identity.json")
    fleet.receive(seal_snapshot(snapshot(), identity, worker, 1), actual)
    assert load_config().backends["deepseek"].base_url == "http://127.0.0.1:7777/v1"


def test_managed_worker_save_does_not_overwrite_local_config(tmp_path, monkeypatch):
    from agentroute.config import save_config

    master_home, worker_home, _, worker = setup_pair(tmp_path)
    actual = worker_home.parent / "fleet"
    worker_home.rename(actual)
    monkeypatch.setenv("AGENTROUTE_HOME", str(actual.parent))
    local = actual.parent / "config.yaml"
    local.write_text(__import__("yaml").safe_dump(default_config().model_dump(mode="json")))
    original = local.read_bytes()
    identity = fleet.read_private(master_home / "identity.json")
    fleet.receive(seal_snapshot(snapshot(), identity, worker, 1), actual)
    import pytest

    with pytest.raises(ValueError, match="managed by sync"):
        save_config(load_config())
    assert local.read_bytes() == original


def test_native_token_reloads_key_but_rejects_endpoint_change(tmp_path, monkeypatch):
    import hashlib

    from agentroute.config import ExecutionBackendConfig, ModelTarget

    master_home, worker_home, _, worker = setup_pair(tmp_path)
    actual = worker_home.parent / "fleet"
    worker_home.rename(actual)
    monkeypatch.setenv("AGENTROUTE_HOME", str(actual.parent))
    master = fleet.read_private(master_home / "identity.json")
    config = default_config()
    config.backends["custom"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="custom",
        display_name="Custom",
        base_url="https://first.example/v1",
        api_key_env="CUSTOM_KEY",
        tiers={"fast": ModelTarget(model="model"), "normal": ModelTarget(model="model")},
    )

    def body(key):
        data = snapshot(config)
        data["files"]["agentroute/backend-credentials.env"] = base64.b64encode(
            f"export CUSTOM_KEY={key}\n".encode()
        ).decode()
        return data

    digest = hashlib.sha256(b"https://first.example/v1").hexdigest()
    fleet.receive(seal_snapshot(body("first"), master, worker, 1), actual)
    assert fleet.native_token("custom", digest) == "first"
    fleet.receive(seal_snapshot(body("second"), master, worker, 2), actual)
    assert fleet.native_token("custom", digest) == "second"
    config.backends["custom"].base_url = "https://second.example/v1"
    fleet.receive(seal_snapshot(body("third"), master, worker, 3), actual)
    with pytest.raises(ValueError, match="endpoint changed"):
        fleet.native_token("custom", digest)


def test_classifier_keys_are_bound_to_config_snapshot(tmp_path, monkeypatch):
    from agentroute.classifier import read_api_key

    master_home, worker_home, _, worker = setup_pair(tmp_path)
    actual = worker_home.parent / "fleet"
    worker_home.rename(actual)
    monkeypatch.setenv("AGENTROUTE_HOME", str(actual.parent))
    master = fleet.read_private(master_home / "identity.json")
    config = default_config()
    config.routing.classifier.api_key_env = "CLASSIFIER_KEY"

    def body(key):
        payload = snapshot(config)
        payload["files"]["agentroute/backend-credentials.env"] = base64.b64encode(
            f"export CLASSIFIER_KEY={key}\n".encode()
        ).decode()
        return payload

    fleet.receive(seal_snapshot(body("first"), master, worker, 1), actual)
    selected = load_config().routing.classifier
    fleet.receive(seal_snapshot(body("second"), master, worker, 2), actual)
    assert read_api_key(selected) == "first"
    assert read_api_key(load_config().routing.classifier) == "second"


def test_missing_optional_classifier_key_does_not_break_worker_routes(tmp_path, monkeypatch):
    master_home, worker_home, master_public, worker = setup_pair(tmp_path)
    actual = worker_home.parent / "fleet"
    worker_home.rename(actual)
    monkeypatch.setenv("AGENTROUTE_HOME", str(actual.parent))
    fleet.trust_master(
        master_public,
        actual,
        {"routing": {"classifier": {"api_key_file": str(tmp_path / "missing-key")}}},
    )
    identity = fleet.read_private(master_home / "identity.json")
    fleet.receive(seal_snapshot(snapshot(), identity, worker, 1), actual)
    loaded = load_config()
    assert loaded.backends["gpt"].enabled
    from agentroute.classifier import read_api_key

    assert read_api_key(loaded.routing.classifier) is None


def test_native_launch_rejects_reassigned_credential_binding(tmp_path, monkeypatch):
    from agentroute.config import ExecutionBackendConfig, ModelTarget

    master_home, worker_home, _, worker = setup_pair(tmp_path)
    actual = worker_home.parent / "fleet"
    worker_home.rename(actual)
    monkeypatch.setenv("AGENTROUTE_HOME", str(actual.parent))
    identity = fleet.read_private(master_home / "identity.json")
    config = default_config()
    config.backends["custom"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="custom",
        display_name="Custom",
        base_url="https://same.example/v1",
        api_key_env="OLD_KEY",
        api_key_header="api-key",
        tiers={"fast": ModelTarget(model="model"), "normal": ModelTarget(model="model")},
    )
    fleet.receive(seal_snapshot(snapshot(config), identity, worker, 1), actual)
    old = load_config()
    config.backends["custom"].api_key_env = "NEW_KEY"
    fleet.receive(seal_snapshot(snapshot(config), identity, worker, 2), actual)
    with pytest.raises(ValueError, match="changed during launch"):
        fleet.worker_environment({}, old)


def test_worker_snapshot_key_makes_backend_ready(tmp_path, monkeypatch):
    from agentroute.providers import backend_readiness

    master_home, worker_home, _, worker = setup_pair(tmp_path)
    actual = worker_home.parent / "fleet"
    worker_home.rename(actual)
    monkeypatch.setenv("AGENTROUTE_HOME", str(actual.parent))
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    master = fleet.read_private(master_home / "identity.json")
    config = default_config()
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = "https://example.openai.azure.com/openai/v1"
    payload = snapshot(config)
    payload["files"]["agentroute/backend-credentials.env"] = base64.b64encode(
        b"export AZURE_OPENAI_API_KEY=managed\n"
    ).decode()

    # The local credential file is absent; only the snapshot carries the key.
    assert not (actual.parent / "backend-credentials.env").exists()
    fleet.receive(seal_snapshot(payload, master, worker, 1), actual)

    assert backend_readiness(load_config(), "azure") == (True, [])
