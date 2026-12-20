from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from .config import AppConfig, agentroute_home, config_path, load_config

# Repeated global --enable flags can be replaced by flags after a Codex
# subcommand. Config overrides are inherited and keep the routing dependencies.
BASE_CODEX_ARGS = [
    "-c",
    "features.step_model_switching=true",
    "-c",
    "features.code_mode=true",
    "-c",
    "features.code_mode_host=true",
    "-c",
    "features.task_awareness=true",
    "-c",
    "suppress_unstable_features_warning=true",
]


def _has_config_override(args: Sequence[str], key: str) -> bool:
    for index, arg in enumerate(args):
        if arg in {"-c", "--config"}:
            assignment = args[index + 1] if index + 1 < len(args) else ""
        elif arg.startswith("--config="):
            assignment = arg.removeprefix("--config=")
        elif arg.startswith("-c"):
            assignment = arg[2:]
        else:
            continue
        if assignment.partition("=")[0].strip() == key and "=" in assignment:
            return True
    return False


def _has_model_override(args: Sequence[str]) -> bool:
    return any(
        arg in {"-m", "--model"} or arg.startswith("--model=") for arg in args
    ) or _has_config_override(args, "model")


def startup_route_args(config: AppConfig, user_args: Sequence[str]) -> list[str]:
    """Select a safe initial provider before any prompt or compaction request runs."""
    command_index, command = _launch_command_position(user_args)
    if command in {"resume", "fork"} or (
        command in {"exec", "e"} and _launch_command(user_args[command_index + 1 :]) == "resume"
    ):
        # Resume/fork owns its saved provider. Injecting the new-session route is
        # an explicit provider override to Codex and can reject the saved thread.
        # User-supplied overrides are still forwarded unchanged by codex_argv.
        return []
    if _has_config_override(user_args, "model_provider"):
        return []
    backend_name = config.routing.backend_by_tier.get("normal", "gpt")
    backend = config.backends.get(backend_name)
    if backend is None or not backend.enabled:
        backend = config.backends["gpt"]
    target = backend.tiers["normal"]
    args = ["-c", f'model_provider="{backend.codex_provider}"']
    if not _has_model_override(user_args):
        args.extend(["--model", target.model])
    if target.reasoning_effort and not _has_config_override(user_args, "model_reasoning_effort"):
        args.extend(["-c", f'model_reasoning_effort="{target.reasoning_effort}"'])
    return args


def progress_review_route_args(config: AppConfig, user_args: Sequence[str]) -> list[str]:
    review_args = []
    name = config.routing.progress_review_backend
    if name:
        backend = config.backends.get(name)
        if backend is None or not backend.enabled:
            raise ValueError(f"Progress review backend {name!r} is missing or disabled")
        if not _has_config_override(user_args, "progress_review_provider"):
            review_args.extend(
                ["-c", f"progress_review_provider={json.dumps(backend.codex_provider)}"]
            )
        if not _has_config_override(user_args, "progress_review_model"):
            model = backend.tiers[config.routing.progress_review_tier].model
            review_args.extend(["-c", f"progress_review_model={json.dumps(model)}"])
    if config.routing.progress_review_live_switching and not _has_model_override(user_args):
        # Keep policy in AgentRoute. Core only accepts this explicit allowlist.
        # Budgeted backends require a live capacity check and are excluded here.
        from .models import ORDINARY_TIERS, Tier

        routes = {}
        ceiling = Tier.parse(config.policy.max_tier)
        # Progress review is automatic and therefore never offers YOLO.
        for tier in ORDINARY_TIERS:
            if tier > ceiling:
                continue
            backend_name = config.routing.backend_by_tier.get(str(tier), "gpt")
            backend = config.backends.get(backend_name)
            if (
                backend is None
                or not backend.enabled
                or backend.daily_budget_usd
                or backend.monthly_budget_usd
            ):
                continue
            target = backend.target(tier)
            routes[str(tier)] = {
                "model": target.model,
                "provider": backend.codex_provider,
                "effort": target.reasoning_effort,
            }
        if not _has_config_override(user_args, "progress_review_routes"):
            review_args.extend(["-c", "progress_review_routes=" + json.dumps(json.dumps(routes))])
    return review_args


def codex_argv(
    binary: Path, user_args: Sequence[str], config: AppConfig | None = None
) -> list[str]:
    config = config or load_config()
    return [
        str(binary),
        *BASE_CODEX_ARGS,
        *startup_route_args(config, user_args),
        *progress_review_route_args(config, user_args),
        *user_args,
    ]


def _launch_command(user_args: Sequence[str]) -> str:
    return _launch_command_position(user_args)[1]


def _launch_command_position(user_args: Sequence[str]) -> tuple[int, str]:
    value_options = {
        "-c",
        "--config",
        "--enable",
        "--disable",
        "-m",
        "--model",
        "-C",
        "--cd",
        "-s",
        "--sandbox",
        "-a",
        "--ask-for-approval",
        "-i",
        "--image",
        "-p",
        "--profile",
        "--remote",
        "--remote-auth-token-env",
        "--add-dir",
        "--local-provider",
        "-o",
        "--output-last-message",
        "--output-schema",
        "--color",
        "--thread-source",
        "--cyber-access-program",
    }
    commands = {
        "exec",
        "e",
        "review",
        "login",
        "logout",
        "mcp",
        "mcp-server",
        "app-server",
        "app",
        "completion",
        "sandbox",
        "debug",
        "apply",
        "a",
        "resume",
        "fork",
        "cloud",
        "features",
        "remote-control",
        "doctor",
        "update",
        "help",
        "exec-server",
    }
    skip_value = False
    for index, arg in enumerate(user_args):
        if skip_value:
            skip_value = False
            continue
        if arg == "--":
            return index, "start"  # Everything after -- is the initial prompt.
        if arg in value_options:
            skip_value = True
        elif not arg.startswith("-"):
            return index, arg if arg in commands else "start"
    return len(user_args), "start"


def interactive_launch(user_args: Sequence[str]) -> bool:
    """Only TUI start/resume/fork commands attach; utility commands stay native."""
    if any(arg in {"--help", "-h", "--version", "-V"} for arg in user_args):
        return False
    return _launch_command(user_args) in {"start", "resume", "fork"}


def herdr_session_args(environment: dict[str, str]) -> list[str]:
    """Pass only pane identity to a shared owner's per-thread shell policy."""
    if environment.get("HERDR_ENV") != "1" or not environment.get("HERDR_PANE_ID"):
        return []
    names = (
        "HERDR_ENV",
        "HERDR_PANE_ID",
        "HERDR_WORKSPACE_ID",
        "HERDR_TAB_ID",
        "HERDR_SESSION",
        "HERDR_SOCKET_PATH",
    )
    args = []
    for name in names:
        if name in environment:
            value = json.dumps(environment[name])
            args.extend(["-c", f"shell_environment_policy.set.{name}={value}"])
    return args


def shared_client_args(user_args: Sequence[str], endpoint: Path) -> list[str]:
    if _has_config_override(user_args, "model_provider") or any(
        arg in {"--oss", "-p", "--profile"} or arg.startswith("--profile=") for arg in user_args
    ):
        from .shared_server import SharedServerError

        raise SharedServerError(
            "shared sessions use the server's provider/profile; choose a routed @backend tag "
            "or disable shared mode with `agentroute server disable` for this configuration"
        )
    args = ["--remote", f"unix://{endpoint}"]
    if _launch_command(user_args) == "start" and not any(
        arg in {"-C", "--cd"} or arg.startswith("--cd=") or arg.startswith("-C")
        for arg in user_args
    ):
        args.extend(["--cd", str(Path.cwd())])
    return args


def desktop_server_launch(binary: Path, user_args: Sequence[str]) -> bool:
    """The routed Desktop starts app-server over stdio; join our owner via a transport adapter."""
    if not (binary.parent / "agentroute-build-id").exists():
        return False
    if _launch_command(user_args) != "app-server":
        return False
    index = list(user_args).index("app-server")
    server_args = list(user_args)[index + 1 :]
    for index, arg in enumerate(server_args):
        if arg == "--listen" and (
            index + 1 == len(server_args) or server_args[index + 1] != "stdio://"
        ):
            return False
        if arg.startswith("--listen=") and arg != "--listen=stdio://":
            return False
    return not any(arg in {"--help", "-h"} for arg in server_args) and not any(
        arg in {"daemon", "proxy", "generate-ts", "generate-json-schema", "help"}
        for arg in server_args
    )


def _config_assignments(args: Sequence[str]) -> dict[str, str]:
    assignments: dict[str, str] = {}
    iterator = iter(args)
    for arg in iterator:
        if arg in {"-c", "--config"}:
            assignment = next(iterator, "")
        elif arg.startswith("--config="):
            assignment = arg[len("--config=") :]
        elif arg in {"--enable", "--disable"}:
            assignments[f"features.{next(iterator, '')}"] = "true" if arg == "--enable" else "false"
            continue
        else:
            continue
        if "=" in assignment:
            key, value = assignment.split("=", 1)
            assignments[key.strip()] = value.strip()
    return assignments


def validate_desktop_startup(user_args: Sequence[str], config: AppConfig) -> None:
    from .shared_server import SharedServerError, server_argv

    configured = _config_assignments(server_argv(agentroute_home() / "bin" / "codex-bin", config))
    requested = _config_assignments(user_args)
    missing = [key for key, value in requested.items() if configured.get(key) != value]
    if (
        "--analytics-default-enabled" in user_args
        and not config.shared_server.analytics_default_enabled
    ):
        missing.append("analytics default")
    if missing:
        raise SharedServerError(
            "Desktop startup settings are missing from the shared owner: "
            + ", ".join(missing)
            + ". Set them with `agentroute server configure`, "
            "then finish its sessions and stop/start."
        )


def browser_auth_helper_launch(binary: Path, user_args: Sequence[str]) -> bool:
    """Identify the bundled browser's standalone authentication subprocess."""
    if sys.platform != "darwin" or list(user_args) != ["app-server", "--listen", "stdio://"]:
        return False
    if binary.name != "codex-bin" or not (binary.parent / "agentroute-build-id").is_file():
        return False
    expected_parent = binary.parent / "cua_node" / "bin" / "node_repl"
    if not expected_parent.is_file():
        return False
    try:
        parent = subprocess.run(
            ["/bin/ps", "-p", str(os.getppid()), "-o", "comm="],
            capture_output=True,
            text=True,
            check=True,
            timeout=2,
        ).stdout.strip()
        return bool(parent) and Path(parent).resolve() == expected_parent.resolve()
    except (OSError, subprocess.SubprocessError):
        return False


def launch_codex(binary: Path | None, user_args: Sequence[str], profile: str | None = None) -> None:
    binary = binary or agentroute_home() / "bin" / "codex-bin"
    if profile is None and browser_auth_helper_launch(binary, user_args):
        # Authentication uses the existing ChatGPT identity even when ordinary
        # chats default to another provider. Do not route this utility into a
        # shared conversation server or run model/catalog preparation for it.
        environment = os.environ.copy()
        environment.pop("AGENTROUTE_LOCAL_SERVER_SOCKET", None)
        argv = [str(binary), "-c", 'model_provider="openai"', *user_args]
        os.execve(argv[0], argv, environment)
        return
    config = load_config()
    from .fleet import fleet_home

    fleet_provider_args = []
    if (fleet_home() / "worker.json").exists():
        if config.launch_config:
            raise ValueError(
                "Synced workers use local overrides; launch_config redirects are unsupported"
            )
        from .fleet import native_provider_args

        fleet_provider_args = native_provider_args(config)
    launch_config_path: Path | None = None
    if config.launch_config and not os.environ.get("AGENTROUTE_CONFIG"):
        launch_config_path = Path(config.launch_config).expanduser()
        if not launch_config_path.is_absolute():
            launch_config_path = config_path().parent / launch_config_path
        launch_config_path = launch_config_path.resolve(strict=True)
        config = load_config(launch_config_path)
        if config.launch_config:
            raise ValueError("launch_config must select one configuration, not a redirect chain")
        if config.shared_server.enabled:
            raise ValueError(
                "launch_config requires direct sessions; shared-server owners cannot reload it"
            )
        from .classifier_refresh import refresh_classifier_catalog

        try:
            refresh_classifier_catalog(config, launch_config_path)
        except (OSError, ValueError, RuntimeError) as error:
            # Match the ordinary launcher's fail-open classifier refresh behavior.
            print(f"AgentRoute classifier refresh: {error}", file=sys.stderr)
    if profile is not None:
        print(
            "◆ ACCOUNT NOTICE · --profile no longer changes CODEX_HOME; "
            "select accounts at the next routed turn boundary",
            file=sys.stderr,
        )
    environment = os.environ.copy()
    from .fleet import worker_environment

    environment = worker_environment(environment, config)
    if launch_config_path is not None:
        # Hooks inherit this path. Existing processes keep their original config,
        # while every new ordinary launch uses the selected complete configuration.
        environment["AGENTROUTE_CONFIG"] = str(launch_config_path)
    # Only this invocation's verified shared-owner attachment may request local semantics.
    environment.pop("AGENTROUTE_LOCAL_SERVER_SOCKET", None)
    from .storage import prepare_capture

    prepare_capture(environment)
    argv = codex_argv(binary, user_args, config)
    argv[1:1] = fleet_provider_args
    explicit_remote = any(arg == "--remote" or arg.startswith("--remote=") for arg in user_args)
    if (
        not explicit_remote
        and _launch_command(user_args)
        in {"start", "resume", "fork", "exec", "review", "app-server"}
        and not any(arg in {"--help", "-h", "--version", "-V"} for arg in user_args)
        and not _has_config_override(user_args, "model_catalog_json")
        and not any(arg in {"-p", "--profile"} or arg.startswith("--profile=") for arg in user_args)
    ):
        from .providers import refresh_launch_catalog

        catalog_path = refresh_launch_catalog(config)
        if catalog_path is not None:
            argv[1:1] = ["-c", f"model_catalog_json={json.dumps(str(catalog_path))}"]
    desktop_proxy = config.shared_server.enabled and desktop_server_launch(binary, user_args)
    if desktop_proxy:
        from .shared_server import SharedServerError, ensure_server

        try:
            validate_desktop_startup(user_args, config)
            # CLI and Desktop carry separate copies of the same build. Always own sessions
            # with the canonical binary so their launch fingerprints agree.
            endpoint = ensure_server(agentroute_home() / "bin" / "codex-bin", config, environment)
        except (OSError, SharedServerError) as error:
            print(f"AgentRoute shared server: {error}", file=sys.stderr)
            raise SystemExit(1) from error
        argv = [sys.executable, "-m", "agentroute.shared_server", "proxy", str(endpoint)]
    elif (
        config.shared_server.enabled
        and interactive_launch(user_args)
        and not explicit_remote
        and "--no-daemon" not in user_args
    ):
        from .shared_server import SharedServerError, ensure_server, socket_path

        try:
            client_args = shared_client_args(user_args, socket_path())
            endpoint = ensure_server(binary, config, environment)
        except (OSError, SharedServerError) as error:
            print(f"AgentRoute shared server: {error}", file=sys.stderr)
            raise SystemExit(1) from error
        argv[1:1] = [*client_args, *herdr_session_args(environment)]
        environment["AGENTROUTE_LOCAL_SERVER_SOCKET"] = str(endpoint)
    if environment.get("HERDR_ENV") == "1" and environment.get("HERDR_PANE_ID"):
        from .herdr_cli import run_in_pane, track_new_chat

        # A bare interactive invocation has no CLI overrides to carry over.
        # Establish exact identity even when Herdr's native SessionStart hook
        # has not run yet. Explicit prompts, flags and session selectors keep
        # Codex's normal startup and use its native identity report if available.
        if not user_args and (shared_socket := environment.get("AGENTROUTE_LOCAL_SERVER_SOCKET")):
            argv = track_new_chat(argv, Path(shared_socket))
        raise SystemExit(run_in_pane(argv, environment))
    os.execve(argv[0], argv, environment)
