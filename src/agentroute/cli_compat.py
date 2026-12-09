"""Old command names that stay available as hidden aliases of the grouped CLI.

Commands grew as flat names such as ``backend-add`` and ``capacity account-login``.
They now live in groups (``backend add``, ``account login``). Scripts, launchd units
and muscle memory still use the old names, so each one keeps working. It is hidden
from ``--help``, forwards to the same function, and points interactive users at the
replacement. Scripted callers see no extra output.
"""

from __future__ import annotations

import functools
import sys
from collections.abc import Callable

import typer

# Old command path -> replacement path, for example "backend-add" -> "backend add".
# `agentroute commands` publishes this so bots can migrate without parsing prose.
DEPRECATED_COMMANDS: dict[str, str] = {}


def warn_deprecated(old: str, new: str) -> None:
    """Tell a person at a terminal about the new name.

    Services, pipes and scripts do not get the notice: it would land in their logs or
    in output they parse, and they keep working either way.
    """
    if sys.stderr.isatty():
        message = f"agentroute: `agentroute {old}` is deprecated; use `agentroute {new}`."
        typer.echo(message, err=True)


def register_alias(
    group: typer.Typer, name: str, function: Callable, *, old: str, new: str
) -> None:
    """Register ``function`` under the hidden legacy ``name`` of ``group``."""
    DEPRECATED_COMMANDS[old] = new

    @functools.wraps(function)
    def alias(*args, **kwargs):
        warn_deprecated(old, new)
        return function(*args, **kwargs)

    group.command(name, hidden=True)(alias)


def register_group_alias(
    parent: typer.Typer, group: typer.Typer, name: str, *, old: str, new: str
) -> None:
    """Mount ``group`` under the hidden legacy ``name`` with a deprecation notice."""
    DEPRECATED_COMMANDS[old] = new

    def notice() -> None:
        warn_deprecated(f"{old} ...", f"{new} ...")

    parent.add_typer(group, name=name, hidden=True, callback=notice)
