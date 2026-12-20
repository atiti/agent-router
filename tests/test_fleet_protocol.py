import base64
import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from agentroute import fleet_protocol as protocol


@pytest.fixture
def identities(tmp_path):
    master = protocol.create_identity(tmp_path / "master" / "identity.json", "master", "primary")
    worker = protocol.create_identity(tmp_path / "worker" / "identity.json", "worker", "build-1")
    return master, worker


@pytest.fixture
def payload():
    return {
        "created_at": "2026-12-20T08:30:00Z",
        "config": {"routes": {"default": "gpt"}},
        "files": {"codex/auth.json": base64.b64encode(b"example test credential").decode("ascii")},
    }


def _package(payload, identities, generation):
    master, worker = identities
    envelope = protocol.seal_snapshot(payload, master, protocol.public_identity(worker), generation)
    decoded, metadata = protocol.open_snapshot(envelope, worker, protocol.public_identity(master))
    receipt = protocol.make_receipt(metadata, worker)
    return envelope, decoded, metadata, receipt


def _wire(document):
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii")


def test_enrollment_and_snapshot_round_trip(tmp_path, identities, payload):
    master, worker = identities
    for role, original in zip(("master", "worker"), identities, strict=True):
        path = tmp_path / role / "identity.json"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert protocol.load_identity(path) == original

    enrollment = protocol.public_identity(worker)
    assert enrollment.keys() == {"version", "id", "encryption_key", "signing_key"}
    assert protocol.public_identity(master).keys() == {"version", "id", "signing_key"}
    envelope, decoded, metadata, receipt = _package(payload, identities, 42)

    assert decoded == payload
    assert b"codex/auth.json" not in envelope
    assert payload["files"]["codex/auth.json"].encode() not in envelope
    assert metadata == protocol.snapshot_metadata(envelope)
    assert metadata["generation"] == 42
    protocol.verify_receipt(receipt, enrollment, metadata)

    snapshot_home = tmp_path / "store"
    assert protocol.current_snapshot_dir(snapshot_home) is None
    assert protocol.install_snapshot(snapshot_home, decoded, metadata, receipt=receipt)
    current = snapshot_home / "current"
    assert current.is_symlink()
    assert protocol.current_snapshot_dir(snapshot_home) == current.resolve()
    assert stat.S_IMODE(current.resolve().stat().st_mode) == 0o700
    auth_file = current / "files" / "codex" / "auth.json"
    assert auth_file.read_bytes() == b"example test credential"
    assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600
    assert json.loads((current / "config.json").read_bytes()) == payload["config"]
    receipt_file = current / "receipt.json"
    assert stat.S_IMODE(receipt_file.stat().st_mode) == 0o600
    assert json.loads(receipt_file.read_bytes()) == receipt
    assert json.loads((current / "accounts.json").read_bytes()) == []
    assert json.loads((current / "environment.json").read_bytes()) == {}


def test_snapshot_account_and_environment_round_trip(tmp_path, identities, payload):
    payload.update(
        accounts=[
            {
                "provider": "gpt",
                "profile": "example",
                "status": "ready",
                "account_hash": "0123456789abcdef",
                "expires_at": "2026-12-20T08:30:00+00:00",
                "detail": "api-key",
            },
            {"provider": "claude", "profile": "secondary", "status": "disabled"},
        ],
        environment={
            "AGENTROUTE_GEMINI_TRANSPORT": "vertex",
            "AGENTROUTE_GEMINI_VERTEX_LOCATION": "global",
        },
    )
    _, decoded, metadata, receipt = _package(payload, identities, 1)
    home = tmp_path / "store"
    assert decoded == payload
    assert protocol.install_snapshot(home, decoded, metadata, receipt=receipt)
    generation = protocol.current_snapshot_dir(home)
    assert generation is not None
    for key in ("accounts", "environment"):
        path = generation / f"{key}.json"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert json.loads(path.read_bytes()) == payload[key]


@pytest.mark.parametrize(
    "fields",
    [
        {"accounts": {}},
        {"accounts": [{"provider": "gpt", "profile": "test", "status": []}]},
        {"accounts": [{"provider": "gpt", "profile": "test", "status": "invalid"}]},
        {"accounts": [{"provider": "gpt", "profile": "test", "status": "ready", "token": "abc"}]},
        {
            "accounts": [
                {"provider": "gpt", "profile": "test", "status": "ready", "account_hash": "abc"},
            ],
        },
        {
            "accounts": [
                {
                    "provider": "gpt",
                    "profile": "test",
                    "status": "ready",
                    "expires_at": "2030-01-01",
                },
            ],
        },
        {"environment": {"AGENTROUTE_GEMINI_ACCESS_TOKEN": "secret"}},
        {"environment": {"AGENTROUTE_GEMINI_TRANSPORT": {"invalid": "nested"}}},
        {"environment": {"AGENTROUTE_GEMINI_TRANSPORT": "vertex\n"}},
        {"unknown": "invalid"},
    ],
)
def test_optional_snapshot_metadata_fails_closed(tmp_path, identities, payload, fields):
    master, worker = identities
    _, _, metadata, _ = _package(payload, identities, 1)
    invalid = {**payload, **fields}
    home = tmp_path / "store"
    with pytest.raises(protocol.FleetProtocolError):
        protocol.seal_snapshot(invalid, master, protocol.public_identity(worker), 2)
    with pytest.raises(protocol.FleetProtocolError):
        protocol.install_snapshot(home, invalid, metadata)
    assert not home.exists()


def test_tampering_wrong_master_wrong_worker_and_noncanonical_envelope(
    tmp_path, identities, payload
):
    master, worker = identities
    envelope, _, _, _ = _package(payload, identities, 2)
    master_public = protocol.public_identity(master)
    tampered = json.loads(envelope)
    ciphertext = bytearray(base64.b64decode(tampered["ciphertext"]))
    ciphertext[0] ^= 0x80
    tampered["ciphertext"] = base64.b64encode(ciphertext).decode()
    with pytest.raises(protocol.FleetProtocolError, match="signature"):
        protocol.open_snapshot(_wire(tampered), worker, master_public)
    tampered = json.loads(envelope)
    tampered["generation"] += 1
    with pytest.raises(protocol.FleetProtocolError, match="signature"):
        protocol.open_snapshot(_wire(tampered), worker, master_public)
    with pytest.raises(protocol.FleetProtocolError, match="invalid fleet envelope"):
        protocol.open_snapshot(envelope + b"\n", worker, master_public)

    wrong_master = protocol.create_identity(
        tmp_path / "wrong-master" / "id", "master", master["id"]
    )
    with pytest.raises(protocol.FleetProtocolError, match="signature"):
        protocol.open_snapshot(envelope, worker, protocol.public_identity(wrong_master))
    wrong_worker = protocol.create_identity(
        tmp_path / "wrong-worker" / "id", "worker", worker["id"]
    )
    with pytest.raises(protocol.FleetProtocolError, match="decrypt"):
        protocol.open_snapshot(envelope, wrong_worker, master_public)
    wrong_id = {**worker, "id": "different-worker"}
    with pytest.raises(protocol.FleetProtocolError, match="identity mismatch"):
        protocol.open_snapshot(envelope, wrong_id, master_public)


def test_receipt_is_bound_to_exact_envelope_and_worker(tmp_path, identities, payload):
    _, worker = identities
    _, _, metadata, receipt = _package(payload, identities, 2)
    _, _, other_metadata, _ = _package(payload, identities, 2)
    with pytest.raises(protocol.FleetProtocolError, match="does not match"):
        protocol.verify_receipt(receipt, protocol.public_identity(worker), other_metadata)
    wrong_worker = protocol.create_identity(tmp_path / "other" / "id", "worker", worker["id"])
    with pytest.raises(protocol.FleetProtocolError, match="signature"):
        protocol.verify_receipt(receipt, protocol.public_identity(wrong_worker), metadata)


def test_exact_replay_is_idempotent_and_generation_cannot_go_back(tmp_path, identities, payload):
    home = tmp_path / "store"
    _, old, older, _ = _package(payload, identities, 3)
    _, decoded, metadata, receipt = _package(payload, identities, 4)
    _, _, conflicting, _ = _package(payload, identities, 4)

    assert protocol.install_snapshot(home, decoded, metadata, receipt=receipt)
    first_target = (home / "current").readlink()
    assert not protocol.install_snapshot(home, decoded, metadata, receipt=receipt)
    with pytest.raises(protocol.FleetProtocolError, match="stale"):
        protocol.install_snapshot(home, old, older)
    with pytest.raises(protocol.FleetProtocolError, match="conflicting"):
        protocol.install_snapshot(home, decoded, conflicting)
    assert (home / "current").readlink() == first_target
    assert len(list((home / "generations").iterdir())) == 1


@pytest.mark.parametrize("name", ["../outside", "/absolute", "a/../outside", "a//b", "a\\b", "a/."])
def test_worker_rejects_traversal_and_ambiguous_paths(tmp_path, identities, payload, name):
    _, _, metadata, _ = _package(payload, identities, 1)
    invalid = {**payload, "files": {name: "YQ=="}}
    with pytest.raises(protocol.FleetProtocolError, match="file path"):
        protocol.install_snapshot(tmp_path / "store", invalid, metadata)
    assert not (tmp_path / "store").exists()


@pytest.mark.parametrize("files", [{"dir": "", "dir/file": ""}, {"Auth/a": "", "auth/b": ""}])
def test_file_paths_cannot_collide(tmp_path, identities, payload, files):
    _, _, metadata, _ = _package(payload, identities, 1)
    with pytest.raises(protocol.FleetProtocolError, match="file path"):
        protocol.install_snapshot(tmp_path / "store", {**payload, "files": files}, metadata)


def test_identity_and_store_reject_symlinks(tmp_path, identities, payload):
    _, _, metadata, _ = _package(payload, identities, 1)
    source = tmp_path / "worker" / "identity.json"
    identity_link = source.with_name("link")
    identity_link.symlink_to(source)
    with pytest.raises(protocol.FleetProtocolError, match="read fleet identity"):
        protocol.load_identity(identity_link)
    with pytest.raises(protocol.FleetProtocolError, match="already exists"):
        protocol.create_identity(identity_link, "worker", "duplicate")
    source.chmod(0o644)
    with pytest.raises(protocol.FleetProtocolError, match="mode 0600"):
        protocol.load_identity(source)

    real_home = tmp_path / "outside"
    real_home.mkdir(mode=0o700)
    fake_home = tmp_path / "store"
    fake_home.symlink_to(real_home, target_is_directory=True)
    with pytest.raises(protocol.FleetProtocolError, match="mode 0700"):
        protocol.install_snapshot(fake_home, payload, metadata)
    fake_home.unlink()
    fake_home.mkdir(mode=0o700)
    (fake_home / "generations").symlink_to(real_home, target_is_directory=True)
    with pytest.raises(protocol.FleetProtocolError, match="mode 0700"):
        protocol.install_snapshot(fake_home, payload, metadata)
    assert not list(real_home.iterdir())
    (fake_home / "current").symlink_to(real_home, target_is_directory=True)
    with pytest.raises(protocol.FleetProtocolError, match="invalid fleet current pointer"):
        protocol.current_snapshot_dir(fake_home)


def test_failed_pointer_swap_preserves_previous_generation(
    tmp_path, identities, payload, monkeypatch
):
    home = tmp_path / "store"
    _, decoded, metadata, _ = _package(payload, identities, 1)
    protocol.install_snapshot(home, decoded, metadata)
    previous = (home / "current").readlink()
    pinned = protocol.current_snapshot_dir(home)
    updated = {**payload, "config": {"routes": {"default": "claude"}}}
    _, decoded_update, next_metadata, _ = _package(updated, identities, 2)

    original_replace = os.replace

    def fail_swap(source, destination):
        if destination == home / "current":
            raise OSError("test pointer swap failure")
        return original_replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(protocol.os, "replace", fail_swap)
        with pytest.raises(protocol.FleetProtocolError, match="could not install"):
            protocol.install_snapshot(home, decoded_update, next_metadata)
    assert (home / "current").readlink() == previous
    assert len(list((home / "generations").iterdir())) == 1
    assert not list(home.glob(".current-*"))

    assert protocol.install_snapshot(home, decoded_update, next_metadata)
    assert json.loads((home / "current" / "config.json").read_bytes()) == updated["config"]
    assert json.loads((pinned / "config.json").read_bytes()) == payload["config"]


def test_concurrent_deliveries_leave_highest_generation_current(tmp_path, identities, payload):
    home = tmp_path / "store"
    snapshots = [_package(payload, identities, number) for number in range(1, 7)]

    def install(snapshot):
        _, decoded, metadata, receipt = snapshot
        try:
            protocol.install_snapshot(home, decoded, metadata, receipt=receipt)
        except protocol.FleetProtocolError as exc:
            assert str(exc) == "stale fleet snapshot generation"

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(install, reversed(snapshots)))
    installed = json.loads((home / "current" / "metadata.json").read_bytes())
    assert installed["generation"] == 6


def _generation_numbers(home):
    return sorted(int(path.name[1:].split("-")[0]) for path in (home / "generations").iterdir())


def test_installs_keep_only_newest_generations(tmp_path, identities, payload):
    home = tmp_path / "store"
    pinned = {}
    for generation in range(1, 7):
        _, decoded, metadata, _ = _package(payload, identities, generation)
        assert protocol.install_snapshot(home, decoded, metadata)
        pinned[generation] = protocol.current_snapshot_dir(home)
        assert len(_generation_numbers(home)) <= protocol.RETAINED_GENERATIONS

    assert _generation_numbers(home) == [4, 5, 6]
    assert pinned[6] == (home / "current").resolve()
    assert (pinned[5] / "files" / "codex" / "auth.json").read_bytes() == b"example test credential"
    assert not pinned[3].exists()

    assert not protocol.install_snapshot(home, decoded, metadata)
    assert _generation_numbers(home) == [4, 5, 6]


def test_generation_cleanup_ignores_foreign_entries(tmp_path, identities, payload):
    home = tmp_path / "store"
    _, decoded, metadata, _ = _package(payload, identities, 5)
    protocol.install_snapshot(home, decoded, metadata)
    generations = home / "generations"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("outside data")
    (generations / "g1-link").symlink_to(outside, target_is_directory=True)
    (generations / "g2-file").write_text("not a generation directory")
    (generations / "notes").mkdir()
    (generations / "notes" / "keep.txt").write_text("unrelated data")
    interrupted = generations / "g9-interrupted"
    interrupted.mkdir(mode=0o700)
    stale = generations / "g3-old"
    stale.mkdir(mode=0o700)
    (stale / "link").symlink_to(outside, target_is_directory=True)

    for generation in (6, 7):
        _, decoded, metadata, _ = _package(payload, identities, generation)
        assert protocol.install_snapshot(home, decoded, metadata)

    assert (outside / "keep.txt").read_text() == "outside data"
    assert (generations / "g1-link").is_symlink()
    assert (generations / "g2-file").is_file()
    assert (generations / "notes" / "keep.txt").read_text() == "unrelated data"
    assert not interrupted.exists()
    assert not stale.exists()
    published = sorted(
        int(path.name[1:].split("-")[0])
        for path in generations.iterdir()
        if path.is_dir() and not path.is_symlink() and path.name != "notes"
    )
    assert published == [5, 6, 7]


def test_envelope_and_plaintext_size_limits(tmp_path, identities, payload, monkeypatch):
    master, worker = identities
    envelope, _, metadata, _ = _package(payload, identities, 1)
    monkeypatch.setattr(protocol, "MAX_ENVELOPE_BYTES", len(envelope) - 1)
    with pytest.raises(protocol.FleetProtocolError, match="envelope size"):
        protocol.open_snapshot(envelope, worker, protocol.public_identity(master))

    monkeypatch.setattr(protocol, "MAX_FILE_BYTES", 1)
    invalid = {**payload, "files": {"a": "YQ==", "b": "Yg=="}}
    with pytest.raises(protocol.FleetProtocolError, match="binary field"):
        protocol.install_snapshot(tmp_path / "store", invalid, metadata)
