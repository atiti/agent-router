"""Authenticated fleet snapshots and their worker-local generation store."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

VERSION = 1
MAX_ENVELOPE_BYTES = 32 * 1024 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_CONFIG_BYTES = 1024 * 1024
MAX_FILES = 256
MAX_ACCOUNTS = 512
RETAINED_GENERATIONS = 3
GEMINI_SETUP_ENV = frozenset(
    {
        "AGENTROUTE_GEMINI_TRANSPORT",
        "AGENTROUTE_GEMINI_VERTEX_PROJECT",
        "AGENTROUTE_GEMINI_VERTEX_LOCATION",
        "AGENTROUTE_GEMINI_MODELS",
    }
)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_COMPONENT = re.compile(r"[A-Za-z0-9._-]{1,255}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_GENERATION_NAME = re.compile(r"g([1-9][0-9]{0,18})-[a-z0-9_]+")
_GENERATION_DIR = re.compile(r"generations/" + _GENERATION_NAME.pattern)
_SNAPSHOT_DOMAIN = b"agentroute fleet snapshot v1\0"
_KEY_DOMAIN = b"agentroute fleet snapshot key v1\0"
_RECEIPT_DOMAIN = b"agentroute fleet receipt v1\0"
_STATUS_REQUEST_DOMAIN = b"agentroute fleet status request v1\0"
_STATUS_REPORT_DOMAIN = b"agentroute fleet status report v1\0"
STATUS_MAX_SKEW_SECONDS = 120
MAX_STATUS_REPORT_BYTES = 64 * 1024
_HEADER_FIELDS = {
    "version",
    "master_id",
    "worker_id",
    "generation",
    "ephemeral_key",
    "nonce",
}
_METADATA_FIELDS = {"master_id", "worker_id", "generation", "envelope_sha256"}
_PRIVATE_FIELDS = {"version", "role", "id", "signing_private_key"}
_PUBLIC_FIELDS = {"version", "id", "signing_key"}
_PAYLOAD_FIELDS = {"created_at", "config", "files"}
_OPTIONAL_PAYLOAD_FIELDS = {"accounts", "environment"}
_ACCOUNT_FIELDS = {"provider", "profile", "status"}
_OPTIONAL_ACCOUNT_FIELDS = {"expires_at", "account_hash", "detail"}
_ACCOUNT_STATUSES = {"ready", "disabled", "expired", "unavailable", "unsupported"}
_ACCOUNT_HASH = re.compile(r"[a-f0-9]{16}")


class FleetProtocolError(ValueError):
    """Fleet data or local storage failed validation."""


def _json_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
    except (TypeError, ValueError, RecursionError):
        raise FleetProtocolError("invalid fleet JSON") from None


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise FleetProtocolError("duplicate key in fleet JSON")
        value[key] = item
    return value


def _reject_constant(_value: str) -> None:
    raise FleetProtocolError("invalid constant in fleet JSON")


def _json_read(raw: bytes) -> Any:
    try:
        return json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise FleetProtocolError("invalid fleet JSON") from None


def _fields(value: Any, keys: set[str]) -> bool:
    return isinstance(value, dict) and value.keys() == keys


def _version(value: Any) -> bool:
    return type(value) is int and value == VERSION


def _node_id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _generation(value: Any) -> bool:
    return type(value) is int and 1 <= value <= (1 << 63) - 1


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(value: Any, *, length: int | None = None, limit: int | None = None) -> bytes:
    bound = length if length is not None else limit
    if not isinstance(value, str) or (bound is not None and len(value) > 4 * ((bound + 2) // 3)):
        raise FleetProtocolError("invalid fleet binary field")
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise FleetProtocolError("invalid fleet binary field") from None
    if (length is not None and len(raw) != length) or (limit is not None and len(raw) > limit):
        raise FleetProtocolError("invalid fleet binary field length")
    return raw


def _raw_private(key: ed25519.Ed25519PrivateKey | x25519.X25519PrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )


def _raw_public(key: ed25519.Ed25519PublicKey | x25519.X25519PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _identity_keys(
    identity: Any,
    role: str,
) -> tuple[ed25519.Ed25519PrivateKey, x25519.X25519PrivateKey | None]:
    fields = _PRIVATE_FIELDS | ({"encryption_private_key"} if role == "worker" else set())
    if not (
        role in {"master", "worker"}
        and _fields(identity, fields)
        and identity["role"] == role
        and _version(identity["version"])
        and _node_id(identity["id"])
    ):
        raise FleetProtocolError("invalid fleet private identity")
    signer = ed25519.Ed25519PrivateKey.from_private_bytes(
        _unb64(identity["signing_private_key"], length=32),
    )
    decryptor = None
    if role == "worker":
        decryptor = x25519.X25519PrivateKey.from_private_bytes(
            _unb64(identity["encryption_private_key"], length=32),
        )
    return signer, decryptor


def _public_keys(
    identity: Any,
    role: str,
) -> tuple[ed25519.Ed25519PublicKey, x25519.X25519PublicKey | None]:
    fields = _PUBLIC_FIELDS | ({"encryption_key"} if role == "worker" else set())
    if not (
        _fields(identity, fields) and _version(identity["version"]) and _node_id(identity["id"])
    ):
        raise FleetProtocolError("invalid fleet public identity")
    signer = ed25519.Ed25519PublicKey.from_public_bytes(
        _unb64(identity["signing_key"], length=32),
    )
    encryption_key = None
    if role == "worker":
        encryption_key = x25519.X25519PublicKey.from_public_bytes(
            _unb64(identity["encryption_key"], length=32),
        )
    return signer, encryption_key


def _private_directory(path: Path, *, create: bool = False) -> None:
    if os.name == "nt":
        raise FleetProtocolError("fleet credential storage requires macOS or Linux")
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    details = path.lstat()
    if (
        not stat.S_ISDIR(details.st_mode)
        or details.st_uid != os.getuid()
        or stat.S_IMODE(details.st_mode) != 0o700
    ):
        raise FleetProtocolError("fleet directory must be owned by this user with mode 0700")


def _private_file(fd: int) -> None:
    details = os.fstat(fd)
    if (
        not stat.S_ISREG(details.st_mode)
        or details.st_uid != os.getuid()
        or stat.S_IMODE(details.st_mode) != 0o600
        or details.st_nlink != 1
    ):
        raise FleetProtocolError("fleet file must be owned by this user with mode 0600")


def _read_private(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        _private_file(fd)
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise FleetProtocolError("fleet file exceeds size limit")
    return raw


def _write_fd(fd: int, data: bytes) -> None:
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(fd, 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(fd)


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    _write_fd(fd, data)


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create_identity(path: Path, role: str, node_id: str) -> dict[str, Any]:
    """Create fresh key material. Existing identity files are never replaced."""
    if role not in {"master", "worker"} or not _node_id(node_id):
        raise FleetProtocolError("invalid fleet role or node ID")
    identity: dict[str, Any] = {
        "version": VERSION,
        "role": role,
        "id": node_id,
        "signing_private_key": _b64(_raw_private(ed25519.Ed25519PrivateKey.generate())),
    }
    if role == "worker":
        identity["encryption_private_key"] = _b64(
            _raw_private(x25519.X25519PrivateKey.generate()),
        )
    path = Path(path)
    try:
        _private_directory(path.parent, create=True)
        fd, scratch_name = tempfile.mkstemp(prefix=".identity-", dir=path.parent)
        try:
            _write_fd(fd, _json_bytes(identity))
            os.link(scratch_name, path, follow_symlinks=False)
        finally:
            os.unlink(scratch_name)
        _sync_dir(path.parent)
    except FileExistsError:
        raise FleetProtocolError("fleet identity already exists") from None
    except OSError:
        raise FleetProtocolError("could not write fleet identity") from None
    return identity


def load_identity(path: Path) -> dict[str, Any]:
    path = Path(path)
    try:
        _private_directory(path.parent)
        identity = _json_read(_read_private(path, 4096))
    except OSError:
        raise FleetProtocolError("could not read fleet identity") from None
    role = identity.get("role") if isinstance(identity, dict) else None
    if role not in ("master", "worker"):
        raise FleetProtocolError("invalid fleet private identity")
    _identity_keys(identity, role)
    return identity


def public_identity(identity: dict[str, Any]) -> dict[str, Any]:
    role = identity.get("role")
    if role not in ("master", "worker"):
        raise FleetProtocolError("invalid fleet private identity")
    signer, decryptor = _identity_keys(identity, role)
    result = {
        "version": VERSION,
        "id": identity["id"],
        "signing_key": _b64(_raw_public(signer.public_key())),
    }
    if decryptor is not None:
        result["encryption_key"] = _b64(_raw_public(decryptor.public_key()))
    return result


def _is_timestamp(timestamp: Any) -> bool:
    if not isinstance(timestamp, str) or len(timestamp) > 40:
        return False
    try:
        parsed = datetime.fromisoformat(
            timestamp[:-1] + "+00:00" if timestamp.endswith("Z") else timestamp,
        )
    except ValueError:
        return False
    return parsed.utcoffset() is not None


def _is_short_text(value: Any, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()


def _validate_account(account: Any) -> None:
    if (
        not isinstance(account, dict)
        or not _ACCOUNT_FIELDS <= account.keys() <= _ACCOUNT_FIELDS | _OPTIONAL_ACCOUNT_FIELDS
        or not _is_short_text(account["provider"], 128)
        or not _node_id(account["profile"])
        or not isinstance(account["status"], str)
        or account["status"] not in _ACCOUNT_STATUSES
    ):
        raise FleetProtocolError("invalid fleet account metadata")
    if "expires_at" in account and not _is_timestamp(account["expires_at"]):
        raise FleetProtocolError("invalid fleet account expiry")
    if "account_hash" in account and (
        not isinstance(account["account_hash"], str)
        or not _ACCOUNT_HASH.fullmatch(account["account_hash"])
    ):
        raise FleetProtocolError("invalid fleet account hash")
    if "detail" in account and not _node_id(account["detail"]):
        raise FleetProtocolError("invalid fleet account detail")


def _payload_files(payload: Any) -> dict[str, bytes]:
    if (
        not isinstance(payload, dict)
        or not _PAYLOAD_FIELDS <= payload.keys() <= _PAYLOAD_FIELDS | _OPTIONAL_PAYLOAD_FIELDS
    ):
        raise FleetProtocolError("invalid fleet snapshot fields")
    if not _is_timestamp(payload["created_at"]):
        raise FleetProtocolError("invalid fleet snapshot timestamp")
    accounts = payload.get("accounts", [])
    if not isinstance(accounts, list) or len(accounts) > MAX_ACCOUNTS:
        raise FleetProtocolError("invalid fleet account metadata list")
    for account in accounts:
        _validate_account(account)
    environment = payload.get("environment", {})
    if (
        not isinstance(environment, dict)
        or not environment.keys() <= GEMINI_SETUP_ENV
        or any(not _is_short_text(value, 2048) for value in environment.values())
    ):
        raise FleetProtocolError("invalid fleet snapshot environment")
    config = payload["config"]
    if not isinstance(config, dict) or len(_json_bytes(config)) > MAX_CONFIG_BYTES:
        raise FleetProtocolError("invalid fleet snapshot config")
    files = payload["files"]
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise FleetProtocolError("invalid fleet snapshot file count")
    result: dict[str, bytes] = {}
    paths: dict[str, str] = {}
    directories: set[str] = set()
    remaining = MAX_FILE_BYTES
    for name, encoded in files.items():
        if not isinstance(name, str) or len(name) > 512:
            raise FleetProtocolError("invalid fleet snapshot file path")
        components = name.split("/")
        if len(components) > 16 or any(
            part in {".", ".."} or not _COMPONENT.fullmatch(part) for part in components
        ):
            raise FleetProtocolError("invalid fleet snapshot file path")
        for index in range(1, len(components) + 1):
            prefix = "/".join(components[:index])
            folded = prefix.casefold()
            if paths.setdefault(folded, prefix) != prefix:
                raise FleetProtocolError("ambiguous fleet snapshot file path")
            if index < len(components):
                directories.add(prefix)
        raw = _unb64(encoded, limit=remaining)
        result[name] = raw
        remaining -= len(raw)
    if directories & result.keys():
        raise FleetProtocolError("conflicting fleet snapshot file paths")
    return result


def _derive_key(shared: bytes, aad: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=_KEY_DOMAIN + aad,
    ).derive(shared)


def seal_snapshot(
    payload: dict[str, Any],
    master: dict[str, Any],
    worker: dict[str, Any],
    generation: int,
) -> bytes:
    """Encrypt a snapshot for the enrolled worker and sign it as the master."""
    if not _generation(generation):
        raise FleetProtocolError("invalid fleet snapshot generation")
    _payload_files(payload)
    signer, _ = _identity_keys(master, "master")
    _, recipient = _public_keys(worker, "worker")
    assert recipient is not None
    ephemeral = x25519.X25519PrivateKey.generate()
    nonce = os.urandom(12)
    header = {
        "version": VERSION,
        "master_id": master["id"],
        "worker_id": worker["id"],
        "generation": generation,
        "ephemeral_key": _b64(_raw_public(ephemeral.public_key())),
        "nonce": _b64(nonce),
    }
    aad = _json_bytes(header)
    try:
        key = _derive_key(ephemeral.exchange(recipient), aad)
    except ValueError:
        raise FleetProtocolError("invalid fleet worker encryption key") from None
    ciphertext = AESGCM(key).encrypt(nonce, _json_bytes(payload), aad)
    signed = {**header, "ciphertext": _b64(ciphertext)}
    signature = signer.sign(_SNAPSHOT_DOMAIN + _json_bytes(signed))
    envelope = _json_bytes({**signed, "signature": _b64(signature)})
    if len(envelope) > MAX_ENVELOPE_BYTES:
        raise FleetProtocolError("fleet envelope exceeds size limit")
    return envelope


def _read_envelope(
    envelope: bytes,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    if not isinstance(envelope, bytes) or len(envelope) > MAX_ENVELOPE_BYTES:
        raise FleetProtocolError("invalid fleet envelope size")
    signed = _json_read(envelope)
    if not (
        _fields(signed, _HEADER_FIELDS | {"ciphertext", "signature"})
        and _version(signed["version"])
        and _generation(signed["generation"])
        and _node_id(signed["master_id"])
        and _node_id(signed["worker_id"])
        and _json_bytes(signed) == envelope
    ):
        raise FleetProtocolError("invalid fleet envelope")
    header = {field: signed[field] for field in _HEADER_FIELDS}
    metadata = {
        "generation": header["generation"],
        "master_id": header["master_id"],
        "worker_id": header["worker_id"],
        "envelope_sha256": hashlib.sha256(envelope).hexdigest(),
    }
    return signed, header, metadata


def snapshot_metadata(envelope: bytes) -> dict[str, Any]:
    """Read the receipt binding for an envelope emitted by this master."""
    _, _, metadata = _read_envelope(envelope)
    return metadata


def open_snapshot(
    envelope: bytes,
    worker: dict[str, Any],
    trusted_master: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Authenticate and decrypt an envelope for this worker."""
    _, decryptor = _identity_keys(worker, "worker")
    assert decryptor is not None
    verifier, _ = _public_keys(trusted_master, "master")
    signed, header, metadata = _read_envelope(envelope)
    if header["master_id"] != trusted_master["id"] or header["worker_id"] != worker["id"]:
        raise FleetProtocolError("fleet envelope identity mismatch")
    signature = _unb64(signed.pop("signature"), length=64)
    try:
        verifier.verify(signature, _SNAPSHOT_DOMAIN + _json_bytes(signed))
    except InvalidSignature:
        raise FleetProtocolError("invalid fleet envelope signature") from None
    aad = _json_bytes(header)
    nonce = _unb64(header["nonce"], length=12)
    ephemeral = x25519.X25519PublicKey.from_public_bytes(_unb64(header["ephemeral_key"], length=32))
    ciphertext = _unb64(signed["ciphertext"], limit=MAX_ENVELOPE_BYTES)
    try:
        key = _derive_key(decryptor.exchange(ephemeral), aad)
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
    except (ValueError, InvalidTag):
        raise FleetProtocolError("could not decrypt fleet envelope") from None
    payload = _json_read(plaintext)
    _payload_files(payload)
    return payload, metadata


def _validate_metadata(metadata: Any) -> None:
    if not (
        _fields(metadata, _METADATA_FIELDS)
        and _node_id(metadata["master_id"])
        and _node_id(metadata["worker_id"])
        and _generation(metadata["generation"])
        and isinstance(metadata["envelope_sha256"], str)
        and _DIGEST.fullmatch(metadata["envelope_sha256"])
    ):
        raise FleetProtocolError("invalid fleet snapshot metadata")


def make_receipt(metadata: dict[str, Any], worker: dict[str, Any]) -> dict[str, Any]:
    """Sign the worker's receipt for a verified envelope."""
    _validate_metadata(metadata)
    signer, _ = _identity_keys(worker, "worker")
    if metadata["worker_id"] != worker["id"]:
        raise FleetProtocolError("fleet receipt identity mismatch")
    fields = {"version": VERSION, **metadata}
    return {**fields, "signature": _b64(signer.sign(_RECEIPT_DOMAIN + _json_bytes(fields)))}


def _receipt_fields(receipt: Any, expected: dict[str, Any]) -> dict[str, Any]:
    _validate_metadata(expected)
    if not (
        _fields(receipt, _METADATA_FIELDS | {"version", "signature"})
        and _version(receipt["version"])
    ):
        raise FleetProtocolError("invalid fleet receipt")
    _validate_metadata({field: receipt[field] for field in _METADATA_FIELDS})
    if any(receipt[field] != expected[field] for field in _METADATA_FIELDS):
        raise FleetProtocolError("fleet receipt does not match the snapshot")
    return {field: receipt[field] for field in _METADATA_FIELDS | {"version"}}


def verify_receipt(
    receipt: dict[str, Any],
    worker: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    """Verify receipt signature and its exact snapshot binding."""
    verifier, _ = _public_keys(worker, "worker")
    fields = _receipt_fields(receipt, expected)
    if fields["worker_id"] != worker["id"]:
        raise FleetProtocolError("fleet receipt identity mismatch")
    signature = _unb64(receipt["signature"], length=64)
    try:
        verifier.verify(signature, _RECEIPT_DOMAIN + _json_bytes(fields))
    except InvalidSignature:
        raise FleetProtocolError("invalid fleet receipt signature") from None


def sign_status_request(master: dict[str, Any], worker_id: str, now: float) -> dict[str, Any]:
    """Ask one worker for its status. Only the trusted master can sign this request."""
    signer, _ = _identity_keys(master, "master")
    if not _node_id(worker_id):
        raise FleetProtocolError("invalid fleet worker ID")
    fields = {
        "version": VERSION,
        "master_id": master["id"],
        "worker_id": worker_id,
        "issued_at": int(now),
        "nonce": _b64(os.urandom(16)),
    }
    return {**fields, "signature": _b64(signer.sign(_STATUS_REQUEST_DOMAIN + _json_bytes(fields)))}


def verify_status_request(
    request: Any, master: dict[str, Any], worker_id: str, now: float
) -> dict[str, Any]:
    """Check the master's signature, the addressed worker and the request's freshness."""
    keys = {"version", "master_id", "worker_id", "issued_at", "nonce"}
    if not (
        _fields(request, keys | {"signature"})
        and _version(request["version"])
        and request["master_id"] == master.get("id")
        and request["worker_id"] == worker_id
        and isinstance(request["issued_at"], int)
        and not isinstance(request["issued_at"], bool)
        and abs(now - request["issued_at"]) <= STATUS_MAX_SKEW_SECONDS
    ):
        raise FleetProtocolError("invalid or expired fleet status request")
    _unb64(request["nonce"], length=16)
    verifier, _ = _public_keys(master, "master")
    fields = {key: request[key] for key in keys}
    try:
        verifier.verify(
            _unb64(request["signature"], length=64), _STATUS_REQUEST_DOMAIN + _json_bytes(fields)
        )
    except InvalidSignature:
        raise FleetProtocolError("invalid fleet status request signature") from None
    return fields


def sign_status_report(
    report: dict[str, Any], worker: dict[str, Any], request: dict[str, Any]
) -> dict[str, Any]:
    """Sign the worker's status report and bind it to the master's request nonce."""
    signer, _ = _identity_keys(worker, "worker")
    fields = {
        "version": VERSION,
        "worker_id": worker["id"],
        "nonce": request["nonce"],
        "report": report,
    }
    if len(_json_bytes(fields)) > MAX_STATUS_REPORT_BYTES:
        raise FleetProtocolError("fleet status report is too large")
    return {**fields, "signature": _b64(signer.sign(_STATUS_REPORT_DOMAIN + _json_bytes(fields)))}


def verify_status_report(
    signed: Any, worker: dict[str, Any], request: dict[str, Any]
) -> dict[str, Any]:
    """Return the report only when the enrolled worker signed it for this request."""
    keys = {"version", "worker_id", "nonce", "report"}
    if not (
        _fields(signed, keys | {"signature"})
        and _version(signed["version"])
        and signed["worker_id"] == worker.get("id")
        and signed["nonce"] == request["nonce"]
        and isinstance(signed["report"], dict)
    ):
        raise FleetProtocolError("invalid fleet status report")
    verifier, _ = _public_keys(worker, "worker")
    fields = {key: signed[key] for key in keys}
    try:
        verifier.verify(
            _unb64(signed["signature"], length=64), _STATUS_REPORT_DOMAIN + _json_bytes(fields)
        )
    except InvalidSignature:
        raise FleetProtocolError("invalid fleet status report signature") from None
    return signed["report"]


def current_snapshot_dir(home: Path) -> Path | None:
    """Pin the current generation for one short read of its config and files.

    Resolve the pointer again for every read and do not store the returned path. Installs keep
    only the newest ``RETAINED_GENERATIONS`` generations, so a path held across later installs
    can disappear.
    """
    home = Path(home)
    try:
        pointer = os.readlink(home / "current")
    except FileNotFoundError:
        return None
    except OSError:
        raise FleetProtocolError("invalid fleet current pointer") from None
    try:
        if not _GENERATION_DIR.fullmatch(pointer):
            raise FleetProtocolError("invalid fleet current pointer")
        target = home / pointer
        _private_directory(home)
        _private_directory(target.parent)
        _private_directory(target)
        return target
    except OSError:
        raise FleetProtocolError("could not read fleet current generation") from None


def _current_metadata(target: Path) -> dict[str, Any]:
    metadata = _json_read(_read_private(target / "metadata.json", 4096))
    _validate_metadata(metadata)
    if not target.name.startswith(f"g{metadata['generation']}-"):
        raise FleetProtocolError("fleet current generation metadata mismatch")
    return metadata


def _prune_generations(home: Path, current: Path | None, current_generation: int | None) -> None:
    """Delete old plaintext generations before a new one is published.

    The caller holds the install lock, so no other generation is being staged. Keep the current
    generation and the newest older ones so that, after publishing, the store holds
    ``RETAINED_GENERATIONS``. A generation equal to or newer than the current one, other than
    current itself, is left from an interrupted install and is removed. Only real directories owned
    by this user and named like generations are deleted. Other entries are left untouched.
    """
    generations = home / "generations"
    older: list[tuple[int, str]] = []
    leftovers: list[str] = []
    with os.scandir(generations) as entries:
        for entry in entries:
            match = _GENERATION_NAME.fullmatch(entry.name)
            if match is None or (current is not None and entry.name == current.name):
                continue
            details = entry.stat(follow_symlinks=False)
            if not stat.S_ISDIR(details.st_mode) or details.st_uid != os.getuid():
                continue
            generation = int(match[1])
            if current_generation is not None and generation < current_generation:
                older.append((generation, entry.name))
            else:
                leftovers.append(entry.name)
    older.sort(reverse=True)
    expired = [name for _, name in older[RETAINED_GENERATIONS - 2 :]] + leftovers
    for name in expired:
        shutil.rmtree(generations / name)
    if expired:
        _sync_dir(generations)


def _stage_generation(
    stage: Path,
    payload: dict[str, Any],
    files: dict[str, bytes],
    metadata: dict[str, Any],
    receipt: dict[str, Any] | None,
) -> None:
    files_root = stage / "files"
    files_root.mkdir(mode=0o700)
    for name, raw in files.items():
        destination = files_root / name
        parent = files_root
        for part in Path(name).parts[:-1]:
            parent /= part
            _private_directory(parent, create=True)
        _write_private(destination, raw)
    _write_private(stage / "config.json", _json_bytes(payload["config"]))
    _write_private(stage / "metadata.json", _json_bytes(metadata))
    _write_private(stage / "accounts.json", _json_bytes(payload.get("accounts", [])))
    _write_private(stage / "environment.json", _json_bytes(payload.get("environment", {})))
    if receipt is not None:
        _write_private(stage / "receipt.json", _json_bytes(receipt))
    for directory, _, _ in os.walk(stage, topdown=False):
        _sync_dir(Path(directory))


def _publish_generation(
    home: Path,
    payload: dict[str, Any],
    files: dict[str, bytes],
    metadata: dict[str, Any],
    receipt: dict[str, Any] | None,
) -> None:
    generations = home / "generations"
    stage = Path(tempfile.mkdtemp(prefix=f"g{metadata['generation']}-", dir=generations))
    link = home / f".current-{stage.name}"
    published = False
    try:
        _stage_generation(stage, payload, files, metadata, receipt)
        _sync_dir(generations)
        link.symlink_to(stage.relative_to(home))
        os.replace(link, home / "current")
        published = True
        _sync_dir(home)
    finally:
        if not published:
            link.unlink(missing_ok=True)
            shutil.rmtree(stage)


def install_snapshot(
    home: Path,
    payload: dict[str, Any],
    metadata: dict[str, Any],
    *,
    receipt: dict[str, Any] | None = None,
) -> bool:
    """Safely publish a verified generation. Return false for an exact retry."""
    _validate_metadata(metadata)
    files = _payload_files(payload)
    if receipt is not None:
        _receipt_fields(receipt, metadata)
        _unb64(receipt["signature"], length=64)
    home = Path(home)
    try:
        _private_directory(home, create=True)
        import fcntl

        fd = os.open(
            home / ".install.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
        with os.fdopen(fd, "rb+"):
            _private_file(fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            _private_directory(home / "generations", create=True)
            target = current_snapshot_dir(home)
            current_generation = None
            if target is not None:
                current = _current_metadata(target)
                current_generation = current["generation"]
                if metadata["generation"] < current["generation"]:
                    raise FleetProtocolError("stale fleet snapshot generation")
                if metadata["generation"] == current["generation"]:
                    if metadata == current:
                        if receipt is not None:
                            stored = _json_read(_read_private(target / "receipt.json", 4096))
                            if stored != receipt:
                                raise FleetProtocolError("stored fleet receipt does not match")
                        _sync_dir(home)
                        return False
                    raise FleetProtocolError("conflicting fleet snapshot generation")
            _prune_generations(home, target, current_generation)
            _publish_generation(home, payload, files, metadata, receipt)
    except OSError:
        raise FleetProtocolError("could not install fleet snapshot") from None
    return True
