from __future__ import annotations

import json
import os
import platform
import plistlib
from dataclasses import dataclass
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib

from .audit import AuditStore
from .bridge_service import (
    DEFAULT_BRIDGE_PORT,
    probe_health,
    service_installed,
    service_port,
    wait_for_health,
)
from .classifier import JevShadowClassifier, catalog_age_seconds, is_loopback_endpoint, read_api_key
from .config import (
    AppConfig,
    ModelTarget,
    agentroute_home,
    codex_home,
    config_path,
    model_capabilities,
)
from .install import hook_command
from .model_selection import DirectModelError, source_models
from .models import Tier
from .profiles import account_credential_home, profile_catalog_slugs
from .provenance import ProvenanceCheck, provenance_checks
from .providers import (
    END_MARKER,
    START_MARKER,
    _installed_codex_catalog,
    _is_managed_model_catalog_path,
    backend_readiness,
    refresh_launch_catalog,
)

EXPECTED_RUNTIME_REVISION = "provider-routing-v81"


@dataclass(frozen=True)
class DoctorCheck:
    name: str
    status: str
    detail: str


def _hooks_check() -> DoctorCheck:
    path = codex_home() / "hooks.json"
    if not path.exists():
        return DoctorCheck("hooks", "fail", f"missing {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return DoctorCheck("hooks", "fail", f"unreadable hooks config: {type(error).__name__}")
    hooks = payload.get("hooks", {})
    expected = {
        "UserPromptSubmit": hook_command("user-prompt-submit"),
        "Stop": hook_command("stop"),
        "SubagentStop": hook_command("stop"),
        "Interrupt": hook_command("interrupt"),
    }
    missing = []
    for event, command in expected.items():
        groups = hooks.get(event, []) if isinstance(hooks, dict) else []
        installed = {
            str(item.get("command", ""))
            for group in groups
            if isinstance(group, dict)
            for item in group.get("hooks", [])
            if isinstance(item, dict)
        }
        if command not in installed:
            missing.append(event)
    if missing:
        return DoctorCheck("hooks", "fail", "missing events: " + ", ".join(missing))
    return DoctorCheck(
        "hooks",
        "pass",
        "UserPromptSubmit, Stop, SubagentStop, and Interrupt are installed",
    )



def _state_access_check() -> DoctorCheck:
    """Report AgentRoute state locations this process cannot write.

    Agents running in a restricted sandbox hit these as repeated approval prompts or
    silent audit and wait failures. The fix is to allow the directories once.
    """
    blocked: list[str] = []
    for path in (agentroute_home(), codex_home()):
        existing = path
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        if not os.access(existing, os.W_OK):
            blocked.append(str(path))
    if not blocked:
        return DoctorCheck("state-access", "pass", "AgentRoute and Codex state are writable")
    return DoctorCheck(
        "state-access",
        "warn",
        "not writable from this process: " + ", ".join(blocked)
        + "; if Codex runs in a sandbox, add them under [sandbox_workspace_write] "
        "writable_roots in the Codex config.toml",
    )

def _desktop_check(destination: Path, build_id: str) -> DoctorCheck:
    embedded = destination / "Contents" / "Resources" / "codex-bin"
    app_build = "unknown"
    info_path = destination / "Contents" / "Info.plist"
    if info_path.exists():
        with info_path.open("rb") as handle:
            app_build = str(plistlib.load(handle).get("AgentRouteDesktopBuild", "unknown"))
    desktop_ready = embedded.exists() and app_build == build_id
    return DoctorCheck(
        "desktop",
        "pass" if desktop_ready else "warn" if embedded.exists() else "fail",
        "routed app matches local runtime"
        if desktop_ready
        else f"embedded build {app_build}; local build {build_id}"
        if embedded.exists()
        else "routed binary missing",
    )


def _bridge_check(config: AppConfig) -> DoctorCheck:
    """Report whether the Claude bridge backend is installed and answering.

    Only runs when a Claude backend is configured, so an AgentRoute install that
    never opted into the bridge does not collect a permanent warning.
    """
    claude_backends = {
        name: backend
        for name, backend in config.backends.items()
        if name == "claude"
        or (backend.display_name or "").lower().startswith("claude")
        or (backend.codex_provider or "").startswith("agentroute-claude")
    }
    if not claude_backends:
        return DoctorCheck("bridge", "pass", "not configured; no Claude backend")
    if not service_installed():
        return DoctorCheck(
            "bridge",
            "fail",
            "not installed; run `agentroute claude install`",
        )
    configured_port = service_port()
    port = configured_port or DEFAULT_BRIDGE_PORT
    health = probe_health(port)
    if health.status == "healthy":
        return DoctorCheck("bridge", "pass", f"installed and healthy on 127.0.0.1:{port}")
    if health.status == "unhealthy":
        return DoctorCheck("bridge", "fail", f"installed but {health.detail}")
    return DoctorCheck(
        "bridge",
        "fail",
        f"installed but not answering on 127.0.0.1:{port}; run `agentroute claude install`",
    )


def _effective_model_catalog(config: AppConfig) -> tuple[dict | None, str]:
    """Load the catalog that a new routed Codex launch will use."""
    config_file = codex_home() / "config.toml"
    try:
        settings = tomllib.loads(config_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        settings = {}
    configured_path = settings.get("model_catalog_json")
    if configured_path is not None and not _is_managed_model_catalog_path(
        configured_path, config_file
    ):
        path = Path(configured_path).expanduser()
        if not path.is_absolute():
            path = config_file.parent / path
        return json.loads(path.read_text(encoding="utf-8")), f"configured catalog {path}"

    path = refresh_launch_catalog(config)
    if path is not None:
        return json.loads(path.read_text(encoding="utf-8")), f"launch catalog {path}"
    catalog = _installed_codex_catalog()
    if catalog is not None:
        return catalog, "installed Codex catalog"
    return None, "installed Codex catalog unavailable"


def _context_windows_check(
    config: AppConfig,
    backend_config_ready: dict[str, bool] | None = None,
) -> DoctorCheck:
    """Compare configured model limits with the catalog used by new Codex launches."""
    try:
        catalog, source = _effective_model_catalog(config)
        try:
            settings = tomllib.loads((codex_home() / "config.toml").read_text())
        except FileNotFoundError:
            settings = {}
    except (OSError, ValueError, TypeError) as error:
        return DoctorCheck(
            "context-windows",
            "fail",
            f"cannot load effective Codex model catalog: {type(error).__name__}: {error}",
        )
    if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list):
        return DoctorCheck(
            "context-windows",
            "warn",
            f"{source}; model window sizes cannot be cross-checked",
        )

    by_slug = {
        model["slug"]: model
        for model in catalog["models"]
        if isinstance(model, dict) and isinstance(model.get("slug"), str)
    }
    failures: list[str] = []
    warnings: list[str] = []
    details: list[str] = []
    configured_path = settings.get("model_catalog_json")
    custom_catalog = configured_path is not None and not _is_managed_model_catalog_path(
        configured_path, codex_home() / "config.toml"
    )
    account_slugs = set()
    if not custom_catalog:
        account_catalog = _installed_codex_catalog() or {}
        account_slugs.update(model.get("slug") for model in account_catalog.get("models", []))
        account_slugs.update(catalog.get("agentroute_account_models", []))
    for backend_name, backend in sorted(config.backends.items()):
        if not backend.enabled:
            continue
        profile = (
            config.capacity.profiles.get(config.capacity.active_profile or "")
            if backend_name == "gpt" else None
        )
        explicit_windows: dict[str, set[int]] = {}
        for target in (
            *(profile.target(Tier.parse(tier), target) if profile else target
              for tier, target in backend.tiers.items()),
            *(profile.models.values() if profile else backend.models.values()),
        ):
            if target.context_window is not None:
                explicit_windows.setdefault(target.model, set()).add(target.context_window)
        for model_name, windows in explicit_windows.items():
            if len(windows) > 1:
                failures.append(
                    f"{backend_name}/{model_name}: conflicting configured context windows "
                    + ", ".join(f"{window:,}" for window in sorted(windows))
                )
        try:
            targets = source_models(config, backend_name, config.capacity.active_profile)
        except DirectModelError as error:
            failures.append(f"{backend_name}: {error}")
            continue
        if backend_name != "gpt" and backend.review_model:
            targets.setdefault(backend.review_model, ModelTarget(model=backend.review_model))
        for model_name, target in sorted(targets.items()):
            capabilities = model_capabilities(config, backend_name, model_name)
            declared = target.context_window or capabilities.context_window
            slugs = [model_name]
            if model_name.startswith("dev-"):
                slugs.append(model_name.removeprefix("dev-"))
            if model_name in config.pricing.aliases:
                slugs.append(config.pricing.aliases[model_name])
            descriptor = next((by_slug[slug] for slug in slugs if slug in by_slug), None)
            if descriptor is None:
                if declared is not None:
                    detail = (
                        f"{backend_name}/{model_name}: configured {declared:,} tokens, "
                        "missing from effective Codex catalog"
                    )
                else:
                    detail = f"{backend_name}/{model_name}: context window unknown; missing"
                (failures if declared is not None else warnings).append(detail)
                continue

            current = descriptor.get("context_window")
            maximum = descriptor.get("max_context_window")
            shared_account_maximum = backend_name != "gpt" and any(
                slug in account_slugs for slug in slugs
            )
            if shared_account_maximum:
                # The shared ChatGPT descriptor cannot establish an API deployment's maximum.
                maximum = None
            provider_settings = settings.get("model_providers", {}).get(backend.codex_provider, {})
            provider_window = provider_settings.get("capabilities", {}).get(
                "context_windows", {}
            ).get(model_name)
            if backend_name != "gpt" and type(provider_window) is int and provider_window > 0:
                current = provider_window
            valid_current = type(current) is int and current > 0
            valid_maximum = type(maximum) is int and maximum > 0
            if not valid_current:
                warnings.append(f"{backend_name}/{model_name}: catalog context window missing")
            if not valid_maximum and not shared_account_maximum:
                warnings.append(f"{backend_name}/{model_name}: catalog maximum window missing")
            if valid_current and valid_maximum and current > maximum:
                failures.append(
                    f"{backend_name}/{model_name}: catalog context {current:,} exceeds "
                    f"maximum {maximum:,}"
                )
            if declared is not None and valid_maximum and declared > maximum:
                failures.append(
                    f"{backend_name}/{model_name}: configured {declared:,} exceeds "
                    f"Codex maximum {maximum:,}"
                )
            if (
                backend_name != "gpt"
                and declared is not None
                and valid_current
                and current != declared
            ):
                failures.append(
                    f"{backend_name}/{model_name}: effective Codex context {current:,} "
                    f"does not match configured {declared:,}"
                )
            if declared is not None and valid_current and current > declared:
                warnings.append(
                    f"{backend_name}/{model_name}: Codex currently allows {current:,}, "
                    f"above configured {declared:,}"
                )

            window_detail = f"{backend_name}/{model_name}: "
            if valid_current:
                window_detail += f"current {current:,}"
            else:
                window_detail += "current unknown"
            if valid_maximum:
                window_detail += f", maximum {maximum:,}"
            else:
                window_detail += ", maximum unknown"
            if declared is not None:
                window_detail += f", configured {declared:,}"
            if backend_name != "gpt":
                window_detail += "; configured locally, provider limit unverified"
                warnings.append(
                    f"{backend_name}/{model_name}: provider-reported context limit is "
                    "unavailable to verify the configured value"
                )
            if backend_config_ready is not None and not backend_config_ready.get(
                backend_name, True
            ):
                window_detail += "; backend configuration incomplete"
                warnings.append(
                    f"{backend_name}/{model_name}: backend configuration incomplete; "
                    "provider limit unverified"
                )
            details.append(window_detail)

    status = "fail" if failures else "warn" if warnings else "pass"
    summary = failures + warnings + details
    if not summary:
        return DoctorCheck("context-windows", "warn", "no enabled model targets")
    return DoctorCheck("context-windows", status, f"{source}; " + "; ".join(summary))


def _account_models_check(config: AppConfig) -> DoctorCheck:
    """Flag GPT tier targets that a ChatGPT account's own catalog does not list.

    Codex rejects an unlisted model for that account, and the failure then surfaces as a
    compaction error after the next model switch. Catalogs can lag a server-side access
    change, so a mismatch warns instead of failing.
    """
    gpt = config.backends.get("gpt")
    if gpt is None or not gpt.enabled:
        return DoctorCheck("account-models", "pass", "gpt backend disabled")
    problems: list[str] = []
    unverified: list[str] = []
    verified = 0
    for name, profile in sorted(config.capacity.profiles.items()):
        if not profile.enabled:
            continue
        slugs = profile_catalog_slugs(name, profile)
        if slugs is None:
            unverified.append(name)
            continue
        verified += 1
        missing = [
            f"{tier}={profile.target(Tier.parse(tier), target).model}"
            for tier, target in gpt.tiers.items()
            if profile.target(Tier.parse(tier), target).model not in slugs
        ]
        if missing:
            problems.append(
                f"{name}: " + ", ".join(missing) + " not offered to this account "
                f"(offers {', '.join(sorted(slugs))})"
            )
    if problems:
        return DoctorCheck(
            "account-models",
            "warn",
            "; ".join(problems)
            + "; set an override with `agentroute capacity profile-model ACCOUNT TIER MODEL`",
        )
    detail = f"{verified} account catalog(s) list every GPT tier target"
    if unverified:
        detail += "; unverified (missing or stale catalog): " + ", ".join(unverified)
    return DoctorCheck("account-models", "pass", detail)


def _yolo_check(config: AppConfig) -> DoctorCheck:
    """Report YOLO admission and each priority backend's mapping, without probing."""
    from .yolo import admitted, candidate_pool, resolve_target

    if not admitted(config):
        return DoctorCheck(
            "yolo",
            "pass",
            f"not admitted (policy.max_tier {config.policy.max_tier}); @yolo is blocked",
        )
    routes: list[str] = []
    available = 0
    for name in candidate_pool(config):
        backend = config.backends.get(name)
        if backend is None:
            continue
        target, reason = resolve_target(config, name)
        if target is None:
            routes.append(f"{name}: {reason}")
        elif not backend_readiness(config, name)[0]:
            routes.append(f"{name}: not ready")
        else:
            available += 1
            routes.append(f"{name}={target.model}/{target.reasoning_effort or 'default'}")
    detail = "admitted; priority " + "; ".join(routes)
    if not available:
        return DoctorCheck("yolo", "warn", detail + "; no ready YOLO route")
    return DoctorCheck(
        "yolo", "pass", detail + "; mappings are configuration, verify with a live smoke"
    )


def run_doctor(config: AppConfig) -> tuple[DoctorCheck, ...]:
    """Run local, non-networked checks without exposing credentials."""
    return run_doctor_report(config)[0]


def run_doctor_report(
    config: AppConfig,
) -> tuple[tuple[DoctorCheck, ...], list[ProvenanceCheck], str]:
    """Run doctor and also return the provenance summaries used by ``--fingerprint``."""
    checks: list[DoctorCheck] = []
    checks.append(
        DoctorCheck(
            "config",
            "pass" if config_path().exists() else "warn",
            f"loaded {config_path()}" if config_path().exists() else "using bundled defaults",
        )
    )
    if not config.capacity.enabled:
        checks.append(DoctorCheck("capacity", "warn", "disabled; no quota or budget failover"))
    else:
        problems: list[str] = []
        if config.capacity.warn_percent > config.capacity.switch_percent:
            problems.append("warn threshold exceeds switch threshold")
        for name, backend in config.backends.items():
            if backend.fallback_backend and backend.fallback_backend not in config.backends:
                problems.append(f"{name} fallback is unknown: {backend.fallback_backend}")
            if backend.fallback_backend == name:
                problems.append(f"{name} fallback points to itself")
        checks.append(
            DoctorCheck(
                "capacity",
                "fail" if problems else "pass",
                "; ".join(dict.fromkeys(problems))
                if problems
                else (
                    f"enabled; warn {config.capacity.warn_percent:g}%; switch "
                    f"{config.capacity.switch_percent:g}%"
                ),
            )
        )
        active = config.capacity.active_profile
        missing = [
            name
            for name, profile in config.capacity.profiles.items()
            if profile.enabled and not account_credential_home(name, profile).is_dir()
        ]
        if active and active not in config.capacity.profiles:
            checks.append(
                DoctorCheck("capacity-accounts", "fail", f"unknown active account: {active}")
            )
        elif missing:
            checks.append(
                DoctorCheck(
                    "capacity-accounts",
                    "warn",
                    "missing credential slots: " + ", ".join(sorted(missing)),
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    "capacity-accounts",
                    "pass",
                    f"{len(config.capacity.profiles)} configured; active {active or 'default'}; "
                    f"canonical home {codex_home()}",
                )
            )
        checks.append(_account_models_check(config))
    checks.append(
        DoctorCheck(
            "routing",
            "pass" if config.enabled else "warn",
            "enabled" if config.enabled else "observe-only mode",
        )
    )

    home = agentroute_home()
    binary = home / "bin" / "codex-bin"
    build_path = home / "build-id"
    build_id = build_path.read_text(encoding="utf-8").strip() if build_path.exists() else "missing"
    if not binary.is_file() or not os.access(binary, os.X_OK):
        checks.append(DoctorCheck("runtime", "fail", f"missing executable {binary}"))
    elif EXPECTED_RUNTIME_REVISION not in build_id:
        checks.append(DoctorCheck("runtime", "warn", f"outdated build {build_id}"))
    else:
        checks.append(DoctorCheck("runtime", "pass", build_id))

    checks.append(_hooks_check())
    checks.append(_state_access_check())
    provider_path = codex_home() / "config.toml"
    provider_text = provider_path.read_text(encoding="utf-8") if provider_path.exists() else ""
    external_enabled = any(
        name != "gpt" and backend.enabled for name, backend in config.backends.items()
    )
    provider_ok = START_MARKER in provider_text and END_MARKER in provider_text
    checks.append(
        DoctorCheck(
            "provider-config",
            "pass" if provider_ok or not external_enabled else "fail",
            "managed provider block present"
            if provider_ok
            else "no managed provider block required"
            if not external_enabled
            else f"missing managed provider block in {provider_path}",
        )
    )

    try:
        store = AuditStore()
        with store.connection() as connection:
            result = str(connection.execute("PRAGMA quick_check").fetchone()[0])
        checks.append(DoctorCheck("audit-db", "pass" if result == "ok" else "fail", result))
    except Exception as error:
        checks.append(DoctorCheck("audit-db", "fail", type(error).__name__))

    backend_config_ready: dict[str, bool] = {}
    for name, backend in config.backends.items():
        ready, problems = backend_readiness(config, name)
        backend_config_ready[name] = ready
        status = "pass" if ready else "warn" if not backend.enabled else "fail"
        checks.append(
            DoctorCheck(
                f"backend-config:{name}",
                status,
                f"{backend.display_name}; provider not contacted"
                if ready
                else ", ".join(problems),
            )
        )
        if backend.enabled:
            unknown = sorted(
                {
                    target.model
                    for target in backend.tiers.values()
                    if model_capabilities(config, name, target.model).tool_calling == "unknown"
                }
            )
            if unknown:
                checks.append(
                    DoctorCheck(
                        f"capabilities:{name}",
                        "warn",
                        "unknown tool compatibility: " + ", ".join(unknown),
                    )
                )
            unpriced = sorted(
                {
                    target.model
                    for target in backend.tiers.values()
                    if (
                        model_capabilities(config, name, target.model).pricing_model
                        or target.model
                    )
                    not in config.pricing.models
                    and (
                        model_capabilities(config, name, target.model).pricing_model
                        or target.model
                    )
                    not in config.pricing.aliases
                }
            )
            if unpriced:
                checks.append(
                    DoctorCheck(
                        f"pricing:{name}",
                        "warn",
                        "unpriced models: " + ", ".join(unpriced),
                    )
                )

    checks.append(_context_windows_check(config, backend_config_ready))
    checks.append(_yolo_check(config))

    classifier = config.routing.classifier
    if not classifier.enabled:
        checks.append(DoctorCheck("classifier", "warn", "disabled; deterministic routing only"))
    elif classifier.transport == "codex_subscription" and classifier.engine != "jev":
        checks.append(DoctorCheck(
            "classifier", "warn",
            f"subscription {classifier.backend}/{classifier.model}; "
            "use `agentroute classifier verify` to validate live inference",
        ))
    elif classifier.engine == "jev":
        active = classifier.jev_shadow
        try:
            JevShadowClassifier(active)
            remote = not is_loopback_endpoint(active.endpoint)
            if remote and not active.allow_remote:
                checks.append(DoctorCheck("classifier", "fail", "remote JEV prompt egress blocked"))
            elif remote and not read_api_key(active):
                checks.append(DoctorCheck("classifier", "fail", "JEV credential missing"))
            elif remote and (
                (age := catalog_age_seconds(active)) is None or age > active.catalog_ttl_seconds
            ):
                checks.append(DoctorCheck("classifier", "warn", "JEV catalog stale or unverified"))
            else:
                checks.append(
                    DoctorCheck("classifier", "pass", f"{active.model}; {active.endpoint}")
                )
        except (OSError, RuntimeError, ValueError) as error:
            checks.append(DoctorCheck("classifier", "fail", str(error)))
    else:
        try:
            credential_ready = bool(read_api_key(classifier)) or classifier.endpoint.startswith(
                ("http://127.0.0.1", "http://localhost", "http://[::1]")
            )
            age = catalog_age_seconds(classifier)
            catalog_ready = age is not None and age <= classifier.catalog_ttl_seconds
            if not credential_ready:
                checks.append(DoctorCheck("classifier", "fail", "credential missing"))
            elif not catalog_ready:
                checks.append(
                    DoctorCheck(
                        "classifier", "warn", "model catalog is stale or unverified"
                    )
                )
            else:
                checks.append(
                    DoctorCheck(
                        "classifier", "pass", f"{classifier.model}; catalog age {age:.0f}s"
                    )
                )
        except Exception as error:
            checks.append(DoctorCheck("classifier", "fail", type(error).__name__))

    checks.append(_bridge_check(config))
    grok = config.backends.get("grok")
    if grok and grok.enabled:
        from urllib.parse import urlparse

        endpoint = urlparse(grok.base_url or "")
        # The first loopback request can wake the socket-activated host.
        health = wait_for_health(endpoint.port or 8092, timeout=8, allow_cold_start=True)
        ready = health.status == "healthy" and (health.payload or {}).get("provider") == "grok"
        checks.append(DoctorCheck("grok-bridge", "pass" if ready else "fail",
                                  "healthy" if ready else "check the Grok listener"))

    if platform.system() == "Darwin":
        destination = Path("/Applications/ChatGPT-Routed.app")
        if destination.exists():
            checks.append(_desktop_check(destination, build_id))
    provenance = provenance_checks(config, build_id)
    checks.extend(DoctorCheck(item.name, item.status, item.detail) for item in provenance)
    return tuple(checks), provenance, build_id
