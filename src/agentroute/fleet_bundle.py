"""Portable AgentRoute settings and access-only provider credentials for fleet push."""

from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import json
import math
import os
import platform
import re
import shlex
import shutil
import socket
import stat
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib

from . import claude_profiles, gateway_chatgpt, gemini_bridge, grok_bridge, profiles, providers
from .claude_bridge import CredentialError as ClaudeCredentialError
from .config import AppConfig, SubscriptionProfileConfig, default_config
from .fleet_protocol import GEMINI_SETUP_ENV
from .install import _CodexAppServer

MAX_FILE_BYTES = 8 * 1024 * 1024
_PROFILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_EXTRA_COMPONENT = re.compile(r"[A-Za-z0-9_.-]{1,255}\Z")
_GROK_SCOPE = "https://auth.x.ai::"
_BACKEND_FILE = "agentroute/backend-credentials.env"
_GROK_AUTH = "grok/auth.json"
_GROK_API = "agentroute/grok-api-credentials.env"
_GEMINI_AUTH = "agentroute/gemini-oauth.json"
_GEMINI_MODELS = "agentroute/gemini-models.json"
_VERTEX_AUTH = "gemini/oauth_creds.json"
_CLAUDE_ACCOUNT_FIELDS = ("accountUuid", "organizationUuid")
_CLAUDE_OAUTH_FIELDS = (
    "accessToken",
    "expiresAt",
    "scopes",
    "subscriptionType",
    "rateLimitTier",
)
_LOCAL_KEYS = frozenset({grok_bridge.BRIDGE_KEY_ENV, grok_bridge.SUBSCRIPTION_BRIDGE_KEY_ENV})
# These aliases also bind specific AgentRoute config fields on the worker.
EXTRA_FILES = {
    "classifier-api-key": "extras/classifier-api-key",
    "classifier-tls-ca": "extras/classifier-tls-ca.pem",
    "jev-api-key": "extras/jev-api-key",
}
_LOCAL_TOP_LEVEL = ("launch_config", "shared_server", "audit", "ui")


def extra_destination(alias: str) -> str:
    """Resolve an explicitly listed setup file within the worker's extras directory."""
    if not isinstance(alias, str) or len(alias) > 505:
        raise ValueError("Unsupported fleet extra file alias")
    if alias in EXTRA_FILES:
        return EXTRA_FILES[alias]
    parts = alias.split("/")
    reserved = {name.split("/")[1].casefold() for name in EXTRA_FILES.values()}
    if (
        len(parts) > 15
        or parts[0].casefold() in reserved
        or any(part in {".", ".."} or not _EXTRA_COMPONENT.fullmatch(part) for part in parts)
    ):
        raise ValueError("Unsupported fleet extra file alias")
    return f"extras/{alias}"


def _profile_dir(provider: str, name: str) -> str:
    if not _PROFILE.fullmatch(name) or name in {".", ".."}:
        raise ValueError("Invalid fleet profile name")
    return f"{provider}/{name}"


def _read_file(path: Path, *, private: bool = True, max_bytes: int = MAX_FILE_BYTES) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            raise ValueError("Fleet source is not a small regular file")
        if private and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError("Fleet credential file must be owner-only")
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Fleet source exceeds the file size limit")
    return data


def _read_object(path: Path, *, private: bool = True) -> dict[str, Any]:
    data = json.loads(_read_file(path, private=private))
    if not isinstance(data, dict):
        raise ValueError("Fleet credential file must contain an object")
    return data


def _selected(data: Mapping[str, Any], keys: Sequence[str]) -> dict[str, Any]:
    # Explicit field allowlists keep unrelated tokens and nested master state out.
    return {
        k: data[k]
        for k in keys
        if isinstance(data.get(k), (str, int, float, bool))
        or (isinstance(data.get(k), list) and all(isinstance(v, str) for v in data[k]))
    }


def _timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def _expiry(value: Any) -> float:
    try:
        number = float(value)
        if not math.isfinite(number):
            return 0
        number = number / 1000 if number > 100_000_000_000 else number
        return number if 0 < number < 253_402_300_799 else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def _expiry_timestamp(value: Any) -> float:
    number = _expiry(value)
    if number or not isinstance(value, str):
        return number
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return _expiry(date.timestamp()) if date.tzinfo is not None else 0
    except (ValueError, OverflowError):
        return 0


def _token_expiry(access_token: Any) -> float:
    if not isinstance(access_token, str):
        return 0
    try:
        claim = access_token.split(".")[1]
        return _expiry(json.loads(base64.urlsafe_b64decode(claim + "=" * (-len(claim) % 4)))["exp"])
    except (IndexError, ValueError, KeyError, TypeError, binascii.Error):
        return 0


def _local_url(value: str | None) -> bool:
    if not value:
        return False
    try:
        host = urlsplit(value).hostname
        if not host:
            return False
        if host in {"localhost", socket.gethostname().lower()} or host.endswith(".localhost"):
            return True
        addr = ipaddress.ip_address(host)
        return addr.is_loopback or addr.is_unspecified
    except ValueError:
        return False


def _portable_config(config: AppConfig) -> dict[str, Any]:
    exported = config.model_dump(mode="json")
    for key in _LOCAL_TOP_LEVEL:
        exported.pop(key, None)
    exported["context"].pop("related_cwds", None)
    classifier = exported["routing"]["classifier"]
    jev = classifier["jev_shadow"]
    for settings in (classifier, jev):
        for key in ("api_key_file", "tls_ca_file", "codex_binary"):
            settings.pop(key, None)
        if _local_url(settings.get("endpoint")):
            settings.pop("endpoint")
    for backend in exported["backends"].values():
        if _local_url(backend.get("base_url")):
            backend.pop("base_url", None)
    configured = exported["capacity"]["profiles"]
    for name in tuple(configured):
        if not _PROFILE.fullmatch(name):
            configured.pop(name)
    for profile in configured.values():
        profile.pop("codex_home", None)
        profile.pop("credential_home", None)
    exported["capacity"]["profiles"].setdefault(
        "default",
        SubscriptionProfileConfig(priority=0).model_dump(
            mode="json", exclude={"codex_home", "credential_home"}
        ),
    )
    if exported["capacity"]["active_profile"] not in configured:
        exported["capacity"]["active_profile"] = "default"
    for profile in exported["claude_subscriptions"]["profiles"].values():
        profile.pop("config_dir", None)
    for namespace in exported["zellij"]["namespaces"].values():
        namespace.pop("project_roots", None)
    return exported


class SnapshotBuilder:
    """Credential adapter input and the snapshot's file and status writers."""

    def __init__(self, config: AppConfig, *, now: float, refresh: bool) -> None:
        self.config = config
        self.now = now
        self.refresh = refresh
        self.files: dict[str, str] = {}
        self.accounts: list[dict[str, Any]] = []

    def file(self, name: str, data: bytes) -> None:
        parts = name.split("/")
        if (
            len(parts) < 2
            or any(not part or part in {".", ".."} for part in parts)
            or any("\\" in part or "\0" in part or ":" in part for part in parts)
            or name in self.files
            or len(data) > MAX_FILE_BYTES
        ):
            raise ValueError("Invalid or duplicated fleet file")
        self.files[name] = base64.b64encode(data).decode("ascii")

    def json_file(self, name: str, data: Mapping[str, Any]) -> None:
        self.file(name, (json.dumps(data, sort_keys=True, allow_nan=False) + "\n").encode())

    def account(
        self,
        provider: str,
        profile: str,
        status: str,
        *,
        expires_at: float = 0,
        identity: str | None = None,
        detail: str | None = None,
    ) -> None:
        entry: dict[str, Any] = {"provider": provider, "profile": profile, "status": status}
        if expires_at:
            entry["expires_at"] = _timestamp(expires_at)
        if identity:
            entry["account_hash"] = identity
        if detail:
            entry["detail"] = detail
        self.accounts.append(entry)

    def catalog(self, name: str, path: Path) -> None:
        try:
            self.json_file(name, _read_object(path, private=False))
        except (OSError, ValueError, TypeError):
            pass


def _codex_tokens(data: Mapping[str, Any]) -> tuple[dict[str, Any], float]:
    raw_tokens = data.get("tokens")
    if not isinstance(raw_tokens, dict):
        raise ValueError("Missing Codex login tokens")
    tokens = _selected(raw_tokens, ("access_token", "id_token", "account_id"))
    if "account_id" not in tokens and isinstance(raw_tokens.get("accountId"), str):
        tokens["account_id"] = raw_tokens["accountId"]
    if not all(
        isinstance(tokens.get(k), str) and tokens[k]
        for k in (
            "access_token",
            "id_token",
            "account_id",
        )
    ):
        raise ValueError("Incomplete Codex login tokens")
    return tokens, _token_expiry(tokens["access_token"])


def _codex_last_refresh(data: Mapping[str, Any], expiry: float) -> str:
    value = data.get("last_refresh")
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
    # Native Codex requires a timestamp even for externally supplied tokens.
    # Keep it stable when old login files lack the field.
    return _timestamp(expiry)


def _codex_keychain_login(home: Path) -> dict[str, Any]:
    if platform.system() != "Darwin" or os.environ.get("AGENTROUTE_FLEET_ACCESS_ONLY") == "1":
        raise FileNotFoundError("Codex direct Keychain storage is unavailable")
    try:
        canonical = home.resolve(strict=True)
    except OSError:
        canonical = home
    # Match Codex direct Keychain storage: service `Codex Auth`, account with the
    # prefix of the SHA-256 digest of the credential home's canonical path.
    digest = hashlib.sha256(os.fsencode(canonical)).hexdigest()[:16]
    try:
        result = subprocess.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                "Codex Auth",
                "-a",
                f"cli|{digest}",
                "-w",
            ],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise FileNotFoundError("Codex direct Keychain login is unavailable") from None
    if result.returncode:
        raise FileNotFoundError("Codex direct Keychain login is unavailable")
    if len(result.stdout) > 1_000_000:
        raise ValueError("Codex Keychain credential exceeds the size limit")
    data = json.loads(result.stdout)
    if not isinstance(data, dict):
        raise ValueError("Codex Keychain credential must contain an object")
    return data


def _codex_store(home: Path) -> str | None:
    try:
        data = _read_file(home / "config.toml", private=False, max_bytes=1_000_000)
        store = tomllib.loads(data.decode("utf-8")).get("cli_auth_credentials_store")
    except (OSError, ValueError):
        return None
    return store if isinstance(store, str) else None


def _codex_login(home: Path) -> tuple[dict[str, Any], bool]:
    storage = _codex_store(home)
    if storage == "ephemeral":
        raise FileNotFoundError("Codex login is in process memory")
    if storage in {"auto", "keyring"}:
        try:
            return _codex_keychain_login(home), True
        except FileNotFoundError:
            if storage == "keyring":
                raise
    try:
        return _read_object(home / "auth.json"), False
    except FileNotFoundError:
        if storage is not None:
            raise
    return _codex_keychain_login(home), True


def _refresh_codex_login(home: Path, *, keychain: bool, mode: str | None) -> dict[str, Any]:
    if keychain or mode is None:
        with _CodexAppServer(
            profiles.routed_codex_binary(), codex_home=home, model_provider="openai"
        ) as client:
            client.request("account/read", {"refreshToken": True})
    else:
        gateway_chatgpt.current_login(home)
    return _codex_keychain_login(home) if keychain else _read_object(home / "auth.json")


def _codex_profiles(config: AppConfig) -> dict[str, SubscriptionProfileConfig]:
    configured = dict(config.capacity.profiles)
    configured.setdefault("default", SubscriptionProfileConfig(priority=0))
    return configured


def _collect_codex(builder: SnapshotBuilder) -> None:
    for name, profile in sorted(_codex_profiles(builder.config).items()):
        try:
            relative = _profile_dir("codex", name)
        except ValueError:
            builder.account("gpt", "invalid", "unsupported", detail="invalid-profile-name")
            continue
        if not profile.enabled:
            builder.account("gpt", name, "disabled")
            continue
        home = profiles.account_credential_home(name, profile)
        try:
            data, keychain = _codex_login(home)
            mode = data.get("auth_mode")
            if (
                mode in (None, "apikey")
                and isinstance(data.get("OPENAI_API_KEY"), str)
                and data["OPENAI_API_KEY"]
            ):
                builder.account("gpt", name, "unsupported", detail="use-configured-api-backend")
                continue
            if mode not in (None, "chatgpt", "chatgptAuthTokens"):
                builder.account("gpt", name, "unsupported", detail="codex-auth-mode")
                continue
            tokens, expiry = _codex_tokens(data)
            failed_refresh = False
            if (
                builder.refresh
                and mode != "chatgptAuthTokens"
                and expiry - builder.now <= gateway_chatgpt.REFRESH_MARGIN_SECONDS
            ):
                try:
                    refreshed = _refresh_codex_login(home, keychain=keychain, mode=mode)
                    tokens, expiry = _codex_tokens(refreshed)
                    data = refreshed
                except (RuntimeError, OSError, ValueError):
                    failed_refresh = True
            identity = profiles.account_hash(tokens["account_id"])
            if expiry <= builder.now:
                builder.account("gpt", name, "expired", expires_at=expiry, identity=identity)
                continue
            # Codex's external-token auth mode never uses the refresh authority.
            # Its TokenData schema still requires this field to be a string.
            tokens["refresh_token"] = ""
            builder.json_file(
                f"{relative}/auth.json",
                {
                    "auth_mode": "chatgptAuthTokens",
                    "OPENAI_API_KEY": None,
                    "tokens": tokens,
                    "last_refresh": _codex_last_refresh(data, expiry),
                },
            )
            builder.catalog(f"{relative}/models_cache.json", home / "models_cache.json")
            builder.account(
                "gpt",
                name,
                "ready",
                expires_at=expiry,
                identity=identity,
                detail="master-refresh-failed"
                if failed_refresh
                else "keychain"
                if keychain
                else None,
            )
        except FileNotFoundError:
            builder.account("gpt", name, "unavailable", detail="persistent-login-missing")
        except (OSError, ValueError, TypeError, OverflowError):
            builder.account("gpt", name, "unavailable", detail="persistent-login-unreadable")


def _collect_claude(builder: SnapshotBuilder) -> None:
    for name, profile in sorted(builder.config.claude_subscriptions.profiles.items()):
        if not profile.enabled:
            builder.account("claude", name, "disabled")
            continue
        relative = _profile_dir("claude", name)
        try:
            credential = claude_profiles.profile_credential(builder.config, name)
            if not credential.account_identity:
                builder.account("claude", name, "unavailable", detail="account-identity-missing")
                continue
            failed_refresh = False
            if builder.refresh:
                try:
                    credential.token()
                except (ClaudeCredentialError, OSError, ValueError):
                    failed_refresh = True
            with claude_profiles.profile_login_lock(profile):
                credential._check_account_identity()
                metadata_path = (
                    claude_profiles.profile_directory(profile) / ".claude.json"
                    if profile.config_dir
                    else Path.home() / ".claude.json"
                )
                account = _read_object(metadata_path, private=False).get("oauthAccount")
                if not isinstance(account, dict):
                    builder.account(
                        "claude", name, "unavailable", detail="account-identity-missing"
                    )
                    continue
                account_id, organization_id = (account.get(key) for key in _CLAUDE_ACCOUNT_FIELDS)
                if (
                    not isinstance(account_id, str)
                    or not isinstance(organization_id, str)
                    or profiles.account_hash(f"{account_id}:{organization_id}")
                    != credential.account_identity
                ):
                    builder.account(
                        "claude", name, "unavailable", detail="account-identity-changed"
                    )
                    continue
                data = credential._read_keychain().get("claudeAiOauth")
                credential._check_account_identity()
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("accessToken"), str)
                or not data["accessToken"]
            ):
                raise ValueError("Missing Claude access token")
            expiry = _expiry(data.get("expiresAt"))
            if expiry <= builder.now:
                builder.account(
                    "claude",
                    name,
                    "expired",
                    expires_at=expiry,
                    identity=credential.account_identity,
                )
                continue
            builder.json_file(
                f"{relative}/.credentials.json",
                {
                    "claudeAiOauth": _selected(data, _CLAUDE_OAUTH_FIELDS),
                },
            )
            builder.json_file(
                f"{relative}/.claude.json",
                {
                    "oauthAccount": _selected(account, _CLAUDE_ACCOUNT_FIELDS),
                },
            )
            builder.account(
                "claude",
                name,
                "ready",
                expires_at=expiry,
                identity=credential.account_identity,
                detail="master-refresh-failed" if failed_refresh else None,
            )
        except (ClaudeCredentialError, OSError, ValueError, TypeError, OverflowError):
            builder.account("claude", name, "unavailable", detail="login-unreadable")


def _grok_login(path: Path) -> tuple[str, dict[str, Any], float]:
    data = _read_object(path)
    entries = [
        (scope, entry)
        for scope, entry in data.items()
        if (
            scope.startswith(_GROK_SCOPE)
            and isinstance(entry, dict)
            and isinstance(entry.get("key"), str)
            and entry["key"]
        )
    ]
    if len(entries) != 1:
        raise ValueError("Expected one first-party Grok login")
    scope, entry = entries[0]
    return scope, entry, grok_bridge.GrokCredential._expiry(entry).timestamp()


def _grok_source() -> tuple[Path, Path]:
    home = Path(os.environ.get("GROK_HOME") or Path.home() / ".grok").expanduser()
    path = Path(os.environ.get("GROK_AUTH_PATH") or home / "auth.json").expanduser()
    return home, path


def _collect_grok(builder: SnapshotBuilder) -> None:
    home, path = _grok_source()
    try:
        scope, entry, expiry = _grok_login(path)
        failed_refresh = False
        if builder.refresh and expiry - builder.now < 120:
            if binary := shutil.which("grok"):
                try:
                    grok_bridge.GrokCredential(binary, home).current()
                    scope, entry, expiry = _grok_login(path)
                except (OSError, ValueError):
                    failed_refresh = True
            else:
                failed_refresh = True
        identity = (
            profiles.account_hash(entry.get("user_id"))
            if isinstance(entry.get("user_id"), str)
            else None
        )
        if expiry <= builder.now:
            builder.account("grok", "default", "expired", expires_at=expiry, identity=identity)
            return
        builder.json_file(
            _GROK_AUTH,
            {
                scope: _selected(entry, ("key", "expires_at", "user_id", "account_id", "id_token")),
            },
        )
        builder.account(
            "grok",
            "default",
            "ready",
            expires_at=expiry,
            identity=identity,
            detail="master-refresh-failed" if failed_refresh else None,
        )
    except (OSError, ValueError, TypeError, OverflowError):
        builder.account("grok", "default", "unavailable", detail="first-party-file-login-missing")


def _managed_keys(path: Path, names: set[str]) -> dict[str, str]:
    """Parse the export-only format emitted by import_backend_credential."""
    try:
        content = _read_file(path, max_bytes=65536).decode("utf-8")
    except FileNotFoundError:
        return {}
    result: dict[str, str] = {}
    duplicates: set[str] = set()
    for line in content.splitlines():
        match = re.match(r"^export ([A-Z_][A-Z0-9_]*)=", line)
        if not match or match[1] not in names:
            continue
        name = match[1]
        try:
            parts = shlex.split(line)
        except ValueError:
            continue
        if len(parts) == 2 and parts[1].startswith(f"{name}=") and parts[1][len(name) + 1 :]:
            if name in result:
                duplicates.add(name)
            value = parts[1][len(name) + 1 :]
            if "\0" not in value:
                result[name] = value
    return {name: value for name, value in result.items() if name not in duplicates}


def _env_file(values: Mapping[str, str]) -> bytes:
    lines = (f"export {key}={shlex.quote(value)}\n" for key, value in sorted(values.items()))
    return "".join(lines).encode()


def _collect_api_keys(builder: SnapshotBuilder) -> None:
    configured = {
        name: backend.api_key_env
        for name, backend in builder.config.backends.items()
        if backend.api_key_env
        and backend.api_key_env not in _LOCAL_KEYS
        and providers.ENV_NAME.fullmatch(backend.api_key_env)
    }
    classifier = builder.config.routing.classifier
    configured_names = set(configured.values())
    for settings in (classifier, classifier.jev_shadow):
        if providers.ENV_NAME.fullmatch(settings.api_key_env):
            configured_names.add(settings.api_key_env)
    configured_names -= _LOCAL_KEYS
    stored_names = configured_names | {"ANTHROPIC_API_KEY"}
    try:
        values = _managed_keys(providers.credentials_path(), stored_names)
    except (OSError, ValueError):
        values = {}
    # Match the runtime's precedence while limiting environment export to the
    # credential variables this configuration references.
    for name in configured_names:
        value = os.environ.get(name)
        if value and not any(char in value for char in "\r\n\0"):
            values[name] = value
    if values:
        builder.file(_BACKEND_FILE, _env_file(values))
    for provider, variable in sorted(configured.items()):
        if variable in values:
            builder.account(provider, "api-key", "ready")
        else:
            builder.account(provider, "api-key", "unavailable", detail="managed-api-key-missing")
    try:
        grok_key = grok_bridge.GrokApiCredential().token()
        builder.file(_GROK_API, _env_file({"XAI_API_KEY": grok_key}))
        builder.account("grok-api", "api-key", "ready")
    except (OSError, ValueError):
        builder.account("grok-api", "api-key", "unavailable", detail="managed-api-key-missing")


def _vertex_expiry(access_token: str, declared: Any) -> float:
    bounds = (_expiry_timestamp(declared), _token_expiry(access_token))
    return min((value for value in bounds if value), default=0)


def _vertex_token_file() -> Path:
    override = os.environ.get("AGENTROUTE_GEMINI_TOKEN_FILE")
    return Path(override).expanduser() if override else Path.home() / ".gemini" / "oauth_creds.json"


def _vertex_sources() -> list[tuple[dict[str, Any], float]]:
    sources: list[tuple[dict[str, Any], float]] = []
    if access := os.environ.get("AGENTROUTE_GEMINI_ACCESS_TOKEN"):
        declared = os.environ.get("AGENTROUTE_GEMINI_ACCESS_TOKEN_EXPIRES_AT")
        sources.append(({"access_token": access}, _vertex_expiry(access, declared)))
    try:
        data = _read_object(_vertex_token_file())
    except (OSError, ValueError):
        return sources
    access = data.get("access_token")
    if isinstance(access, str) and access:
        expiry = _vertex_expiry(access, data.get("expiry_date") or data.get("expires_at"))
        sources.append((data, expiry))
    return sources


def _collect_vertex(builder: SnapshotBuilder) -> None:
    sources = _vertex_sources()
    for data, expiry in sources:
        if expiry > builder.now:
            portable = _selected(data, ("access_token", "token_type", "scope", "id_token"))
            portable["expiry_date"] = int(expiry * 1000)
            builder.json_file(_VERTEX_AUTH, portable)
            builder.account("gemini", "vertex", "ready", expires_at=expiry)
            return
    expiry = max((expiry for _, expiry in sources), default=0)
    if expiry:
        builder.account("gemini", "vertex", "expired", expires_at=expiry)
    else:
        detail = "vertex-access-expiry-unknown" if sources else "vertex-access-missing"
        builder.account("gemini", "vertex", "unsupported", detail=detail)


CredentialAdapter = Callable[[SnapshotBuilder], None]


def _collect_extras(builder: SnapshotBuilder, extras: Mapping[str, Path]) -> None:
    credential_files = {
        _grok_source()[1],
        _vertex_token_file(),
        gemini_bridge.credential_path(),
        providers.credentials_path(),
        grok_bridge.api_credentials_path(),
        *(
            profiles.account_credential_home(name, profile) / "auth.json"
            for name, profile in _codex_profiles(builder.config).items()
        ),
        *(
            claude_profiles.profile_directory(profile) / ".credentials.json"
            for profile in builder.config.claude_subscriptions.profiles.values()
        ),
    }
    credential_files = {path.resolve() for path in credential_files}
    for alias, source in sorted(extras.items()):
        destination = extra_destination(alias)
        try:
            path = Path(source).expanduser()
            is_raw_credential = path.resolve() in credential_files
        except (OSError, RuntimeError, TypeError, ValueError):
            raise ValueError(f"Fleet extra file {alias} is unreadable") from None
        if is_raw_credential:
            raise ValueError(f"Fleet extra file {alias} is a provider credential store")
        try:
            builder.file(
                destination,
                _read_file(
                    path,
                    private=alias in {"classifier-api-key", "jev-api-key"},
                ),
            )
        except (OSError, ValueError):
            raise ValueError(f"Fleet extra file {alias} is unreadable") from None


_SCOPE_TOKEN = re.compile(r"[a-z][a-z0-9-]{0,40}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,63})?")


def validate_login_scope(scope: Any) -> list[str]:
    """Check a worker's login allowlist: provider names or provider/profile pairs."""
    if (
        not isinstance(scope, list)
        or not scope
        or len(scope) > 64
        or not all(isinstance(item, str) and _SCOPE_TOKEN.fullmatch(item) for item in scope)
    ):
        raise ValueError("Login scope must list provider or provider/profile names")
    return sorted(set(scope))


def _login_allowed(scope: Sequence[str], provider: str, profile: str) -> bool:
    return provider in scope or f"{provider}/{profile}" in scope


def _file_login(path: str) -> tuple[str, str] | None:
    """Return the login a snapshot file belongs to. Unknown files belong to no login."""
    parts = path.split("/")
    if len(parts) >= 3 and parts[0] == "codex":
        return "gpt", parts[1]
    if len(parts) >= 3 and parts[0] == "claude":
        return "claude", parts[1]
    if path == _GROK_AUTH:
        return "grok", "default"
    if path == _GROK_API:
        return "grok-api", "api-key"
    if path in (_GEMINI_AUTH, _GEMINI_MODELS, _VERTEX_AUTH):
        return "gemini", "oauth"
    return None


def restrict_snapshot(snapshot: Mapping[str, Any], scope: Sequence[str]) -> dict[str, Any]:
    """Return a copy holding only the allowed logins, their files and their API keys.

    Setup files, classifier keys and every other login are left out, so a service worker
    receives no credential beyond its allowlist.
    """
    allowed_env = {
        backend["api_key_env"]
        for name, backend in snapshot["config"]["backends"].items()
        if isinstance(backend.get("api_key_env"), str) and _login_allowed(scope, name, "api-key")
    }
    files: dict[str, str] = {}
    for path, encoded in snapshot["files"].items():
        if path == _BACKEND_FILE:
            lines = base64.b64decode(encoded).decode("utf-8").splitlines(keepends=True)
            kept = [
                line
                for line in lines
                if (match := re.match(r"^export ([A-Z_][A-Z0-9_]*)=", line))
                and match[1] in allowed_env
            ]
            if kept:
                files[path] = base64.b64encode("".join(kept).encode()).decode("ascii")
            continue
        owner = _file_login(path)
        if owner and _login_allowed(scope, *owner):
            files[path] = encoded
    accounts = [
        row
        for row in snapshot.get("accounts", [])
        if _login_allowed(scope, row["provider"], row["profile"])
    ]
    environment = snapshot.get("environment", {}) if "gemini" in scope else {}
    return {**snapshot, "files": files, "accounts": accounts, "environment": dict(environment)}


class SnapshotCollector:
    """Keep the master's Gemini OAuth cache across successive publications."""

    def __init__(self, *, adapters: Sequence[CredentialAdapter] = ()) -> None:
        self.adapters = (
            _collect_codex,
            _collect_claude,
            _collect_grok,
            _collect_api_keys,
            *adapters,
        )
        self._gemini: gemini_bridge.GeminiCredential | None = None

    def _collect_gemini(self, builder: SnapshotBuilder) -> None:
        builder.catalog(_GEMINI_MODELS, gemini_bridge.models_cache_path())
        if gemini_bridge.transport() == "vertex":
            _collect_vertex(builder)
            return
        path = gemini_bridge.credential_path()
        try:
            data = _read_object(path)
            access, expiry = data.get("access_token"), _expiry(data.get("expires_at"))
            failed_refresh = False
            if builder.refresh and (not access or expiry - builder.now <= 60):
                if self._gemini is None or self._gemini._path != path:
                    self._gemini = gemini_bridge.GeminiCredential()
                try:
                    access, expiry = self._gemini.token(), self._gemini._expires_at
                except (gemini_bridge.CredentialError, OSError, ValueError, TypeError):
                    failed_refresh = True
            if not isinstance(access, str) or not access or expiry <= builder.now:
                builder.account(
                    "gemini", "oauth", "unavailable", detail="master-access-token-missing"
                )
                return
            portable = _selected(data, ("id_token", "token_type", "scope"))
            portable.update(access_token=access, expires_at=expiry)
            builder.json_file(_GEMINI_AUTH, portable)
            builder.account(
                "gemini",
                "oauth",
                "ready",
                expires_at=expiry,
                detail="master-refresh-failed" if failed_refresh else None,
            )
        except (OSError, ValueError, TypeError, OverflowError):
            builder.account("gemini", "oauth", "unavailable", detail="oauth-file-login-missing")

    def collect(
        self,
        config: AppConfig,
        *,
        extras: Mapping[str, Path] | None = None,
        refresh: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        builder = SnapshotBuilder(config, now=time.time() if now is None else now, refresh=refresh)
        if extras:
            _collect_extras(builder, extras)
        for adapter in self.adapters:
            adapter(builder)
        self._collect_gemini(builder)
        return {
            "created_at": _timestamp(builder.now),
            "config": _portable_config(config),
            "files": builder.files,
            "accounts": builder.accounts,
            "environment": {
                key: os.environ[key] for key in GEMINI_SETUP_ENV if os.environ.get(key)
            },
        }


def collect_snapshot(
    config: AppConfig,
    *,
    extras: Mapping[str, Path] | None = None,
    refresh: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Export allowlisted files and settings. The master may enable refresh explicitly."""
    return SnapshotCollector().collect(config, extras=extras, refresh=refresh, now=now)


def materialize_config(
    payload: Mapping[str, Any],
    worker_home: Path,
    local_config: AppConfig | None = None,
) -> AppConfig:
    """Resolve fleet account paths under the worker's stable material directory."""
    root = worker_home.expanduser().absolute()
    local = (local_config or default_config()).model_dump(mode="json")
    portable = deepcopy(payload["config"])
    files = payload["files"]
    for key in _LOCAL_TOP_LEVEL:
        portable[key] = local[key]
    portable["context"]["related_cwds"] = local["context"]["related_cwds"]
    classifier = portable["routing"]["classifier"]
    local_classifier = local["routing"]["classifier"]
    for settings, overrides in (
        (classifier, local_classifier),
        (classifier["jev_shadow"], local_classifier["jev_shadow"]),
    ):
        for key in ("api_key_file", "tls_ca_file", "codex_binary"):
            if key in overrides:
                settings[key] = overrides[key]
        if "endpoint" not in settings or _local_url(overrides.get("endpoint")):
            settings["endpoint"] = overrides["endpoint"]
    for settings, key, alias in (
        (classifier, "api_key_file", "classifier-api-key"),
        (classifier, "tls_ca_file", "classifier-tls-ca"),
        (classifier["jev_shadow"], "api_key_file", "jev-api-key"),
    ):
        if not settings.get(key) and EXTRA_FILES[alias] in files:
            settings[key] = str(root / EXTRA_FILES[alias])
    for name, backend in portable["backends"].items():
        override = local["backends"].get(name, {}).get("base_url")
        if "base_url" not in backend or _local_url(override):
            backend["base_url"] = override
    for name, profile in portable["capacity"]["profiles"].items():
        profile.pop("codex_home", None)
        profile["credential_home"] = str(root / _profile_dir("codex", name))
    for name, profile in portable["claude_subscriptions"]["profiles"].items():
        profile["config_dir"] = str(root / _profile_dir("claude", name))
    for name, namespace in portable["zellij"]["namespaces"].items():
        local_namespace = local["zellij"]["namespaces"].get(name, {})
        namespace["project_roots"] = local_namespace.get("project_roots", [])
    return AppConfig.model_validate(portable)


def runtime_environment(
    payload: Mapping[str, Any], worker_home: Path, *, credential_root: Path | None = None
) -> dict[str, str]:
    """Allowlist worker environment overrides. Values are for processes, never logs."""
    root = worker_home.expanduser().absolute()
    environment = {
        "AGENTROUTE_FLEET_ACCESS_ONLY": "1",
        "AGENTROUTE_FLEET_EXTRAS_DIR": str(root / "extras"),
    }
    settings = payload.get("environment", {})
    for name in GEMINI_SETUP_ENV:
        if isinstance(settings.get(name), str) and settings[name]:
            environment[name] = settings[name]
    for variable, name in (
        ("GROK_AUTH_PATH", _GROK_AUTH),
        ("AGENTROUTE_GROK_API_CREDENTIALS_FILE", _GROK_API),
        ("AGENTROUTE_GEMINI_CREDENTIALS", _GEMINI_AUTH),
        ("AGENTROUTE_GEMINI_TOKEN_FILE", _VERTEX_AUTH),
        ("AGENTROUTE_GEMINI_MODELS_CACHE", _GEMINI_MODELS),
    ):
        environment[variable] = str(root / name)
    # Preserve the parser's worker-local client credentials and make managed
    # upstream API keys available to native launchers that read environment only.
    names = {
        backend["api_key_env"]
        for backend in payload["config"]["backends"].values()
        if isinstance(backend.get("api_key_env"), str)
    } | {"ANTHROPIC_API_KEY"}
    classifier = payload["config"]["routing"]["classifier"]
    names.update((classifier["api_key_env"], classifier["jev_shadow"]["api_key_env"]))
    credential_file = (credential_root or root) / _BACKEND_FILE
    environment.update(_managed_keys(credential_file, names - _LOCAL_KEYS))
    return environment


def managed_backend_api_key(worker_home: Path, name: str) -> str | None:
    """Read an upstream key from the pinned fleet generation on each request."""
    if name in _LOCAL_KEYS or not providers.ENV_NAME.fullmatch(name):
        return None
    return _managed_keys(worker_home / _BACKEND_FILE, {name}).get(name)
