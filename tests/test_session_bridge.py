import json
import sqlite3
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from agentroute import session_bridge as bridge


def test_history_only_returns_user_and_assistant_messages(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "codex_home", lambda: tmp_path)
    thread = "12345678-1234-4234-8234-123456789abc"
    directory = tmp_path / "sessions"
    directory.mkdir()
    transcript = directory / "test.jsonl"
    records = [
        {"type": "session_meta", "payload": {"id": thread}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "hello"}],
            },
        },
        {"type": "response_item", "payload": {"type": "function_call_output", "output": "secret"}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "hi"}],
            },
        },
    ]
    transcript.write_text("".join(json.dumps(r) + "\n" for r in records))
    with sqlite3.connect(tmp_path / "state_5.sqlite") as db:
        db.execute("create table threads (id text, rollout_path text)")
        db.execute("insert into threads values (?, ?)", (thread, str(transcript)))
    assert [m["text"] for m in bridge.history(thread)["messages"]] == ["hello", "hi"]
    transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": "wrong"}}) + "\n")
    with pytest.raises(ValueError, match="identity"):
        bridge.history(thread)


def test_http_rejects_bad_token_and_handles_authenticated_call(monkeypatch):
    monkeypatch.setattr(bridge, "sessions", lambda **kw: [{"id": "fixture"}])
    server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.Handler)
    server.token = "test-secret"
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    url = f"http://127.0.0.1:{server.server_port}/v1/call"
    body = json.dumps({"operation": "sessions"}).encode()
    try:
        with pytest.raises(HTTPError) as error:
            urlopen(Request(url, data=body, headers={"Authorization": "Bearer wrong"}))
        assert error.value.code == 401
        with urlopen(
            Request(url, data=body, headers={"Authorization": "Bearer test-secret"})
        ) as response:
            assert json.load(response)["result"] == [{"id": "fixture"}]
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_followup_retries_do_not_send_twice(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "agentroute_home", lambda: tmp_path)
    monkeypatch.setattr(bridge, "_preflight", lambda thread: {"kind": "wait", "recipient": thread})
    calls = []
    monkeypatch.setattr(bridge, "_submit", lambda *args: calls.append(args) or {"id": "w-1234"})
    thread = "12345678-1234-4234-8234-123456789abc"
    request = "12345678-1234-4234-8234-123456789abd"
    assert bridge.followup(thread, request, "hello")["id"] == "w-1234"
    assert bridge.followup(thread, request, "hello")["id"] == "w-1234"
    assert len(calls) == 1
    with pytest.raises(ValueError):
        bridge.followup(thread, request, "different")


def test_preflight_failure_is_retryable_and_queryable(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "agentroute_home", lambda: tmp_path)

    def fail(_):
        raise OSError("offline")

    monkeypatch.setattr(bridge, "_preflight", fail)
    thread = "12345678-1234-4234-8234-123456789abc"
    request = "12345678-1234-4234-8234-123456789abd"
    assert bridge.followup(thread, request, "hello")["state"] == "retryable"
    assert bridge.request_status(request)["state"] == "retryable"
    monkeypatch.setattr(bridge, "_preflight", lambda thread: {"kind": "wait", "recipient": thread})
    monkeypatch.setattr(bridge, "_submit", lambda *a: {"id": "w-1234"})
    assert bridge.followup(thread, request, "hello")["id"] == "w-1234"


def test_unknown_submission_reconciles_without_resending(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "agentroute_home", lambda: tmp_path)
    monkeypatch.setattr(bridge, "_preflight", lambda thread: {"kind": "wait", "recipient": thread})
    calls = []

    def fail(*args):
        calls.append(args)
        raise TimeoutError()

    monkeypatch.setattr(bridge, "_submit", fail)
    monkeypatch.setattr(bridge, "_reconcile", lambda *a: (_ for _ in ()).throw(OSError()))
    thread = "12345678-1234-4234-8234-123456789abc"
    request = "12345678-1234-4234-8234-123456789abd"
    assert bridge.followup(thread, request, "hello")["state"] == "unconfirmed"
    monkeypatch.setattr(bridge, "_reconcile", lambda *a: {"id": "w-1234", "state": "queued"})
    monkeypatch.setattr(bridge, "delivery_status", lambda _: {"receipt_state": "accepted_by_codex"})
    assert bridge.request_status(request)["receipt_state"] == "accepted_by_codex"
    assert bridge.followup(thread, request, "hello")["id"] == "w-1234"
    assert len(calls) == 1


def test_stopped_herdr_is_recoverable_without_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "agentroute_home", lambda: tmp_path)
    monkeypatch.setattr(
        bridge,
        "_preflight",
        lambda t: {"kind": "herdr", "team": "test", "member": "worker", "recipient": t},
    )
    attempts = []

    def submit(*args):
        attempts.append(1)
        if len(attempts) == 1:
            raise bridge.typer.BadParameter("Target is not live; no message sent")
        return {"id": "herdr:test:voice-123", "state": "queued"}

    monkeypatch.setattr(bridge, "_submit", submit)
    monkeypatch.setattr(bridge, "_reconcile", lambda *a: None)
    thread = "12345678-1234-4234-8234-123456789abc"
    request = "12345678-1234-4234-8234-123456789abd"
    assert bridge.followup(thread, request, "hello")["state"] == "retryable"
    assert bridge.request_status(request)["state"] == "retryable"
    assert bridge.followup(thread, request, "hello")["state"] == "queued"
    assert bridge.followup(thread, request, "hello")["state"] == "queued"
    assert len(attempts) == 2


def test_mcp_initialize_discovery_call_and_notification(monkeypatch):
    monkeypatch.setattr(bridge, "sessions", lambda **kw: [{"id": "fixture"}])
    server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.Handler)
    server.token = "test-secret"
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    url = f"http://127.0.0.1:{server.server_port}/mcp"

    def send(data):
        request = Request(
            url, data=json.dumps(data).encode(), headers={"Authorization": "Bearer test-secret"}
        )
        return urlopen(request)

    try:
        with send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            }
        ) as response:
            assert json.load(response)["result"]["protocolVersion"] == "2025-03-26"
        with send({"jsonrpc": "2.0", "method": "notifications/initialized"}) as response:
            assert response.status == 202
        with send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) as response:
            assert {t["name"] for t in json.load(response)["result"]["tools"]} == {
                "sessions",
                "history",
                "followup",
                "receipt",
            }
        with send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "sessions", "arguments": {}},
            }
        ) as response:
            text = json.load(response)["result"]["content"][0]["text"]
            assert json.loads(text) == [{"id": "fixture"}]
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_sessions_cursor_preserves_equal_timestamps(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "codex_home", lambda: tmp_path)
    with sqlite3.connect(tmp_path / "state_5.sqlite") as db:
        db.execute(
            "create table threads (id text, title text, source text, cwd text, "
            "updated_at integer, archived integer)"
        )
        for suffix in ("a", "b", "c"):
            db.execute(
                "insert into threads values (?, ?, ?, ?, ?, ?)",
                ("12345678-1234-4234-8234-123456789ab" + suffix, "", "cli", "/", 42, 0),
            )
    first = bridge.sessions(limit=2)
    second = bridge.sessions(limit=2, cursor=first["next_cursor"])
    assert len({r["id"] for r in first["sessions"] + second["sessions"]}) == 3
    assert second["next_cursor"] is None


def test_history_paginates_past_one_megabyte(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "codex_home", lambda: tmp_path)
    thread = "12345678-1234-4234-8234-123456789abc"
    directory = tmp_path / "sessions"
    directory.mkdir()
    transcript = directory / "test.jsonl"
    records = [{"type": "session_meta", "payload": {"id": thread}}]
    records += [
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": str(i) + "x" * 4000}],
            },
        }
        for i in range(300)
    ]
    transcript.write_text("".join(json.dumps(r) + "\n" for r in records))
    with sqlite3.connect(tmp_path / "state_5.sqlite") as db:
        db.execute("create table threads (id text, rollout_path text)")
        db.execute("insert into threads values (?, ?)", (thread, str(transcript)))
    cursor, messages = 0, []
    while cursor is not None:
        page = bridge.history(thread, limit=17, cursor=cursor)
        messages.extend(page["messages"])
        cursor = page["next_cursor"]
    assert len(messages) == 300
    assert messages[-1]["text"].startswith("299")


def test_archived_followup_returns_unsupported(monkeypatch):
    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def request(self, method, params):
            return {"thread": {"id": params["threadId"], "archived": True}}

    monkeypatch.setattr(bridge, "RpcClient", Client)
    result = bridge._preflight("12345678-1234-4234-8234-123456789abc")
    assert result["kind"] == "unsupported"


@pytest.mark.parametrize("status", ["idle", "notLoaded"])
def test_followup_queues_loaded_and_unloaded_sessions(monkeypatch, status):
    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def request(self, method, params):
            return {"thread": {"id": params["threadId"], "status": {"type": status}}}

    monkeypatch.setattr(bridge, "RpcClient", Client)
    monkeypatch.setattr(bridge.dashboard_packet_routes, "core_member", lambda _: None)
    submitted = []
    monkeypatch.setattr(
        bridge.waits,
        "register",
        lambda *args, **kwargs: submitted.append((args, kwargs)) or {"id": "w-1234"},
    )
    monkeypatch.setattr(bridge.dashboard_actions, "queued", lambda wait: wait)
    thread = "12345678-1234-4234-8234-123456789abc"
    route = bridge._preflight(thread)
    result = bridge._submit(route, "12345678-1234-4234-8234-123456789abd", "hello")
    assert result["id"] == "w-1234"
    assert len(submitted) == 1


def test_service_generates_private_token_and_preserves_it(tmp_path):
    import plistlib

    from agentroute.session_bridge_cli import prepare_service

    path, token = prepare_service(
        "100.115.185.18", 18982, home=tmp_path, executable=tmp_path / "agentroute"
    )
    secret = token.read_text()
    assert len(secret.strip()) >= 32
    assert token.stat().st_mode & 0o777 == 0o600
    payload = plistlib.loads(path.read_bytes())
    assert payload["KeepAlive"] and "100.115.185.18" in payload["ProgramArguments"]
    assert secret.strip() not in str(payload)
    prepare_service("100.115.185.18", 18982, home=tmp_path, executable=tmp_path / "agentroute")
    assert token.read_text() == secret


def test_bridge_restart_recovers_fired_waits(tmp_path, monkeypatch):
    import sys

    token = tmp_path / "token"
    token.write_text("a" * 40)
    token.chmod(0o600)
    monkeypatch.setattr(sys, "argv", ["bridge", "--token-file", str(token)])
    monkeypatch.setattr(bridge.waits, "load", lambda: [{"state": "fired"}])
    monkeypatch.setattr(bridge, "agentroute_home", lambda: tmp_path)
    starts = []
    monkeypatch.setattr(bridge.waits, "ensure_daemon", lambda: starts.append("start"))

    class Server:
        def __init__(self, address, handler):
            pass

        def serve_forever(self):
            import time

            time.sleep(0.1)

        def server_close(self):
            pass

    monkeypatch.setattr(bridge, "ThreadingHTTPServer", Server)
    bridge.main()
    assert starts == ["start"]


def test_reconcile_finds_wait_by_request_id(tmp_path, monkeypatch):
    from contextlib import contextmanager

    request = "12345678-1234-4234-8234-123456789abd"
    thread = "12345678-1234-4234-8234-123456789abc"
    marker = bridge.request_identity("rakazo-owner-bridge", request)
    wait = {"id": "w-1234", "thread_id": thread, "spec": {"dashboard_request": marker}}

    @contextmanager
    def snapshot():
        yield [wait]

    monkeypatch.setattr(bridge.waits, "locked_snapshot", snapshot)
    monkeypatch.setattr(bridge.waits, "archive_path", lambda: tmp_path / "absent")
    monkeypatch.setattr(bridge.dashboard_actions, "queued", lambda w: {"id": w["id"]})
    assert bridge._reconcile({"kind": "wait", "recipient": thread}, request) == {"id": "w-1234"}
    with pytest.raises(ValueError):
        bridge._reconcile({"kind": "wait", "recipient": "wrong"}, request)


def test_reconcile_finds_herdr_ledger_by_request_id(monkeypatch):
    from contextlib import contextmanager

    request = "12345678-1234-4234-8234-123456789abd"
    thread = "12345678-1234-4234-8234-123456789abc"
    marker = bridge.request_identity("rakazo-owner-bridge", request)
    entry = {"state": "unknown", "target_thread": thread}

    @contextmanager
    def locked(team):
        yield {"messages": {"voice-" + marker: entry}}

    monkeypatch.setattr(bridge.herdr_team, "locked", locked)
    monkeypatch.setattr(bridge, "team_receipt", lambda team, mid, record: record)
    assert (
        bridge._reconcile({"kind": "herdr", "team": "test", "recipient": thread}, request) == entry
    )
    with pytest.raises(ValueError):
        bridge._reconcile({"kind": "herdr", "team": "test", "recipient": "wrong"}, request)


def test_crash_before_submit_recovers_with_same_request(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "agentroute_home", lambda: tmp_path)
    monkeypatch.setattr(bridge.waits, "load", lambda: [])
    monkeypatch.setattr(bridge, "_preflight", lambda t: {"kind": "wait", "recipient": t})
    thread = "12345678-1234-4234-8234-123456789abc"
    request = "12345678-1234-4234-8234-123456789abd"
    directory, db = bridge._ledger()
    fingerprint = bridge.hashlib.sha256(json.dumps([thread, "hello"]).encode()).hexdigest()
    db.execute(
        "INSERT INTO requests VALUES (?, ?, ?, ?)",
        (
            request,
            fingerprint,
            json.dumps({"state": "submitting", "route": {"kind": "wait", "recipient": thread}}),
            json.dumps({"thread": thread, "message": "hello"}),
        ),
    )
    db.commit()
    db.close()
    monkeypatch.setattr(bridge, "_reconcile", lambda *a: None)
    calls = []
    monkeypatch.setattr(bridge, "_submit", lambda *a: calls.append(a) or {"id": "w-1234"})
    assert bridge.recovery_tick() == 0
    assert len(calls) == 1 and calls[0][1] == request and calls[0][0]["recipient"] == thread
    assert bridge.followup(thread, request, "hello")["id"] == "w-1234"
    assert len(calls) == 1


def test_stopped_herdr_is_automatically_retried_to_exact_session(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "agentroute_home", lambda: tmp_path)
    monkeypatch.setattr(bridge.waits, "load", lambda: [])
    monkeypatch.setattr(
        bridge,
        "_preflight",
        lambda t: {"kind": "herdr", "team": "test", "member": "worker", "recipient": t},
    )
    attempts = []

    def submit(route, request, message):
        attempts.append((route["recipient"], request, message))
        if len(attempts) == 1:
            raise bridge.typer.BadParameter("Target is not live; no message sent")
        return {"id": "herdr:test:voice-123", "state": "queued"}

    monkeypatch.setattr(bridge, "_submit", submit)
    monkeypatch.setattr(bridge, "_reconcile", lambda *args: None)
    thread = "12345678-1234-4234-8234-123456789abc"
    request = "12345678-1234-4234-8234-123456789abd"
    assert bridge.followup(thread, request, "hello")["state"] == "retryable"
    assert bridge.recovery_tick() == 0
    assert attempts == [(thread, request, "hello"), (thread, request, "hello")]
    assert bridge.followup(thread, request, "hello")["state"] == "queued"
    assert len(attempts) == 2


def test_daemon_supervision_rechecks_each_tick(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "agentroute_home", lambda: tmp_path)
    monkeypatch.setattr(bridge.waits, "load", lambda: [{"state": "fired"}])
    starts = []
    monkeypatch.setattr(bridge.waits, "ensure_daemon", lambda: starts.append(1))
    assert bridge.recovery_tick() == 0
    assert bridge.recovery_tick() == 0
    assert len(starts) == 2


def test_herdr_queue_recovers_with_real_team_ledger(tmp_path, monkeypatch):
    from agentroute import herdr_team

    monkeypatch.setattr(bridge, "agentroute_home", lambda: tmp_path)
    monkeypatch.setattr(herdr_team, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(bridge.waits, "load", lambda: [])
    thread = "12345678-1234-4234-8234-123456789abc"
    request = "12345678-1234-4234-8234-123456789abd"
    team = {
        "id": "demo",
        "namespace": "markster",
        "packet": "packet",
        "item": "item",
        "core_session": "ar123",
        "tui_session": "agentroute",
        "messages": {},
        "members": {"worker": {"attempt": "a", "thread": thread}},
    }
    path = herdr_team.path_for("demo")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(team))
    monkeypatch.setattr(herdr_team, "save", lambda name, data: path.write_text(json.dumps(data)))
    active = {"live": False}
    monkeypatch.setattr(
        herdr_team,
        "own_terminal",
        lambda *_: {"state": "live", "address": "t1"} if active["live"] else None,
    )
    sent = []
    monkeypatch.setattr(herdr_team, "core", lambda *args, **kw: sent.append(args) or {"ok": True})
    monkeypatch.setattr(
        bridge,
        "_preflight",
        lambda t: {"kind": "herdr", "team": "demo", "member": "worker", "recipient": t},
    )
    monkeypatch.setattr(
        bridge,
        "team_receipt",
        lambda team, mid, record: {"id": f"herdr:{team}:{mid}", "state": record["state"]},
    )
    assert bridge.followup(thread, request, "hello")["state"] == "retryable"
    active["live"] = True
    assert bridge.recovery_tick() == 0
    assert len(sent) == 1
    entry = next(iter(json.loads(path.read_text())["messages"].values()))
    assert entry["target_thread"] == thread and entry["state"] == "submitted"
    bridge.recovery_tick()
    assert len(sent) == 1
