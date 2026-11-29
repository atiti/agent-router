from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .capacity import CapacityState, subscription_state
from .config import AppConfig, SubscriptionProfileConfig, TierUnavailableError, agentroute_home
from .config import codex_home as canonical_codex_home
from .install import _CodexAppServer
from .model_selection import DirectModelError, resolve_model
from .models import Tier


@dataclass(frozen=True)
class ProfileStatus:
    name: str
    codex_home: str
    priority: int
    enabled: bool
    authenticated: bool
    account_hash: str | None
    capacity: CapacityState
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        capacity = asdict(self.capacity)
        capacity.pop("account_id", None)
        payload["capacity"] = capacity
        return payload


@dataclass(frozen=True)
class TurnProfileSelection:
    """A ChatGPT subscription profile selected for one routed turn."""

    current_name: str | None
    current: ProfileStatus | None
    selected: ProfileStatus | None
    switched: bool
    source: str
    use_profile_home: bool


def account_hash(account_id: str | None) -> str | None:
    if not account_id:
        return None
    return hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:16]


def account_credential_home(
    name: str, profile: SubscriptionProfileConfig
) -> Path:
    """Resolve an account's credentials without changing the canonical CODEX_HOME.

    ``default`` deliberately uses the standard Codex credential path. Legacy
    profile homes remain readable so an upgrade never invalidates an existing
    signed-in account; new named accounts live underneath the canonical home.
    """
    if profile.credential_home:
        return Path(profile.credential_home).expanduser()
    if name == "default":
        return canonical_codex_home()
    if profile.codex_home:
        return Path(profile.codex_home).expanduser()
    return canonical_codex_home() / "accounts" / name


def profile_has_daybreak_blue(name: str, profile: SubscriptionProfileConfig) -> bool:
    """Use the selected ChatGPT account's catalog as a conservative entitlement hint.

    The catalog is account-specific and may lag a server-side access change. An
    absent, unreadable, or stale catalog never opts a profile into Daybreak.
    """
    catalog = account_credential_home(name, profile) / "models_cache.json"
    try:
        payload = json.loads(catalog.read_text(encoding="utf-8"))
        fetched_at = datetime.fromisoformat(payload["fetched_at"].replace("Z", "+00:00"))
        if datetime.now(timezone.utc) - fetched_at > timedelta(days=1):
            return False
        for model in payload.get("models", []):
            if not isinstance(model, dict):
                continue
            access = model.get("available_access_programs")
            if (
                model.get("slug") == "gpt-daybreak-blue-latest"
                and model.get("visibility") == "list"
                and isinstance(access, dict)
                and "daybreak_blue" in access.get("cyber", [])
            ):
                return True
        return False
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return False


def profile_catalog_slugs(
    name: str,
    profile: SubscriptionProfileConfig,
    *,
    max_age: timedelta = timedelta(days=1),
) -> set[str] | None:
    """Return the model slugs a ChatGPT account's own catalog lists.

    ChatGPT accounts differ in model access, and Codex rejects a model the signed-in
    account does not list. ``None`` means the catalog is missing, unreadable, or older than
    ``max_age``; callers must treat that as unverified rather than as an empty list.
    """
    catalog = account_credential_home(name, profile) / "models_cache.json"
    try:
        payload = json.loads(catalog.read_text(encoding="utf-8"))
        fetched_at = datetime.fromisoformat(payload["fetched_at"].replace("Z", "+00:00"))
        if datetime.now(timezone.utc) - fetched_at > max_age:
            return None
        slugs = {
            model["slug"]
            for model in payload.get("models", [])
            if isinstance(model, dict) and isinstance(model.get("slug"), str)
        }
    except (OSError, KeyError, TypeError, ValueError, AttributeError, json.JSONDecodeError):
        return None
    return slugs or None


def refresh_profile_catalog(config: AppConfig, name: str) -> None:
    """Refresh through stock account discovery, isolated from generated alias catalogs.

    The credential symlink preserves Codex token-refresh handling. Never infer access
    from model/list itself: generated catalogs can advertise other providers' aliases.
    A per-account cooldown bounds retries when the provider is unavailable.
    """
    profile = config.capacity.profiles[name]
    home = account_credential_home(name, profile)
    auth = home / "auth.json"
    marker = home / ".agentroute-model-refresh"
    if not auth.is_file():
        return
    try:
        if marker.exists() and time.time() - marker.stat().st_mtime < 300:
            return
        marker.touch(mode=0o600)
        with tempfile.TemporaryDirectory(prefix="agentroute-account-models-") as temporary:
            isolated = Path(temporary)
            (isolated / "auth.json").symlink_to(auth.resolve())
            with _CodexAppServer(routed_codex_binary(), codex_home=isolated) as client:
                client.request("model/list", {"limit": 100})
            catalog = isolated / "models_cache.json"
            # Validate the actual native cache before atomically replacing the old cache.
            isolated_profile = profile.model_copy(update={"credential_home": str(isolated)})
            if profile_catalog_slugs(name, isolated_profile) is not None:
                with tempfile.NamedTemporaryFile(dir=home, delete=False) as output:
                    staged = Path(output.name)
                    try:
                        output.write(catalog.read_bytes())
                        output.flush()
                        os.replace(staged, home / "models_cache.json")
                    finally:
                        staged.unlink(missing_ok=True)
    except (OSError, RuntimeError):
        return


def profile_model_support(
    config: AppConfig,
    name: str,
    tier: Tier | None,
    requested_model: str | None = None,
) -> bool | None:
    """Tri-state account entitlement; unknown never qualifies a new automatic destination."""
    if tier is None and requested_model is None:
        return None
    profile = config.capacity.profiles[name]
    try:
        target = (
            resolve_model(config, "gpt", requested_model, name)
            if requested_model
            else profile.target(tier, config.backends["gpt"].target(tier))
        )
    except (DirectModelError, TierUnavailableError):
        return False
    slugs = profile_catalog_slugs(name, profile)
    return target.model in slugs if slugs is not None else None


def profile_account_hash(name: str, profile: SubscriptionProfileConfig) -> str | None:
    """Read a profile's local account identity without exposing the raw identifier."""
    auth_path = account_credential_home(name, profile) / "auth.json"
    try:
        payload = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, json.JSONDecodeError):
        return None
    tokens = payload.get("tokens")
    if not isinstance(tokens, dict):
        return None
    raw_account_id = tokens.get("account_id") or tokens.get("accountId")
    return account_hash(str(raw_account_id)) if raw_account_id else None


def profile_name_for_account(config: AppConfig, account_id: str | None) -> str | None:
    """Match a hook account to a configured profile using hashes only."""
    current_hash = account_hash(account_id)
    if current_hash is None:
        return None
    matches = [
        (profile.priority, name)
        for name, profile in config.capacity.profiles.items()
        if profile.enabled and profile_account_hash(name, profile) == current_hash
    ]
    return min(matches)[1] if matches else None


def profile_name_for_home(config: AppConfig, current_codex_home: str | None = None) -> str | None:
    """Identify legacy process homes; canonical homes always mean ``default``."""
    raw_home = current_codex_home or os.environ.get("CODEX_HOME")
    current_home = (
        Path(raw_home).expanduser().resolve()
        if raw_home
        else canonical_codex_home().resolve()
    )
    matches = [
        (profile.priority, name)
        for name, profile in config.capacity.profiles.items()
        if profile.enabled
        and name != "default"
        and profile.codex_home
        and Path(profile.codex_home).expanduser().resolve() == current_home
    ]
    if matches:
        return min(matches)[1]
    if current_home == canonical_codex_home().resolve() and "default" in config.capacity.profiles:
        return "default"
    return None


def _current_profile_status(
    name: str,
    profile: SubscriptionProfileConfig,
    capacity: CapacityState,
    current_hash: str | None,
) -> ProfileStatus:
    return ProfileStatus(
        name=name,
        codex_home=str(account_credential_home(name, profile)),
        priority=profile.priority,
        enabled=profile.enabled,
        authenticated=current_hash is not None,
        account_hash=current_hash,
        capacity=capacity,
    )


def routed_codex_binary() -> Path:
    return agentroute_home() / "bin" / "codex-bin"


def probe_profile(
    name: str,
    profile: SubscriptionProfileConfig,
    config: AppConfig,
    *,
    codex_binary: Path | None = None,
    timeout: float = 15.0,
) -> ProfileStatus:
    home = account_credential_home(name, profile)
    binary = codex_binary or routed_codex_binary()
    if not profile.enabled:
        return ProfileStatus(
            name, str(home), profile.priority, False, False, None,
            CapacityState("gpt", "unavailable", "profile disabled", "profile"),
        )
    if not home.is_dir():
        return ProfileStatus(
            name, str(home), profile.priority, True, False, None,
            CapacityState("gpt", "unavailable", "account credentials do not exist", "profile"),
            "account credentials do not exist",
        )
    if not binary.is_file():
        return ProfileStatus(
            name, str(home), profile.priority, True, False, None,
            CapacityState("gpt", "unavailable", "routed Codex binary missing", "profile"),
            "routed Codex binary missing",
        )
    try:
        # Account discovery hides ChatGPT auth under API-backed providers. Scope
        # OpenAI to this probe; never change the user's saved execution provider.
        with _CodexAppServer(
            binary, codex_home=home, model_provider="openai", timeout=timeout
        ) as client:
            account = client.request("account/read", {"refreshToken": False})
            limits = client.request(
                "account/rateLimits/read", {"supportsLunaReserve": False}
            )
        authenticated = account.get("account") is not None
        raw_account_id = limits.get("accountId") or limits.get("account_id")
        capacity = subscription_state(
            config,
            limits,
            str(raw_account_id) if raw_account_id else None,
        )
        if not authenticated:
            capacity = CapacityState(
                "gpt", "unavailable", "profile is not signed in", "profile"
            )
        return ProfileStatus(
            name,
            str(home),
            profile.priority,
            True,
            authenticated,
            account_hash(str(raw_account_id) if raw_account_id else None),
            capacity,
        )
    except (OSError, RuntimeError) as error:
        return ProfileStatus(
            name,
            str(home),
            profile.priority,
            True,
            False,
            None,
            CapacityState("gpt", "unavailable", "profile probe failed", "profile"),
            f"{type(error).__name__}: {error}",
        )


def probe_profiles(
    config: AppConfig, *, codex_binary: Path | None = None
) -> tuple[ProfileStatus, ...]:
    return tuple(
        probe_profile(name, profile, config, codex_binary=codex_binary)
        for name, profile in sorted(
            config.capacity.profiles.items(), key=lambda item: (item[1].priority, item[0])
        )
    )


def reviewer_fallback_profiles(
    config: AppConfig,
    selected: ProfileStatus,
    *,
    codex_binary: Path | None = None,
) -> tuple[ProfileStatus, ...]:
    """Return healthy, distinct subscription profiles for reviewer-only failover."""
    return tuple(
        profile
        for profile in probe_profiles(config, codex_binary=codex_binary)
        if profile.name != selected.name
        and profile.enabled
        and profile.authenticated
        and profile.capacity.status in {"healthy", "warning"}
        and (
            selected.account_hash is None
            or profile.account_hash is None
            or profile.account_hash != selected.account_hash
        )
    )


def select_launch_profile(
    config: AppConfig,
    requested: str | None = None,
    *,
    codex_binary: Path | None = None,
) -> tuple[str | None, ProfileStatus | None, tuple[ProfileStatus, ...]]:
    profiles = config.capacity.profiles
    if requested:
        if requested not in profiles:
            raise ValueError(f"unknown subscription profile: {requested}")
        status = probe_profile(requested, profiles[requested], config, codex_binary=codex_binary)
        return requested, status, (status,)
    if not profiles:
        return None, None, ()
    statuses = probe_profiles(config, codex_binary=codex_binary)
    by_name = {item.name: item for item in statuses}
    active = config.capacity.active_profile
    selected = by_name.get(active) if active else None
    if not config.capacity.enabled or not config.capacity.auto_select_profile:
        return active, selected, statuses
    if selected is not None and selected.capacity.available and selected.authenticated:
        return active, selected, statuses
    candidate = next(
        (
            item
            for item in statuses
            if item.enabled and item.authenticated and item.capacity.available
        ),
        selected,
    )
    return (candidate.name if candidate else active), candidate, statuses


def select_turn_profile(
    config: AppConfig,
    current_capacity: CapacityState,
    *,
    current_account_id: str | None = None,
    sticky_profile: str | None = None,
    codex_binary: Path | None = None,
    tier: Tier | None = None,
    requested_model: str | None = None,
    excluded_account_ids: frozenset[str] = frozenset(),
    recovery_model_order: tuple[str, ...] = (),
) -> TurnProfileSelection | None:
    """Select an authenticated profile without switching on unknown telemetry.

    New automatic destinations require fresh model support and known capacity.
    Affinity is retained on unknown telemetry, while verified recovery below the
    quota margin returns a session to its configured preferred account.
    """
    profiles = config.capacity.profiles
    if not profiles:
        return None

    excluded_hashes = {account_hash(value) for value in excluded_account_ids}

    def compatible(name: str, *, destination: bool = False) -> bool:
        if (excluded_hashes
                and profile_account_hash(name, profiles[name]) in excluded_hashes):
            return False
        support = profile_model_support(config, name, tier, requested_model)
        if support is None and destination:
            refresh_profile_catalog(config, name)
            support = profile_model_support(config, name, tier, requested_model)
        return support is True if destination else support is not False

    current_hash = account_hash(current_account_id)
    home_match = profile_name_for_home(config)
    account_match = profile_name_for_account(config, current_account_id)
    # A legacy non-canonical home is stronger evidence than account identity:
    # two old homes may intentionally hold the same login with different model
    # compatibility mappings. Canonical single-home sessions use account ID.
    matched_name = (
        home_match if home_match not in {None, "default"} else account_match or home_match
    )
    configured = config.capacity.active_profile
    configured_profile = profiles.get(configured) if configured else None
    if (recovery_model_order and config.capacity.enabled and config.capacity.auto_select_profile
            and tier is not None and tier is not Tier.YOLO and not requested_model):
        try:
            fallback = config.backends["gpt"].target(tier)
        except TierUnavailableError:
            return None
        current_name = sticky_profile or matched_name or configured
        statuses = probe_profiles(config, codex_binary=codex_binary)
        current = next((item for item in statuses if item.name == current_name), None)
        order = {model: index for index, model in enumerate(dict.fromkeys(recovery_model_order))}
        candidates = sorted(statuses, key=lambda item: (
            order.get(profiles[item.name].target(tier, fallback).model, len(order)),
            item.name != current_name,
            item.name != configured,
            item.priority,
            item.name,
        ))
        selected = next((
            item for item in candidates
            if item.enabled and item.authenticated
            and item.capacity.status in {"healthy", "warning"}
            and item.capacity.account_id
            and item.account_hash == account_hash(item.capacity.account_id)
            and item.account_hash not in excluded_hashes and compatible(item.name, destination=True)
        ), None)
        if selected is None:
            return TurnProfileSelection(current_name, current, None, False, "unavailable", False)
        return TurnProfileSelection(
            current_name, current, selected, selected.name != current_name,
            "quota_recovery", selected.account_hash != current_hash,
        )
    if sticky_profile is None and configured_profile is not None and configured != matched_name:
        selected = probe_profile(
            configured,
            configured_profile,
            config,
            codex_binary=codex_binary,
        )
        if (
            selected.enabled
            and selected.authenticated
            and selected.capacity.available
            and compatible(configured, destination=True)
        ):
            current = (
                _current_profile_status(
                    matched_name,
                    profiles[matched_name],
                    current_capacity,
                    current_hash,
                )
                if matched_name in profiles
                else None
            )
            return TurnProfileSelection(
                matched_name,
                current,
                selected,
                True,
                "default_account",
                selected.account_hash != current_hash,
            )
    if not config.capacity.enabled or not config.capacity.auto_select_profile:
        if matched_name is None:
            return None
        current = _current_profile_status(
            matched_name,
            profiles[matched_name],
            current_capacity,
            current_hash,
        )
        return TurnProfileSelection(
            matched_name,
            current,
            current if compatible(matched_name) else None,
            False,
            "account_match",
            False,
        )
    current_name = sticky_profile or matched_name
    # Reclaim the configured account only below the recovery threshold. Unknown quota or
    # model access never triggers a switch; hysteresis prevents ping-pong near exhaustion.
    if (
        current_name
        and configured
        and configured != current_name
        and configured_profile is not None
        and compatible(configured, destination=True)
    ):
        preferred = probe_profile(configured, configured_profile, config, codex_binary=codex_binary)
        recovery_limit = max(
            0, config.capacity.switch_percent - config.capacity.recovery_margin_percent
        )
        if (
            preferred.enabled
            and preferred.authenticated
            and preferred.capacity.status == "healthy"
            and preferred.capacity.used_percent is not None
            and preferred.capacity.used_percent <= recovery_limit
        ):
            return TurnProfileSelection(
                current_name,
                None,
                preferred,
                True,
                "preferred_account_recovered",
                preferred.account_hash != current_hash,
            )

    verified_current = None
    if sticky_profile is not None:
        profile = profiles.get(sticky_profile)
        current = (
            probe_profile(
                sticky_profile,
                profile,
                config,
                codex_binary=codex_binary,
            )
            if profile is not None
            else None
        )
        if (
            current is not None
            and current.error
            and current.capacity.detail == "profile probe failed"
            and current_capacity.status not in {"exhausted", "unavailable"}
        ):
            # A transport failure says nothing about the account's quota.
            # Preserve affinity only if the loaded account is provably its owner.
            if (
                current_hash is None
                or profile_account_hash(sticky_profile, profile) != current_hash
                or not compatible(sticky_profile)
            ):
                return TurnProfileSelection(
                    current_name, current, None, False, "unavailable", False
                )
            retained = _current_profile_status(
                sticky_profile, profile,
                CapacityState("gpt", "unknown", "profile probe failed"),
                current_hash,
            )
            return TurnProfileSelection(
                current_name, retained, retained, False, "session_affinity", False
            )
        if (
            current is not None
            and current.enabled
            and current.authenticated
            and current.capacity.status not in {"exhausted", "unavailable"}
            and compatible(current_name)
        ):
            return TurnProfileSelection(
                current_name,
                current,
                current,
                False,
                "session_affinity",
                current.account_hash != current_hash,
            )
        needs_failover = True
    elif current_capacity.status not in {"exhausted", "unavailable"} and (
        matched_name is None or compatible(matched_name)
    ):
        if matched_name is None:
            return None
        current = _current_profile_status(
            matched_name,
            profiles[matched_name],
            current_capacity,
            current_hash,
        )
        # A new thread can start before Codex has supplied a quota snapshot.
        # Consult the current account directly, but never infer a switch from
        # a failed/unknown probe or from a different account's credentials.
        if current_capacity.status == "unknown" and current_hash is not None:
            observed = probe_profile(
                matched_name, profiles[matched_name], config, codex_binary=codex_binary,
                timeout=2.0,
            )
            if (
                observed.enabled
                and observed.authenticated
                and observed.account_hash == current_hash
                and observed.capacity.status == "exhausted"
            ):
                current = observed
                verified_current = observed
                needs_failover = True
            else:
                return TurnProfileSelection(
                    matched_name, current, current, False, "account_match", False
                )
        else:
            return TurnProfileSelection(
                matched_name, current, current, False, "account_match", False
            )
    else:
        current = None
        needs_failover = True

    if not needs_failover:
        return None

    if verified_current is not None:
        # Keep the identity-bound observation; a second read of this account
        # could race a credential change. Only probe other destinations.
        statuses = tuple(
            verified_current
            if name == matched_name
            else probe_profile(name, profile, config, codex_binary=codex_binary)
            for name, profile in sorted(
                profiles.items(), key=lambda item: (item[1].priority, item[0])
            )
        )
    else:
        statuses = probe_profiles(config, codex_binary=codex_binary)
    by_name = {item.name: item for item in statuses}
    if current_name is None and current_hash is not None:
        current_name = next(
            (item.name for item in statuses if item.account_hash == current_hash),
            None,
        )
    if current_name is None:
        current_name = config.capacity.active_profile
    current = current or by_name.get(current_name)
    current_profile_hash = current.account_hash if current is not None else None
    if current_profile_hash is None and current_name == matched_name:
        # The hook supplied the identity for this matched account even when a
        # separate status probe could not return one. Never use it for a
        # different sticky profile whose ownership has not been established.
        current_profile_hash = current_hash

    # A fresh account read can supersede an exhausted snapshot retained by a
    # long-running session. Reuse the same account before seeking a different one.
    refreshed_current = by_name.get(current_name)
    if (
        refreshed_current is not None
        and refreshed_current.enabled
        and refreshed_current.authenticated
        and refreshed_current.capacity.status in {"healthy", "warning"}
        and compatible(current_name)
    ):
        return TurnProfileSelection(
            current_name,
            refreshed_current,
            refreshed_current,
            False,
            "quota_refresh",
            refreshed_current.account_hash != current_hash,
        )

    candidate = next(
        (
            item
            for item in statuses
            if item.name != current_name
            and compatible(item.name, destination=True)
            and current_profile_hash is not None
            and item.account_hash is not None
            and item.account_hash != current_profile_hash
            and item.enabled
            and item.authenticated
            and item.capacity.status in {"healthy", "warning"}
        ),
        None,
    )
    if candidate is None:
        if current is not None and current.account_hash in excluded_hashes:
            current = replace(current, capacity=CapacityState(
                "gpt", "exhausted", "confirmed quota failure in this turn", "subscription",
            ))
        return TurnProfileSelection(current_name, current, None, False, "unavailable", False)
    return TurnProfileSelection(
        current_name,
        by_name.get(current_name),
        candidate,
        candidate.name != current_name,
        "failover",
        candidate.account_hash != current_hash,
    )
