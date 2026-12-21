"""Built-in master push and worker enrollment commands."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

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
def add(
    name: str,
    enrollment: Path,
    transport: Path | None = typer.Argument(None, help="JSON transport file: argv array or {url}."),
    url: str | None = typer.Option(
        None, help="Worker listener URL, for example http://100.64.0.5:8097."
    ),
    accounts: str | None = typer.Option(
        None,
        help="Comma-separated logins this worker may receive, such as gpt or claude/second. "
        "Default is every login, and an existing scope is kept.",
    ),
    all_accounts: bool = typer.Option(
        False, "--all-accounts", help="Remove an existing login scope and send every login."
    ),
) -> None:
    """Enroll a worker with a listener URL or an outbound transport command."""
    if (transport is None) == (url is None):
        raise typer.BadParameter("Give either a transport file or --url")
    try:
        target = {"url": url} if url else json.loads(transport.read_text())
        scope = [item.strip() for item in accounts.split(",") if item.strip()] if accounts else None
        fleet.enroll_worker(
            name,
            json.loads(enrollment.read_text()),
            target,
            accounts=scope,
            all_accounts=all_accounts,
        )
    except (OSError, ValueError) as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(f"Enrolled {name}; the master will push without opening a listener.")


@app.command("listen")
def listen(
    host: str = typer.Option(
        "127.0.0.1", help="Interface to bind. Use a private address, such as a Tailscale IP."
    ),
    port: int = typer.Option(8097, help="Port to bind."),
) -> None:
    """Accept authenticated master pushes and status requests on this worker."""
    from .fleet_listener import serve

    try:
        serve(host=host, port=port)
    except (OSError, ValueError) as error:
        raise typer.BadParameter(str(error)) from error


PROVIDER_STYLES = {
    "gpt": "green",
    "claude": "dark_orange",
    "grok": "bright_white",
    "grok-api": "bright_white",
    "azure": "blue",
    "azure-direct": "blue",
    "deepseek": "cyan",
    "gemini": "magenta",
    "strata-gpu": "yellow",
}
SYNC_STATES = {
    "synced": ("●", "green"),
    "pending": ("◐", "yellow"),
    "never": ("○", "dim"),
}


def sync_state(state: str) -> tuple[str, str]:
    """Return an icon and rich style for a push state. Unknown states are failures."""
    return SYNC_STATES.get(state, ("✖", "red"))


def span_text(seconds: float) -> str:
    seconds = int(abs(seconds))
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    if seconds < 2 * 86400:
        hours, minutes = divmod(seconds // 60, 60)
        return f"{hours}h {minutes:02d}m" if hours < 10 else f"{hours}h"
    return f"{seconds // 86400}d"


def age_text(value: float | None, now: float) -> Text:
    """How long ago a sync happened. Fresh is green, a missed schedule turns yellow then red."""
    if not value:
        return Text("never", style="dim")
    age = max(0.0, now - value)
    style = "green" if age < 900 else "yellow" if age < 3600 else "red"
    return Text(f"{span_text(age)} ago", style=style)


def expiry_text(expires_at: str | None, detail: str | None, now: float) -> Text:
    """Time left on a login. Soon-to-expire logins matter because only the master renews them."""
    from datetime import datetime, timezone

    if not expires_at:
        return Text(detail or "no expiry", style="red" if detail else "dim")
    try:
        parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return Text(expires_at, style="dim")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    left = parsed.timestamp() - now
    if left <= 0:
        return Text(f"expired {span_text(left)} ago", style="bold red")
    style = "red" if left < 7200 else "yellow" if left < 86400 else "green"
    return Text(f"in {span_text(left)}", style=style)


def compact_number(value: int) -> str:
    for limit, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "k")):
        if value >= limit:
            return f"{value / limit:.1f}{suffix}"
    return str(value)


def share_bar(part: int, whole: int, width: int = 14) -> Text:
    filled = round(width * part / whole) if whole else 0
    bar = Text("█" * filled, style="cyan")
    bar.append("░" * (width - filled), style="grey30")
    return bar


def collect_fleet(live: bool) -> dict:
    home = fleet.fleet_home()
    try:
        settings = fleet.read_private(home / "master.json")
    except ValueError as error:
        raise typer.BadParameter("This machine is not a fleet master") from error
    state_path = home / "publish.json"
    published = fleet.read_private(state_path) if state_path.exists() else {}
    rows = []
    for name, target in settings.get("workers", {}).items():
        transport = target.get("transport")
        last = published.get("workers", {}).get(name, {})
        row = {
            "worker": name,
            "enabled": target.get("enabled", True),
            "transport": transport["url"] if isinstance(transport, dict) else "command",
            "state": last.get("state", "never"),
            "generation": last.get("generation"),
            "last_attempt_at": last.get("at"),
            "last_synced_at": last.get("last_synced_at"),
            "last_synced_generation": last.get("last_synced_generation"),
            "reason": last.get("reason"),
            "accounts": target.get("accounts"),
        }
        if live:
            try:
                row["live"] = fleet.query_status(name, home)
            except (OSError, ValueError) as error:
                row["live_error"] = (
                    str(error) if isinstance(error, fleet.FleetError) else type(error).__name__
                )
        rows.append(row)
    return {
        "master": settings.get("id"),
        "generation": published.get("generation"),
        "accounts": published.get("accounts", []),
        "workers": rows,
    }


def render_fleet(report: dict, console: Console, now: float) -> None:
    from rich import box
    from rich.panel import Panel

    workers = report["workers"]
    healthy = sum(1 for row in workers if row["state"] == "synced")
    attention = len(workers) - healthy
    summary = Text()
    summary.append("master ", style="dim")
    summary.append(str(report["master"]), style="bold cyan")
    summary.append("   generation ", style="dim")
    summary.append(str(report["generation"] or "-"), style="bold")
    summary.append("   workers ", style="dim")
    summary.append(f"{healthy} synced", style="bold green")
    if attention:
        summary.append(f" · {attention} need attention", style="bold red")
    console.print(
        Panel(summary, title="[bold magenta]⛵ AgentRoute fleet[/]", border_style="magenta")
    )

    table = Table(box=box.ROUNDED, border_style="blue", header_style="bold blue")
    for column in ("Worker", "Link", "Logins", "Status", "Last sync", "Gen", "Details"):
        table.add_column(column, overflow="fold" if column == "Link" else "ellipsis")
    for row in workers:
        icon, style = sync_state(row["state"])
        details = Text()
        live_row = row.get("live")
        if live_row:
            behind = live_row.get("generation") != row["last_synced_generation"]
            details.append(
                f"installed g{live_row.get('generation')}", style="yellow" if behind else "green"
            )
            details.append(f" · AgentRoute {live_row.get('agentroute_version')}", style="dim")
        elif row.get("live_error"):
            details.append(f"live check failed: {row['live_error']}", style="red")
        elif row.get("reason"):
            details.append(str(row["reason"]), style="red")
        name = Text(row["worker"], style="bold")
        if not row["enabled"]:
            name.append(" (disabled)", style="dim")
        table.add_row(
            name,
            Text(row["transport"], style="cyan"),
            Text(", ".join(row["accounts"]), style="magenta")
            if row.get("accounts")
            else Text("all", style="dim"),
            Text(f"{icon} {row['state']}", style=style),
            age_text(row["last_synced_at"], now),
            str(row["last_synced_generation"] or "-"),
            details,
        )
    console.print(table)

    accounts = Table(
        title="Published logins",
        title_style="bold",
        box=box.ROUNDED,
        border_style="blue",
        header_style="bold blue",
    )
    for column in ("Provider", "Profile", "Status", "Expires"):
        accounts.add_column(column)
    for account in report["accounts"]:
        provider = account.get("provider", "")
        ready = account.get("status") == "ready"
        accounts.add_row(
            Text(provider, style=f"bold {PROVIDER_STYLES.get(provider, 'white')}"),
            account.get("profile", ""),
            Text(
                "● ready" if ready else "○ " + str(account.get("status", "")),
                style="green" if ready else "red",
            ),
            expiry_text(account.get("expires_at"), None if ready else account.get("detail"), now),
        )
    console.print(accounts)

    for row in workers:
        usage = (row.get("live") or {}).get("usage_7d")
        if usage is None:
            continue
        if not usage:
            console.print(
                f"[bold]{row['worker']}[/] [dim]no gateway requests in the last 7 days[/]"
            )
            continue
        total = sum(item["requests"] for item in usage)
        table = Table(
            title=f"{row['worker']} gateway usage · last 7 days",
            title_style="bold",
            box=box.ROUNDED,
            border_style="blue",
            header_style="bold blue",
        )
        for column in ("Provider", "Share", "Requests", "Failures", "Input", "Output", "Last used"):
            table.add_column(
                column, justify="right" if column not in ("Provider", "Share") else "left"
            )
        for item in usage:
            failures = Text(str(item["failures"]), style="red" if item["failures"] else "dim")
            table.add_row(
                Text(
                    item["backend"], style=f"bold {PROVIDER_STYLES.get(item['backend'], 'white')}"
                ),
                share_bar(item["requests"], total),
                str(item["requests"]),
                failures,
                compact_number(item["input_tokens"]),
                compact_number(item["output_tokens"]),
                item["last_day"],
            )
        console.print(table)


def fleet_view(
    live: bool = typer.Option(False, help="Ask listener workers for their signed status."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """Show enrolled workers, their last sync and, with --live, accounts and usage."""
    report = collect_fleet(live)
    if as_json:
        typer.echo(json.dumps(report, indent=2))
        return
    render_fleet(report, Console(), time.time())


app.command("fleet")(fleet_view)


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
