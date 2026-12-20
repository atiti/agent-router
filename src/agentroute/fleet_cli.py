"""Built-in master push and worker enrollment commands."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import typer

from . import fleet
from .config import load_config

app = typer.Typer(
    no_args_is_help=True, help="Push setup and logins from one master to enrolled workers."
)


@app.command("init")
def init(role: str, name: str) -> None:
    """Create this machine's private identity; print its public enrollment only."""
    try:
        typer.echo(json.dumps(fleet.initialize(role, name), indent=2))
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error


@app.command("add")
def add(name: str, enrollment: Path, transport: Path) -> None:
    """Enroll a worker and an outbound transport JSON argument array."""
    try:
        fleet.enroll_worker(
            name, json.loads(enrollment.read_text()), json.loads(transport.read_text())
        )
    except (OSError, ValueError) as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(f"Enrolled {name}; the master will push without opening a listener.")


@app.command("trust")
def trust(enrollment: Path, overrides: Path | None = None) -> None:
    """Trust a master public enrollment and optional worker-local setting overrides."""
    try:
        fleet.trust_master(
            json.loads(enrollment.read_text()),
            overrides=json.loads(overrides.read_text()) if overrides else None,
        )
    except (OSError, ValueError) as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo("Trusted master; ready for encrypted updates on stdin.")


@app.command("receive")
def receive() -> None:
    """Apply an authenticated encrypted snapshot from stdin and return a signed receipt."""
    from .fleet_protocol import MAX_ENVELOPE_BYTES

    try:
        envelope = sys.stdin.buffer.read(MAX_ENVELOPE_BYTES + 1)
        receipt = fleet.receive(envelope)
    except (OSError, ValueError) as error:
        typer.echo(f"Fleet update rejected: {type(error).__name__}", err=True)
        raise typer.Exit(1) from error
    typer.echo(json.dumps(receipt, separators=(",", ":")))


@app.command("push")
def push(worker: str | None = None, timeout: int = 60) -> None:
    """Refresh master-owned logins and push a revision to one or all enrolled workers."""
    try:
        result = fleet.push(load_config(), worker=worker, timeout=timeout)
    except (OSError, ValueError) as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(json.dumps(result, indent=2))
    if any(row["state"] != "synced" for row in result["workers"].values()):
        raise typer.Exit(1)


@app.command("status")
def status() -> None:
    """Show role, enrolled workers and last sync receipts without login material."""
    home = fleet.fleet_home()
    result = {}
    for name in ("master", "worker"):
        path = home / f"{name}.json"
        if path.exists():
            settings = fleet.read_private(path)
            result.update(role=name, id=settings["id"])
            if name == "master":
                result["workers"] = list(settings.get("workers", {}))
    state = home / "publish.json"
    if state.exists():
        published = fleet.read_private(state)
        result["last_push"] = published.get("workers", {})
        result["accounts"] = published.get("accounts", [])
    current = home / "current" / "metadata.json"
    if current.exists():
        metadata = json.loads(current.read_text())
        result["installed"] = {key: metadata.get(key) for key in ("generation", "master_id")}
        accounts = home / "current" / "accounts.json"
        if accounts.exists():
            result["accounts"] = json.loads(accounts.read_text())
    typer.echo(json.dumps(result, indent=2))


@app.command("run")
def run(interval: int = typer.Option(300, min=30), once: bool = False) -> None:
    """Run periodic master pushes; service managers can supervise this command."""
    while True:
        failed = False
        try:
            result = fleet.push(load_config())
            failed = any(row["state"] != "synced" for row in result["workers"].values())
            typer.echo(json.dumps(result, separators=(",", ":")), err=True)
        except (OSError, ValueError) as error:
            failed = True
            typer.echo(f"Fleet push held: {type(error).__name__}", err=True)
        if once:
            if failed:
                raise typer.Exit(1)
            return
        time.sleep(interval)


@app.command("schedule")
def schedule(interval: int = typer.Option(300, min=30), remove: bool = False) -> None:
    """Install the master's periodic push job on macOS or Linux."""
    import os
    import platform
    import plistlib
    import subprocess

    from .bridge_service import _agentroute_executable

    home = fleet.fleet_home()
    fleet.read_private(home / "master.json")
    executable = str(_agentroute_executable())
    label = "com.agentroute.fleet-sync"
    system = platform.system()
    if system == "Darwin":
        path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        payload = {
            "Label": label,
            "ProgramArguments": [executable, "sync", "run", "--once"],
            "RunAtLoad": True,
            "StartInterval": interval,
            "StandardOutPath": str(home / "schedule.log"),
            "StandardErrorPath": str(home / "schedule.log"),
            "EnvironmentVariables": {
                "AGENTROUTE_HOME": str(home.parent),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            },
        }
        domain = f"gui/{os.getuid()}"
        if path.is_symlink():
            raise typer.BadParameter("Refusing symlinked schedule")
        if path.exists():
            existing = plistlib.loads(path.read_bytes())
            if existing.get("Label") != label or existing.get("ProgramArguments", [])[:2] != [
                executable,
                "sync",
            ]:
                raise typer.BadParameter("Existing job does not belong to AgentRoute sync")
            subprocess.run(
                ["launchctl", "bootout", f"{domain}/{label}"],
                check=False,
                capture_output=True,
                timeout=20,
            )
        if remove:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(plistlib.dumps(payload))
            os.chmod(path, 0o600)
            subprocess.run(
                ["launchctl", "bootstrap", domain, str(path)],
                check=True,
                capture_output=True,
                timeout=20,
            )
    elif system == "Linux":
        directory = Path.home() / ".config" / "systemd" / "user"
        directory.mkdir(parents=True, exist_ok=True)
        service = directory / "agentroute-sync.service"
        timer = directory / "agentroute-sync.timer"
        if any(path.is_symlink() for path in (service, timer)):
            raise typer.BadParameter("Refusing symlinked schedule")
        for path in (service, timer):
            if path.exists() and not path.read_text().startswith("# Managed by AgentRoute sync\n"):
                raise typer.BadParameter("Existing schedule does not belong to AgentRoute sync")
        if remove:
            subprocess.run(
                ["systemctl", "--user", "disable", "--now", timer.name],
                check=False,
                capture_output=True,
                timeout=20,
            )
            service.unlink(missing_ok=True)
            timer.unlink(missing_ok=True)
        else:
            fleet.private_bytes(
                service,
                (
                    "# Managed by AgentRoute sync\n[Unit]\nDescription=AgentRoute master push\n"
                    "[Service]\nType=oneshot\n"
                    + f'ExecStart="{executable}" sync run --once\n'
                    + f'Environment="AGENTROUTE_HOME={home.parent}"\n'
                ).encode(),
            )
            fleet.private_bytes(
                timer,
                (
                    "# Managed by AgentRoute sync\n[Unit]\nDescription=AgentRoute periodic push\n"
                    "[Timer]\n"
                    + f"OnBootSec=30s\nOnUnitActiveSec={interval}s\nPersistent=true\n"
                    + "[Install]\nWantedBy=timers.target\n"
                ).encode(),
            )
            subprocess.run(
                ["systemctl", "--user", "daemon-reload"],
                check=True,
                capture_output=True,
                timeout=20,
            )
            subprocess.run(
                ["systemctl", "--user", "enable", "--now", timer.name],
                check=True,
                capture_output=True,
                timeout=20,
            )
    else:
        raise typer.BadParameter("Use your service manager to run `agentroute sync run` on this OS")
    typer.echo("Periodic push schedule removed." if remove else "Periodic push schedule installed.")


@app.command("extra")
def extra(alias: str, source: Path, remove: bool = False) -> None:
    """Allowlist a setup file for encrypted distribution under the worker extras directory."""
    from .fleet_bundle import extra_destination

    try:
        extra_destination(alias)
        home = fleet.fleet_home()
        settings = fleet.read_private(home / "master.json")
        extras = settings.setdefault("extras", {})
        if remove:
            extras.pop(alias, None)
        else:
            extras[alias] = str(source.expanduser().resolve(strict=True))
        fleet.private_json(home / "master.json", settings)
    except (OSError, ValueError) as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(f"Setup file {alias} {'removed' if remove else 'allowlisted'}.")


@app.command("token", hidden=True)
def token(name: str, endpoint_digest: str) -> None:
    """Resolve a current native provider key, bound to the launch's endpoint."""
    try:
        value = fleet.native_token(name, endpoint_digest)
    except (OSError, ValueError) as error:
        typer.echo(f"Managed credential unavailable: {type(error).__name__}", err=True)
        raise typer.Exit(1) from error
    typer.echo(value)
