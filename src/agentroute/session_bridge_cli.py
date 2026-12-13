"""Install the owner-scoped session bridge as a macOS LaunchAgent."""

from __future__ import annotations

import os
import plistlib
import secrets
import subprocess
from pathlib import Path

import typer

from .bridge_service import _agentroute_executable
from .session_bridge import main as serve_main

app = typer.Typer(no_args_is_help=True)
LABEL = "com.agentroute.session-bridge"


def prepare_service(host: str, port: int, *, home: Path, executable: Path) -> tuple[Path, Path]:
    directory = home / ".agentroute" / "session-bridge"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    token = directory / "token"
    try:
        fd = os.open(token, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        if token.is_symlink() or token.stat().st_uid != os.getuid() or token.stat().st_mode & 0o077:
            raise ValueError("Existing token has unsafe ownership or permissions") from None
    else:
        with os.fdopen(fd, "w") as stream:
            stream.write(secrets.token_urlsafe(48) + "\n")
    agent = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    agent.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "Label": LABEL,
        "ProgramArguments": [
            str(executable),
            "session-bridge",
            "serve",
            "--host",
            host,
            "--port",
            str(port),
            "--token-file",
            str(token),
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(directory / "service.log"),
        "StandardErrorPath": str(directory / "service.log"),
    }
    with agent.open("wb") as stream:
        plistlib.dump(payload, stream)
    agent.chmod(0o600)
    return agent, token


@app.command("serve", context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def serve(ctx: typer.Context) -> None:
    """Run the bridge; supply --host, --port and --token-file."""
    import sys

    original = sys.argv
    try:
        sys.argv = [original[0], *ctx.args]
        serve_main()
    finally:
        sys.argv = original


@app.command("install")
def install(host: str = "127.0.0.1", port: int = 18982) -> None:
    """Generate a dedicated token and install a persistent macOS service."""
    import platform

    if platform.system() != "Darwin":
        raise typer.BadParameter("LaunchAgent installation requires macOS")
    agent, token = prepare_service(
        host, port, home=Path.home(), executable=_agentroute_executable()
    )
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(agent)], check=True)
    typer.echo(f"Installed {agent}; token file {token}")
