"""Outbound master-to-worker setup synchronization; the master opens no listener."""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from yaml import YAMLError

from .config import AppConfig, agentroute_home

MAX_TRANSPORT_OUTPUT = 64 * 1024
RECEIVE_PATH = "/v1/fleet/receive"
STATUS_PATH = "/v1/fleet/status"
_COLLECTOR = None


class FleetError(ValueError):
    """A safe operator diagnostic; never includes credentials or transport output."""


def fleet_home() -> Path:
    return agentroute_home() / "fleet"


def private_json(path: Path, payload: dict) -> None:
    private_bytes(path, json.dumps(payload, sort_keys=True).encode())


def private_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise FleetError("Refusing to overwrite a symlinked fleet file")
    fd, temporary = tempfile.mkstemp(prefix=".fleet-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_private(path: Path) -> dict:
    if path.is_symlink():
        raise FleetError("Fleet private configuration must not be a symlink")
    try:
        info = path.stat()
        if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise FleetError("Fleet private configuration must be owner-only")
        payload = json.loads(path.read_text())
        if not isinstance(payload, dict):
            raise ValueError
        return payload
    except (OSError, ValueError) as error:
        raise FleetError("Fleet configuration is missing or invalid") from error


@contextmanager
def master_lock(home: Path):
    """One publisher owns token collection, generations and pending envelopes."""
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "nt":
        import msvcrt

        with (home / ".publish.lock").open("a+b") as stream:
            stream.write(b"0")
            stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        with (home / ".publish.lock").open("a") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise FleetError("A fleet push is already running") from error
            yield


def initialize(role: str, name: str, home: Path | None = None) -> dict:
    from .fleet_protocol import create_identity, public_identity

    home = home or fleet_home()
    if role not in {"master", "worker"}:
        raise FleetError("Role must be master or worker")
    identity = create_identity(home / "identity.json", role, name)
    private_json(
        home / f"{role}.json",
        {"version": 1, "role": role, "id": name, "workers": {} if role == "master" else None},
    )
    return public_identity(identity)


def enroll_worker(
    name: str,
    enrollment: dict,
    transport: list[str] | dict,
    home: Path | None = None,
    *,
    accounts: list[str] | None = None,
    all_accounts: bool = False,
) -> None:
    """Enroll or update a worker. An existing login scope persists unless widened on purpose."""
    from .fleet_bundle import validate_login_scope
    from .fleet_protocol import _node_id

    home = home or fleet_home()
    if not _node_id(name) or not isinstance(enrollment, dict) or enrollment.get("id") != name:
        raise FleetError("Worker enrollment identity does not match its name")
    if not _valid_transport(transport):
        raise FleetError("Transport must be a nonempty JSON argument array")
    with master_lock(home):
        settings = read_private(home / "master.json")
        entry = {"enrollment": enrollment, "transport": transport, "enabled": True}
        existing_scope = settings.get("workers", {}).get(name, {}).get("accounts")
        if accounts is not None and all_accounts:
            raise FleetError("Choose a login scope or all accounts, not both")
        if accounts is not None:
            try:
                entry["accounts"] = validate_login_scope(accounts)
            except ValueError as error:
                raise FleetError(str(error)) from None
        elif existing_scope and not all_accounts:
            entry["accounts"] = existing_scope
        settings.setdefault("workers", {})[name] = entry
        private_json(home / "master.json", settings)


def _valid_transport(transport: Any) -> bool:
    """A transport is a command argument array or ``{"url": "http(s)://host:port"}``."""
    if isinstance(transport, dict):
        return transport.keys() == {"url"} and _valid_listener_url(transport["url"])
    return (
        isinstance(transport, list)
        and bool(transport)
        and all(isinstance(arg, str) and arg and "\0" not in arg for arg in transport)
    )


def _valid_listener_url(url: Any) -> bool:
    from urllib.parse import urlsplit

    if not isinstance(url, str) or len(url) > 512:
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme in {"http", "https"}
        and bool(parts.hostname)
        and port is not None
        and not parts.username
        and not parts.password
        and parts.path in {"", "/"}
        and not parts.query
        and not parts.fragment
    )


def _listener_post(url: str, path: str, body: bytes, content_type: str, timeout: int) -> bytes:
    """POST to a worker listener without proxies and return a bounded success body."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        url.rstrip("/") + path,
        data=body,
        method="POST",
        headers={"Content-Type": content_type, "User-Agent": "agentroute-fleet"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            data = response.read(MAX_TRANSPORT_OUTPUT + 1)
    except urllib.error.HTTPError as error:
        raise FleetError(f"Worker listener rejected the request ({error.code})") from None
    if len(data) > MAX_TRANSPORT_OUTPUT:
        raise FleetError("Worker transport output exceeded the receipt limit")
    return data


def trust_master(enrollment: dict, home: Path | None = None, overrides: dict | None = None) -> None:
    from .fleet_protocol import load_identity

    home = home or fleet_home()
    identity = load_identity(home / "identity.json")
    if identity.get("role") != "worker":
        raise FleetError("Initialize this machine as a worker first")
    private_json(
        home / "worker.json",
        {
            "version": 1,
            "role": "worker",
            "id": identity["id"],
            "master": enrollment,
            "overrides": overrides or {},
        },
    )


def receive(envelope: bytes, home: Path | None = None) -> dict:
    from .config import config_path, load_config
    from .fleet_bundle import materialize_config
    from .fleet_protocol import install_snapshot, load_identity, make_receipt, open_snapshot

    home = home or fleet_home()
    settings = read_private(home / "worker.json")
    worker = load_identity(home / "identity.json")
    payload, metadata = open_snapshot(envelope, worker, settings["master"])
    # Validate against the same local configuration the worker will use after installation.
    local_path = config_path() if home == fleet_home() else home.parent / "config.yaml"
    try:
        local = _worker_config(load_config(local_path), settings, payload["config"])
        materialize_config(payload, home / "current" / "files", local)
    except (OSError, KeyError, TypeError, ValueError, YAMLError):
        raise FleetError("Worker configuration is invalid") from None
    receipt = make_receipt(metadata, worker)
    install_snapshot(home, payload, metadata, receipt=receipt)
    return receipt


def _send_snapshot(transport: list[str] | dict, pending: Path, timeout: int) -> bytes:
    """Send the encrypted outbox and collect at most one bounded receipt."""
    if isinstance(transport, dict):
        return _listener_post(
            transport["url"],
            RECEIVE_PATH,
            pending.read_bytes(),
            "application/octet-stream",
            timeout,
        )
    deadline = time.monotonic() + timeout
    with pending.open("rb") as source:
        child = subprocess.Popen(
            transport,
            stdin=source,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    output = bytearray()
    complete = False
    assert child.stdout is not None
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise subprocess.TimeoutExpired(transport, timeout)
                available = MAX_TRANSPORT_OUTPUT + 1 - len(output)
                chunk = os.read(child.stdout.fileno(), min(8192, available))
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > MAX_TRANSPORT_OUTPUT:
                    raise FleetError("Worker transport output exceeded the receipt limit")
        returncode = child.wait(timeout=max(0, deadline - time.monotonic()))
        complete = True
        if returncode:
            raise FleetError("Worker transport exited unsuccessfully")
        return bytes(output)
    finally:
        child.stdout.close()
        if not complete:
            # A local transport can leave children holding the receipt pipe open.
            # Kill its process group and close the pipe without collecting further output.
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait(timeout=1)


def _record_result(publish_state: dict, path: Path, name: str, **result: Any) -> dict:
    workers = publish_state.setdefault("workers", {})
    previous = workers.get(name, {})
    entry = {"at": time.time(), **result}
    if result["state"] == "synced":
        entry.update(last_synced_at=entry["at"], last_synced_generation=result["generation"])
    else:
        for field in ("last_synced_at", "last_synced_generation"):
            if field in previous:
                entry[field] = previous[field]
        if previous.get("state") == "synced":
            entry.setdefault("last_synced_at", previous["at"])
            entry.setdefault("last_synced_generation", previous["generation"])
    workers[name] = entry
    private_json(path, publish_state)
    return entry


def push(
    config: AppConfig, *, worker: str | None = None, home: Path | None = None, timeout: int = 60
) -> dict:
    from .fleet_bundle import SnapshotCollector, restrict_snapshot
    from .fleet_protocol import (
        MAX_ENVELOPE_BYTES,
        _node_id,
        load_identity,
        seal_snapshot,
        snapshot_metadata,
        verify_receipt,
    )

    home = home or fleet_home()
    if timeout <= 0:
        raise FleetError("Worker transport timeout must be positive")
    global _COLLECTOR
    if _COLLECTOR is None:
        _COLLECTOR = SnapshotCollector()
    with master_lock(home):
        master = load_identity(home / "identity.json")
        settings = read_private(home / "master.json")
        workers = settings.get("workers", {})
        if worker and worker not in workers:
            raise FleetError("Unknown enrolled worker")
        state_path = home / "publish.json"
        state = (
            read_private(state_path) if state_path.exists() else {"generation": 0, "workers": {}}
        )
        snapshot = None
        collection_failed = False
        results: dict[str, Any] = {}
        for name, target in workers.items():
            if worker and name != worker:
                continue
            try:
                if not target.get("enabled", True):
                    continue
                transport = target["transport"]
                enrollment = target["enrollment"]
                if not (
                    _node_id(name) and _valid_transport(transport) and enrollment.get("id") == name
                ):
                    raise ValueError
            except (AttributeError, KeyError, ValueError):
                results[name] = _record_result(state, state_path, name, state="invalid_enrollment")
                continue
            pending = home / "pending" / f"{name}.json"
            if pending.exists() or pending.is_symlink():
                try:
                    if pending.is_symlink() or not pending.is_file():
                        raise FleetError("Invalid pending envelope file")
                    with pending.open("rb") as stream:
                        envelope = stream.read(MAX_ENVELOPE_BYTES + 1)
                    metadata = snapshot_metadata(envelope)
                    if (metadata["master_id"], metadata["worker_id"]) != (master["id"], name):
                        raise FleetError("Pending envelope identity does not match enrollment")
                except (OSError, ValueError):
                    reason = "invalid_envelope"
                    try:
                        pending.rename(pending.with_suffix(".invalid"))
                    except OSError:
                        reason = "quarantine_failed"
                    results[name] = _record_result(
                        state, state_path, name, state="invalid_pending", reason=reason
                    )
                    continue
            else:
                if snapshot is None and not collection_failed:
                    try:
                        snapshot = _COLLECTOR.collect(
                            config, extras=settings.get("extras"), refresh=True
                        )
                    except (OSError, ValueError):
                        collection_failed = True
                if collection_failed:
                    results[name] = _record_result(
                        state, state_path, name, state="collection_failed"
                    )
                    continue
                try:
                    generation = state["generation"] + 1
                    scope = target.get("accounts")
                    worker_snapshot = restrict_snapshot(snapshot, scope) if scope else snapshot
                    envelope = seal_snapshot(worker_snapshot, master, enrollment, generation)
                    metadata = snapshot_metadata(envelope)
                except (OSError, ValueError):
                    results[name] = _record_result(state, state_path, name, state="snapshot_failed")
                    continue
                state.update(
                    generation=generation,
                    accounts=snapshot.get("accounts", []),
                    accounts_at=snapshot["created_at"],
                )
                private_json(state_path, state)
                try:
                    # Preserve identical bytes after an uncertain transport outcome.
                    private_bytes(pending, envelope)
                except (OSError, ValueError):
                    results[name] = _record_result(
                        state, state_path, name, state="outbox_failed", generation=generation
                    )
                    continue
            generation = metadata["generation"]
            _record_result(state, state_path, name, state="pending", generation=generation)
            try:
                receipt = json.loads(_send_snapshot(transport, pending, timeout))
                verify_receipt(receipt, enrollment, metadata)
            except (OSError, RecursionError, subprocess.SubprocessError, ValueError) as error:
                results[name] = _record_result(
                    state,
                    state_path,
                    name,
                    state="pending",
                    generation=generation,
                    reason=type(error).__name__,
                )
                continue
            results[name] = _record_result(
                state, state_path, name, state="synced", generation=generation
            )
            try:
                pending.unlink()
            except OSError:
                # The signed delivery is durable. A retry of these same bytes is safe.
                pass
        return {"workers": results, "accounts": state.get("accounts", [])}


def worker_status_report(home: Path | None = None) -> dict:
    """Describe this worker's installed setup, account readiness and gateway usage.

    The report holds no login material, prompts or file contents.
    """
    from . import __version__, gateway_usage
    from .fleet_protocol import current_snapshot_dir

    home = home or fleet_home()
    report: dict[str, Any] = {"agentroute_version": __version__, "generation": None}
    current = current_snapshot_dir(home)
    if current is not None:
        metadata = json.loads((current / "metadata.json").read_text())
        report.update(
            generation=metadata.get("generation"),
            master_id=metadata.get("master_id"),
            installed_at=current.stat().st_mtime,
        )
        accounts = current / "accounts.json"
        if accounts.exists():
            report["accounts"] = [
                {key: row.get(key) for key in ("provider", "profile", "status", "expires_at")}
                for row in json.loads(accounts.read_text())
                if isinstance(row, dict)
            ]
    report["usage_7d"] = gateway_usage.summary(7, path=home.parent / "gateway-usage.db")
    return report


def query_status(name: str, home: Path | None = None, timeout: int = 10) -> dict:
    """Ask an enrolled listener worker for its signed status report."""
    from .fleet_protocol import (
        load_identity,
        sign_status_request,
        verify_status_report,
    )

    home = home or fleet_home()
    settings = read_private(home / "master.json")
    target = settings.get("workers", {}).get(name)
    if not target:
        raise FleetError("Unknown enrolled worker")
    transport = target["transport"]
    if not isinstance(transport, dict):
        raise FleetError("Live status needs a listener URL transport")
    master = load_identity(home / "identity.json")
    request = sign_status_request(master, name, time.time())
    raw = _listener_post(
        transport["url"],
        STATUS_PATH,
        json.dumps(request).encode(),
        "application/json",
        timeout,
    )
    return verify_status_report(json.loads(raw), target["enrollment"], request)


def worker_overlay(config: AppConfig) -> AppConfig:
    """Resolve the current immutable snapshot at each new local configuration read."""
    from .fleet_bundle import materialize_config, runtime_environment
    from .fleet_protocol import current_snapshot_dir

    home = fleet_home()
    marker = home / "worker.json"
    if not marker.exists():
        return config
    settings = read_private(marker)
    if settings.get("role") != "worker":
        return config
    os.environ["AGENTROUTE_FLEET_ACCESS_ONLY"] = "1"
    current = current_snapshot_dir(home)
    if current is None:
        raise FleetError("This worker has not received its first master snapshot")
    try:
        payload = json.loads((current / "config.json").read_text())
        files = {
            str(path.relative_to(current / "files")): ""
            for path in (current / "files").rglob("*")
            if path.is_file()
        }
        config = _worker_config(config, settings, payload)
        managed = materialize_config(
            {"config": payload, "files": files}, home / "current" / "files", config
        )
        _pin_classifier_keys(managed, current / "files")
        snapshot = {"config": payload}
        environment_path = current / "environment.json"
        if environment_path.exists():
            snapshot["environment"] = json.loads(environment_path.read_text())
        environment = runtime_environment(
            snapshot, home / "current" / "files", credential_root=current / "files"
        )
        # Only non-secret path hints enter this process; child launches receive
        # a separately filtered environment. Request readers use their snapshot.
        os.environ.update(
            {
                key: value
                for key, value in environment.items()
                if key.startswith("AGENTROUTE_FLEET_")
                or key
                in {
                    "GROK_AUTH_PATH",
                    "AGENTROUTE_GROK_API_CREDENTIALS_FILE",
                    "AGENTROUTE_GEMINI_CREDENTIALS",
                    "AGENTROUTE_GEMINI_TOKEN_FILE",
                    "AGENTROUTE_GEMINI_MODELS_CACHE",
                }
            }
        )
        return managed
    except (OSError, KeyError, ValueError, TypeError) as error:
        raise FleetError(
            "Worker snapshot is invalid; previous generation must be restored"
        ) from error


def _worker_config(config: AppConfig, settings: dict, portable: dict | None = None) -> AppConfig:
    overrides = settings.get("overrides", {})
    if not isinstance(overrides, dict):
        raise FleetError("Worker overrides must be an object")
    if not overrides:
        return config
    local = config.model_dump(mode="json")
    if portable:
        for name in overrides.get("backends", {}):
            if name not in local["backends"] and name in portable.get("backends", {}):
                local["backends"][name] = portable["backends"][name]
    _merge_settings(local, overrides)
    return AppConfig.model_validate(local)


def _merge_settings(target: dict, changes: dict) -> None:
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge_settings(target[key], value)
        else:
            target[key] = value


def managed_file(relative: str) -> Path | None:
    """Resolve a credential from the latest installed worker generation for each request."""
    from .fleet_protocol import current_snapshot_dir

    home = fleet_home()
    if not (home / "worker.json").exists():
        return None
    if relative.startswith("/") or ".." in Path(relative).parts:
        raise FleetError("Invalid managed credential name")
    current = current_snapshot_dir(home)
    return current / "files" / relative if current is not None else None


def managed_api_key(name: str) -> str | None:
    from .fleet_bundle import managed_backend_api_key

    home = managed_file("agentroute/backend-credentials.env")
    if home is None:
        return None
    return managed_backend_api_key(home.parent.parent, name)


def activate_worker() -> None:
    """Bridge entrypoints resolve current managed paths before constructing credential readers."""
    marker = fleet_home() / "worker.json"
    if marker.exists():
        from .config import load_config

        load_config()


def require_local_owner() -> None:
    """Reject login/config writes before they can modify an immutable worker snapshot."""
    if (fleet_home() / "worker.json").exists():
        raise FleetError("This worker's setup and logins are managed by its master")


@contextmanager
def snapshot_reader():
    """Hold a short shared lease while reading one coherent credential revision."""
    import fcntl

    from .fleet_protocol import current_snapshot_dir

    home = fleet_home()
    fd = os.open(home / ".install.lock", os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        current = current_snapshot_dir(home)
        if current is None:
            raise FleetError("Worker has no synchronized snapshot")
        yield current


def native_provider_args(config: AppConfig) -> list[str]:
    """Provide native setup at launch without rewriting the worker's own config.toml."""
    import hashlib

    from .bridge_service import _agentroute_executable
    from .providers import _provider_block

    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    fields = tomllib.loads(_provider_block(config, preserve_reasoning_compatibility=True))
    args = []

    def literal(value):
        if isinstance(value, dict):
            return (
                "{ "
                + ", ".join(json.dumps(k) + " = " + literal(v) for k, v in value.items())
                + " }"
            )
        if isinstance(value, list):
            return "[" + ", ".join(literal(v) for v in value) + "]"
        return json.dumps(value)

    for provider, settings in fields.get("model_providers", {}).items():
        backend_name = next(
            (
                name
                for name, backend in config.backends.items()
                if backend.codex_provider == provider
            ),
            None,
        )
        backend = config.backends.get(backend_name) if backend_name else None
        if (
            backend
            and backend.api_key_env
            and backend.api_key_header.lower() == "authorization"
            and backend.api_key_env
            not in {"AGENTROUTE_GROK_BRIDGE_KEY", "AGENTROUTE_GROK_SUBSCRIPTION_BRIDGE_KEY"}
        ):
            settings.pop("env_key", None)
            settings["auth"] = {
                "command": str(_agentroute_executable()),
                "args": [
                    "sync",
                    "token",
                    backend_name,
                    hashlib.sha256((backend.base_url or "").encode()).hexdigest(),
                ],
                "refresh_interval_ms": 30000,
            }
        args.extend(["-c", f"model_providers.{provider}={literal(settings)}"])
    return args


def pinned_config(current: Path, local: AppConfig) -> AppConfig:
    from .fleet_bundle import materialize_config

    settings = read_private(fleet_home() / "worker.json")
    portable = json.loads((current / "config.json").read_text())
    root = current / "files"
    files = {str(p.relative_to(root)): "" for p in root.rglob("*") if p.is_file()}
    config = materialize_config(
        {"config": portable, "files": files}, root, _worker_config(local, settings, portable)
    )
    _pin_classifier_keys(config, root)
    return config


def _pin_classifier_keys(config: AppConfig, root: Path) -> None:
    from .fleet_bundle import managed_backend_api_key

    for item in (config.routing.classifier, config.routing.classifier.jev_shadow):
        item._fleet_managed = True
        key = managed_backend_api_key(root, item.api_key_env)
        if not key and item.api_key_file:
            path = Path(item.api_key_file)
            if "/current/files/" in str(path):
                path = root / str(path).split("/current/files/", 1)[1]
            try:
                from .fleet_bundle import _read_file

                key = _read_file(path, private=True, max_bytes=64 * 1024).decode().strip()
            except (OSError, ValueError, UnicodeError):
                key = None
        item._fleet_key = key


def worker_environment(base: dict[str, str], config: AppConfig) -> dict[str, str]:
    from .fleet_bundle import runtime_environment

    result = dict(base)
    if not (fleet_home() / "worker.json").exists():
        return result
    with snapshot_reader() as current:
        from .config import config_path, load_config

        effective = pinned_config(current, load_config(config_path()))
        for name, backend in config.backends.items():
            current_backend = effective.backends.get(name)
            if (
                backend.enabled
                and backend.api_key_env
                and (
                    current_backend is None
                    or not current_backend.enabled
                    or current_backend.base_url != backend.base_url
                    or current_backend.api_key_env != backend.api_key_env
                    or current_backend.api_key_header != backend.api_key_header
                )
            ):
                raise FleetError("Setup changed during launch; retry with the current revision")
        payload = {
            "config": json.loads((current / "config.json").read_text()),
            "environment": json.loads((current / "environment.json").read_text()),
        }
        for backend in config.backends.values():
            if backend.api_key_env and backend.api_key_env not in {
                "AGENTROUTE_GROK_BRIDGE_KEY",
                "AGENTROUTE_GROK_SUBSCRIPTION_BRIDGE_KEY",
            }:
                result.pop(backend.api_key_env, None)
        result.pop(config.routing.classifier.api_key_env, None)
        result.update(
            runtime_environment(
                payload, fleet_home() / "current/files", credential_root=current / "files"
            )
        )
    return result


def native_token(name: str, endpoint_digest: str) -> str:
    import hashlib

    from .fleet_bundle import managed_backend_api_key

    with snapshot_reader() as current:
        from .config import config_path, load_config

        config = pinned_config(current, load_config(config_path()))
        backend = config.backends.get(name)
        if (
            not backend
            or hashlib.sha256((backend.base_url or "").encode()).hexdigest() != endpoint_digest
        ):
            raise FleetError(
                "Provider endpoint changed; start a new native turn before using its credential"
            )
        token = managed_backend_api_key(current / "files", backend.api_key_env or "")
        if not token:
            raise FleetError("Managed provider credential is unavailable")
        return token
