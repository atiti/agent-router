"""A machine-readable list of every AgentRoute command, for scripts and coding agents.

Reading ``--help`` screens one group at a time is slow and fragile for a bot. This walks the
real command tree, so the catalog cannot drift from the CLI itself.
"""

from __future__ import annotations

from typing import Any

from .cli_compat import DEPRECATED_COMMANDS


def _parameters(command: Any) -> tuple[list[dict], list[dict]]:
    arguments: list[dict] = []
    options: list[dict] = []
    for parameter in command.params:
        if parameter.param_type_name == "option":
            if parameter.opts == ["--help"]:
                continue
            options.append(
                {
                    "flags": list(parameter.opts) + list(parameter.secondary_opts),
                    "required": bool(parameter.required),
                    "help": (parameter.help or "").strip(),
                }
            )
        else:
            arguments.append({"name": parameter.name, "required": bool(parameter.required)})
    return arguments, options


def _replacement(name: str) -> str | None:
    """The new spelling of an old command, including commands nested under an old group."""
    for old, new in DEPRECATED_COMMANDS.items():
        if name == old or name.startswith(f"{old} "):
            return new + name[len(old) :]
    return None


def _first_line(text: str | None) -> str:
    return (text or "").strip().split("\n", 1)[0]


def command_catalog(root: Any, *, include_hidden: bool = False) -> list[dict]:
    """Return one entry per runnable command, with its arguments, options and any new name."""
    entries: list[dict] = []

    def walk(command: Any, path: list[str], hidden: bool) -> None:
        children = getattr(command, "commands", None)
        if children is not None:
            for name, child in sorted(children.items()):
                walk(child, [*path, name], hidden or bool(child.hidden))
            return
        if hidden and not include_hidden:
            return
        name = " ".join(path)
        arguments, options = _parameters(command)
        entries.append(
            {
                "command": name,
                "help": _first_line(command.help),
                "arguments": arguments,
                "options": options,
                "deprecated_for": _replacement(name),
                "hidden": hidden,
            }
        )

    walk(root, [], False)
    return entries
