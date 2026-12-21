from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table
from typer.core import TyperGroup

from .analytics import usage_analytics
from .approvals import approvals_app, gh_get, packet_read
from .audit import AuditStore
from .bridge_service import (
    BridgeServiceError,
)
from .bridge_service import (
    install_service as install_bridge_service,
)
from .bridge_service import (
    probe_health as probe_bridge_health,
)
from .bridge_service import (
    service_installed as bridge_service_installed,
)
from .bridge_service import (
    service_loaded as bridge_service_loaded,
)
from .bridge_service import (
    service_port as bridge_service_port,
)
from .bridge_service import (
    service_unit_path as bridge_service_unit_path,
)
from .bridge_service import (
    uninstall_service as uninstall_bridge_service,
)
from .browser_cli import browser_app
from .capacity import (
    backend_spend,
    backend_state,
    fallback_chain,
    local_time_description,
    reset_description,
)
from .classifier import (
    JevShadowClassifier,
    OpenAICompatibleClassifier,
    catalog_age_seconds,
    is_loopback_endpoint,
    is_private_endpoint,
    read_api_key,
)
from .classifier_refresh import refresh_classifier_catalog
from .claude_bridge import (
    DEFAULT_PORT as CLAUDE_BRIDGE_DEFAULT_PORT,
)
from .claude_bridge import (
    ClaudeCodeCredential,
    CredentialError,
    ResponsesStream,
    anthropic_stream,
    catalog_from_config,
    fetch_subscription_usage,
    read_usage_state,
    resolve_credential,
    summarize_subscription_usage,
    translate_request,
)
from .claude_bridge import (
    serve as serve_claude_bridge,
)
from .claude_cache_cli import app as claude_cache_app
from .claude_profile_cli import add as claude_profile_add
from .claude_profile_cli import login as claude_profile_login
from .claude_profile_cli import remove as claude_profile_remove
from .claude_profile_cli import status as claude_profile_status
from .claude_profile_cli import use as claude_profile_use
from .claude_profile_pool import ClaudeProfilePool
from .claude_profiles import (
    profile_account_identity,
    profile_credential,
    profile_status,
    profile_usage_path,
)
from .cli_catalog import command_catalog
from .cli_compat import register_alias, register_group_alias
from .codex_patch import apply_patch, build_codex, install_binary
from .config import (
    ExecutionBackendConfig,
    ModelTarget,
    SubscriptionProfileConfig,
    codex_home,
    config_path,
    default_config,
    load_config,
    model_capabilities,
    save_config,
)
from .context_cli import app as context_app
from .desktop import (
    DEFAULT_DESTINATION_APP,
    DEFAULT_SOURCE_APP,
    build_desktop_app,
    desktop_status,
    open_official_desktop,
    rollback_desktop_app,
)
from .doctor import run_doctor_report
from .efficiency import efficiency_report
from .fleet_cli import app as fleet_app
from .fleet_cli import fleet_view
from .gateway_cli import app as gateway_app
from .gemini_cli import app as gemini_app
from .grok_cli import app as grok_app
from .herdr_cli import herdr_app
from .herdr_team import team_app
from .hook import _prompt_help, codex_interrupt, codex_stop, codex_user_prompt_submit
from .install import hook_command as installed_hook_command
from .install import merge_codex_hook, trust_agentroute_hooks
from .launcher import launch_codex
from .maintenance_cli import maintenance_app
from .memory_cli import memory_app
from .models import RouteContext, Tier
from .pricing import cost_report
from .profiles import account_credential_home, probe_profiles, routed_codex_binary
from .providers import (
    backend_readiness,
    effective_review_model,
    ensure_claude_bridge_backend,
    import_backend_credential,
    sync_codex_providers,
)
from .release import install_latest_release
from .router import Router
from .server_cli import server_app
from .session_bridge_cli import app as session_bridge_app
from .storage_cli import storage_app
from .wait_cli import wait_app, wake
from .work_cli import sessions_app, work_app
from .zellij_cli import zellij_app

# Help-screen sections: a flat list of sixty commands is hard to scan.
HELP_PANELS = {
    "Get started": ("setup", "init", "update", "version", "doctor", "help"),
    "Routing": (
        "models", "test", "why", "history", "label", "observe", "enable", "provider-selection",
        "classifier", "stats", "analytics", "audit-report", "audit-sample",
    ),
    "Providers and accounts": (
        "account", "claude", "grok", "gemini", "backend", "gateway", "capacity",
    ),
    "Sessions and workspace": (
        "server", "herdr", "zellij", "work", "sessions", "session-bridge", "voice", "dashboard",
        "desktop",
    ),
    "Automation": ("wait", "wake", "maintenance", "approvals", "sync", "fleet"),
    "Diagnostics and storage": ("context", "memory", "storage", "browser", "commands"),
    "Integration plumbing": (
        "gh-get", "packet-read", "hook", "hook-json", "install-hook", "codex-patch",
    ),
}  # fmt: skip




class SectionedGroup(TyperGroup):
    """List commands by help section, in the order the sections are declared."""

    def list_commands(self, ctx):
        position = {
            name: (section, index)
            for section, (_, names) in enumerate(HELP_PANELS.items())
            for index, name in enumerate(names)
        }
        return sorted(self.commands, key=lambda name: position.get(name, (len(HELP_PANELS), 0)))


app = typer.Typer(
    cls=SectionedGroup,
    no_args_is_help=True,
    help="Local, auditable model routing for coding agents.",
)
desktop_app = typer.Typer(no_args_is_help=True, help="Build and manage Codex Desktop locally.")
capacity_app = typer.Typer(
    no_args_is_help=True, help="Quota thresholds, spend budgets and fallback order per backend."
)
account_app = typer.Typer(
    no_args_is_help=True,
    help="Add, sign in, select and list ChatGPT and Claude accounts in one place.",
)
claude_app = typer.Typer(
    no_args_is_help=True,
    help="Run and inspect the Claude bridge. Accounts are managed with `agentroute account`.",
)
backend_app = typer.Typer(no_args_is_help=True, help="Add, enable and route execution backends.")
classifier_app = typer.Typer(
    no_args_is_help=True, help="Choose and inspect the routing classifier."
)
classifier_use_app = typer.Typer(
    no_args_is_help=True, help="Choose which classifier makes the live routing decision."
)
classifier_shadow_app = typer.Typer(
    no_args_is_help=True, help="Compare the local JEV classifier with the live one."
)
classifier_app.add_typer(classifier_use_app, name="use")
classifier_app.add_typer(classifier_shadow_app, name="shadow")
app.add_typer(desktop_app, name="desktop")
app.add_typer(capacity_app, name="capacity")
app.add_typer(browser_app, name="browser")
app.add_typer(account_app, name="account")
app.add_typer(fleet_app, name="sync")
app.command("fleet")(fleet_view)
app.add_typer(context_app, name="context")
app.add_typer(memory_app, name="memory")
app.add_typer(grok_app, name="grok")
app.add_typer(gateway_app, name="gateway")
app.add_typer(gemini_app, name="gemini")
app.add_typer(claude_app, name="claude")
app.add_typer(backend_app, name="backend")
app.add_typer(classifier_app, name="classifier")
claude_app.add_typer(claude_cache_app, name="cache")
app.add_typer(server_app, name="server")
app.add_typer(session_bridge_app, name="session-bridge")
app.add_typer(storage_app, name="storage")
app.add_typer(work_app, name="work")
app.add_typer(wait_app, name="wait")
app.add_typer(maintenance_app, name="maintenance")
app.add_typer(approvals_app, name="approvals")
app.command("gh-get")(gh_get)
app.command("packet-read")(packet_read)
app.command("wake")(wake)
app.add_typer(sessions_app, name="sessions")
app.add_typer(zellij_app, name="zellij")
herdr_app.add_typer(team_app, name="team")
app.add_typer(herdr_app, name="herdr")
console = Console()


@app.command("version")
def version_command() -> None:
    """Show AgentRoute's release/runtime versions separately from Codex compatibility."""
    from . import __version__

    home = Path(os.environ.get("AGENTROUTE_HOME", Path.home() / ".agentroute"))
    build_path = home / "build-id"
    build_id = build_path.read_text(encoding="utf-8").strip() if build_path.exists() else "unknown"
    runtime = build_id.rsplit("-provider-routing-", 1)[-1]
    binary = home / "bin" / "codex-bin"
    codex_compatibility = "unknown"
    if binary.is_file():
        try:
            result = subprocess.run(
                [str(binary), "--version"], capture_output=True, text=True, check=True
            )
            codex_compatibility = (result.stdout or result.stderr).strip() or "unknown"
        except (OSError, subprocess.CalledProcessError):
            pass
    console.print(f"AgentRoute: v{__version__}")
    console.print(f"Routing runtime: {runtime}")
    console.print(f"Codex compatibility: {codex_compatibility}")


@app.command("help")
def help_command() -> None:
    """Show the prompt tags and routing examples."""
    console.print(_prompt_help(load_config()))


@app.command(
    "launch-codex",
    hidden=True,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def launch_codex_command(
    ctx: typer.Context,
    binary: Path | None = typer.Option(None, help="Routed Codex executable."),
    profile: str | None = typer.Option(None, help="Named isolated ChatGPT profile."),
) -> None:
    """Start Codex on the configured default backend before the first turn."""
    launch_codex(binary, ctx.args, profile)


def _format_duration(milliseconds: float | None) -> str:
    if milliseconds is None:
        return "—"
    seconds = milliseconds / 1000
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} h"
    if seconds >= 60:
        return f"{seconds / 60:.1f} min"
    if seconds >= 1:
        return f"{seconds:.1f} s"
    return f"{milliseconds:.0f} ms"


@capacity_app.command("enable")
def capacity_enable_command(
    warn_percent: float = typer.Option(85, min=0, max=100),
    switch_percent: float = typer.Option(95, min=0, max=100),
    recovery_margin_percent: float = typer.Option(20, min=0, max=100),
) -> None:
    """Enable quota and API-budget routing guardrails."""
    if warn_percent > switch_percent:
        raise typer.BadParameter("--warn-percent cannot exceed --switch-percent")
    config = load_config()
    config.capacity.enabled = True
    config.capacity.warn_percent = warn_percent
    config.capacity.switch_percent = switch_percent
    config.capacity.recovery_margin_percent = recovery_margin_percent
    save_config(config)
    console.print(
        "Capacity management enabled. Automatic routes may fail over between ready "
        "backends; explicit/sticky routes fail closed."
    )


@capacity_app.command("disable")
def capacity_disable_command() -> None:
    """Disable automatic quota and budget enforcement."""
    config = load_config()
    config.capacity.enabled = False
    save_config(config)
    console.print("Capacity management disabled; routing behavior is unchanged by quota state.")


@capacity_app.command("budget")
def capacity_budget_command(
    backend: str,
    daily: float | None = typer.Option(None, min=0.01, help="Daily USD limit."),
    monthly: float | None = typer.Option(None, min=0.01, help="Monthly USD limit."),
    clear_daily: bool = typer.Option(False, help="Remove the daily limit."),
    clear_monthly: bool = typer.Option(False, help="Remove the monthly limit."),
) -> None:
    """Set audited API-equivalent spend limits for one backend."""
    config = load_config()
    backend = backend.lower()
    if backend not in config.backends or backend == "gpt":
        raise typer.BadParameter("budgets apply to configured API backends, not gpt")
    target = config.backends[backend]
    if daily is not None:
        target.daily_budget_usd = daily
    if monthly is not None:
        target.monthly_budget_usd = monthly
    if clear_daily:
        target.daily_budget_usd = None
    if clear_monthly:
        target.monthly_budget_usd = None
    save_config(config)
    console.print(
        f"{backend} budget: daily "
        f"{target.daily_budget_usd if target.daily_budget_usd is not None else 'unlimited'}; "
        "monthly "
        f"{target.monthly_budget_usd if target.monthly_budget_usd is not None else 'unlimited'} "
        "USD."
    )


@capacity_app.command("fallback")
def capacity_fallback_command(
    backend: str,
    fallback: str | None = typer.Argument(None),
) -> None:
    """Set or clear a backend's next automatic fallback."""
    config = load_config()
    backend = backend.lower()
    fallback = fallback.lower() if fallback else None
    if backend not in config.backends:
        raise typer.BadParameter(f"unknown backend: {backend}")
    if fallback is not None and fallback not in config.backends:
        raise typer.BadParameter(f"unknown fallback backend: {fallback}")
    if fallback == backend:
        raise typer.BadParameter("a backend cannot fall back to itself")
    config.backends[backend].fallback_backend = fallback
    save_config(config)
    console.print(
        f"{backend} fallback: {fallback or 'none'}. "
        "Preference rings are supported; each backend is tried at most once per turn."
    )


def capacity_profile_add_command(
    name: str,
    codex_home: Path,
    priority: int = typer.Option(100),
    select: bool = typer.Option(False, "--select", help="Use for future launches."),
) -> None:
    """Legacy: register an existing isolated Codex home as an account source."""
    config = load_config()
    name = name.strip().lower()
    if not name or name == "default":
        raise typer.BadParameter(
            "choose a non-default account name; default always uses ~/.codex/auth.json"
        )
    config.capacity.profiles[name] = SubscriptionProfileConfig(
        codex_home=str(codex_home.expanduser()), priority=priority
    )
    if select or config.capacity.active_profile is None:
        config.capacity.active_profile = name
    save_config(config)
    console.print(
        f"Registered legacy account {name} → {codex_home.expanduser()}. "
        "Use `agentroute capacity account-migrate` to move only its auth into the canonical home."
    )


def capacity_profile_remove_command(name: str) -> None:
    """Remove a profile reference; its CODEX_HOME and credentials are untouched."""
    config = load_config()
    name = name.lower()
    if name == "default":
        raise typer.BadParameter(
            "default is the canonical ~/.codex/auth.json account and cannot be removed"
        )
    if name not in config.capacity.profiles:
        raise typer.BadParameter(f"unknown subscription profile: {name}")
    del config.capacity.profiles[name]
    if config.capacity.active_profile == name:
        config.capacity.active_profile = None
    save_config(config)
    console.print(f"Removed profile {name}; its files were not deleted.")


def capacity_profile_select_command(name: str) -> None:
    """Select the default account for future routed turns."""
    config = load_config()
    name = name.lower()
    if name not in config.capacity.profiles:
        raise typer.BadParameter(f"unknown subscription profile: {name}")
    config.capacity.active_profile = name
    save_config(config)
    console.print(
        f"Selected {name}. New threads use it; existing threads retain account affinity "
        "until capacity failover or an explicit account switch."
    )


def capacity_profile_model_command(
    name: str,
    tier: str,
    model: str | None = typer.Argument(
        None, help="Profile-compatible model name. Omit when using --clear."
    ),
    reasoning_effort: str | None = typer.Option(None, "--reasoning-effort"),
    clear: bool = typer.Option(False, "--clear", help="Use the global GPT tier target."),
) -> None:
    """Set a model compatibility override for one ChatGPT profile and tier."""
    config = load_config()
    name = name.strip().lower()
    profile = config.capacity.profiles.get(name)
    if profile is None:
        raise typer.BadParameter(f"unknown subscription profile: {name}")
    try:
        parsed_tier = Tier.parse(tier)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    tier_name = str(parsed_tier)
    if clear:
        if model is not None or reasoning_effort is not None:
            raise typer.BadParameter("--clear cannot be combined with a model or reasoning effort")
        profile.tiers.pop(tier_name, None)
        save_config(config)
        console.print(
            f"Cleared {name} {tier_name.upper()} override; it now uses the global GPT target."
        )
        return
    if not model or not model.strip():
        raise typer.BadParameter("MODEL is required unless --clear is used")
    profile.tiers[tier_name] = ModelTarget(model=model.strip(), reasoning_effort=reasoning_effort)
    save_config(config)
    effort = f" ({reasoning_effort} reasoning)" if reasoning_effort else ""
    console.print(f"Set {name} {tier_name.upper()} → {model.strip()}{effort}.")


def capacity_account_add_command(
    name: str,
    priority: int = typer.Option(100),
    select: bool = typer.Option(False, "--select", help="Use for new routed threads."),
) -> None:
    """Add a named credential slot under the canonical Codex home."""
    config = load_config()
    name = name.strip().lower()
    if not name or name == "default":
        raise typer.BadParameter("choose a non-default account name")
    profile = SubscriptionProfileConfig(
        credential_home=str(codex_home() / "accounts" / name), priority=priority
    )
    config.capacity.profiles[name] = profile
    if select:
        config.capacity.active_profile = name
    save_config(config)
    destination = account_credential_home(name, profile)
    destination.mkdir(parents=True, exist_ok=True)
    destination.chmod(0o700)
    console.print(
        f"Added account {name} → {destination}. This directory stores credentials only; "
        f"configuration, MCPs, skills, hooks, and sessions remain in {codex_home()}."
    )


def capacity_account_migrate_command(
    name: str,
    source: Path = typer.Argument(..., help="Legacy Codex home containing auth.json."),
    select: bool = typer.Option(False, "--select", help="Use for new routed threads."),
) -> None:
    """Copy only a file-backed legacy auth.json into a named account slot."""
    source = source.expanduser()
    auth_source = source / "auth.json"
    if not auth_source.is_file():
        raise typer.BadParameter(
            f"no file-backed auth.json in {source}; sign in again with account-login"
        )
    config = load_config()
    name = name.strip().lower()
    if not name or name == "default":
        raise typer.BadParameter("choose a non-default account name")
    existing = config.capacity.profiles.get(name)
    profile = SubscriptionProfileConfig(
        credential_home=str(codex_home() / "accounts" / name),
        priority=existing.priority if existing is not None else 100,
    )
    destination = account_credential_home(name, profile)
    destination.mkdir(parents=True, exist_ok=True)
    destination.chmod(0o700)
    destination_auth = destination / "auth.json"
    shutil.copy2(auth_source, destination_auth)
    destination_auth.chmod(0o600)
    config.capacity.profiles[name] = profile
    if select:
        config.capacity.active_profile = name
    save_config(config)
    console.print(
        f"Migrated only auth.json into account {name}. The legacy home remains unchanged; "
        "all Codex state continues in the canonical home."
    )


def capacity_account_login_command(name: str) -> None:
    """Open Codex login against a credential-only account slot."""
    config = load_config()
    name = name.strip().lower()
    profile = config.capacity.profiles.get(name)
    if profile is None:
        raise typer.BadParameter(f"unknown account: {name}")
    destination = account_credential_home(name, profile)
    destination.mkdir(parents=True, exist_ok=True)
    destination.chmod(0o700)
    environment = os.environ.copy()
    environment["CODEX_HOME"] = str(destination)
    result = subprocess.run([str(routed_codex_binary()), "login"], env=environment, check=False)
    if result.returncode:
        raise typer.Exit(result.returncode)
    console.print(
        f"Signed in account {name}. Its credentials are isolated; normal Codex sessions "
        f"still use {codex_home()}."
    )


class AccountProvider(str, Enum):
    gpt = "gpt"
    claude = "claude"


PROVIDER_OPTION = typer.Option(
    None,
    "--provider",
    help="gpt (default) or claude. Names that exist only as Claude accounts need no flag.",
)


def _account_provider(name: str, provider: AccountProvider | None) -> AccountProvider:
    """GPT unless told otherwise or the name only exists as a Claude account."""
    if provider is not None:
        return provider
    key = name.strip().lower()
    config = load_config()
    in_claude = key in config.claude_subscriptions.profiles
    only_claude = in_claude and key not in config.capacity.profiles
    if only_claude and key != "default":
        return AccountProvider.claude
    return AccountProvider.gpt


def _gpt_only(provider: AccountProvider, command: str) -> None:
    if provider is AccountProvider.claude:
        raise typer.BadParameter(f"`account {command}` applies to GPT accounts only")


@account_app.command("add")
def account_add_command(
    name: str,
    priority: int = typer.Option(100),
    select: bool = typer.Option(False, "--select", help="Use for new routed threads."),
    provider: AccountProvider | None = PROVIDER_OPTION,
    config_dir: Path | None = typer.Option(
        None, help="Claude only: use an existing Claude Code credential directory."
    ),
) -> None:
    """Add an account. New accounts are GPT unless --provider claude is given."""
    if (provider or AccountProvider.gpt) is AccountProvider.claude:
        claude_profile_add(name, config_dir, priority)
        if select:
            claude_profile_use(name)
        return
    if config_dir is not None:
        raise typer.BadParameter("--config-dir applies to --provider claude only")
    capacity_account_add_command(name, priority, select)


@account_app.command("login")
def account_login_command(name: str, provider: AccountProvider | None = PROVIDER_OPTION) -> None:
    from .fleet import require_local_owner
    require_local_owner()
    """Sign an account in without creating another Codex home."""
    if _account_provider(name, provider) is AccountProvider.claude:
        claude_profile_login(name)
        return
    capacity_account_login_command(name)


@account_app.command("migrate")
def account_migrate_command(
    name: str,
    source: Path = typer.Argument(..., help="Legacy Codex home containing auth.json."),
    select: bool = typer.Option(False, "--select"),
    provider: AccountProvider | None = PROVIDER_OPTION,
) -> None:
    """Migrate only auth.json from an old isolated Codex home (GPT accounts)."""
    _gpt_only(provider or AccountProvider.gpt, "migrate")
    capacity_account_migrate_command(name, source, select)


@account_app.command("use")
def account_use_command(name: str, provider: AccountProvider | None = PROVIDER_OPTION) -> None:
    """Select the account used for new routed threads."""
    if _account_provider(name, provider) is AccountProvider.claude:
        claude_profile_use(name)
        return
    capacity_profile_select_command(name)


@account_app.command("remove")
def account_remove_command(name: str, provider: AccountProvider | None = PROVIDER_OPTION) -> None:
    """Remove an account configuration without deleting its credentials."""
    if _account_provider(name, provider) is AccountProvider.claude:
        claude_profile_remove(name)
        return
    if name.strip().lower() == "default":
        raise typer.BadParameter(
            "default is the canonical ~/.codex/auth.json account and cannot be removed"
        )
    capacity_profile_remove_command(name)


@account_app.command("model")
def account_model_command(
    name: str,
    tier: str,
    model: str | None = typer.Argument(None),
    reasoning_effort: str | None = typer.Option(None, "--reasoning-effort"),
    clear: bool = typer.Option(False, "--clear"),
    provider: AccountProvider | None = PROVIDER_OPTION,
) -> None:
    """Set or clear a model compatibility override for one GPT account."""
    _gpt_only(provider or AccountProvider.gpt, "model")
    capacity_profile_model_command(name, tier, model, reasoning_effort, clear)


def _account_rows(config, *, no_probe: bool, provider: AccountProvider | None) -> list[dict]:
    """One row per account and limit window, across providers, in a single shape."""
    rows: list[dict] = []
    if provider in (None, AccountProvider.gpt):
        if no_probe:
            gpt_accounts = [
                {
                    "name": name,
                    "default": name == config.capacity.active_profile,
                    "status": "not probed",
                    "detail": "run without --no-probe for live quota",
                    "used_percent": None,
                    "resets_at": None,
                }
                for name in sorted(config.capacity.profiles)
            ]
        else:
            probe_config = config.model_copy(
                update={"capacity": config.capacity.model_copy(update={"enabled": True})}
            )
            gpt_accounts = [
                {
                    "name": item.name,
                    "default": item.name == config.capacity.active_profile,
                    "status": (
                        item.capacity.status if item.authenticated else "signed out"
                    ),
                    "detail": item.capacity.detail,
                    "used_percent": item.capacity.used_percent,
                    "resets_at": item.capacity.resets_at,
                }
                for item in probe_profiles(probe_config)
            ]
        rows += [{"provider": "gpt", "limit": "subscription", **item} for item in gpt_accounts]
    if provider in (None, AccountProvider.claude):
        for name in config.claude_subscriptions.profiles:
            account = profile_status(config, name, offline=no_probe)
            for limit in account["limits"] or [{}]:
                rows.append(
                    {
                        "provider": "claude",
                        "name": name,
                        "default": bool(account["active"]),
                        "status": account["status"],
                        "detail": account["error"] or "",
                        "limit": str(limit.get("label") or "—"),
                        "used_percent": limit.get("percent"),
                        "resets_at": limit.get("resets_at"),
                    }
                )
    return rows


@account_app.command("list")
def account_list_command(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
    no_probe: bool = typer.Option(False, help="Skip live quota reads."),
    provider: AccountProvider | None = typer.Option(
        None, "--provider", help="Show only gpt or only claude accounts."
    ),
) -> None:
    """List every account, its default, status and quota windows."""
    config = load_config()
    rows = _account_rows(config, no_probe=no_probe, provider=provider)
    if json_output:
        console.print_json(json.dumps({"accounts": rows}, sort_keys=True))
        return
    table = Table("Provider", "Account", "Default", "Status", "Limit", "Used", "Resets")
    for row in rows:
        used = row["used_percent"]
        table.add_row(
            row["provider"],
            row["name"],
            "yes" if row["default"] else "",
            row["status"],
            row["limit"],
            f"{used:g}%" if isinstance(used, (int, float)) else "—",
            local_time_description(row["resets_at"]) or "—",
        )
    console.print(table)
    console.print(
        "Grok signs in through the Grok CLI (`grok login`); see `agentroute grok status`. "
        "Backend limits and spend: `agentroute capacity status`."
    )


@capacity_app.command("profile-bootstrap", hidden=True)
def capacity_profile_bootstrap_command(name: str) -> None:
    """Compatibility alias: shared Codex setup is now canonical and needs no copy."""
    config = load_config()
    if name.lower() not in config.capacity.profiles:
        raise typer.BadParameter(f"unknown account: {name}")
    console.print(
        "No bootstrap is needed: hooks, MCPs, skills, config, and sessions are shared "
        f"from {codex_home()}."
    )


@capacity_app.command("status")
def capacity_status_command(
    json_output: bool = typer.Option(False, "--json"),
    no_probe: bool = typer.Option(False, help="Skip live quota reads."),
) -> None:
    """Show GPT and Claude subscription profiles, quota, API budgets, and fallbacks."""
    config = load_config()
    now = datetime.now(timezone.utc)
    daily, monthly = backend_spend(AuditStore().spend_rows(now), config, now=now)
    # Status reports quota even when capacity-based switching is disabled. Only
    # this diagnostic copy enables interpretation of the subscription snapshot.
    probe_config = config.model_copy(
        update={"capacity": config.capacity.model_copy(update={"enabled": True})}
    )
    profiles = () if no_probe else probe_profiles(probe_config)
    active_profile = next(
        (profile for profile in profiles if profile.name == config.capacity.active_profile),
        None,
    )
    backend_rows = []
    for name, backend in config.backends.items():
        state = (
            active_profile.capacity
            if name == "gpt" and active_profile is not None
            else backend_state(
                config,
                name,
                daily_spend=daily.get(name, 0.0),
                monthly_spend=monthly.get(name, 0.0),
                probe=not no_probe,
            )
        )
        ready, problems = backend_readiness(config, name)
        backend_rows.append(
            {
                "name": name,
                "ready": ready,
                "readiness_detail": ", ".join(problems) or "ready",
                # Scripts read `status` as the management decision. With capacity
                # management disabled, live usage stays visible via observed_status.
                "status": state.status if config.capacity.enabled else "disabled",
                "observed_status": state.status,
                "detail": state.detail,
                "used_percent": state.used_percent,
                "remaining_percent": (
                    max(0.0, 100.0 - state.used_percent) if state.used_percent is not None else None
                ),
                "resets_at": state.resets_at,
                "reset_local": reset_description(state.resets_at),
                "daily_spend_usd": daily.get(name, 0.0),
                "daily_budget_usd": backend.daily_budget_usd,
                "monthly_spend_usd": monthly.get(name, 0.0),
                "monthly_budget_usd": backend.monthly_budget_usd,
                "fallback_chain": fallback_chain(config, name),
            }
        )
    claude_subscriptions = [
        profile_status(config, name, offline=no_probe)
        for name in config.claude_subscriptions.profiles
    ]
    active_claude_subscription = next(
        (account for account in claude_subscriptions if account["active"]), None
    )
    claude_subscription = None
    if "claude" in config.backends:
        if active_claude_subscription is not None:
            usage_rows = active_claude_subscription["limits"]
            claude_subscription = {
                "profile": active_claude_subscription["name"],
                "status": active_claude_subscription["status"],
                "observed_at": active_claude_subscription["observed_at"],
                "observed_at_local": local_time_description(
                    active_claude_subscription["observed_at"]
                ),
                "live_read_unavailable": (
                    active_claude_subscription["status"] != "live"
                    and active_claude_subscription["error"] is not None
                ),
                "limits": [
                    {
                        "kind": row.get("kind"),
                        "label": row.get("label") or row.get("kind"),
                        "used_percent": row.get("percent"),
                        "remaining_percent": (
                            max(0.0, 100.0 - row["percent"])
                            if isinstance(row.get("percent"), (int, float))
                            else None
                        ),
                        "resets_at": row.get("resets_at"),
                        "reset_local": local_time_description(row.get("resets_at")),
                        "is_active": row.get("is_active"),
                    }
                    for row in usage_rows
                ],
            }
    payload = {
        "enabled": config.capacity.enabled,
        "warn_percent": config.capacity.warn_percent,
        "switch_percent": config.capacity.switch_percent,
        "recovery_margin_percent": config.capacity.recovery_margin_percent,
        "active_profile": config.capacity.active_profile,
        "backends": backend_rows,
        "profiles": [item.as_dict() for item in profiles],
        "claude_subscription": claude_subscription,
        "claude_subscriptions": claude_subscriptions,
    }
    if json_output:
        console.print_json(json.dumps(payload, sort_keys=True))
        return
    mode = "enabled" if config.capacity.enabled else "disabled"
    console.print(
        f"[bold]Capacity management: {mode}[/bold] · warn {config.capacity.warn_percent:g}% "
        f"· switch {config.capacity.switch_percent:g}% · recovery margin "
        f"{config.capacity.recovery_margin_percent:g}%"
    )
    table = Table("Backend", "Ready", "Capacity", "Today", "Month", "Fallback")
    for item in backend_rows:
        table.add_row(
            item["name"],
            "yes" if item["ready"] else item["readiness_detail"],
            (
                f"{item['status']}: {item['detail']}"
                if item["status"] == item["observed_status"]
                else f"{item['status']} (observed {item['observed_status']}): {item['detail']}"
            )
            + (f"; reset {item['reset_local']}" if item["reset_local"] else ""),
            f"${item['daily_spend_usd']:.2f} / "
            f"{item['daily_budget_usd'] if item['daily_budget_usd'] else '∞'}",
            f"${item['monthly_spend_usd']:.2f} / "
            f"{item['monthly_budget_usd'] if item['monthly_budget_usd'] else '∞'}",
            " → ".join(item["fallback_chain"]) or "—",
        )
    console.print(table)
    if claude_subscriptions:
        claude_table = Table(
            "Profile",
            "Default",
            "Identity",
            "Usage source",
            "Limit",
            "Used",
            "Left",
            "Reset",
            title=(
                "Claude subscription profiles · saved readings"
                if no_probe
                else "Claude subscription profiles"
            ),
        )
        for account in claude_subscriptions:
            for limit in account["limits"] or [{}]:
                used = limit.get("percent")
                left = f"{max(0.0, 100.0 - used):g}%" if isinstance(used, (int, float)) else "—"
                claude_table.add_row(
                    account["name"],
                    "yes" if account["active"] else "",
                    account["identity_status"],
                    account["status"],
                    str(limit.get("label") or account["error"] or "unavailable"),
                    f"{used:g}%" if isinstance(used, (int, float)) else "—",
                    left,
                    local_time_description(limit.get("resets_at")) or "—",
                )
        console.print(claude_table)
    if no_probe and config.capacity.profiles:
        console.print("Profile probes skipped; run without --no-probe for live quota state.")
    elif profiles:
        profile_table = Table(
            "Profile",
            "Default",
            "Signed in",
            "Account hash",
            "Quota",
            "Reset",
            title="GPT subscription profiles",
        )
        for item in profiles:
            profile_table.add_row(
                item.name,
                "yes" if item.name == config.capacity.active_profile else "",
                "yes" if item.authenticated else "no",
                item.account_hash or "—",
                f"{item.capacity.status}: {item.capacity.detail}",
                reset_description(item.capacity.resets_at) or "—",
            )
        console.print(profile_table)
    if config.capacity.profiles:
        console.print(
            "The selected GPT account applies to new routed threads. "
            "If a current subscription becomes "
            "unavailable, a patched Codex runtime can continue the same thread on another "
            "signed-in account at the next turn boundary."
        )


@app.command("init")
def init_command(
    enable: bool = typer.Option(False, help="Enable native switching; requires patched Codex."),
    force: bool = typer.Option(False, help="Replace an existing AgentRoute config."),
) -> None:
    """Create a local configuration. Starts in observe mode by default."""
    path = config_path()
    if path.exists() and not force:
        console.print(f"Config already exists: {path}")
        raise typer.Exit(1)
    config = default_config()
    config.enabled = enable
    save_config(config, path)
    console.print(f"Created {path}")
    console.print("Mode: [bold]enabled[/bold]" if enable else "Mode: [bold]observe only[/bold]")


@app.command("enable")
def enable_command() -> None:
    """Enable model overrides in hook output."""
    config = load_config()
    config.enabled = True
    save_config(config)
    console.print("AgentRoute enabled. Use a patched Codex binary with step_model_switching.")


@app.command("setup")
def setup_command() -> None:
    """Initialize, enable, and connect an installed AgentRoute runtime."""
    from .fleet import require_local_owner
    require_local_owner()
    path = config_path()
    if path.exists():
        config = load_config()
        config.enabled = True
    else:
        config = default_config()
        config.enabled = True
    save_config(config, path)
    hooks_path, backup = merge_codex_hook()
    providers_path, providers_backup = sync_codex_providers(config)
    console.print(f"✓ Config enabled: {path}")
    console.print(f"✓ Codex hooks connected: {hooks_path}")
    console.print(f"✓ Provider config synchronized: {providers_path}")
    if backup:
        console.print(f"  Hooks backup: {backup}")
    if providers_backup:
        console.print(f"  Provider backup: {providers_backup}")
    routed = Path(os.environ.get("AGENTROUTE_HOME", str(Path.home() / ".agentroute")))
    routed /= "bin/codex-bin"
    if not routed.exists():
        console.print(
            "[yellow]Patched Codex binary is missing; install a release or build from source."
            "[/yellow]"
        )
    else:
        console.print("✓ Routed Codex runtime is installed")
        try:
            trusted_count = trust_agentroute_hooks(routed, hooks_path=hooks_path)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            console.print(f"[red]Could not trust AgentRoute hooks: {error}[/red]")
            raise typer.Exit(1) from error
        console.print(
            f"✓ Trusted {trusted_count} exact AgentRoute hooks for interactive and exec use"
        )


@app.command("update")
def update_command(
    repository: str | None = typer.Option(
        None, help="GitHub owner/repository; defaults to the official AgentRoute repository."
    ),
    allow_downgrade: bool = typer.Option(
        False,
        "--allow-downgrade",
        help="Explicitly permit installing an older published version.",
    ),
) -> None:
    """Download, checksum, and install the latest prebuilt AgentRoute release."""
    console.print("Downloading the latest release for this platform...")
    try:
        version = install_latest_release(repository, allow_downgrade=allow_downgrade)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        console.print(f"[red]Update failed: {error}[/red]")
        raise typer.Exit(1) from error
    console.print(f"AgentRoute {version} installed. Restart active Codex sessions.")


@app.command("observe")
def observe_command() -> None:
    """Record and show decisions without changing models."""
    config = load_config()
    config.enabled = False
    save_config(config)
    console.print("AgentRoute is observing only.")


@app.command("test")
def test_command(
    prompt: str,
    provider: str = "codex",
    current: str = "normal",
    previous: str | None = None,
) -> None:
    """Simulate a routing decision without writing audit state."""
    context = RouteContext(
        session_id="simulation",
        provider=provider,
        latest_prompt=prompt,
        current_tier=Tier.parse(current),
        previous_task_tier=Tier.parse(previous) if previous else None,
    )
    decision = Router().route(context)
    console.print(
        f"[bold]{decision.tier.name}[/bold] → {decision.model} "
        f"via {decision.backend}/{decision.model_provider} "
        f"({decision.confidence:.0%} "
        f"{'classifier' if decision.classifier_confidence is not None else 'rule'} confidence)"
    )
    for item in decision.contributions:
        sign = "+" if item.weight > 0 else ""
        console.print(f"  {sign}{item.weight:g} {item.code.value}: {item.detail}")


@app.command("models")
def models_command() -> None:
    """Show configured answer models and their declared agent capabilities."""
    config = load_config()
    table = Table(
        "Backend",
        "Tier",
        "Model",
        "Tools",
        "Reasoning",
        "Effort",
        "Vision",
        "Context",
        "Price / 1M",
    )
    table.columns[2].overflow = "fold"
    for backend_name, backend in sorted(config.backends.items()):
        for tier, target in backend.tiers.items():
            capabilities = model_capabilities(config, backend_name, target.model)
            pricing_model = capabilities.pricing_model or target.model
            resolved_price_model = config.pricing.aliases.get(pricing_model, pricing_model)
            price = config.pricing.models.get(resolved_price_model)
            configured_context = target.context_window or capabilities.context_window
            table.add_row(
                backend_name,
                tier.upper(),
                target.model,
                capabilities.tool_calling,
                "yes"
                if capabilities.reasoning
                else "no"
                if capabilities.reasoning is False
                else "unknown",
                target.reasoning_effort or "unset",
                "yes"
                if capabilities.vision
                else "no"
                if capabilities.vision is False
                else "unknown",
                f"{configured_context:,}" if configured_context else "unknown",
                (
                    f"{config.pricing.currency} {price.input_per_million:g} in / "
                    f"{price.output_per_million:g} out"
                    if price
                    else "unpriced"
                ),
            )
    console.print(table)
    console.print(
        "Reasoning: model support; effort and context: configured tier defaults. "
        "Effort can change per request; runtime/account context limits may differ."
    )


@app.command("doctor")
def doctor_command(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
    fingerprint: bool = typer.Option(
        False, "--fingerprint", help="Print a redacted setup snapshot to share for comparison."
    ),
    compare: Path | None = typer.Option(
        None, "--compare", exists=True, dir_okay=False,
        help="Compare a fingerprint file from another machine with this one.",
    ),
) -> None:
    """Validate the local runtime, hooks, providers, classifier, audit store, and capabilities."""
    try:
        config = load_config()
        checks, provenance, build_id = run_doctor_report(config)
    except Exception as error:
        console.print(
            f"[red]Doctor could not load configuration: {type(error).__name__}: {error}[/red]"
        )
        raise typer.Exit(1) from error
    if fingerprint or compare is not None:
        from .provenance import build_fingerprint, compare_fingerprints, format_differences

        ours = build_fingerprint(config, checks, provenance, build_id)
        if compare is None:
            typer.echo(json.dumps(ours, indent=2, sort_keys=True))
            return
        try:
            theirs = json.loads(compare.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            console.print(f"[red]Cannot read fingerprint: {type(error).__name__}[/red]")
            raise typer.Exit(1) from error
        if not isinstance(theirs, dict):
            console.print("[red]Fingerprint file is not a JSON object[/red]")
            raise typer.Exit(1)
        differences = compare_fingerprints(theirs, ours)
        if json_output:
            typer.echo(json.dumps({
                "schema": {"theirs": theirs.get("schema"), "ours": ours.get("schema")},
                "differences": differences,
            }, indent=2, sort_keys=True))
        else:
            typer.echo(format_differences(differences, (theirs.get("schema"), ours.get("schema"))))
        return
    if json_output:
        console.print_json(json.dumps([asdict(check) for check in checks], sort_keys=True))
    else:
        table = Table("Status", "Check", "Detail")
        labels = {
            "pass": "[green]PASS[/green]",
            "warn": "[yellow]WARN[/yellow]",
            "fail": "[red]FAIL[/red]",
        }
        for check in checks:
            table.add_row(labels[check.status], check.name, check.detail)
        console.print(table)
        passed = sum(check.status == "pass" for check in checks)
        warnings = sum(check.status == "warn" for check in checks)
        failures = sum(check.status == "fail" for check in checks)
        console.print(f"{passed} passed; {warnings} warnings; {failures} failures")
    if any(check.status == "fail" for check in checks):
        raise typer.Exit(1)


@app.command("voice")
def voice_command(
    cwd: Path = typer.Option(Path("."), "--cwd", exists=True, file_okay=False),
    port: int = typer.Option(0, min=0, max=65535, help="Loopback port (0 picks a free port)."),
    https_origin: str | None = typer.Option(
        None, help="Exact Tailscale Serve HTTPS origin allowed to proxy Voice.",
    ),
    access_key_file: Path | None = typer.Option(
        None, dir_okay=False, help="Create or reuse a private key file for a stable link.",
    ),
) -> None:
    """Talk with a dedicated Codex voice thread about your AgentRoute sessions."""
    from .voice_server import serve

    try:
        serve(cwd.resolve(), port=port, https_origin=https_origin,
              access_key_file=access_key_file)
    except ValueError as error:
        raise typer.BadParameter(
            str(error), param_hint="--https-origin or --access-key-file",
        ) from error
    except KeyboardInterrupt:
        return
    except OSError as error:
        console.print(f"[red]Could not start the local voice page: {error}[/red]")
        raise typer.Exit(1) from error


@app.command("dashboard")
def dashboard_command(
    host: str = typer.Option("127.0.0.1", "--host", help="Address to listen on."),
    port: int | None = typer.Option(
        None, "--port", help="Port to listen on (default 8719); 0 picks a free one."
    ),
    no_open: bool = typer.Option(False, "--no-open", help="Do not open a browser window."),
    me: list[str] = typer.Option(
        None, "--me", help="A name that marks a recorded hold as yours; repeat for several. "
                           "Default: the first word of your git user.name."),
) -> None:
    """Serve a live view of agents, waits, goals and work packets with local packet replies."""
    from .dashboard_server import DEFAULT_PORT, serve

    chosen = DEFAULT_PORT if port is None else port
    try:
        serve(host, chosen, open_browser=not no_open, names=list(me) if me else None)
    except OSError as error:
        console.print(f"[red]Dashboard could not listen on {host}:{chosen}: {error}[/red]")
        console.print("Pick another port with --port, or --port 0 for any free one.")
        raise typer.Exit(1) from error


@app.command("hook")
def hook_command(provider: str, event: str) -> None:
    """Run a provider hook protocol over stdin/stdout."""
    handlers = {
        ("codex", "user-prompt-submit"): codex_user_prompt_submit,
        ("codex", "stop"): codex_stop,
        ("codex", "interrupt"): codex_interrupt,
    }
    handler = handlers.get((provider, event))
    if handler is None:
        raise typer.BadParameter(
            "supported hooks: codex user-prompt-submit, codex stop, codex interrupt"
        )
    raise typer.Exit(handler())


@app.command("why")
def why_command(session: str | None = None, decision_id: int | None = None) -> None:
    """Explain the latest decision, or a specific decision ID."""
    store = AuditStore()
    if decision_id is not None:
        with store.connection() as connection:
            row = connection.execute(
                "SELECT * FROM routing_decisions WHERE id = ?", (decision_id,)
            ).fetchone()
        if row is not None and session and row["session_id"] != session:
            row = None
    else:
        row = store.latest(session)
    if row is None:
        console.print("No routing decisions recorded.")
        raise typer.Exit(1)
    console.print(f"Decision {row['id']} · {row['created_at']} · session {row['session_id']}")
    console.print(
        f"[bold]{row['selected_tier'].upper()}[/bold] → {row['model']} "
        f"via {row['backend']}/{row['model_provider']} ({row['route_scope']})"
    )
    console.print(f"Codex application: {row['route_application_state'] or 'unknown'}")
    if row["actual_model"] or row["actual_model_provider"]:
        actual_effort = (
            f" · {row['actual_reasoning_effort']} reasoning"
            if row["actual_reasoning_effort"]
            else ""
        )
        console.print(
            f"Observed answer: {row['actual_backend'] or 'unknown'}/"
            f"{row['actual_model_provider'] or 'unknown'} · "
            f"{row['actual_model'] or 'unknown'}{actual_effort}"
        )
    if row["route_application_reason"]:
        console.print(f"Application detail: {row['route_application_reason']}")
    console.print(
        f"Confidence: {row['confidence']:.0%}; rule score: {row['raw_score']:g}; "
        f"classifier: {row['classifier_version']}"
    )
    console.print(f"Classification source: {row['classification_source']}")
    if row["classifier_confidence"] is not None:
        console.print(
            f"LLM confidence: {row['classifier_confidence']:.0%}; "
            f"task type: {row['classifier_task_type']}"
        )
    if row["classifier_latency_ms"] is not None:
        usage = json.loads(row["classifier_usage"] or "{}")
        console.print(
            f"Classifier latency: {row['classifier_latency_ms']:.1f} ms; "
            f"usage: {json.dumps(usage, sort_keys=True)}"
        )
    if row["comparison_tier"]:
        console.print(
            f"Compared with: {row['comparison_tier']}; proposed: {row['proposed_tier']}; "
            f"previous context sent: {'yes' if row['previous_context_sent'] else 'no'}; "
            f"task inherited: {'yes' if row['resolved_task_inherited'] else 'no'}"
        )
    if row["agent_requested_tier"]:
        console.print(f"Approved agent request: {row['agent_requested_tier']}")
    try:
        goal_routing = json.loads(row["selection_receipt"] or "{}").get("goal_routing")
    except (TypeError, json.JSONDecodeError, AttributeError):
        goal_routing = None
    if goal_routing:
        console.print(f"Goal routing: {goal_routing['goal_id']} · {goal_routing['mode']}")
    try:
        receipt = json.loads(row["selection_receipt"] or "{}")
        if not isinstance(receipt, dict):
            receipt = {}
    except (TypeError, json.JSONDecodeError):
        receipt = {}
    provider = receipt.get("provider_selection")
    if isinstance(provider, dict):
        console.print(
            f"Provider selection: mode={provider.get('mode', 'unknown')}; "
            f"pool={provider.get('selection_pool', 'not recorded')}; "
            f"recommended={provider.get('recommended_backend') or 'none'}; "
            f"selected={provider.get('selected_backend') or 'none'}; "
            f"lock={provider.get('locked_by') or 'none'}"
        )
        for candidate in provider.get("candidates", []):
            if not isinstance(candidate, dict):
                continue
            exclusions = ", ".join(str(x) for x in candidate.get("exclusions", [])) or "none"
            used = candidate.get("used_percent")
            console.print(
                f"  {candidate.get('backend', '?')}: "
                f"billing={candidate.get('billing_class', 'not recorded')}, "
                f"eligible={candidate.get('eligible', 'unknown')}, "
                f"score={candidate.get('score', 'unknown')}, "
                f"capacity={candidate.get('capacity_status', 'unknown')}, "
                f"used={used if used is not None else 'unknown'}%, "
                f"excluded={exclusions}"
            )
            console.print(
                "    score components: "
                f"suitability={candidate.get('suitability', 'unknown')}, "
                f"usage_penalty={candidate.get('usage_penalty', 'unknown')}, "
                f"switch_penalty={candidate.get('switch_penalty', 'unknown')}, "
                f"cost_penalty={candidate.get('cost_penalty', 'unknown')}, "
                f"budget_fraction={candidate.get('budget_fraction', 'unknown')}"
            )
    console.print(
        f"Turn outcome: {row['turn_outcome'] or 'unknown'}; "
        f"feedback: {row['outcome_label'] or 'unlabeled'}"
    )
    if row["selection_receipt_hash"]:
        console.print(f"Selection receipt: {row['selection_receipt_hash']}")
    for item in json.loads(row["contributions"]):
        sign = "+" if item["weight"] > 0 else ""
        console.print(f"  {sign}{item['weight']:g} {item['code']}: {item['detail']}")


@app.command("history")
def history_command(session: str | None = None, limit: int = 20) -> None:
    """Show recent routing decisions."""
    table = Table(
        "ID",
        "Time",
        "Scope",
        "Session",
        "Route",
        "Backend",
        "Model",
        "Source",
        "Confidence",
        "Application",
        "Reasons",
    )
    for row in AuditStore().history(session, limit):
        reasons = ", ".join(json.loads(row["reason_codes"]))
        table.add_row(
            str(row["id"]),
            row["created_at"][11:19],
            row["route_scope"],
            row["session_id"][:8],
            f"{row['comparison_tier'] or row['current_tier']} → {row['selected_tier']}",
            row["backend"],
            row["model"],
            row["classification_source"],
            f"{row['confidence']:.0%}",
            str(row["route_application_state"] or "unknown"),
            reasons,
        )
    console.print(table)


@app.command("label")
def label_command(
    decision_id: int,
    outcome: str,
    notes: str | None = None,
) -> None:
    """Label a routing outcome for later calibration."""
    allowed = {"correct", "too-low", "too-high", "changed-task", "failed", "overridden"}
    if outcome not in allowed:
        raise typer.BadParameter(f"outcome must be one of: {', '.join(sorted(allowed))}")
    if not AuditStore().label(decision_id, outcome, notes):
        console.print(f"No routing decision with ID {decision_id}.")
        raise typer.Exit(1)
    console.print(f"Labeled decision {decision_id}: {outcome}")


@app.command("audit-sample")
def audit_sample_command(
    count: int = typer.Option(20, min=1, max=200, help="Decisions to draw."),
    days: int = typer.Option(7, min=1, help="Look-back window."),
) -> None:
    """Draw unlabelled completed decisions, spread across classifier sources, for labelling.

    Judge each against its outcome, then record `agentroute label ID correct|too-low|too-high`.
    """
    rows = AuditStore().sample(count=count, days=days)
    if not rows:
        console.print("No unlabelled completed automatic decisions in that window.")
        return
    table = Table(title=f"Routing sample: {len(rows)} unlabelled decisions")
    for column in ("ID", "When (UTC)", "Source", "Task type", "Tier", "Model", "Turn", "Summary"):
        table.add_column(column)
    for row in rows:
        duration = row["turn_duration_ms"]
        table.add_row(
            str(row["id"]),
            str(row["created_at"])[5:16].replace("T", " "),
            str(row["classification_source"]),
            str(row["classifier_task_type"] or "-"),
            str(row["selected_tier"]),
            str(row["actual_model"] or row["model"]),
            f"{duration / 1000:.0f}s" if duration else "-",
            str(row["task_summary"] or "(enable audit.store_task_summary)"),
        )
    console.print(table)
    console.print(
        "Inspect one with `agentroute why --decision-id ID`; label with `agentroute label`."
    )


@app.command("audit-report")
def audit_report_command(limit: int = 500) -> None:
    """Summarize automatic routes and available quality labels."""
    rows = AuditStore().history(limit=limit)
    automatic = [row for row in rows if not row["manual_override"]]
    console.print(f"Automatic decisions: {len(automatic)} of {len(rows)}")
    for tier in map(str, Tier):
        console.print(f"  {tier.upper()}: {sum(row['selected_tier'] == tier for row in automatic)}")
    sources: dict[str, int] = {}
    for row in automatic:
        source = str(row["classification_source"])
        sources[source] = sources.get(source, 0) + 1
    console.print("Classification sources:")
    for source, count in sorted(sources.items()):
        console.print(f"  {source}: {count}")
    labeled = [row for row in automatic if row["outcome_label"]]
    console.print(f"Labeled automatic decisions: {len(labeled)}")
    counts: dict[str, int] = {}
    for row in labeled:
        label = str(row["outcome_label"])
        counts[label] = counts.get(label, 0) + 1
    for label, count in sorted(counts.items()):
        console.print(f"  {label}: {count}")
    override_signals = [row for row in automatic if row["next_manual_override_tier"]]
    stronger = sum(
        Tier.parse(str(row["next_manual_override_tier"])) > Tier.parse(str(row["selected_tier"]))
        for row in override_signals
    )
    console.print(
        f"Next-turn manual tier signals: {len(override_signals)} ({stronger} stronger). "
        "These are navigation signals, not quality labels."
    )
    llm = [row for row in automatic if row["classifier_latency_ms"] is not None]
    latencies = [float(row["classifier_latency_ms"]) for row in llm if row["classifier_latency_ms"]]
    if latencies:
        console.print(
            f"LLM latency: avg {sum(latencies) / len(latencies):.0f} ms; "
            f"min {min(latencies):.0f}; max {max(latencies):.0f}"
        )
    usage_totals: dict[str, int | float] = {}
    for row in llm:
        for name, value in json.loads(row["classifier_usage"] or "{}").items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                usage_totals[name] = usage_totals.get(name, 0) + value
    if usage_totals:
        console.print(f"LLM usage totals: {json.dumps(usage_totals, sort_keys=True)}")

    def counts(label: str, values: list[str]) -> None:
        counter = Counter(values)
        console.print(
            f"{label}: "
            + (
                ", ".join(f"{name}={count}" for name, count in sorted(counter.items()))
                if counter
                else "none"
            )
        )

    counts("Classifier status", [str(row["classifier_status"] or "unknown") for row in rows])
    counts("Classifier versions", [str(row["classifier_version"] or "unknown") for row in rows])
    counts("Classified task types", [str(row["classifier_task_type"] or "unknown") for row in rows])
    counts("Application states", [str(row["route_application_state"] or "unknown") for row in rows])
    counts("Turn outcomes", [str(row["turn_outcome"] or "unknown") for row in rows])
    receipts = []
    for row in automatic:
        try:
            selection = json.loads(row["selection_receipt"] or "{}").get("provider_selection")
        except (TypeError, json.JSONDecodeError, AttributeError):
            continue
        if isinstance(selection, dict):
            receipts.append(selection)
    console.print(f"Provider receipts: {len(receipts)} of {len(automatic)} automatic decisions")
    counts("Provider modes", [str(x.get("mode") or "unknown") for x in receipts])
    counts("Selection pools", [str(x.get("selection_pool") or "not recorded") for x in receipts])
    counts("Selected providers", [str(x.get("selected_backend") or "none") for x in receipts])
    counts(
        "Candidate exclusions",
        [
            str(reason)
            for receipt in receipts
            for candidate in receipt.get("candidates", [])
            if isinstance(candidate, dict)
            for reason in candidate.get("exclusions", [])
        ],
    )
    counts("Provider locks", [str(x.get("locked_by")) for x in receipts if x.get("locked_by")])
    console.print(
        "Feedback is voluntary and may be biased; unlabeled, pending and older decisions "
        "are not evidence of correctness. Pool=all_eligible includes fallback and score-only mode."
    )


@app.command("stats")
def stats_command(
    baseline: str | None = typer.Option(None, help="Fixed model used for comparison."),
    limit: int = typer.Option(500, min=1, help="Most recent routing decisions to include."),
) -> None:
    """Estimate routed cost and savings from measured per-turn token usage."""
    config = load_config()
    baseline = baseline or config.pricing.baseline_model
    if baseline not in config.pricing.models and baseline not in config.pricing.aliases:
        raise typer.BadParameter(f"no configured price for baseline model: {baseline}")
    rows = AuditStore().history(limit=limit)
    report = cost_report(rows, config.pricing, baseline)
    currency = config.pricing.currency
    console.print(
        f"Measured turns: {report.measured_turns}; awaiting/unmeasured: {report.unmeasured_turns}"
    )
    console.print(
        "Answer tokens: "
        f"input {report.input_tokens:,}; cached {report.cached_input_tokens:,}; "
        f"cache write {report.cache_write_input_tokens:,}; output {report.output_tokens:,}; "
        f"reasoning output {report.reasoning_output_tokens:,}"
    )
    console.print(
        f"Priced answer subtotal ({report.priced_turns}/{report.measured_turns} token receipts): "
        f"{currency} {report.actual_cost:.4f}"
    )
    if report.incomplete_pricing_turns:
        console.print(
            f"[yellow]Incomplete request usage: {report.incomplete_pricing_turns} turns "
            "excluded from both cost and savings estimates.[/yellow]"
        )
    console.print(
        f"Fixed {baseline} baseline ({report.comparable_turns} comparable turns): "
        f"{currency} {report.baseline_cost:.4f}"
    )
    console.print(f"Classifier overhead: {currency} {report.classifier_cost:.4f}")
    if report.unpriced_models:
        console.print(
            "[yellow]Unpriced models excluded from routed cost: "
            + ", ".join(report.unpriced_models)
            + ". Add rates or aliases under pricing.models/pricing.aliases.[/yellow]"
        )
    if report.net_savings is not None:
        percent = f"{report.savings_percent:.1f}%" if report.savings_percent is not None else "—"
        console.print(
            f"Net estimated savings on {report.comparable_turns} comparable turns: "
            f"{currency} {report.net_savings:.4f} ({percent})"
        )
    else:
        console.print("Net estimated savings: unavailable; no comparable priced turns")
    console.print(
        "Estimate uses observed routed-turn token counts at configured API rates; "
        "it is not a Codex subscription invoice or a prediction of another model's token count."
    )


@app.command("analytics")
def analytics_command(
    days: int = typer.Option(30, min=1, help="Rolling UTC window to include."),
    all_time: bool = typer.Option(False, "--all", help="Include all local audit history."),
    bucket: str = typer.Option("day", help="Timeline bucket: day, week, or month."),
    baseline: str | None = typer.Option(None, help="Fixed model used for comparison."),
    session: str | None = typer.Option(None, help="Restrict to one local session ID."),
    longest: int = typer.Option(10, min=0, help="Number of longest completed turns to show."),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable local analytics."
    ),
) -> None:
    """Break down local model and classifier usage, including a UTC timeline."""
    if bucket not in {"day", "week", "month"}:
        raise typer.BadParameter("bucket must be one of: day, week, month")
    config = load_config()
    baseline = baseline or config.pricing.baseline_model
    if baseline not in config.pricing.models and baseline not in config.pricing.aliases:
        raise typer.BadParameter(f"no configured price for baseline model: {baseline}")
    since = None if all_time else datetime.now(timezone.utc) - timedelta(days=days)
    rows = AuditStore().rows_since(since=since, session_id=session)
    report = usage_analytics(rows, config.pricing, baseline, bucket=bucket, longest=longest)
    currency = config.pricing.currency
    if json_output:
        payload = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "since": since.isoformat() if since else None,
            "bucket": bucket,
            "baseline": baseline,
            "currency": currency,
            "rows": report.rows,
            "model_mismatch_turns": report.model_mismatch_turns,
            "route_application": report.route_application,
            "overall": asdict(report.overall)
            | {
                "gross_savings": report.overall.gross_savings,
                "net_savings": report.overall.net_savings,
                "savings_percent": report.overall.savings_percent,
            },
            "by_model": [asdict(item) for item in report.by_model],
            "over_time": [asdict(item) for item in report.over_time],
            "classifiers": [asdict(item) for item in report.classifiers],
            "duration": asdict(report.duration),
            "reconciliation": asdict(report.reconciliation),
            "capacity": asdict(report.capacity),
            "calibration": asdict(report.calibration),
            "efficiency": efficiency_report(rows, config.pricing),
            "longest_turns": [asdict(item) for item in report.longest_turns],
        }
        console.print_json(json.dumps(payload, sort_keys=True))
        return
    if not rows:
        window = "all time" if all_time else f"the last {days} day(s)"
        console.print(f"No local routing decisions in {window}.")
        return

    console.print(
        f"[bold]Local usage ({'all time' if all_time else f'last {days} day(s)'}, UTC)[/bold]"
    )
    console.print(
        f"Turns: {report.rows}; token receipts: {report.overall.measured_turns}; "
        f"without token receipt: {report.overall.unmeasured_turns}"
    )
    efficiency = efficiency_report(rows, config.pricing)
    observed_failures = efficiency["observed_tool_failures"]
    failure_count = str(observed_failures) if observed_failures is not None else "unknown"
    console.print(
        f"Execution receipts: {efficiency['measured_turns']} "
        f"({efficiency['partial_turns']} partial); "
        f"responses: {efficiency['response_count']}; "
        f"observed tool failures: {failure_count}; "
        f"measured tool work: {_format_duration(efficiency['tool_work_ms'])} (may overlap); "
        f"no observed tool events: {efficiency['tool_unobserved_turns']} turns; "
        f"legacy tool coverage unverified: {efficiency['legacy_tool_unverified_turns']} turns"
    )
    review_cost = efficiency["progress_review_estimated_cost"]
    if (
        efficiency["progress_review_priced_count"]
        or efficiency["progress_review_unpriced_or_unobserved_count"]
    ):
        estimate = f"{currency} {review_cost:.6f}" if review_cost is not None else "unavailable"
        console.print(
            f"Progress reviews: estimated cost {estimate}; "
            f"priced {efficiency['progress_review_priced_count']}; "
            f"unpriced or unobserved {efficiency['progress_review_unpriced_or_unobserved_count']}"
        )
    console.print(
        f"Completed: {report.duration.completed_turns}; "
        f"duration avg {_format_duration(report.duration.average_ms)}; "
        f"p50 {_format_duration(report.duration.p50_ms)}; "
        f"p95 {_format_duration(report.duration.p95_ms)}; "
        f"max {_format_duration(report.duration.maximum_ms)}"
    )
    if report.route_application:
        console.print(
            "Route application: "
            + "; ".join(f"{state} {count}" for state, count in report.route_application.items())
        )
    reconciliation = report.reconciliation
    console.print(
        "Reconciliation: "
        f"metered {reconciliation.completed_metered}; "
        f"completed without receipt {reconciliation.completed_unmetered}; "
        f"pending {reconciliation.pending}; stale {reconciliation.stale_unreconciled}; "
        f"failed {reconciliation.failed}; interrupted {reconciliation.interrupted}; "
        f"superseded {reconciliation.superseded}"
    )
    capacity = report.capacity
    console.print(
        "Capacity: "
        f"warnings {capacity.warnings}; fallbacks {capacity.fallbacks}; "
        f"blocked {capacity.blocked}; fallback runtime "
        f"{_format_duration(capacity.fallback_duration_ms)}"
    )
    if capacity.by_route:
        console.print(
            "Fallback routes: "
            + ", ".join(f"{route}={count}" for route, count in capacity.by_route.items())
        )
    calibration = report.calibration
    console.print(
        "Calibration: "
        f"explicit labels {calibration.labeled_turns}/{calibration.automatic_turns}; "
        f"correct {calibration.explicit_correct}; too low {calibration.too_low}; "
        f"too high {calibration.too_high}; execution failed {calibration.execution_failed}; "
        f"next-turn manual tier signals {calibration.next_manual_override_signals} "
        f"({calibration.stronger_next_override_signals} stronger)"
    )
    console.print(
        "Reasoning effort: "
        + ", ".join(f"{effort}={count}" for effort, count in calibration.reasoning_efforts.items())
        + "; source "
        + ", ".join(
            f"{source}={count}" for source, count in calibration.reasoning_effort_sources.items()
        )
    )
    if calibration.task_types:
        console.print(
            "Classifier task types: "
            + ", ".join(
                f"{task_type}={count}"
                for task_type, count in list(calibration.task_types.items())[:12]
            )
        )
        console.print(
            "Classifier confidence: "
            + ", ".join(f"{band}={count}" for band, count in calibration.confidence_bands.items())
        )
    console.print(
        f"Priced answer subtotal ({report.overall.priced_turns}/"
        f"{report.overall.measured_turns} token receipts): "
        f"{currency} {report.overall.actual_cost:.4f}; "
        f"fixed {baseline} ({report.overall.comparable_turns} comparable turns): "
        f"{currency} {report.overall.baseline_cost:.4f}; "
        f"classifier overhead (all attempts): {currency} {report.overall.classifier_cost:.4f}"
    )
    savings = report.overall.net_savings
    if report.overall.incomplete_pricing_turns:
        console.print(
            f"[yellow]Incomplete request usage: {report.overall.incomplete_pricing_turns} turns "
            "excluded from both cost and savings estimates.[/yellow]"
        )
    percent = report.overall.savings_percent
    if savings is not None:
        percentage = f"{percent:.1f}%" if percent is not None else "—"
        console.print(
            f"Comparable net savings: {currency} {savings:.4f} ({percentage}); "
            f"same {report.overall.comparable_turns} comparable turns, "
            "including their classifier overhead"
        )
    else:
        console.print("Comparable net savings: unavailable; no comparable priced turns")

    models = Table(
        "Backend",
        "Answer model",
        "Turns",
        "Completed",
        "Token receipts",
        "Tokens",
        "Estimated cost",
    )
    for item in report.by_model:
        models.add_row(
            item.backend,
            item.model,
            str(item.turns),
            str(item.completed_turns),
            str(item.measured_turns),
            f"{item.total_tokens:,}",
            f"{currency} {item.answer_cost:.4f}"
            + (" (partial)" if item.cost_status == "partial" else "")
            if item.answer_cost is not None
            else item.cost_status,
        )
    console.print(models)

    durations = Table("Backend", "Answer model", "Completed", "Avg", "P50", "P95", "Max")
    for item in report.by_model:
        if not item.completed_turns:
            continue
        durations.add_row(
            item.backend,
            item.model,
            str(item.completed_turns),
            _format_duration(item.average_duration_ms),
            _format_duration(item.p50_duration_ms),
            _format_duration(item.p95_duration_ms),
            _format_duration(item.maximum_duration_ms),
        )
    console.print(durations)

    timeline = Table(
        "Period (UTC)",
        "Backend",
        "Answer model",
        "Turns",
        "Avg time",
        "Tokens",
        "Estimated cost",
    )
    for item in report.over_time:
        timeline.add_row(
            item.period,
            item.backend,
            item.model,
            str(item.turns),
            _format_duration(item.average_duration_ms),
            f"{item.total_tokens:,}",
            f"{currency} {item.answer_cost:.4f}"
            + (" (partial)" if item.cost_status == "partial" else "")
            if item.answer_cost is not None
            else item.cost_status,
        )
    console.print(timeline)

    if report.classifiers:
        classifiers = Table(
            "Classifier model",
            "Attempts",
            "OK",
            "Fallback",
            "Timeout",
            "Error",
            "No latency",
            "Tokens",
            "Avg",
            "P50",
            "P95",
            "Estimated cost",
            "Failure reasons",
        )
        for item in report.classifiers:
            classifiers.add_row(
                item.model,
                str(item.calls),
                f"{item.successful_calls} ({item.success_rate:.1%})",
                f"{item.fallback_calls} ({item.fallback_rate:.1%})",
                f"{item.timeout_calls} ({item.timeout_rate:.1%})",
                str(item.error_calls),
                str(item.errors_without_latency),
                f"{item.total_tokens:,}",
                _format_duration(item.average_latency_ms),
                _format_duration(item.p50_latency_ms),
                _format_duration(item.p95_latency_ms),
                f"{currency} {item.estimated_cost:.4f}",
                ", ".join(f"{reason}={count}" for reason, count in item.failure_reasons.items())
                or "—",
            )
        console.print(classifiers)
    if report.longest_turns:
        longest_table = Table("ID", "Started (UTC)", "Route", "Tier", "Duration", "Tokens")
        for item in report.longest_turns:
            longest_table.add_row(
                str(item.decision_id),
                item.created_at[:19].replace("T", " "),
                f"{item.backend}/{item.model}",
                item.tier,
                _format_duration(item.duration_ms),
                f"{item.total_tokens:,}",
            )
        console.print(longest_table)
    if report.model_mismatch_turns:
        console.print(
            f"[yellow]Normalized {report.model_mismatch_turns} historical Stop-hook model "
            "receipts that reported the frozen session-start model instead of the routed model."
            "[/yellow]"
        )
    if report.overall.unpriced_models:
        console.print(
            "[yellow]Unpriced models excluded from cost estimates: "
            + ", ".join(report.overall.unpriced_models)
            + ". Add rates or aliases under pricing.models/pricing.aliases.[/yellow]"
        )
    console.print(
        "Costs are API-equivalent estimates from observed token counters, "
        "not a subscription invoice."
    )


@app.command("provider-selection")
def provider_selection_command(
    mode: str | None = typer.Argument(None, help="static, shadow, or adaptive"),
    candidate: list[str] = typer.Option(None, "--candidate", help="Admit this configured backend."),
) -> None:
    """Inspect or change turn-boundary provider selection without restarting chats."""
    config = load_config()
    policy = config.routing.provider_selection
    if mode is not None and mode not in {"static", "shadow", "adaptive"}:
        raise typer.BadParameter("mode must be static, shadow, or adaptive")
    if candidate:
        unknown = set(candidate) - set(config.backends)
        if unknown:
            raise typer.BadParameter(f"Unknown backends: {', '.join(sorted(unknown))}")
        policy.candidates = list(dict.fromkeys(candidate))
    if mode is not None:
        policy.mode = mode
    if mode is not None or candidate:
        save_config(config)
    console.print(f"Provider selection: {policy.mode}; admitted: {', '.join(policy.candidates)}")
    console.print("Explicit source/model preferences stay pinned; @auto clears the preference.")


@classifier_app.command("status")
def classifier_status_command() -> None:
    """Show classifier backend, privacy gate, and credential readiness."""
    routing = load_config().routing
    classifier = routing.classifier
    engine = classifier.engine
    console.print(
        f"LLM transport: {classifier.transport}; backend: {classifier.backend}; "
        f"model: {classifier.model}; timeout: {classifier.timeout_seconds:g}s"
    )
    active = classifier.jev_shadow if engine == "jev" else classifier
    backend = (
        "local"
        if is_loopback_endpoint(active.endpoint)
        else "private"
        if is_private_endpoint(active.endpoint)
        else "cloud"
    )
    subscription_active = engine != "jev" and classifier.transport == "codex_subscription"
    subscription_credential = (
        "ChatGPT subscription login (no API key read)"
        if classifier.backend == "gpt"
        else f"{classifier.backend} selected backend credentials (subscription bridge)"
    )
    if subscription_active:
        credential_detail = subscription_credential
    elif backend == "local":
        credential_detail = "not required"
    else:
        try:
            credential = bool(read_api_key(active))
            credential_detail = "available" if credential else "missing"
        except (OSError, RuntimeError) as error:
            credential_detail = str(error)
    console.print(f"Mode: {routing.mode}")
    active_model = active.model
    active_endpoint = active.endpoint
    console.print(f"Classifier: {'enabled' if classifier.enabled else 'disabled'} ({engine})")
    console.print(f"Model: {active_model}")
    console.print(f"Endpoint: {active_endpoint}")
    console.print(f"Remote prompt egress: {'allowed' if active.allow_remote else 'blocked'}")
    if subscription_active:
        console.print(f"Credential: {credential_detail}")
    else:
        credential_source = active.api_key_file or active.api_key_env
        console.print(f"Credential {credential_source}: {credential_detail}")
    console.print(
        f"Ambiguity threshold: {classifier.ambiguity_threshold:.0%}; "
        f"timeout: {active.timeout_seconds:g}s"
    )
    if engine == "jev" and classifier.transport == "codex_subscription":
        console.print(f"LLM fallback credential: {subscription_credential}")
    age = catalog_age_seconds(active)
    catalog_status = (
        "unverified" if age is None else "fresh" if age <= active.catalog_ttl_seconds else "stale"
    )
    console.print(
        f"Catalog: {catalog_status}; checked: {active.catalog_checked_at or 'never'}; "
        f"models: {len(active.catalog_models)}"
    )
    shadow = classifier.jev_shadow
    console.print(
        "JEV shadow: "
        + ("enabled" if shadow.enabled else "disabled")
        + f" ({shadow.model} · {shadow.endpoint} · {shadow.timeout_seconds:g}s timeout)"
    )
    if engine == "jev":
        console.print(
            "JEV acceptance threshold: "
            f"{classifier.jev_shadow.acceptance_threshold:.0%} "
            + (
                "(lower-confidence selections use the configured LLM fallback)"
                if classifier.jev_shadow.llm_fallback_enabled
                else "(lower-confidence selections retain the heuristic route)"
            )
        )


@classifier_use_app.command("jev")
def classifier_jev_enable_command(
    endpoint: str = typer.Option(
        "http://127.0.0.1:8091/v1/systemone", help="Local HTTP or hosted HTTPS System One endpoint."
    ),
    model: str = typer.Option(
        "nli-deberta-large", help="System One model name, e.g. nli-deberta-large or jev-latest."
    ),
    timeout_seconds: float = typer.Option(
        0.75, "--timeout", min=0.05, max=10, help="Per-turn ceiling in seconds."
    ),
    acceptance_threshold: float = typer.Option(
        0.55,
        "--acceptance-threshold",
        min=0.0,
        max=1.0,
        help="Minimum JEV tier confidence required to override heuristics.",
    ),
    allow_remote: bool = typer.Option(
        False, help="Permit classification prompts to leave this host."
    ),
    api_key_env: str = typer.Option(
        "TYPESAFE_API_KEY", help="Hosted JEV credential environment name."
    ),
    api_key_file: str | None = typer.Option(
        None, help="Private file containing the hosted JEV key."
    ),
) -> None:
    """Make local or hosted JEV primary; retain the configured LLM fallback."""
    remote = not is_loopback_endpoint(endpoint)
    if remote and not (endpoint.startswith("https://") and allow_remote):
        raise typer.BadParameter("Hosted JEV requires HTTPS and --allow-remote")
    if not endpoint.rstrip("/").endswith("/v1/systemone"):
        raise typer.BadParameter("JEV endpoint must end with /v1/systemone")
    config = load_config()
    shadow = config.routing.classifier.jev_shadow
    shadow.enabled = False
    shadow.endpoint = endpoint
    shadow.model = model
    shadow.timeout_seconds = timeout_seconds
    shadow.acceptance_threshold = acceptance_threshold
    shadow.allow_remote = allow_remote
    shadow.api_key_env = api_key_env
    shadow.api_key_file = api_key_file
    try:
        client = JevShadowClassifier(shadow)
        if remote:
            models, digest, checked_at = client.verify_catalog()
            shadow.catalog_models = models
            shadow.catalog_hash = digest
            shadow.catalog_checked_at = checked_at
        else:
            shadow.catalog_models = []
            shadow.catalog_hash = None
            shadow.catalog_checked_at = None
    except (OSError, RuntimeError, ValueError) as error:
        raise typer.BadParameter(f"Cannot enable JEV: {error}") from error
    config.routing.classifier.engine = "jev"
    config.routing.classifier.enabled = True
    config.routing.mode = "llm"
    save_config(config)
    console.print(
        f"Enabled {'hosted' if remote else 'local'} JEV ({model}) as the live classifier. "
        "Low-confidence selections use the configured LLM fallback; manual tags, policy floors, "
        "and heuristic fallback "
        "remain active."
    )


@classifier_use_app.command("llm")
def classifier_llm_enable_command() -> None:
    """Restore the configured OpenAI-compatible classifier as the live engine."""
    config = load_config()
    config.routing.classifier.engine = "llm"
    config.routing.classifier.enabled = True
    save_config(config)
    console.print("Restored the configured LLM classifier as the live engine.")


@classifier_shadow_app.command("enable")
def classifier_jev_shadow_enable_command(
    endpoint: str = typer.Option(
        "http://127.0.0.1:8091/v1/systemone", help="Loopback local-jev System 1 endpoint."
    ),
    model: str = typer.Option("nli-deberta-large", help="Installed local-jev model name."),
    timeout_seconds: float = typer.Option(
        0.75, "--timeout", min=0.05, max=10, help="Non-blocking per-turn ceiling in seconds."
    ),
) -> None:
    """Record local JEV comparisons beside successful LLM classifications."""
    if not is_loopback_endpoint(endpoint) or not endpoint.startswith("http://"):
        raise typer.BadParameter("JEV shadow accepts loopback HTTP endpoints only")
    if not endpoint.rstrip("/").endswith("/v1/systemone"):
        raise typer.BadParameter("JEV shadow endpoint must end with /v1/systemone")
    config = load_config()
    shadow = config.routing.classifier.jev_shadow
    shadow.enabled = True
    shadow.endpoint = endpoint
    shadow.model = model
    shadow.timeout_seconds = timeout_seconds
    save_config(config)
    console.print(
        f"Enabled non-authoritative JEV shadow ({model}). "
        "It records only alongside successful LLM classifications and never changes a route."
    )


@classifier_shadow_app.command("disable")
def classifier_jev_shadow_disable_command() -> None:
    """Stop JEV shadow requests without changing the live classifier."""
    config = load_config()
    config.routing.classifier.jev_shadow.enabled = False
    save_config(config)
    console.print("JEV shadow disabled; existing audit observations were retained.")


@classifier_shadow_app.command("report")
def classifier_jev_shadow_report_command(
    limit: int = typer.Option(500, min=1, max=10_000, help="Most recent audit rows to inspect."),
) -> None:
    """Summarize agreement and latency from local JEV shadow observations."""
    with AuditStore().connection() as connection:
        rows = connection.execute(
            "SELECT selection_receipt FROM routing_decisions ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    observations: list[dict[str, object]] = []
    for row in rows:
        try:
            receipt = json.loads(row["selection_receipt"] or "{}")
            shadow = receipt.get("shadow_jev")
            if isinstance(shadow, dict):
                observations.append(shadow)
        except (TypeError, json.JSONDecodeError):
            continue
    succeeded = [item for item in observations if item.get("status") == "succeeded"]
    if not observations:
        console.print("No JEV shadow observations yet. Keep using Codex on LLM-classified turns.")
        return
    failures = len(observations) - len(succeeded)
    if not succeeded:
        console.print(f"JEV shadow: {len(observations)} observations; {failures} did not complete.")
        return

    def percentage(key: str) -> str:
        matches = sum(
            bool(item.get("agreement", {}).get(key))
            for item in succeeded
            if isinstance(item.get("agreement"), dict)
        )
        return f"{matches / len(succeeded):.0%}"

    latencies = sorted(float(item["latency_ms"]) for item in succeeded)
    p50 = latencies[(len(latencies) - 1) // 2]
    p95 = latencies[min(len(latencies) - 1, round((len(latencies) - 1) * 0.95))]
    console.print(
        f"JEV shadow: {len(succeeded)} completed / {len(observations)} observed · "
        f"tier agreement {percentage('selected_tier')} · "
        f"effort agreement {percentage('reasoning_effort')} · "
        f"task-type agreement {percentage('task_type')} · "
        f"latency p50 {p50:.0f}ms / p95 {p95:.0f}ms"
    )


@classifier_use_app.command("subscription")
def classifier_subscription_enable_command(
    backend: str = typer.Option("gpt", help="Configured subscription backend."),
    model: str = typer.Option("gpt-6-luna", help="Classifier model on that backend."),
    timeout_seconds: float = typer.Option(20.0, "--timeout", min=0.1, max=30),
    reasoning_effort: str = typer.Option("low"),
    chatgpt_profile: str | None = typer.Option(None),
    codex_binary: Path | None = typer.Option(None),
) -> None:
    """Select a subscription-backed LLM classifier, preserving JEV when primary."""
    config = load_config()
    target = config.backends.get(backend)
    if target is None or not target.enabled:
        raise typer.BadParameter("backend must be configured and enabled")
    if backend not in config.routing.provider_selection.subscription_backends:
        raise typer.BadParameter("backend must be explicitly classified as subscription-backed")
    if chatgpt_profile and backend != "gpt":
        raise typer.BadParameter("--chatgpt-profile requires the gpt backend")
    if reasoning_effort not in {"low", "medium", "high", "xhigh"}:
        raise typer.BadParameter("reasoning effort must be low, medium, high or xhigh")
    settings = config.routing.classifier
    settings.transport = "codex_subscription"
    settings.backend = backend
    settings.model = model
    settings.chatgpt_profile = chatgpt_profile
    settings.codex_binary = codex_binary
    settings.timeout_seconds = timeout_seconds
    settings.reasoning_effort = reasoning_effort
    settings.allow_remote = True
    settings.enabled = True
    settings.jev_shadow.llm_fallback_enabled = True
    settings.catalog_checked_at = None
    settings.catalog_hash = None
    settings.catalog_models = []
    if settings.engine != "jev":
        config.routing.mode = "hybrid"
    save_config(config)
    console.print(
        f"Selected subscription classifier {backend}/{model}; timeout {timeout_seconds:g}s."
    )


@classifier_app.command("enable")
def classifier_enable_command(
    endpoint: str = typer.Option(
        "https://api.openai.com/v1/chat/completions", help="OpenAI-compatible endpoint."
    ),
    model: str = typer.Option("gpt-5.6-luna", help="Classifier model name."),
    api_key_env: str = typer.Option(
        "AGENTROUTE_CLASSIFIER_API_KEY", help="Environment variable containing the API key."
    ),
    api_key_file: Path | None = typer.Option(
        None, help="Private (chmod 600) file containing the API key."
    ),
    allow_remote: bool = typer.Option(
        False, "--allow-remote", help="Allow sending bounded task context to a remote endpoint."
    ),
    allow_private_http: bool = typer.Option(
        False,
        "--allow-private-http",
        help="Allow HTTP only when the endpoint host is a private or Tailscale IP.",
    ),
    timeout_seconds: float = typer.Option(
        5.0, "--timeout", min=0.1, max=30, help="Classifier request timeout in seconds."
    ),
    ambiguity_threshold: float = typer.Option(
        0.80,
        "--ambiguity-threshold",
        min=0.0,
        max=1.0,
        help="Use the LLM below this deterministic confidence.",
    ),
    reasoning_effort: str = typer.Option(
        "low", help="Reasoning effort sent to compatible classifier models."
    ),
) -> None:
    """Enable ambiguity-only LLM classification without storing credentials."""
    if not is_loopback_endpoint(endpoint) and not allow_remote:
        raise typer.BadParameter("remote endpoints require --allow-remote")
    if endpoint.startswith("http://") and not is_loopback_endpoint(endpoint):
        if not allow_private_http or not is_private_endpoint(endpoint):
            raise typer.BadParameter(
                "remote HTTP requires a private/Tailscale IP and --allow-private-http"
            )
    config = load_config()
    config.routing.mode = "hybrid"
    config.routing.classifier.enabled = True
    config.routing.classifier.transport = "openai_compatible"
    config.routing.classifier.endpoint = endpoint
    config.routing.classifier.model = model
    config.routing.classifier.api_key_env = api_key_env
    config.routing.classifier.api_key_file = (
        str(api_key_file.expanduser()) if api_key_file is not None else None
    )
    config.routing.classifier.allow_remote = allow_remote
    config.routing.classifier.allow_private_http = allow_private_http
    config.routing.classifier.timeout_seconds = timeout_seconds
    config.routing.classifier.ambiguity_threshold = ambiguity_threshold
    config.routing.classifier.reasoning_effort = reasoning_effort or None
    config.routing.classifier.catalog_checked_at = None
    config.routing.classifier.catalog_hash = None
    config.routing.classifier.catalog_models = []
    OpenAICompatibleClassifier(config.routing.classifier)
    save_config(config)
    console.print(f"Enabled hybrid classification with {model}.")
    if not is_loopback_endpoint(endpoint) and not api_key_file and not os.environ.get(api_key_env):
        console.print(f"Set {api_key_env} before launching Codex; heuristics remain the fallback.")


@classifier_app.command("verify")
def classifier_verify_command() -> None:
    """Verify the configured model against the provider catalog and cache the receipt."""
    config = load_config()
    settings = config.routing.classifier
    if settings.transport == "codex_subscription" and settings.engine != "jev":
        from .subscription_classifier import SubscriptionClassifier

        result = SubscriptionClassifier(config).classify(
            RouteContext(session_id="classifier-verify", latest_prompt="Say hello.")
        )
        console.print(
            f"Verified subscription inference {settings.backend}/{settings.model}: {result.tier}"
        )
        return
    active = settings.jev_shadow if settings.engine == "jev" else settings
    classifier = (
        JevShadowClassifier(active)
        if settings.engine == "jev"
        else OpenAICompatibleClassifier(settings)
    )
    models, digest, checked_at = classifier.verify_catalog()
    active.catalog_models = models
    active.catalog_hash = digest
    active.catalog_checked_at = checked_at
    save_config(config)
    console.print(
        f"Verified {active.model} in {len(models)} visible models; catalog {digest[:12]}."
    )


@classifier_app.command("refresh")
def classifier_refresh_command() -> None:
    """Refresh a missing or stale remote catalog; otherwise return immediately."""
    config = load_config()
    refresh_classifier_catalog(config)


@classifier_app.command("disable")
def classifier_disable_command() -> None:
    """Disable LLM classification and retain deterministic routing."""
    config = load_config()
    config.routing.classifier.enabled = False
    save_config(config)
    console.print("LLM classification disabled; deterministic routing remains active.")


@backend_app.command("enable")
def backend_enable_command(
    name: str = typer.Argument(..., help="Configured backend name."),
    base_url: str | None = typer.Option(None, help="Responses API base URL."),
    fast_model: str | None = typer.Option(None),
    normal_model: str | None = typer.Option(None),
    smart_model: str | None = typer.Option(None),
    max_model: str | None = typer.Option(None),
    review_model: str | None = typer.Option(
        None,
        help="Dedicated automatic-approval model; defaults to this backend's FAST model.",
    ),
    api_key_header: str | None = typer.Option(
        None,
        help="Credential header: api-key for direct Azure, authorization for bearer proxies.",
    ),
) -> None:
    """Enable an execution backend and sync its non-secret Codex provider config."""
    config = load_config()
    name = name.lower()
    if name not in config.backends:
        raise typer.BadParameter(f"unknown backend: {name}")
    backend = config.backends[name]
    if base_url:
        backend.base_url = base_url.rstrip("/")
    if name == "azure" and not backend.base_url:
        raise typer.BadParameter("Azure requires --base-url ending in /openai/v1")
    if api_key_header:
        normalized_header = api_key_header.lower()
        if normalized_header not in {"api-key", "authorization"}:
            raise typer.BadParameter("--api-key-header must be api-key or authorization")
        backend.api_key_header = normalized_header
    for tier, model in {
        "fast": fast_model,
        "normal": normal_model,
        "smart": smart_model,
        "max": max_model,
    }.items():
        if model:
            backend.tiers[tier].model = model
    if review_model:
        backend.review_model = review_model
    backend.enabled = True
    save_config(config)
    path, backup = sync_codex_providers(config)
    console.print(f"Enabled {name}; synced {path}")
    if backup:
        console.print(f"Backup: {backup}")
    ready, problems = backend_readiness(config, name)
    if not ready:
        missing_credentials = [item for item in problems if item.startswith("missing ")]
        if missing_credentials:
            console.print(
                f"Import {backend.api_key_env} before launching Codex with "
                f"`agentroute backend import-credential {name} SOURCE_ENV`."
            )


BACKEND_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
API_KEY_ENV = re.compile(r"^[A-Z_][A-Z0-9_]*$")


@backend_app.command("add")
def backend_add_command(
    name: str = typer.Argument(..., help="Lowercase backend name used as @NAME."),
    base_url: str = typer.Option(..., help="OpenAI Responses-compatible base URL ending in /v1."),
    model: str = typer.Option(..., help="Default model for every routing tier."),
    fast_model: str | None = typer.Option(None, help="Override the FAST model."),
    normal_model: str | None = typer.Option(None, help="Override the NORMAL model."),
    smart_model: str | None = typer.Option(None, help="Override the SMART model."),
    max_model: str | None = typer.Option(None, help="Override the MAX model."),
    display_name: str | None = typer.Option(None, help="Human-readable provider name."),
    api_key_env: str | None = typer.Option(
        None, help="Optional environment variable holding a bearer token."
    ),
    api_key_header: str = typer.Option(
        "authorization", help="Credential header: authorization or api-key."
    ),
    tool_compatibility: str = typer.Option(
        "functions_and_apply_patch",
        help=(
            "functions_and_apply_patch (safe default), "
            "functions_and_apply_patch_preserve_reasoning, or full."
        ),
    ),
    review_model: str | None = typer.Option(
        None, help="Dedicated automatic-approval model; defaults to FAST."
    ),
) -> None:
    """Add an OpenAI Responses-compatible backend, including local endpoints."""
    normalized_name = name.lower()
    if not BACKEND_NAME.fullmatch(normalized_name):
        raise typer.BadParameter(
            "backend name must be lowercase letters, digits, or hyphens and start with a letter"
        )
    if normalized_name in {"gpt", "azure", "deepseek"}:
        raise typer.BadParameter(
            f"{normalized_name} is built in; use `agentroute backend enable` instead"
        )
    if normalized_name in {"fast", "normal", "smart", "max", "yolo", "auto"}:
        raise typer.BadParameter(f"{normalized_name} is reserved for routing directives")
    if not base_url.rstrip().endswith("/v1"):
        raise typer.BadParameter("--base-url must end in /v1")
    if api_key_header.lower() not in {"authorization", "api-key"}:
        raise typer.BadParameter("--api-key-header must be authorization or api-key")
    if tool_compatibility not in {
        "functions_and_apply_patch",
        "functions_and_apply_patch_preserve_reasoning",
        "full",
    }:
        raise typer.BadParameter(
            "--tool-compatibility must be functions_and_apply_patch, "
            "functions_and_apply_patch_preserve_reasoning, or full"
        )
    if api_key_env and not API_KEY_ENV.fullmatch(api_key_env):
        raise typer.BadParameter("--api-key-env must be a valid uppercase environment variable")

    config = load_config()
    if normalized_name in config.backends:
        raise typer.BadParameter(
            f"backend already exists: {normalized_name}; "
            "use `agentroute backend enable` to modify it"
        )
    tiers = {
        "fast": ModelTarget(model=fast_model or model, reasoning_effort="low"),
        "normal": ModelTarget(model=normal_model or model, reasoning_effort="medium"),
        "smart": ModelTarget(model=smart_model or model, reasoning_effort="high"),
        "max": ModelTarget(model=max_model or model, reasoning_effort="high"),
    }
    config.backends[normalized_name] = ExecutionBackendConfig(
        enabled=True,
        codex_provider=f"agentroute-{normalized_name}",
        display_name=display_name or normalized_name.replace("-", " ").title(),
        base_url=base_url.rstrip(),
        api_key_env=api_key_env,
        api_key_header=api_key_header.lower(),
        tool_compatibility=tool_compatibility,
        review_model=review_model,
        tiers=tiers,
    )
    save_config(config)
    path, backup = sync_codex_providers(config)
    console.print(f"Added {normalized_name}; synced {path}")
    if backup:
        console.print(f"Backup: {backup}")
    if api_key_env:
        console.print(
            f"Set {api_key_env} or import it with "
            f"`agentroute backend import-credential {normalized_name} SOURCE_ENV`."
        )
    else:
        console.print(
            f"Use it with `agentroute backend route fast {normalized_name}` or "
            f"`@{normalized_name} PROMPT` inside Codex."
        )


@backend_app.command("disable")
def backend_disable_command(name: str) -> None:
    """Disable an API backend and remove its generated Codex provider entry."""
    config = load_config()
    name = name.lower()
    if name == "gpt":
        raise typer.BadParameter("the ChatGPT subscription backend cannot be disabled")
    if name not in config.backends:
        raise typer.BadParameter(f"unknown backend: {name}")
    config.backends[name].enabled = False
    for tier, selected in list(config.routing.backend_by_tier.items()):
        if selected == name:
            config.routing.backend_by_tier[tier] = "gpt"
    save_config(config)
    path, _ = sync_codex_providers(config)
    console.print(f"Disabled {name}; synced {path}")


@backend_app.command("import-credential")
def backend_credential_import_command(
    name: str = typer.Argument(..., help="Configured API backend name."),
    source_env: str = typer.Argument(..., help="Environment variable to import from."),
) -> None:
    """Store one backend credential in AgentRoute's owner-only local credential file."""
    config = load_config()
    name = name.lower()
    if name not in config.backends or name == "gpt":
        raise typer.BadParameter(f"backend does not accept an API credential: {name}")
    try:
        path, target_env = import_backend_credential(config, name, source_env)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    console.print(f"Stored {target_env} for {name} in owner-only file {path}; value not shown.")


@backend_app.command("route")
def backend_route_command(
    tier: str = typer.Argument(
        ..., help="fast, normal, smart, or max (YOLO uses its own subscription-first order)"
    ),
    backend: str = typer.Argument(..., help="Enabled backend name."),
) -> None:
    """Choose the default execution backend for one intelligence tier."""
    config = load_config()
    parsed_tier = str(Tier.parse(tier))
    if parsed_tier == str(Tier.YOLO):
        raise typer.BadParameter(
            "YOLO has no default backend; it tries subscriptions before Azure. "
            "Configure backends.<name>.tiers.yolo and pin a backend with @name @yolo."
        )
    backend = backend.lower()
    if backend not in config.backends or not config.backends[backend].enabled:
        raise typer.BadParameter(f"backend is not enabled: {backend}")
    config.routing.backend_by_tier[parsed_tier] = backend
    save_config(config)
    console.print(f"{parsed_tier.upper()} now routes through {backend}.")


@backend_app.command("default")
def backend_default_command(
    backend: str = typer.Argument(..., help="Enabled backend name."),
) -> None:
    """Route every intelligence tier through one ready backend by default."""
    config = load_config()
    backend = backend.lower()
    if backend not in config.backends or not config.backends[backend].enabled:
        raise typer.BadParameter(f"backend is not enabled: {backend}")
    ready, problems = backend_readiness(config, backend)
    if not ready:
        raise typer.BadParameter(f"backend is not ready: {backend} ({', '.join(problems)})")
    for tier in ("fast", "normal", "smart", "max"):
        config.routing.backend_by_tier[tier] = backend
    save_config(config)
    console.print(f"All tiers now default to {backend}.")
    console.print(
        f"Start Codex with `codex`; inside Codex, `@{backend} PROMPT` is an explicit override."
    )


@backend_app.command("list")
def backend_status_command(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Show execution-provider mappings without printing credentials."""
    config = load_config()
    rows = []
    for name, backend in config.backends.items():
        ready, problems = backend_readiness(config, name)
        rows.append(
            {
                "name": name,
                "ready": ready,
                "state": "ready" if ready else ", ".join(problems),
                "codex_provider": backend.codex_provider,
                "endpoint": backend.base_url or "ChatGPT subscription",
                "reviewer": effective_review_model(config, name),
                "models": {tier: target.model for tier, target in backend.tiers.items()},
            }
        )
    defaults = dict(config.routing.backend_by_tier.items())
    if json_output:
        console.print_json(json.dumps({"backends": rows, "defaults": defaults}))
        return
    table = Table("Backend", "State", "Codex provider", "Endpoint", "Reviewer", "Models")
    for row in rows:
        models = ", ".join(f"{tier}={model}" for tier, model in row["models"].items())
        table.add_row(
            row["name"],
            row["state"],
            row["codex_provider"],
            row["endpoint"],
            row["reviewer"],
            models,
        )
    console.print(table)
    console.print(
        "Defaults: " + ", ".join(f"{tier}={backend}" for tier, backend in defaults.items())
    )
    console.print(
        "Change every tier with `agentroute backend default BACKEND`; "
        "provider prefixes such as `@azure` belong inside a Codex prompt, not the shell."
    )


@backend_app.command("review-model")
def backend_review_model_command(
    name: str = typer.Argument(..., help="Configured backend name."),
    model: str | None = typer.Argument(
        None, help="Model that reviews approvals; omit to show it, or use 'default' to reset."
    ),
) -> None:
    """Show or change the model that reviews approval requests for a backend."""
    config = load_config()
    name = name.lower()
    if name not in config.backends:
        raise typer.BadParameter(f"unknown backend: {name}")
    if name == "gpt":
        raise typer.BadParameter("the ChatGPT subscription always uses Codex's own reviewer")
    backend = config.backends[name]
    if model is None:
        console.print(f"{name}: {effective_review_model(config, name)}")
        return
    backend.review_model = None if model == "default" else model
    save_config(config)
    path, _ = sync_codex_providers(config)
    console.print(f"{name}: {effective_review_model(config, name)}; synced {path}")


@backend_app.command("sync")
def backend_sync_command() -> None:
    """Synchronize enabled non-secret providers into Codex configuration."""
    path, backup = sync_codex_providers(load_config())
    console.print(f"Synced {path}")
    if backup:
        console.print(f"Backup: {backup}")


@desktop_app.command("status")
def desktop_status_command(
    source: Path = typer.Option(DEFAULT_SOURCE_APP, help="Official ChatGPT.app path."),
    destination: Path = typer.Option(DEFAULT_DESTINATION_APP, help="Routed app path."),
) -> None:
    """Show official, routed, and embedded Codex versions and build identity."""
    status = desktop_status(source.expanduser(), destination.expanduser())
    for key, value in status.items():
        console.print(f"{key.replace('_', ' ').title()}: {value}")


@desktop_app.command("open")
def desktop_open_command(
    source: Path = typer.Option(DEFAULT_SOURCE_APP, help="Unchanged official Desktop app."),
    runtime: Path | None = typer.Option(
        None, help="AgentRoute launcher; defaults to the installation."
    ),
) -> None:
    """Open the official signed app with AgentRoute as its engine."""
    from .config import agentroute_home

    selected_runtime = runtime or agentroute_home() / "bin/codex"
    try:
        launched = open_official_desktop(source.expanduser(), selected_runtime.expanduser())
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        console.print(f"[red]Desktop launch failed: {error}[/red]")
        raise typer.Exit(1) from error
    if not launched:
        console.print(
            "[yellow]The official Desktop app is already running and keeps its current "
            "engine. Quit the app, then run `agentroute desktop open` again.[/yellow]"
        )
        return
    console.print("Opened the official Desktop app with the AgentRoute engine.")


@desktop_app.command("install")
def desktop_install_command(
    source: Path = typer.Option(DEFAULT_SOURCE_APP, help="Official ChatGPT.app path."),
    destination: Path = typer.Option(DEFAULT_DESTINATION_APP, help="Routed app path."),
    signing_identity: str = typer.Option(
        "-", help="Apple signing identity; '-' creates a local ad-hoc signature."
    ),
    strict_version_match: bool = typer.Option(
        False,
        help="Reject an official app/runtime release-line mismatch instead of continuing.",
    ),
    allow_version_mismatch: bool = typer.Option(
        False,
        "--allow-version-mismatch",
        hidden=True,
        help="Deprecated compatibility option; version mismatches are allowed by default.",
    ),
) -> None:
    """Create a routed app from the locally installed official ChatGPT app."""
    try:
        installed, _ = build_desktop_app(
            source.expanduser(),
            destination.expanduser(),
            signing_identity=signing_identity,
            strict_version_match=strict_version_match and not allow_version_mismatch,
        )
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        console.print(f"[red]Desktop install failed: {error}[/red]")
        raise typer.Exit(1) from error
    console.print(f"Created {installed}")
    console.print("The official app was not modified. Quit it before opening the routed copy.")


@desktop_app.command("rebuild")
def desktop_rebuild_command(
    source: Path = typer.Option(DEFAULT_SOURCE_APP, help="Official ChatGPT.app path."),
    destination: Path = typer.Option(DEFAULT_DESTINATION_APP, help="Routed app path."),
    signing_identity: str = typer.Option(
        "-", help="Apple signing identity; '-' creates a local ad-hoc signature."
    ),
    strict_version_match: bool = typer.Option(
        False,
        help="Reject an official app/runtime release-line mismatch instead of continuing.",
    ),
    allow_version_mismatch: bool = typer.Option(
        False,
        "--allow-version-mismatch",
        hidden=True,
        help="Deprecated compatibility option; version mismatches are allowed by default.",
    ),
) -> None:
    """Rebuild from the latest official app while preserving a rollback copy."""
    try:
        installed, backup = build_desktop_app(
            source.expanduser(),
            destination.expanduser(),
            signing_identity=signing_identity,
            replace=True,
            strict_version_match=strict_version_match and not allow_version_mismatch,
        )
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        console.print(f"[red]Desktop rebuild failed: {error}[/red]")
        raise typer.Exit(1) from error
    console.print(f"Rebuilt {installed}")
    if backup:
        console.print(f"Rollback copy: {backup}")


@desktop_app.command("rollback")
def desktop_rollback_command(
    destination: Path = typer.Option(DEFAULT_DESTINATION_APP, help="Routed app path."),
) -> None:
    """Restore the newest routed Desktop backup."""
    try:
        restored, replaced = rollback_desktop_app(destination.expanduser())
    except (OSError, RuntimeError) as error:
        console.print(f"[red]Desktop rollback failed: {error}[/red]")
        raise typer.Exit(1) from error
    console.print(f"Restored {restored}")
    console.print(f"Replaced app retained at {replaced}")


@app.command("codex-patch")
def codex_patch_command(
    source: Path = typer.Option(..., exists=True, file_okay=False, resolve_path=True),
    check: bool = typer.Option(False, help="Check applicability without changing the checkout."),
    build: bool = typer.Option(False, help="Build Codex after applying the patch."),
    install_to: Path | None = typer.Option(None, help="Copy built binary to this path."),
) -> None:
    """Apply the native per-turn routing patch to an OpenAI Codex checkout."""
    apply_patch(source, check=check)
    console.print(f"{'Patch applies cleanly' if check else 'Applied patch'} to {source}")
    if build and not check:
        binary = build_codex(source)
        console.print(f"Built {binary}")
        if install_to:
            console.print(f"Installed {install_binary(binary, install_to.expanduser())}")


@app.command("hook-json")
def hook_json_command() -> None:
    """Print the Codex hooks.json fragment for AgentRoute."""
    command = installed_hook_command("user-prompt-submit")
    payload = {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": command,
                            "statusMessage": "AgentRoute is selecting a model",
                        }
                    ]
                }
            ],
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": installed_hook_command("stop"),
                            "statusMessage": "AgentRoute is recording token usage",
                        }
                    ]
                }
            ],
            "SubagentStop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": installed_hook_command("stop"),
                            "statusMessage": "AgentRoute is recording subagent token usage",
                        }
                    ]
                }
            ],
            "Interrupt": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": installed_hook_command("interrupt"),
                            "statusMessage": "AgentRoute is saving the interrupted route",
                            "timeout": 3,
                        }
                    ]
                }
            ],
        }
    }
    console.print_json(data=payload)


@app.command("install-hook")
def install_hook_command(path: Path | None = None) -> None:
    """Merge the AgentRoute hook into Codex's hooks.json, with a backup."""
    installed, backup = merge_codex_hook(path)
    console.print(f"Installed AgentRoute hook in {installed}")
    if backup:
        console.print(f"Backup: {backup}")


def _claude_bridge_credential(credential: str, backend: str, profile: str | None = None):
    try:
        source = resolve_credential(credential)
        if source.mode == "claude-code":
            source = profile_credential(load_config(), profile)
    except CredentialError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if source.mode == "claude-code":
        console.print(
            "[yellow]Using the Claude Code subscription credential.[/yellow] "
            "Anthropic does not cover subscription credentials for third-party "
            "clients; set ANTHROPIC_API_KEY or pass --credential api-key to use a "
            "supported Anthropic API key instead."
        )
    return source


@claude_app.command("serve")
def bridge_serve_command(
    host: str = typer.Option("127.0.0.1", help="Loopback interface to bind."),
    port: int = typer.Option(CLAUDE_BRIDGE_DEFAULT_PORT, help="Port to bind."),
    backend: str = typer.Option(
        "claude", help="AgentRoute backend whose tiers define the model catalog."
    ),
    credential: str = typer.Option(
        "auto",
        help="auto, api-key (ANTHROPIC_API_KEY), or claude-code (subscription Keychain).",
    ),
) -> None:
    """Serve an Anthropic Messages bridge as an OpenAI Responses endpoint."""
    config = load_config()
    models = catalog_from_config(config, backend.lower())
    source = _claude_bridge_credential(credential, backend)
    if source.mode == "claude-code":
        source = ClaudeProfilePool()
    serve_claude_bridge(source, host=host, port=port, models=models)


@claude_app.command("install")
def bridge_install_command(
    port: int = typer.Option(
        CLAUDE_BRIDGE_DEFAULT_PORT, help="Loopback port the bridge should listen on."
    ),
    host: str = typer.Option("127.0.0.1", help="Loopback interface to bind."),
    credential: str = typer.Option(
        "claude-code",
        help="claude-code (subscription Keychain) or api-key (ANTHROPIC_API_KEY).",
    ),
    backend: str = typer.Option(
        "claude", help="Backend whose tiers define the model catalog the bridge serves."
    ),
    update_models: bool = typer.Option(
        False, "--update-models", help="Replace Claude tier mappings with current bundled defaults."
    ),
) -> None:
    """Install the Claude bridge as a background service and wait until it answers."""
    if credential not in ("claude-code", "api-key", "auto"):
        raise typer.BadParameter("credential must be claude-code, api-key, or auto")
    config = load_config()
    created = ensure_claude_bridge_backend(config, port, host, update_models=update_models)
    save_config(config)
    providers_path, providers_backup = sync_codex_providers(config)
    try:
        path, detail = install_bridge_service(port=port, credential=credential, host=host)
    except BridgeServiceError as error:
        console.print(f"[red]Bridge install failed:[/red] {error}")
        raise typer.Exit(code=1) from error
    if created:
        console.print(f"✓ Registered the `claude` backend and synced {providers_path}")
    else:
        console.print(f"✓ Reused the existing `claude` backend; synced {providers_path}")
    if providers_backup:
        console.print(f"  Provider backup: {providers_backup}")
    console.print(
        "✓ Explicit Fable route available: @fable (Fable 5.2 on every tier; "
        "automatic Claude routes use Fable 5.2 only at MAX)"
    )
    if update_models:
        console.print(
            "✓ Updated Claude tiers: Haiku 5.5 low / Sonnet 5.5 medium / "
            "Sonnet 5.5 high / Fable 5.2 high; @fable now Fable 5.2"
        )
    console.print(f"✓ Bridge service installed: {path}")
    console.print(f"✓ {detail}")
    console.print(f"  Endpoint: http://{host}:{port}/v1")
    if credential != "api-key":
        console.print(
            "[yellow]The bridge is using the Claude Code subscription credential.[/yellow] "
            "Anthropic does not cover subscription credentials for third-party clients; "
            "re-run with --credential api-key to use a supported Anthropic API key instead."
        )
    console.print("  Next: `agentroute claude check`, then prefix a prompt with @claude.")


@claude_app.command("uninstall")
def bridge_uninstall_command() -> None:
    """Stop the Claude bridge service and remove its definition."""
    path, existed = uninstall_bridge_service()
    if existed:
        console.print(f"✓ Removed {path}")
    else:
        console.print(f"No service definition at {path}; stopped anything that was loaded.")


@claude_app.command("status")
def bridge_status_command() -> None:
    """Report whether the bridge service is installed, loaded, and answering."""
    path = bridge_service_unit_path()
    installed = bridge_service_installed()
    loaded = bridge_service_loaded()
    port = bridge_service_port() or CLAUDE_BRIDGE_DEFAULT_PORT
    health = probe_bridge_health(port)
    console.print(f"unit:      {path} ({'present' if installed else 'missing'})")
    console.print(f"supervisor: {'loaded' if loaded else 'not loaded'}")
    console.print(f"endpoint:  http://127.0.0.1:{port}/v1")
    color = "green" if health.status == "healthy" else "red"
    console.print(f"health:    [{color}]{health.status}[/{color}] ({health.detail})")
    if health.status != "healthy":
        raise typer.Exit(code=1)


@claude_app.command("check")
def bridge_check_command(
    model: str = typer.Option(None, help="Model to test; defaults to the backend FAST tier."),
    backend: str = typer.Option("claude"),
    credential: str = typer.Option("auto"),
    profile: str | None = typer.Option(
        None, "--account", "--profile", help="Claude account to check."
    ),
) -> None:
    """Verify the credential and run one live Claude round trip."""
    config = load_config()
    models = catalog_from_config(config, backend.lower())
    chosen = model or models[0][0]
    source = _claude_bridge_credential(credential, backend, profile)
    payload, freeform, _ = translate_request(
        {
            "model": chosen,
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Reply with the single word: ready"}
                    ],
                }
            ],
            "tools": [],
        },
        mode=source.mode,
        cache_config=config.claude_cache,
    )
    stream = ResponsesStream("resp_check", chosen, freeform, {})
    text: list[str] = []
    completed: dict[str, object] = {}
    for event_type, data in anthropic_stream(source, payload):
        if event_type == "content_block_delta":
            delta = data.get("delta") or {}
            if delta.get("type") == "text_delta":
                text.append(str(delta.get("text") or ""))
        for chunk in stream.feed(event_type, data):
            if b"response.completed" in chunk:
                completed = json.loads(chunk.decode().split("data: ", 1)[1])
    console.print(f"backend: {backend} | model: {chosen} | credential: {source.mode}")
    console.print(f"reply: {''.join(text)!r}")
    console.print(f"usage: {json.dumps(stream.usage)}")
    if not completed:
        raise typer.Exit(code=1)


@claude_app.command("usage")
def bridge_usage_command(
    credential: str = typer.Option(
        "auto",
        help="auto, api-key (ANTHROPIC_API_KEY), or claude-code (subscription Keychain).",
    ),
    offline: bool = typer.Option(
        False, "--offline", help="Only report what the bridge has already recorded."
    ),
    profile: str | None = typer.Option(
        None, "--account", "--profile", help="Claude account to report."
    ),
) -> None:
    """Show Claude subscription usage: 5h session, weekly, and any scoped weekly caps."""
    config = load_config()
    selected = profile or config.claude_subscriptions.active_profile
    selected_profile = config.claude_subscriptions.profiles.get(selected)
    if selected_profile is None:
        raise typer.BadParameter(f"unknown Claude subscription profile: {selected}")
    state = read_usage_state(
        profile_usage_path(
            selected, profile_account_identity(selected_profile), selected_profile.auth_generation
        )
    )
    snapshot = state.get("snapshot")
    if isinstance(snapshot, dict):
        windows = snapshot.get("windows")
        parts = []
        if isinstance(windows, dict):
            for key, label in (("five_hour", "5h"), ("seven_day", "weekly")):
                window = windows.get(key)
                if isinstance(window, dict) and window.get("used_percent") is not None:
                    parts.append(f"{label} {window['used_percent']:g}% used")
        console.print(
            f"bridge: {'; '.join(parts) if parts else 'no windows'} "
            f"(recorded {state.get('updated_at') or 'unknown'})"
        )
    else:
        console.print("bridge: no usage recorded yet; send one Claude turn through it.")

    if offline:
        return

    source = _claude_bridge_credential(credential, "claude", selected)
    try:
        payload = fetch_subscription_usage(source)
    except CredentialError as exc:
        console.print(f"[red]live usage read failed:[/red] {exc}")
        if source.mode == "claude-code":
            console.print(
                "The subscription credential comes from Claude Code's Keychain item; "
                "run `claude` once if the refresh token needs renewing."
            )
        raise typer.Exit(code=1) from exc
    rows = summarize_subscription_usage(payload)
    if not rows:
        console.print_json(data={"subscription": payload})
        return
    table = Table(title="Claude subscription usage")
    table.add_column("limit")
    table.add_column("used", justify="right")
    table.add_column("left", justify="right")
    table.add_column("resets")
    table.add_column("active", justify="center")
    for row in rows:
        percent = row.get("percent")
        used = f"{percent:g}%" if isinstance(percent, (int, float)) else "-"
        left = f"{max(0.0, 100.0 - percent):g}%" if isinstance(percent, (int, float)) else "-"
        table.add_row(
            str(row.get("label") or row.get("kind")),
            used,
            left,
            local_time_description(row.get("resets_at")) or "—",
            "yes" if row.get("is_active") else "",
        )
    console.print(table)


@claude_app.command("refresh")
def bridge_refresh_command(
    profile: str | None = typer.Option(None, "--account", "--profile", help="Claude account."),
) -> None:
    """Renew the Claude Code subscription token now and persist it to Keychain."""
    source = _claude_bridge_credential("claude-code", "claude", profile)
    if not isinstance(source, ClaudeCodeCredential):
        raise typer.BadParameter("this command only handles the claude-code credential")
    try:
        source.refresh_now()
    except CredentialError as exc:
        console.print(f"[red]refresh failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print("[green]refreshed[/green] the Claude Code credential and saved it to Keychain")



def _register_legacy_aliases() -> None:
    """Keep every pre-grouping command name working; see ``cli_compat``."""
    for old_name, function, new in (
        ("account-add", capacity_account_add_command, "account add"),
        ("account-login", capacity_account_login_command, "account login"),
        ("account-migrate", capacity_account_migrate_command, "account migrate"),
        ("profile-select", capacity_profile_select_command, "account use"),
        ("profile-remove", capacity_profile_remove_command, "account remove"),
        ("profile-model", capacity_profile_model_command, "account model"),
        ("profile-add", capacity_profile_add_command, "account migrate"),
    ):
        register_alias(capacity_app, old_name, function, old=f"capacity {old_name}", new=new)
    for old_name, function, new in (
        ("backend-status", backend_status_command, "backend list"),
        ("backend-add", backend_add_command, "backend add"),
        ("backend-enable", backend_enable_command, "backend enable"),
        ("backend-disable", backend_disable_command, "backend disable"),
        ("backend-route", backend_route_command, "backend route"),
        ("backend-default", backend_default_command, "backend default"),
        ("backend-sync", backend_sync_command, "backend sync"),
        (
            "backend-credential-import",
            backend_credential_import_command,
            "backend import-credential",
        ),
        ("classifier-status", classifier_status_command, "classifier status"),
        ("classifier-enable", classifier_enable_command, "classifier enable"),
        ("classifier-disable", classifier_disable_command, "classifier disable"),
        ("classifier-verify", classifier_verify_command, "classifier verify"),
        ("classifier-refresh", classifier_refresh_command, "classifier refresh"),
        ("classifier-llm-enable", classifier_llm_enable_command, "classifier use llm"),
        ("classifier-jev-enable", classifier_jev_enable_command, "classifier use jev"),
        (
            "classifier-subscription-enable",
            classifier_subscription_enable_command,
            "classifier use subscription",
        ),
        (
            "classifier-jev-shadow-enable",
            classifier_jev_shadow_enable_command,
            "classifier shadow enable",
        ),
        (
            "classifier-jev-shadow-disable",
            classifier_jev_shadow_disable_command,
            "classifier shadow disable",
        ),
        (
            "classifier-jev-shadow-report",
            classifier_jev_shadow_report_command,
            "classifier shadow report",
        ),
    ):
        register_alias(app, old_name, function, old=old_name, new=new)
    register_alias(
        backend_app, "status", backend_status_command, old="backend status", new="backend list"
    )

    # `bridge` was the Claude bridge; its account commands now live under `account`.
    bridge_app = typer.Typer(no_args_is_help=True, help="Renamed to `agentroute claude`.")
    for name, function in (
        ("serve", bridge_serve_command),
        ("install", bridge_install_command),
        ("uninstall", bridge_uninstall_command),
        ("status", bridge_status_command),
        ("check", bridge_check_command),
        ("usage", bridge_usage_command),
        ("refresh", bridge_refresh_command),
    ):
        register_alias(bridge_app, name, function, old=f"bridge {name}", new=f"claude {name}")
    bridge_profile_app = typer.Typer(no_args_is_help=True, help="Moved to `agentroute account`.")
    for name, function, new in (
        ("add", claude_profile_add, "account add NAME --provider claude"),
        ("login", claude_profile_login, "account login NAME --provider claude"),
        ("use", claude_profile_use, "account use NAME --provider claude"),
        ("remove", claude_profile_remove, "account remove NAME --provider claude"),
        ("status", claude_profile_status, "account list --provider claude"),
    ):
        register_alias(
            bridge_profile_app, name, function, old=f"bridge profile {name}", new=new
        )
    bridge_app.add_typer(bridge_profile_app, name="profile")
    register_group_alias(
        bridge_app, claude_cache_app, "cache", old="bridge cache", new="claude cache"
    )
    app.add_typer(bridge_app, name="bridge", hidden=True)



@app.command("commands")
def commands_command(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
    include_hidden: bool = typer.Option(
        False, "--all", help="Include hidden commands and deprecated old names."
    ),
) -> None:
    """List every command with its arguments and options. Use --json from scripts and agents."""
    from typer.main import get_command

    entries = command_catalog(get_command(app), include_hidden=include_hidden)
    if json_output:
        console.print_json(json.dumps({"commands": entries}))
        return
    table = Table("Command", "Description", "Replaced by" if include_hidden else None)
    for entry in entries:
        columns = [f"agentroute {entry['command']}", entry["help"]]
        if include_hidden:
            columns.append(entry["deprecated_for"] or "")
        table.add_row(*columns)
    console.print(table)


def _assign_help_panels() -> None:
    panel_of = {name: panel for panel, names in HELP_PANELS.items() for name in names}
    for command in app.registered_commands:
        command.rich_help_panel = panel_of.get(command.name or command.callback.__name__)
    for group in app.registered_groups:
        group.rich_help_panel = panel_of.get(group.name)


_register_legacy_aliases()
_assign_help_panels()

if __name__ == "__main__":
    app()
