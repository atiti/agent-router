import base64
import json
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

import pytest

from agentroute import fleet, gateway_usage
from agentroute.config import default_config
from agentroute.fleet_listener import FleetListener
from agentroute.fleet_protocol import sign_status_request


def snapshot():
    return {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "config": default_config().model_dump(mode="json"),
        "files": {"extras/test": base64.b64encode(b"secret").decode()},
        "accounts": [],
        "environment": {},
    }


@pytest.fixture
def listener_pair(tmp_path, monkeypatch):
    master_home, worker_home = tmp_path / "master/fleet", tmp_path / "worker/fleet"
    master = fleet.initialize("master", "master", master_home)
    worker = fleet.initialize("worker", "worker", worker_home)
    fleet.trust_master(master, worker_home)
    server = FleetListener("127.0.0.1", 0, worker_home)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    fleet.enroll_worker("worker", worker, {"url": url}, master_home)
    monkeypatch.setattr(
        "agentroute.fleet_bundle.SnapshotCollector.collect", lambda *a, **k: snapshot()
    )
    yield master_home, worker_home, url, server
    server.shutdown()
    server.server_close()


def post(url, body, content_type="application/octet-stream"):
    request = urllib.request.Request(
        url, data=body, method="POST", headers={"Content-Type": content_type}
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_master_pushes_to_listener_and_verifies_receipt(listener_pair):
    master_home, worker_home, _, _ = listener_pair
    result = fleet.push(default_config(), home=master_home)
    assert result["workers"]["worker"]["state"] == "synced"
    assert (worker_home / "current/files/extras/test").read_bytes() == b"secret"
    # Resending the identical generation is an idempotent retry.
    pending = master_home / "pending/worker.json"
    assert not pending.exists()


def test_listener_rejects_tampered_envelope_and_unknown_paths(listener_pair):
    _, worker_home, url, _ = listener_pair
    status, body = post(url + fleet.RECEIVE_PATH, b'{"not": "an envelope"}')
    assert status == 400 and body["error"] == "rejected"
    assert not (worker_home / "current").exists()
    assert post(url + "/v1/other", b"x")[0] == 404


def test_status_requires_master_signature_and_rejects_replay(listener_pair):
    master_home, _, url, _ = listener_pair
    fleet.push(default_config(), home=master_home)
    gateway_usage.record(
        "gpt",
        "normal",
        "gpt-test",
        ok=True,
        usage={"input_tokens": 12, "output_tokens": 3},
        path=master_home.parent.parent / "worker/gateway-usage.db",
    )
    report = fleet.query_status("worker", master_home)
    assert report["generation"] == 1 and report["master_id"] == "master"
    assert report["usage_7d"][0]["backend"] == "gpt"
    assert report["usage_7d"][0]["input_tokens"] == 12

    master = fleet.read_private(master_home / "identity.json")
    request = sign_status_request(master, "worker", time.time())
    assert post(url + fleet.STATUS_PATH, json.dumps(request).encode(), "application/json")[0] == 200
    replay = post(url + fleet.STATUS_PATH, json.dumps(request).encode(), "application/json")
    assert replay == (401, {"error": "replayed"})

    forged = dict(sign_status_request(master, "worker", time.time()), worker_id="other")
    assert post(url + fleet.STATUS_PATH, json.dumps(forged).encode(), "application/json")[0] == 401
    expired = sign_status_request(master, "worker", time.time() - 3600)
    assert post(url + fleet.STATUS_PATH, json.dumps(expired).encode(), "application/json")[0] == 401


def test_status_report_from_another_worker_key_is_refused(listener_pair, tmp_path):
    master_home, _, _, _ = listener_pair
    impostor = fleet.initialize("worker", "worker", tmp_path / "impostor")
    settings = fleet.read_private(master_home / "master.json")
    settings["workers"]["worker"]["enrollment"] = impostor
    fleet.private_json(master_home / "master.json", settings)
    with pytest.raises(ValueError, match="signature"):
        fleet.query_status("worker", master_home)


def test_listener_url_validation():
    assert fleet._valid_transport({"url": "http://100.64.0.5:8097"})
    for bad in (
        {"url": "http://100.64.0.5"},
        {"url": "ftp://host:21"},
        {"url": "http://user:pw@host:8097"},
        {"url": "http://host:8097/path"},
        {"url": "http://host:8097", "extra": 1},
    ):
        assert not fleet._valid_transport(bad)


def test_gateway_usage_counts_streamed_and_failed_requests(tmp_path):
    path = tmp_path / "usage.db"
    stream = (
        b'data: {"type":"response.created"}\n\n'
        b'data: {"type":"response.completed","response":{"usage":'
        b'{"input_tokens":40,"output_tokens":7}}}\n\n'
    )
    gateway_usage.record(
        "claude", "smart", "m", ok=True, usage=gateway_usage.usage_from_tail(stream), path=path
    )
    gateway_usage.record("claude", "smart", "m", ok=False, path=path)
    gateway_usage.record(
        "gpt",
        "fast",
        "g",
        ok=True,
        usage=gateway_usage.usage_from_tail(b'{"usage":{"input_tokens":1,"output_tokens":2}}'),
        path=path,
    )
    rows = {row["backend"]: row for row in gateway_usage.summary(7, path=path)}
    assert rows["claude"]["requests"] == 2 and rows["claude"]["failures"] == 1
    assert rows["claude"]["input_tokens"] == 40 and rows["claude"]["output_tokens"] == 7
    assert rows["gpt"]["output_tokens"] == 2
    assert gateway_usage.usage_from_tail(b"data: partial") is None
