import json
from pathlib import Path

from typer.testing import CliRunner

from agentroute import fleet
from agentroute.cli import app


def test_cli_pair_and_receive_are_builtin(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    runner = CliRunner()
    result = runner.invoke(app, ["sync", "init", "master", "master"])
    assert result.exit_code == 0, result.output
    public = json.loads(result.output)
    assert set(public) == {"version", "id", "signing_key"}
    assert "private" not in result.output
    assert runner.invoke(app, ["sync", "status"]).exit_code == 0


def test_schedule_does_not_destroy_unrelated_linux_units(tmp_path, monkeypatch):
    import platform

    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    fleet.initialize("master", "master")
    directory = tmp_path / ".config/systemd/user"
    directory.mkdir(parents=True)
    service = directory / "agentroute-sync.service"
    service.write_text("[Service]\nExecStart=important-job\n")
    result = CliRunner().invoke(app, ["sync", "schedule", "--remove"])
    assert result.exit_code != 0
    assert service.read_text() == "[Service]\nExecStart=important-job\n"


def test_once_reports_failed_push_to_supervisor(monkeypatch):
    monkeypatch.setattr(
        fleet, "push", lambda *a, **k: {"workers": {"worker": {"state": "pending"}}}
    )
    result = CliRunner().invoke(app, ["sync", "run", "--once"])
    assert result.exit_code == 1


def test_worker_launch_materializes_new_native_backend(tmp_path, monkeypatch):
    import base64
    from datetime import datetime, timezone

    from agentroute.config import ExecutionBackendConfig, ModelTarget, default_config
    from agentroute.fleet_protocol import seal_snapshot
    from agentroute.launcher import launch_codex

    master_home = tmp_path / "master"
    worker_root = tmp_path / "worker"
    worker_home = worker_root / "fleet"
    master_public = fleet.initialize("master", "master", master_home)
    worker_public = fleet.initialize("worker", "worker", worker_home)
    fleet.trust_master(master_public, worker_home)
    config = default_config()
    config.backends["custom"] = ExecutionBackendConfig(
        enabled=True,
        codex_provider="custom",
        display_name="Custom",
        base_url="https://custom.example/v1",
        tiers={
            "normal": ModelTarget(model="custom-model"),
            "fast": ModelTarget(model="custom-model"),
        },
    )
    config.routing.backend_by_tier["normal"] = "custom"
    payload = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "config": config.model_dump(mode="json"),
        "files": {"extras/readme": base64.b64encode(b"setup").decode()},
    }
    master = fleet.read_private(master_home / "identity.json")
    fleet.receive(seal_snapshot(payload, master, worker_public, 1), worker_home)
    monkeypatch.setenv("AGENTROUTE_HOME", str(worker_root))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "history"))
    monkeypatch.setenv("AGENTROUTE_FLEET_ACCESS_ONLY", "")

    captured = []

    def exited(*args):
        captured.extend(args[1])
        raise RuntimeError("executed")

    monkeypatch.setattr("os.execve", exited)
    import pytest

    with pytest.raises(RuntimeError, match="executed"):
        launch_codex(Path("/bin/true"), ["--version"])
    assert not (tmp_path / "history/config.toml").exists()
    assert any(item.startswith("model_providers.custom=") for item in captured)
    assert any("https://custom.example/v1" in item for item in captured)


def test_add_with_listener_url_and_fleet_view(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "master"))
    runner = CliRunner()
    assert runner.invoke(app, ["sync", "init", "master", "master"]).exit_code == 0
    worker = fleet.initialize("worker", "worker-a", tmp_path / "worker")
    enrollment = tmp_path / "worker.json"
    enrollment.write_text(json.dumps(worker))
    both = runner.invoke(app, ["sync", "add", "worker-a", str(enrollment)])
    assert both.exit_code != 0
    result = runner.invoke(
        app, ["sync", "add", "worker-a", str(enrollment), "--url", "http://100.64.0.5:8097"]
    )
    assert result.exit_code == 0, result.output
    view = runner.invoke(app, ["sync", "fleet", "--json"])
    assert view.exit_code == 0, view.output
    rows = json.loads(view.output)["workers"]
    assert rows[0]["worker"] == "worker-a"
    assert rows[0]["transport"] == "http://100.64.0.5:8097"
    assert rows[0]["state"] == "never"
    table = runner.invoke(app, ["sync", "fleet"])
    assert table.exit_code == 0 and "worker-a" in table.output


def test_top_level_fleet_command_matches_sync_fleet(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "master"))
    runner = CliRunner()
    assert runner.invoke(app, ["sync", "init", "master", "master"]).exit_code == 0
    worker = fleet.initialize("worker", "worker-a", tmp_path / "worker")
    fleet.enroll_worker("worker-a", worker, {"url": "http://100.64.0.5:8097"})
    assert json.loads(runner.invoke(app, ["fleet", "--json"]).output) == json.loads(
        runner.invoke(app, ["sync", "fleet", "--json"]).output
    )
    assert "worker-a" in runner.invoke(app, ["fleet"]).output
    assert runner.invoke(app, ["fleet", "--help"]).exit_code == 0


def test_fleet_overview_colors_health_expiry_and_usage():
    import time

    from rich.console import Console

    from agentroute import fleet_cli

    now = time.time()
    iso = lambda seconds: time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now + seconds))  # noqa: E731
    assert fleet_cli.expiry_text(iso(3 * 86400), None, now).style == "green"
    assert fleet_cli.expiry_text(iso(5 * 3600), None, now).style == "yellow"
    assert fleet_cli.expiry_text(iso(1800), None, now).style == "red"
    assert fleet_cli.expiry_text(iso(-60), None, now).plain.startswith("expired")
    assert fleet_cli.expiry_text(None, "managed-api-key-missing", now).style == "red"
    assert fleet_cli.expiry_text(None, None, now).plain == "no expiry"
    assert fleet_cli.age_text(now - 60, now).style == "green"
    assert fleet_cli.age_text(now - 2400, now).style == "yellow"
    assert fleet_cli.age_text(now - 7200, now).style == "red"
    assert fleet_cli.age_text(None, now).plain == "never"
    assert fleet_cli.sync_state("synced") == ("●", "green")
    assert fleet_cli.sync_state("collection_failed")[1] == "red"
    assert fleet_cli.compact_number(1_250_000) == "1.2M" and fleet_cli.compact_number(999) == "999"
    assert fleet_cli.share_bar(1, 2).plain.count("█") == 7

    report = {
        "master": "mac",
        "generation": 3,
        "accounts": [
            {"provider": "claude", "profile": "a", "status": "ready", "expires_at": iso(3600)},
            {
                "provider": "gemini",
                "profile": "b",
                "status": "unavailable",
                "detail": "login-missing",
            },
        ],
        "workers": [
            {
                "worker": "w1",
                "enabled": True,
                "transport": "http://100.64.0.5:8097",
                "state": "synced",
                "last_synced_at": now - 30,
                "last_synced_generation": 3,
                "reason": None,
                "live": {
                    "generation": 3,
                    "agentroute_version": "0.5.97",
                    "usage_7d": [
                        {
                            "backend": "gpt",
                            "requests": 30,
                            "failures": 0,
                            "input_tokens": 4_000_000,
                            "output_tokens": 90_000,
                            "last_day": "2026-12-21",
                        },
                        {
                            "backend": "claude",
                            "requests": 10,
                            "failures": 2,
                            "input_tokens": 800,
                            "output_tokens": 50,
                            "last_day": "2026-12-20",
                        },
                    ],
                },
            },
            {
                "worker": "w2",
                "enabled": False,
                "transport": "command",
                "state": "pending",
                "last_synced_at": None,
                "last_synced_generation": None,
                "reason": "TimeoutExpired",
            },
        ],
    }
    console = Console(record=True, width=120, force_terminal=True, color_system="truecolor")
    fleet_cli.render_fleet(report, console, now)
    plain = console.export_text(clear=False)
    styled = console.export_text(styles=True)
    assert "1 synced · 1 need attention" in plain
    assert "w2 (disabled)" in plain and "TimeoutExpired" in plain
    assert "4.0M" in plain and "█" in plain and "login-missing" in plain
    assert "\x1b[" in styled


def test_add_with_login_scope_shows_in_the_fleet_view(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "master"))
    runner = CliRunner()
    assert runner.invoke(app, ["sync", "init", "master", "master"]).exit_code == 0
    worker = fleet.initialize("worker", "voice", tmp_path / "worker")
    enrollment = tmp_path / "worker.json"
    enrollment.write_text(json.dumps(worker))
    args = ["sync", "add", "voice", str(enrollment), "--url", "http://100.64.0.5:8098"]
    assert runner.invoke(app, [*args, "--accounts", "gpt/markster, claude"]).exit_code == 0
    rows = json.loads(runner.invoke(app, ["fleet", "--json"]).output)["workers"]
    assert rows[0]["accounts"] == ["claude", "gpt/markster"]
    table = runner.invoke(app, ["fleet"], env={"COLUMNS": "200"})
    assert "claude, gpt/markster" in table.output
    # Adding again without a scope keeps it; --all-accounts widens it.
    assert runner.invoke(app, args).exit_code == 0
    assert json.loads(runner.invoke(app, ["fleet", "--json"]).output)["workers"][0]["accounts"]
    assert runner.invoke(app, [*args, "--all-accounts"]).exit_code == 0
    assert (
        json.loads(runner.invoke(app, ["fleet", "--json"]).output)["workers"][0]["accounts"] is None
    )
    assert runner.invoke(app, [*args, "--accounts", "BAD NAME"]).exit_code != 0
