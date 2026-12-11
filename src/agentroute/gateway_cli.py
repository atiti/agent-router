"""CLI for the AgentRoute Responses gateway."""

from __future__ import annotations

import typer

from .gateway import DEFAULT_GATEWAY_HOST, DEFAULT_GATEWAY_PORT, load_or_create_gateway_key, serve

app = typer.Typer(
    no_args_is_help=True,
    help="Serve AgentRoute routing to other apps as an OpenAI Responses endpoint.",
)


@app.command("serve")
def serve_command(
    host: str = typer.Option(
        DEFAULT_GATEWAY_HOST,
        help="Interface to bind. Use a private address, such as a Tailscale IP, for other hosts.",
    ),
    port: int = typer.Option(DEFAULT_GATEWAY_PORT, help="Port to bind."),
) -> None:
    """Accept Responses requests and route them to AgentRoute backends."""
    serve(host=host, port=port)


@app.command("key")
def key_command() -> None:
    """Print the client key, creating it on first use. Clients send it as a Bearer token."""
    typer.echo(load_or_create_gateway_key())
