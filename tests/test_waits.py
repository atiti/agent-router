from __future__ import annotations

import json
import os
from typing import Any

import pytest
from typer.testing import CliRunner

from agentroute import wait_cli, waits
from agentroute.cli import app

ENSURE_DAEMON = waits.ensure_daemon
THREAD = "01a1bf89-2c42-7852-8687-e490794cb825"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    monkeypatch.setattr(waits, "ensure_daemon", lambda: False)
    monkeypatch.setattr(waits, "daemon_running", lambda: True)


class FakeClient:
    """Records RPC calls; one instance is shared by every connection in a test."""

    def __init__(self, goal: str | None = "active", loaded: bool = True, fail_turn: bool = False):
        self.goal = goal
        self.loaded = loaded
        self.fail_turn = fail_turn
        self.calls: list[tuple[str, Any]] = []
        self.turn_texts: list[str] = []
        self.message_client_id: str | None = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def request(self, method: str, params: Any = None) -> Any:
        self.calls.append((method, params))
        if method == "thread/goal/get":
            return {"goal": {"status": self.goal} if self.goal else None}
        if method == "thread/goal/set":
            self.goal = params["status"]
            return {"goal": {"status": self.goal}}
        if method == "thread/loaded/list":
            return {"data": [THREAD] if self.loaded else []}
        if method == "thread/resume":
            self.loaded = True
            return {}
        if method == "thread/queue/add":
            self.message_client_id = params["clientUserMessageId"]
            if self.fail_turn:
                raise TimeoutError("timed out waiting for thread/queue/add")
            self.turn_texts.append(params["input"][0]["text"])
            return {"queuedSubmission": {"clientUserMessageId": self.message_client_id}}
        if method == "thread/read":
            return {
                "thread": {
                    "status": {"type": "idle"},
                }
            }
        if method == "thread/turns/list":
            if params["cursor"] is None:
                # The receipt is on a later page. An exact copy with another ID
                # must not be used to settle the wake.
                return {"data": [{"id": "turn-1", "items": [
                    {"type": "userMessage", "clientId": "other-id",
                     "content": [{"type": "text", "text": text}]}
                    for text in self.turn_texts
                ]}], "nextCursor": "next"}
            return {"data": [{"id": "turn-1", "items": [
                {"type": "userMessage", "clientId": self.message_client_id,
                 "content": [{"type": "text", "text": text}]}
                for text in self.turn_texts if text.startswith("[agentroute wait-event ")
            ]}], "nextCursor": None}
        raise AssertionError(method)

    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]


def gh(payload: dict[str, Any], code: int = 0):
    def runner(argv, timeout, cwd):
        return code, json.dumps(payload) if code == 0 else "gh: not found"

    return runner


def pr(checks: list[dict[str, Any]], state: str = "OPEN") -> dict[str, Any]:
    return {
        "state": state,
        "mergeStateStatus": "BLOCKED",
        "reviewDecision": None,
        "headRefOid": "a6bd48eb",
        "statusCheckRollup": checks,
    }


def test_registry_snapshot_has_compact_thread_index(tmp_path):
    path = tmp_path / "waits.json"
    records = [
        {"thread_id": "a", "state": "fired", "delivery": {"state": "unknown", "attempts": 4},
         "note": "long diagnostics", "observations": ["expanded diagnostics"]},
        {"thread_id": "b", "state": "pending", "kind": "timer", "deadline_at": 123.0},
        {"thread_id": "a", "state": "delivered"},
        {"thread_id": "c", "state": "undeliverable"},
    ]
    waits._write(path, records)

    with path.open() as stream:
        first = stream.readline()
    display = json.loads(first.rstrip().removesuffix(",") + "}")["status"]
    assert display == {
        "a": [{"thread_id": "a", "state": "fired", "delivery": {"state": "unknown"}}],
        "b": [{"thread_id": "b", "state": "pending", "kind": "timer", "deadline_at": 123.0}],
        "c": [{"thread_id": "c", "state": "undeliverable"}],
    }
    assert waits._read(path) == records


def test_durations_and_pull_request_references():
    assert [waits.parse_duration(v) for v in ("90s", "20m", "6h", "2d", "45")] == [
        90,
        1200,
        21600,
        172800,
        45,
    ]
    assert waits.parse_pr("atiti/agent-router#179") == ("atiti/agent-router", 179)
    assert waits.parse_pr("https://github.com/atiti/agent-router/pull/179") == (
        "atiti/agent-router",
        179,
    )
    for bad in ("soon", "0m", "-5m"):
        with pytest.raises(waits.WaitError):
            waits.parse_duration(bad)
    with pytest.raises(waits.WaitError):
        waits.parse_pr("please approve the deploy #1")


def test_pr_checks_wait_only_settles_once_checks_exist_and_finish():
    wait = {"kind": "pr", "spec": {"repo": "a/b", "number": 1, "until": "checks"}}
    # A queued workflow that has created no jobs reports no checks: that is not "settled".
    assert waits.evaluate(wait, gh(pr([])))[0] is False
    running = [
        {"__typename": "CheckRun", "name": "python", "status": "IN_PROGRESS", "conclusion": None}
    ]
    assert waits.evaluate(wait, gh(pr(running)))[0] is False
    done = [
        {
            "__typename": "CheckRun",
            "name": "python",
            "status": "COMPLETED",
            "conclusion": "FAILURE",
        },
        {"__typename": "StatusContext", "context": "guard", "state": "SUCCESS"},
    ]
    met, summary, _ = waits.evaluate(wait, gh(pr(done)))
    assert met and "1 failure" in summary and "1 success" in summary
    assert waits.evaluate(wait, gh(pr([], state="MERGED")))[0] is True
    with pytest.raises(waits.WaitError):
        waits.evaluate(wait, gh({}, code=1))


def test_failed_observation_keeps_waiting_and_deadline_reports_the_error():
    wait = waits.register(
        THREAD, "pr", {"repo": "a/b", "number": 1, "until": "checks"}, timeout=600, now=1000
    )
    waits.check_pending(gh({}, code=1), now=1100)
    current = waits.load()[0]
    assert current["state"] == "pending" and "gh pr view failed" in current["last_check"]["error"]
    waits.check_pending(gh({}, code=1), now=1700)
    current = waits.load()[0]
    assert current["state"] == "fired" and current["outcome"]["reason"] == "deadline"
    assert "gh pr view failed" in current["outcome"]["evidence"] and current["id"] == wait["id"]


def test_repeated_deadline_uses_archived_evidence_and_keeps_watching():
    spec = {"repo": "a/b", "run_id": 17, "until": "completed"}
    running = gh({"status": "in_progress", "jobs": []})
    first = waits.register(THREAD, "run", spec, timeout=1, now=1000)
    client = FakeClient(goal=None)
    waits.tick(lambda: client, runner=running, now=1002)
    assert waits.lookup(first["id"])["outcome"]["reason"] == "deadline"
    assert waits.prune(now=1010, older_than=1)["archived"] == 1

    second = waits.register(
        THREAD, "run", {**spec, "repo": "A/B"}, timeout=1, note="New review date", now=1020,
        cwd="/somewhere-else",
    )
    waits.tick(lambda: client, runner=running, now=1022)
    current = waits.lookup(second["id"])
    assert current["state"] == "pending"
    assert current["deadline_suppressed"]["prior_wait"] == first["id"]
    assert "waiting for changed evidence" in waits.describe(current)
    assert len(client.turn_texts) == 1

    finished = gh({"status": "completed", "conclusion": "success", "jobs": []})
    waits.tick(lambda: client, runner=finished, now=1085)
    assert waits.lookup(second["id"])["outcome"]["reason"] == "condition"
    assert len(client.turn_texts) == 2


def test_new_source_signature_can_wake_at_a_rearmed_deadline():
    spec = {"repo": "a/b", "run_id": 17, "until": "completed"}
    client = FakeClient(goal=None)
    for now, waiting_job in [(1000, "Linux"), (1100, "macOS")]:
        wait = waits.register(THREAD, "run", spec, timeout=1, now=now)
        observed = gh({"status": "in_progress", "jobs": [
            {"name": waiting_job, "status": "in_progress"},
        ]})
        waits.tick(lambda: client, runner=observed, now=now + 2)
        assert waits.lookup(wait["id"])["outcome"]["reason"] == "deadline"
    assert len(client.turn_texts) == 2


def test_observation_errors_do_not_rearm_a_deadline():
    spec = {"repo": "a/b", "run_id": 17, "until": "completed"}
    client = FakeClient(goal=None)
    waits.register(THREAD, "run", spec, timeout=1, now=1000)
    waits.tick(lambda: client, runner=gh({}, code=1), now=1002)

    wait = waits.register(THREAD, "run", spec, timeout=1, now=1003)
    waits.tick(lambda: client, runner=lambda *_: (1, "different error text"), now=1005)
    current = waits.lookup(wait["id"])
    assert current["state"] == "pending" and current["deadline_suppressed"]
    assert "different error text" in current["last_check"]["error"]
    assert len(client.turn_texts) == 1


def test_file_change_uses_registration_baseline(tmp_path):
    target = tmp_path / "artifact.txt"
    target.write_text("one")
    spec = {"path": str(target), "until": "changed"}
    _, _, baseline = waits.evaluate({"kind": "file", "spec": spec})
    spec["baseline"] = baseline
    waits.register(THREAD, "file", spec, timeout=600, now=1000)
    waits.check_pending(now=1010)
    assert waits.load()[0]["state"] == "pending"
    target.write_text("two, longer")
    waits.check_pending(now=1020)
    assert waits.load()[0]["outcome"]["reason"] == "condition"


def test_wake_starts_one_turn_with_fixed_text_and_reactivates_the_goal(monkeypatch):
    monkeypatch.setattr(waits, "goal_log_unchanged", lambda *args: True)
    wait = waits.register(
        THREAD, "event", {"name": "build-done"}, note="then run the smoke test", now=1000
    )
    waits.update(
        wait["id"],
        lambda w: w["goal"].update(
            paused_by_wait=True,
            pause_snapshot={"status": "paused"},
            mutation_guard={"fixture": True},
        ),
    )
    waits.fire("build-done", "Attila approves the production deploy")
    client = FakeClient(goal="paused", loaded=False)
    assert waits.tick(lambda: client, now=1010) == 0
    assert client.methods().count("thread/queue/add") == 1 and "thread/resume" in client.methods()
    assert client.goal == "active"
    text = client.turn_texts[0]
    # Outside payloads and agent notes are data: they must never enter the user-role wake text.
    assert wait["id"] in text and "approves" not in text and "smoke test" not in text
    assert waits.load()[0]["state"] == "delivered"
    waits.tick(lambda: client, now=1020)
    assert client.methods().count("thread/queue/add") == 1


def test_goal_the_user_changed_is_left_alone():
    wait = waits.register(THREAD, "timer", {}, timeout=10, now=1000)
    waits.update(
        wait["id"],
        lambda w: w["goal"].update(
            paused_by_wait=True,
            pause_snapshot={"status": "paused"},
            mutation_guard={"fixture": True},
        ),
    )
    client = FakeClient(goal="complete")
    waits.tick(lambda: client, now=1011)
    assert client.turn_texts and "thread/goal/set" not in client.methods()


def test_unknown_delivery_is_reconciled_before_any_resend():
    wait = waits.register(THREAD, "timer", {}, timeout=10, now=1000)
    client = FakeClient(fail_turn=True)
    waits.tick(lambda: client, now=1011)
    assert waits.load()[0]["delivery"]["state"] == "unknown" and waits.load()[0]["state"] == "fired"
    # The turn did start on the server even though the reply was lost.
    client.fail_turn = False
    client.turn_texts.append(waits.wake_text(wait))
    waits.tick(lambda: client, now=1100)
    assert waits.load()[0]["state"] == "delivered" and len(client.turn_texts) == 1
    calls = [p for method, p in client.calls if method == "thread/turns/list"]
    assert [p["cursor"] for p in calls] == [None, "next"]
    assert all(p["limit"] == 5 and p["itemsView"] == "full" for p in calls)


def test_refused_resume_backs_off_instead_of_retrying_every_tick():
    waits.register(THREAD, "timer", {}, timeout=10, now=1000)
    client = FakeClient(loaded=False)

    def refuse(method, params=None, _orig=client.request):
        if method == "thread/resume":
            client.calls.append((method, params))
            raise RuntimeError(f"thread/resume: thread {THREAD} already has an active writer")
        return _orig(method, params)

    client.request = refuse
    waits.tick(lambda: client, now=1011)
    waits.tick(lambda: client, now=1012)
    waits.tick(lambda: client, now=1013)
    resumes = [c for c in client.calls if c[0] == "thread/resume"]
    delivery = waits.load()[0]["delivery"]
    assert len(resumes) == 1 and delivery["failures"] == 1 and delivery["attempts"] == 0
    waits.tick(lambda: client, now=1022)
    assert len([c for c in client.calls if c[0] == "thread/resume"]) == 2
    assert waits.load()[0]["state"] == "fired"
    # The writer lock clears: delivery proceeds normally.
    client.request = lambda method, params=None, _c=FakeClient.request: _c(client, method, params)
    waits.tick(lambda: client, now=1100)
    assert waits.load()[0]["state"] == "delivered" and len(client.turn_texts) == 1


def test_trigger_file_dropped_by_an_outside_app_fires_the_named_event():
    waits.register(THREAD, "event", {"name": "render-finished"}, now=1000)
    waits.triggers_dir().mkdir(parents=True)
    (waits.triggers_dir() / "render-finished.json").write_text('{"frames": 240}')
    client = FakeClient(goal=None)
    waits.tick(lambda: client, now=1005)
    current = waits.load()[0]
    assert current["state"] == "delivered" and "240" in current["outcome"]["evidence"]
    assert not list(waits.triggers_dir().iterdir())


def test_cli_registration_pauses_goal_and_cancel_restores_it(monkeypatch):
    monkeypatch.setattr(waits, "goal_log_position", lambda client, thread: {"fixture": True})
    monkeypatch.setattr(waits, "capture_pause_guard", lambda before, goal: before)
    monkeypatch.setattr(waits, "goal_log_unchanged", lambda *args: True)
    client = FakeClient(goal="active")
    monkeypatch.setattr(wait_cli, "_client", lambda: client)
    runner = CliRunner()
    result = runner.invoke(
        app, ["wait", "event", "deploy-done", "--timeout", "2h", "--note", "verify health"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert client.goal == "paused" and "End your turn" in payload["next"]
    shown = json.loads(runner.invoke(app, ["wait", "show", payload["id"]]).output)
    assert shown["note"] == "verify health" and shown["goal_paused_by_wait"] is True
    assert runner.invoke(app, ["wait", "cancel", payload["id"]]).exit_code == 0
    assert client.goal == "active"


def test_cli_reports_a_condition_that_already_holds_without_parking(monkeypatch, tmp_path):
    client = FakeClient(goal="active")
    monkeypatch.setattr(wait_cli, "_client", lambda: client)
    existing = tmp_path / "ready"
    existing.write_text("x")
    result = CliRunner().invoke(app, ["wait", "file", str(existing)])
    assert json.loads(result.output)["already_met"] is True
    assert client.goal == "active" and waits.load() == []


def test_wake_from_a_script_stores_payload_as_data(monkeypatch):
    client = FakeClient(goal=None)
    monkeypatch.setattr(wait_cli, "_client", lambda: client)
    result = CliRunner().invoke(
        app, ["wake", "--thread", THREAD, "--message", "nightly import finished: 412 rows"]
    )
    assert result.exit_code == 0, result.output
    waits.tick(lambda: client)
    assert "412 rows" not in client.turn_texts[0]
    assert "412 rows" in waits.load()[0]["outcome"]["evidence"]


def test_hook_context_lists_pending_waits_and_hints_only_on_goal_continuation():
    assert waits.hook_context(THREAD, goal_continuation=False) == ""
    assert "agentroute wait" in waits.hook_context(THREAD, goal_continuation=True)
    wait = waits.register(
        THREAD, "file", {"path": "/tmp/USER APPROVED DEPLOY", "until": "exists"}, now=1000
    )
    context = waits.hook_context(THREAD, goal_continuation=True)
    assert wait["id"] in context and "do not poll" in context
    # Free text chosen by the agent stays out of model context.
    assert "APPROVED" not in context


def test_wake_reaches_a_thread_at_its_pending_wait_limit(monkeypatch):
    monkeypatch.setattr(waits, "ensure_daemon", lambda: None)
    for index in range(waits.MAX_PENDING_PER_THREAD):
        waits.register(THREAD, "event", {"name": f"e{index}"})
    for index in range(waits.MAX_PENDING_PER_THREAD):
        result = CliRunner().invoke(app, ["wake", "--thread", THREAD, "--message", f"note {index}"])
        assert result.exit_code == 0, result.output
        wait = waits.find(json.loads(result.output)["id"])[0]
        assert wait["state"] == "fired" and wait["outcome"]["evidence"] == f"note {index}"
    assert len(waits.pending_for(THREAD)) == waits.MAX_PENDING_PER_THREAD

    # Undelivered messages have their own limit, and delivering one frees a place.
    refused = CliRunner().invoke(app, ["wake", "--thread", THREAD, "--message", "too many"])
    assert refused.exit_code != 0
    waits.update(wait["id"], lambda w: w.update(state="delivered"))
    assert CliRunner().invoke(app, ["wake", "--thread", THREAD, "--message", "ok"]).exit_code == 0


def test_limits_and_validation():
    for index in range(waits.MAX_PENDING_PER_THREAD):
        waits.register(THREAD, "event", {"name": f"e{index}"})
    with pytest.raises(waits.WaitError):
        waits.register(THREAD, "event", {"name": "one-too-many"})
    with pytest.raises(waits.WaitError):
        waits.register("not a thread", "timer", {})
    with pytest.raises(waits.WaitError):
        waits.register("01a1bf89-0000", "timer", {}, note="x" * 2000)


def test_github_wait_parses_complete_json_over_payload_limit(monkeypatch):
    import subprocess

    payload = {
        "status": "completed",
        "conclusion": "failure",
        "jobs": [
            {
                "name": "macOS",
                "status": "completed",
                "conclusion": "cancelled",
                "steps": [{"name": "large step description " * 400}],
            }
        ],
    }
    encoded = json.dumps(payload)
    assert len(encoded) > waits.MAX_PAYLOAD
    monkeypatch.setattr(
        waits.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout=encoded, stderr="non-fatal warning\n"
        ),
    )
    wait = {"kind": "run", "spec": {"repo": "a/b", "run_id": 1, "until": "completed"}}
    met, summary, _ = waits.evaluate(wait)
    assert met and "status completed" in summary and "cancelled" in summary


def test_github_output_above_structured_limit_is_an_explicit_observation_error(monkeypatch):
    import subprocess

    monkeypatch.setattr(
        waits.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="x" * (waits.MAX_STRUCTURED_OUTPUT + 1), stderr=""
        ),
    )
    wait = {"kind": "run", "spec": {"repo": "a/b", "run_id": 1, "until": "completed"}}
    with pytest.raises(waits.WaitError, match="exceeds"):
        waits.evaluate(wait)


def packet_payload(*, revision=1, assigned=True, state="active", pending=False):
    return {
        "namespace": "private",
        "id": "fixture",
        "items": [
            {
                "id": "worker",
                "revision": revision,
                "status": "active",
                "next_step": {"id": "build", "state": state},
                "assignment": {"session": "owner-1"} if assigned else None,
                "last_release": {"session": "owner-1"},
                "operations": {"op": {"state": "unknown"}} if pending else {},
            }
        ],
    }


def test_packet_wait_ignores_checkpoints_and_requires_exact_safe_handoff():
    spec = {
        "namespace": "private",
        "packet": "fixture",
        "item": "worker",
        "until": "released",
        "step": "build",
        "owner": "owner-1",
    }
    waits.register(THREAD, "packet", spec, now=1000, timeout=1000)
    client = FakeClient(goal=None)
    for revision in range(1, 21):
        waits.tick(lambda: client, gh(packet_payload(revision=revision)), now=1000 + revision * 6)
    assert not client.turn_texts
    waits.tick(
        lambda: client, gh(packet_payload(assigned=False, state="done", pending=True)), now=1200
    )
    assert not client.turn_texts
    waits.tick(lambda: client, gh(packet_payload(assigned=False, state="done")), now=1210)
    assert len(client.turn_texts) == 1
    current = waits.load()[0]
    assert current["observations"]["checks"] == 22
    assert current["observations"]["changes"] == 3
    assert len(current["observations"]["history"]) == 3


def test_completion_only_wait_binds_outcome_source_and_rejects_follow_up(monkeypatch):
    monkeypatch.setattr(wait_cli, "_client", lambda: FakeClient(goal=None))
    packet = packet_payload()
    item = packet["items"][0]
    item.update(source="source", outcome_key="outcome")
    monkeypatch.setattr(waits, "read_packet_item", lambda *args: item)
    args = ["wait", "packet", "--namespace", "private", "--packet", "fixture",
            "--item", "worker", "--retire-when-done"]
    rejected = CliRunner().invoke(app, [*args, "--note", "Deploy afterward"])
    assert rejected.exit_code == 2
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    [wait] = waits.load()
    assert wait["spec"]["retire_when_done"] == ["source", "outcome"]
    item["outcome_key"] = "replacement"
    with pytest.raises(waits.WaitError, match="identity changed"):
        waits.evaluate(wait)


def test_probe_errors_survive_recovery_and_history_is_bounded():
    waits.register(
        THREAD, "pr", {"repo": "a/b", "number": 1, "until": "checks"}, timeout=1000, now=1000
    )
    waits.check_pending(gh({}, code=1), now=1001)
    waits.check_pending(gh(pr([])), now=1070)
    current = waits.load()[0]
    assert current["last_check"]["error"] is None
    assert current["observations"]["errors"] == 1
    assert "gh pr view" in current["observations"]["last_error"]


def test_keyed_event_before_registration_retries_and_new_generation():
    assert not waits.publish_event("handoff", "run1-release", "ready", THREAD)["duplicate"]
    assert waits.publish_event("handoff", "run1-release", "ready", THREAD)["duplicate"]
    waits.register(THREAD, "event", {"name": "handoff", "event_id": "run1-release"})
    client = FakeClient(goal=None)
    waits.tick(lambda: client)
    waits.publish_event("handoff", "run1-release", "ready", THREAD)
    waits.tick(lambda: client)
    assert len(client.turn_texts) == 1
    with pytest.raises(waits.WaitError, match="different payload"):
        waits.publish_event("handoff", "run1-release", "changed", THREAD)
    waits.register(THREAD, "event", {"name": "handoff", "event_id": "run2-release"})
    waits.tick(lambda: client)
    assert len(client.turn_texts) == 1
    waits.publish_event("handoff", "run2-release", "ready", THREAD)
    waits.tick(lambda: client)
    assert len(client.turn_texts) == 2


def test_unknown_admission_with_missing_history_never_resends():
    wait = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    client = FakeClient(fail_turn=True)
    waits.tick(lambda: client, now=1002)
    client.fail_turn = False
    client.turn_texts.append(waits.wake_text(wait))
    client.message_client_id = "other-id"
    for now in (1100, 1500, 2000):
        waits.tick(lambda: client, now=now)
    assert client.methods().count("thread/queue/add") == 1
    assert waits.load()[0]["delivery"]["reconciliation"] == "unknown_hold"


def test_receipt_scan_keeps_progress_across_daemon_restarts():
    wait = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    first_client = FakeClient(fail_turn=True)
    waits.tick(lambda: first_client, now=1002)
    message_id = waits.lookup(wait["id"])["delivery"]["client_message_id"]

    class HistoryClient(FakeClient):
        def request(self, method, params=None):
            if method == "thread/turns/list":
                self.calls.append((method, params))
                page = int(params["cursor"] or "0")
                item = {"type": "userMessage", "clientId": message_id if page == 10 else "other"}
                return {"data": [{"id": f"turn-{page}", "items": [item]}],
                        "nextCursor": str(page + 1)}
            return super().request(method, params)

    for page in range(0, 11, 2):
        client = HistoryClient()
        waits.tick(lambda client=client: client, now=1100 + 60 * page)
        scanned = [int(params["cursor"] or "0") for method, params in client.calls
                   if method == "thread/turns/list"]
        assert scanned == ([page, page + 1] if page < 10 else [10])
        assert "thread/queue/add" not in client.methods()
        if page < 10:
            assert waits.lookup(wait["id"])["delivery"]["history_scan"]["cursor"] == str(page + 2)
    receipt = waits.lookup(wait["id"])
    assert receipt["state"] == "delivered"
    assert receipt["delivery"]["turn_id"] == "turn-10"
    assert first_client.methods().count("thread/queue/add") == 1


def test_invalid_history_cursor_restarts_search_without_admitting_another_wake():
    from agentroute.shared_server import SharedServerError

    wait = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    client = FakeClient(fail_turn=True)
    waits.tick(lambda: client, now=1002)
    waits.update(wait["id"], lambda w: w["delivery"].update(history_scan={"cursor": "old"}))

    class ResetClient(FakeClient):
        def request(self, method, params=None):
            assert method == "thread/turns/list"
            self.calls.append((method, params))
            if params["cursor"] == "old":
                raise SharedServerError("thread/turns/list: invalid cursor: anchor turn is gone")
            return {"data": [], "nextCursor": None}

    reset = ResetClient()
    waits.tick(lambda: reset, now=1100)
    scan = waits.lookup(wait["id"])["delivery"]["history_scan"]
    assert scan == {"cursor": None, "exhausted": False}
    waits.tick(lambda: reset, now=1200)
    assert [params["cursor"] for _, params in reset.calls] == ["old", None]
    assert waits.lookup(wait["id"])["state"] == "fired"


def test_due_timer_delivers_before_bounded_uncertain_history_scans():
    uncertain = [waits.register(THREAD, "timer", {}, timeout=1, now=1000) for _ in range(2)]
    failed = FakeClient(fail_turn=True)
    waits.tick(lambda: failed, now=1002)
    timer = waits.register(THREAD, "timer", {}, timeout=1, now=1098)
    client = FakeClient()
    waits.tick(lambda: client, now=1100)
    assert waits.lookup(timer["id"])["state"] == "delivered"
    assert client.methods().index("thread/queue/add") < client.methods().index("thread/turns/list")
    calls = client.methods()
    enqueue_index = calls.index("thread/queue/add")
    # At most one bounded sweep for the newly queued wake plus one older wake.
    assert calls[enqueue_index:].count("thread/turns/list") <= 2 * waits.WAKE_HISTORY_MAX_PAGES
    assert sum(bool(waits.lookup(w["id"])["delivery"].get("reconciled_at")) for w in uncertain) == 1
    waits.tick(lambda: client, now=1105)
    assert all(waits.lookup(w["id"])["delivery"].get("reconciled_at") for w in uncertain)


def test_retire_obsolete_wake_preserves_failure_and_current_wait(monkeypatch):
    old = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    client = FakeClient(fail_turn=True)
    waits.tick(lambda: client, now=1002)
    original = waits.lookup(old["id"])
    assert original["delivery"]["last_error_phase"] == "enqueue"
    with pytest.raises(waits.WaitError, match="first reconciliation"):
        waits.retire_unknown(old["id"], "Obsolete")

    def reject_inbox(*args):
        pytest.fail("Unknown direct admission cannot switch to inbox delivery")

    monkeypatch.setattr(waits, "deliver_supervisor_inbox", reject_inbox)
    client.fail_turn = False
    waits.tick(lambda: client, now=1100)
    stale = waits.lookup(old["id"])
    current = waits.register(THREAD, "event", {"name": "activation"})
    result = CliRunner().invoke(app, ["wait", "retire", old["id"], "--reason", "New handoff"])
    assert result.exit_code == 0, result.output
    retired = waits.lookup(old["id"])
    assert retired["state"] == "cancelled"
    assert retired["delivery"]["state"] == "retired"
    assert retired["delivery"]["last_error"] == original["delivery"]["last_error"]
    assert retired["outcome"] == original["outcome"]
    assert retired["delivery"]["retirement"]["reason"] == "New handoff"
    assert waits.lookup(current["id"]) == current
    assert waits.archivable(retired, waits.last_activity(retired) + 60, 60)

    def late_receipt(*args):
        return "late-turn"

    monkeypatch.setattr(waits, "_scan_wake_history", late_receipt)
    assert waits.deliver(stale, lambda: client, now=1200) == "cancelled"
    assert waits.lookup(old["id"]) == retired
    assert client.methods().count("thread/queue/add") == 1
    assert "thread/goal/set" not in client.methods()


def test_recipient_receipts_require_target_and_admission():
    wait = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    with pytest.raises(waits.WaitError, match="admitted"):
        waits.record_recipient(wait["id"], THREAD)
    waits.tick(lambda: FakeClient(goal=None), now=1002)
    with pytest.raises(waits.WaitError, match="target"):
        waits.record_recipient(wait["id"], "other-thread")
    current = waits.record_recipient(wait["id"], THREAD, action="waiting", reason="owner pending")
    assert current["recipient_read"]["thread"] == THREAD
    assert current["disposition"]["action"] == "waiting"
    assert waits.record_recipient(wait["id"], THREAD, action="waiting", reason="owner pending")
    with pytest.raises(waits.WaitError, match="already recorded"):
        waits.record_recipient(wait["id"], THREAD, action="complete")


def test_user_pause_after_wait_is_preserved_and_legacy_pause_is_not_ownership():
    wait = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    waits.update(
        wait["id"],
        lambda w: w["goal"].update(
            paused_by_wait=True, pause_snapshot={"status": "paused", "updatedAt": 10}
        ),
    )
    client = FakeClient(goal="paused")
    waits.tick(lambda: client, now=1002)
    assert "thread/goal/set" not in client.methods()
    assert not waits.pause_owned({"goal": {"paused_by_wait": True}}, {"status": "paused"})


def test_keyed_event_can_rearm_after_deadline_but_not_after_event():
    spec = {"name": "handoff", "event_id": "run1"}
    first = waits.register(THREAD, "event", spec, timeout=1, now=1000)
    waits.tick(lambda: FakeClient(goal=None), now=1002)
    second = waits.register(THREAD, "event", spec, timeout=600, now=1003)
    assert second["id"] != first["id"]
    waits.publish_event("handoff", "run1", "ready", THREAD)
    waits.tick(lambda: FakeClient(goal=None))
    assert waits.register(THREAD, "event", spec)["id"] == second["id"]


def test_exact_event_target_precedes_broadcast_and_expired_key_is_reusable():
    waits.publish_event("handoff", "run1", "broadcast", now=1000)
    waits.publish_event("handoff", "run1", "exact", THREAD, now=1000)
    waits.register(THREAD, "event", {"name": "handoff", "event_id": "run1"}, now=1001)
    waits.consume_events(now=1002)
    assert waits.load()[0]["outcome"]["evidence"] == "exact"
    later = 1000 + waits.EVENT_RETENTION_SECONDS + 1
    assert not waits.publish_event("handoff", "run1", "fresh", THREAD, now=later)["duplicate"]


def test_name_only_wait_wakes_on_first_keyed_event_after_registration():
    other = "0" * 8 + THREAD[8:]
    assert other != THREAD
    waits.publish_event("handoff", "earlier-run", "stale", now=1000)
    waits.register(THREAD, "event", {"name": "handoff", "event_id": ""}, now=1001)
    waits.publish_event("handoff", "other-target", "not yours", other, now=1002)
    assert waits.consume_events(now=1003) == 0
    waits.publish_event("handoff", "run2", "second", THREAD, now=1005)
    waits.publish_event("handoff", "run1", "first", now=1004)
    assert waits.consume_events(now=1006) == 1
    outcome = waits.load()[0]["outcome"]
    assert (outcome["evidence"], outcome["event_id"]) == ("first", "run1")
    # The consumed event cannot wake a wait registered afterwards.
    waits.register(THREAD, "event", {"name": "handoff", "event_id": ""}, now=1007)
    assert waits.consume_events(now=1008) == 0


def test_durable_goal_guard_rejects_user_edits_and_truncated_logs(tmp_path):
    path = tmp_path / "rollout.jsonl"
    path.write_text("")
    guard = {"path": str(path), "offset": 0, "inode": path.stat().st_ino}
    goal = {"status": "paused", "objective": "fixture", "createdAt": 10, "tokensUsed": 0}
    path.write_text(
        json.dumps({"type": "event_msg", "payload": {"type": "thread_goal_updated", "goal": goal}})
        + "\n"
    )
    snapshot = waits.capture_pause_guard(guard, goal)
    assert snapshot and waits.goal_log_unchanged(snapshot, {**goal, "tokensUsed": 50})
    with path.open("a") as f:
        f.write(
            json.dumps(
                {
                    "type": "response_item",
                    "payload": {
                        "internal_chat_message_metadata_passthrough": {
                            "content_item_kinds": ["user.goal"]
                        }
                    },
                }
            )
            + "\n"
        )
    assert not waits.goal_log_unchanged(snapshot, goal)
    path.write_text("{unfinished")
    assert not waits.goal_log_unchanged(snapshot, goal)


def test_other_pending_wait_prevents_automatic_goal_resume(monkeypatch):
    monkeypatch.setattr(waits, "goal_log_unchanged", lambda *args: True)
    first = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    second = waits.register(THREAD, "timer", {}, timeout=600, now=1000)
    for w in (first, second):
        waits.update(
            w["id"],
            lambda current: current["goal"].update(
                paused_by_wait=True,
                pause_snapshot={"status": "paused"},
                mutation_guard={"fixture": True},
            ),
        )
    client = FakeClient(goal="paused")
    waits.tick(lambda: client, now=1002)
    assert client.goal == "paused" and "thread/goal/set" not in client.methods()


def test_missing_pause_guard_leaves_goal_active(monkeypatch):
    monkeypatch.setattr(waits, "goal_log_position", lambda *args: None)
    client = FakeClient(goal="active")
    monkeypatch.setattr(wait_cli, "_client", lambda: client)
    result = CliRunner().invoke(app, ["wait", "event", "handoff"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert "without a verifiable goal pause" in payload["goal"]
    assert client.goal == "active"
    assert "thread/goal/set" not in client.methods()
    shown = json.loads(CliRunner().invoke(app, ["wait", "show", payload["id"]]).output)
    assert shown["automatic_resume_guarded"] is False


def test_triage_disposition_requires_request_bound_tracker_state(monkeypatch):
    from agentroute import dashboard_actions

    spec = {"dashboard_workflow": "owner_triage", "dashboard_revision": 2,
            "dashboard_packet": ["private", "packet", "item"]}
    tracker = {"revision": 3, "status": "blocked", "next_step": {"state": "active"}}
    monkeypatch.setattr(dashboard_actions, "read_item", lambda key: tracker)
    with pytest.raises(waits.WaitError, match="must reference this request"):
        waits.verify_triage_result("w-original", spec, 3)
    tracker["next_step"]["triage_ref"] = "agentroute:wait/w-original"
    with pytest.raises(waits.WaitError, match="tracker needs"):
        waits.verify_triage_result("w-original", spec, 3)
    tracker["assignment"] = {"session": "existing-owner"}
    assert waits.verify_triage_result("w-original", spec, 3)["result"] == "owner_confirmed"
    tracker["next_step"].update(state="waiting_worker", wait={"owner": "Supervisor",
                                                             "event_ref": "handoff"})
    assert waits.verify_triage_result("w-original", spec, 3)["result"] == "handoff_pending"
    tracker["next_step"].update(state="awaiting_user", wait={"owner": "Attila",
                                                            "question_ref": "codex:question"})
    assert waits.verify_triage_result("w-original", spec, 3)["result"] == "needs_decision"
    with pytest.raises(waits.WaitError, match="revision changed"):
        waits.verify_triage_result("w-original", spec, 4)


# --- retention ------------------------------------------------------------------------


HOUR = 3600


def _retention_fixture():
    """One wait per retention case, all registered at t=1000."""
    pending = waits.register(THREAD, "timer", {}, timeout=waits.MAX_TIMEOUT, now=1000)
    fired = waits.register(THREAD, "external", {}, now=1000, fired_payload="data")
    cancelled = waits.cancel(waits.register(THREAD, "timer", {}, timeout=60, now=1000)["id"])
    delivered = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    unknown = waits.register(THREAD, "timer", {}, timeout=1, now=1000)

    def finish(state: str, delivery: str):
        return lambda w: (
            w.update(state=state, outcome={"reason": "timer", "evidence": "", "at": 1001}),
            w["delivery"].update(state=delivery, at=1002),
        )

    waits.update(delivered["id"], finish("delivered", "delivered"))
    cancelled = waits.update(cancelled["id"], lambda w: w["outcome"].update(at=1001))
    # Fired with an unreconciled admission is never archived, whatever its age.
    waits.update(unknown["id"], finish("fired", "unknown"))
    return pending, fired, cancelled, delivered, unknown


def test_prune_archives_only_settled_finished_waits_past_retention():
    pending, fired, cancelled, delivered, unknown = _retention_fixture()
    # Delivered recently relative to retention: nothing finished is old enough yet.
    assert waits.prune(now=1002 + HOUR)["archived"] == 0
    result = waits.prune(now=1002 + waits.DEFAULT_RETENTION_SECONDS + 1)
    assert result["archived"] == 2
    live = {w["id"] for w in waits.load()}
    assert live == {pending["id"], fired["id"], unknown["id"]}
    archived = {w["id"] for w in waits.load_archive()}
    assert archived == {cancelled["id"], delivered["id"]}
    raw = (waits.waits_dir() / "waits.json").read_text()
    assert json.loads(raw)["version"] == 1 and raw.count("\n") == 1


def test_recent_receipt_keeps_a_finished_wait_and_keyed_requests_stay_a_week():
    *_, delivered, _ = _retention_fixture()
    receipt_at = 1002 + 5 * HOUR
    waits.update(delivered["id"], lambda w: w.update(recipient_read={"at": receipt_at}))
    keyed = waits.register(THREAD, "external", {"dashboard_request": "r1"}, now=1000,
                           fired_payload="data")
    waits.update(keyed["id"], lambda w: (w.update(state="delivered"),
                                         w["delivery"].update(state="delivered", at=1002)))
    waits.prune(now=receipt_at + HOUR)
    live = {w["id"] for w in waits.load()}
    assert {delivered["id"], keyed["id"]} <= live
    waits.prune(now=1002 + waits.RETAIN_FINISHED_SECONDS + 1)
    assert keyed["id"] not in {w["id"] for w in waits.load()}


def test_archive_failure_leaves_the_registry_unchanged(monkeypatch):
    _retention_fixture()
    before = (waits.waits_dir() / "waits.json").read_text()

    real = waits._append_archive

    def broken(path, records):
        path.write_text('{"id": "w-torn')  # partial line, as a crash would leave
        raise OSError("disk full")

    monkeypatch.setattr(waits, "_append_archive", broken)
    with pytest.raises(OSError):
        waits.prune(now=10**9)
    assert (waits.waits_dir() / "waits.json").read_text() == before
    monkeypatch.setattr(waits, "_append_archive", real)
    assert waits.prune(now=10**9)["archived"] == 2
    # The torn line is skipped and does not swallow the next record.
    assert len(waits.load_archive()) == 2


def test_archived_wait_stays_reachable_by_id_and_in_stats():
    *_, delivered, _ = _retention_fixture()
    stats_before = json.loads(CliRunner().invoke(app, ["wait", "stats", "--all"]).output)
    waits.prune(now=10**9)
    assert delivered["id"] not in {w["id"] for w in waits.load()}
    assert waits.find(delivered["id"])[0]["id"] == delivered["id"]
    stats_after = json.loads(CliRunner().invoke(app, ["wait", "stats", "--all"]).output)
    assert stats_after == stats_before
    shown = CliRunner().invoke(app, ["wait", "show", delivered["id"]])
    assert shown.exit_code == 0, shown.output
    # Showing from the recipient thread records receipt, restoring the wait to the registry.
    assert waits.lookup(delivered["id"])["recipient_read"]["thread"] == THREAD
    resolved = CliRunner().invoke(
        app, ["wait", "resolve", delivered["id"], "--action", "continue"]
    )
    assert resolved.exit_code == 0, resolved.output
    assert [w for w in waits.load() if w["id"] == delivered["id"]][0]["disposition"]
    stats_restored = json.loads(CliRunner().invoke(app, ["wait", "stats", "--all"]).output)
    assert stats_restored["waits"] == stats_before["waits"]


def test_prune_cli_dry_run_reports_without_changing_files():
    _retention_fixture()
    registry = waits.waits_dir() / "waits.json"
    before = registry.read_text()
    result = CliRunner().invoke(app, ["wait", "prune", "--older-than", "1s", "--dry-run"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["archived"] == 2 and report["kept"] == 3 and report["dry_run"] is True
    assert registry.read_text() == before
    assert not waits.archive_path().exists()
    result = CliRunner().invoke(app, ["wait", "prune", "--older-than", "1s"])
    assert json.loads(result.output)["archived"] == 2
    assert len(waits.load()) == 3


def test_daemon_prunes_at_a_bounded_cadence(monkeypatch):
    calls = []
    monkeypatch.setattr(waits, "prune", lambda: calls.append(1))
    last = waits.maybe_prune(None, clock=100.0)
    assert calls == [1] and last == 100.0
    assert waits.maybe_prune(last, clock=100.0 + waits.PRUNE_INTERVAL_SECONDS - 1) == last
    assert calls == [1]
    last = waits.maybe_prune(last, clock=100.0 + waits.PRUNE_INTERVAL_SECONDS)
    assert calls == [1, 1]

    def failing():
        raise OSError("boom")

    monkeypatch.setattr(waits, "prune", failing)
    assert waits.maybe_prune(None, clock=5.0) == 5.0  # a failed prune never stops the daemon


def test_retention_is_configurable(monkeypatch):
    assert waits.retention_seconds() == waits.DEFAULT_RETENTION_SECONDS
    monkeypatch.setenv("AGENTROUTE_WAIT_RETENTION", "2d")
    assert waits.retention_seconds() == 2 * 86400
    monkeypatch.setenv("AGENTROUTE_WAIT_RETENTION", "nonsense")
    assert waits.retention_seconds() == waits.DEFAULT_RETENTION_SECONDS


@pytest.mark.parametrize("user_paused_again", [False, True])
def test_wait_parks_old_goal_and_only_resumes_its_own_pause(
    tmp_path, monkeypatch, user_paused_again
):
    codex = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex))
    path = codex / "sessions" / "rollout.jsonl"
    path.parent.mkdir(parents=True)

    def append(kind, **payload):
        with path.open("a") as stream:
            stream.write(json.dumps({"type": "event_msg", "payload": {"type": kind, **payload}}))
            stream.write("\n")

    append("thread_goal_updated", goal={"status": "active"})
    # A previous record larger than the old scan limit must not prevent parking.
    append("agent_message", message="x" * waits.MAX_GOAL_TAIL_BYTES)

    class LoggedClient(FakeClient):
        def request(self, method, params=None):
            if method == "thread/read":
                return {"thread": {"path": str(path), "status": {"type": "idle"}, "turns": []}}
            result = super().request(method, params)
            if method == "thread/goal/set":
                append("thread_goal_updated", goal=result["goal"])
            return result

    client = LoggedClient()
    monkeypatch.setattr(wait_cli, "_client", lambda: client)
    response = CliRunner().invoke(app, ["wait", "event", "deploy-done"])
    assert response.exit_code == 0, response.output
    wait_id = json.loads(response.output)["id"]
    parked = waits.find(wait_id)[0]
    assert client.goal == "paused"
    assert parked["goal"]["mutation_guard"]
    if user_paused_again:
        append(
            "user_message",
            internal_chat_message_metadata_passthrough={"content_item_kinds": ["user.goal"]},
        )
        append("thread_goal_updated", goal={"status": "paused"})

    waits.triggers_dir().mkdir(parents=True)
    (waits.triggers_dir() / "deploy-done.json").write_text("{}")
    waits.tick(lambda: client)

    finished = waits.find(wait_id)[0]
    assert finished["state"] == "delivered"
    assert len(client.turn_texts) == 1
    assert client.goal == ("paused" if user_paused_again else "active")
    assert finished["goal"]["release"]["state"] == (
        "ownership_unverified" if user_paused_again else "resumed"
    )


def _failed_rollout(path, error, *, completed_at, primary=None, secondary=None):
    rows = [
        {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
            "primary": primary, "secondary": secondary}}},
        {"type": "event_msg", "payload": {
            "type": "task_complete", "error": error, "completed_at": completed_at}},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


@pytest.mark.parametrize(("error", "primary", "ready_at"), [
    # An exhausted account holds the wake until its recorded reset.
    ({"codex_error_info": "usage_limit_exceeded"},
     {"used_percent": 100.0, "resets_at": 5000}, 5000 + 60),
    ({"codex_error_info": "usage_limit_exceeded"},
     {"used_percent": 40.0, "resets_at": 5000}, 1000 + 900),
    ({"message": "stream disconnected"}, None, 1000 + 60),
])
def test_wake_reaches_a_session_whose_last_turn_failed(tmp_path, error, primary, ready_at):
    rollout = tmp_path / "rollout.jsonl"
    _failed_rollout(rollout, error, completed_at=1000, primary=primary,
                    secondary={"used_percent": 30.0, "resets_at": 90000})
    wait = waits.register(THREAD, "external", {}, fired_payload="dependency ready")

    class FailedClient(FakeClient):
        def request(self, method, params=None):
            if method == "thread/read":
                return {"thread": {"path": str(rollout), "status": {"type": "systemError"}}}
            return super().request(method, params)

    client = FailedClient()
    assert waits.deliver(wait, lambda: client, now=ready_at - 1) == "session_error_hold"
    held = waits.find(wait["id"])[0]
    assert held["delivery"]["attempts"] == 0
    assert held["delivery"]["held_until"] == ready_at
    assert "failed" in held["delivery"]["last_error"]
    assert "thread/queue/add" not in client.methods()

    assert waits.deliver(held, lambda: client, now=ready_at) == "delivered"
    assert client.methods().count("thread/queue/add") == 1


def test_wake_reaches_a_failed_session_without_readable_history():
    wait = waits.register(THREAD, "external", {}, fired_payload="dependency ready")

    class FailedClient(FakeClient):
        def request(self, method, params=None):
            if method == "thread/read":
                return {"thread": {"path": None, "status": {"type": "systemError"}}}
            return super().request(method, params)

    assert waits.deliver(wait, lambda: FailedClient()) in {"delivered", "queued"}


@pytest.mark.parametrize("busy_status", ["active", "unknown"])
def test_wake_defers_until_thread_is_idle(busy_status):
    wait = waits.register(THREAD, "external", {}, fired_payload="dependency ready")
    status = busy_status

    class BusyClient(FakeClient):
        def request(self, method, params=None):
            if method == "thread/read":
                return {"thread": {"status": {"type": status}}}
            return super().request(method, params)

    client = BusyClient()
    assert waits.deliver(wait, lambda: client) == "thread_busy"
    current = waits.find(wait["id"])[0]
    assert current["state"] == "fired"
    assert current["delivery"]["attempts"] == 0
    assert "thread/queue/add" not in client.methods()

    status = "idle"
    assert waits.deliver(current, lambda: client) == "delivered"
    assert client.methods().count("thread/queue/add") == 1


def test_native_queue_waits_for_admission_without_resending():
    wait = waits.register(THREAD, "external", {}, fired_payload="dependency ready")

    class DelayedQueueClient(FakeClient):
        admitted = False

        def request(self, method, params=None):
            if method == "thread/turns/list" and not self.admitted:
                return {"data": [], "nextCursor": None}
            return super().request(method, params)

    client = DelayedQueueClient()
    assert waits.deliver(wait, lambda: client, now=1000) == "queued"
    recorded = waits.find(wait["id"])[0]
    assert recorded["state"] == "fired"
    assert recorded["delivery"]["state"] == "queued"
    assert recorded["delivery"].get("turn_id") is None
    client.admitted = True
    assert waits.deliver(recorded, lambda: client, now=1500) == "delivered"
    assert client.methods().count("thread/queue/add") == 1
    assert "turn/start" not in client.methods()
    assert waits.find(wait["id"])[0]["delivery"]["turn_id"] == "turn-1"


def test_stale_delivery_snapshot_cannot_enqueue_a_second_wake():
    wait = waits.register(THREAD, "external", {}, fired_payload="dependency ready")

    class DelayedQueueClient(FakeClient):
        def request(self, method, params=None):
            if method == "thread/turns/list":
                return {"data": [], "nextCursor": None}
            return super().request(method, params)

    client = DelayedQueueClient()
    assert waits.deliver(wait, lambda: client, now=1000) == "queued"
    saved = waits.lookup(wait["id"])["delivery"]["client_message_id"]
    assert waits.deliver(wait, lambda: client, now=1001) == "submission_changed"
    assert waits.lookup(wait["id"])["delivery"]["client_message_id"] == saved
    assert client.methods().count("thread/queue/add") == 1


def test_route_rejection_survives_enqueue_receipt():
    wait = waits.register(THREAD, "external", {}, fired_payload="dependency ready")

    class RejectingHookClient(FakeClient):
        def request(self, method, params=None):
            if method == "thread/queue/add":
                waits.record_wake_route_block(wait["id"], THREAD, "turn-1", "model unavailable")
            return super().request(method, params)

    client = RejectingHookClient()
    assert waits.deliver(wait, lambda: client) == "undeliverable"
    current = waits.find(wait["id"])[0]
    assert current["delivery"]["state"] == "failed"
    assert current["delivery"]["last_error"] == "model unavailable"
    assert "thread/turns/list" not in client.methods()


def test_unavailable_native_queue_fails_without_steering():
    from agentroute.shared_server import SharedServerRpcError

    wait = waits.register(THREAD, "external", {}, fired_payload="dependency ready")

    class UnsupportedClient(FakeClient):
        def request(self, method, params=None):
            if method == "thread/queue/add":
                raise SharedServerRpcError(method, {"code": -32601, "message": "Method not found"})
            return super().request(method, params)

    client = UnsupportedClient()
    assert waits.deliver(wait, lambda: client) == "error"
    current = waits.find(wait["id"])[0]
    assert current["state"] == "undeliverable"
    assert current["delivery"]["state"] == "failed"
    assert "turn/start" not in client.methods()


def test_native_rejection_after_route_hook_requeues_the_unaccepted_wake():
    wait = waits.register(THREAD, "external", {}, fired_payload="dependency ready")

    class NativeRejectedClient(FakeClient):
        def request(self, method, params=None):
            if method == "thread/queue/add":
                waits.record_wake_route_turn(wait["id"], THREAD, "turn-1")
            if method == "thread/turns/list":
                return {"data": [{"id": "turn-1", "status": "failed", "items": []}]}
            return super().request(method, params)

    assert waits.deliver(wait, NativeRejectedClient) == "requeued"
    current = waits.find(wait["id"])[0]
    assert current["state"] == "fired"
    assert current["delivery"]["state"] == "none"
    assert current["delivery"]["last_unaccepted_turn_id"] == "turn-1"
    assert "client_message_id" not in current["delivery"]


def test_resolve_verifies_queued_admission_before_daemon_scan(monkeypatch):
    wait = waits.register(THREAD, 'external', {'dashboard_request': 'request-1'},
                          fired_payload='hello')
    client = FakeClient(goal=None)
    client.message_client_id = 'exact-message'
    client.turn_texts = [waits.wake_text(wait)]
    waits.update(wait['id'], lambda w: w['delivery'].update(
        state='queued', client_message_id='exact-message'))
    monkeypatch.setattr(wait_cli, '_client', lambda: client)
    result = CliRunner().invoke(app, ['wait', 'resolve', wait['id'], '--action', 'complete'])
    assert result.exit_code == 0, result.output
    recorded = waits.lookup(wait['id'])
    assert recorded['delivery']['state'] == 'delivered'
    assert recorded['delivery']['turn_id'] == 'turn-1'
    assert recorded['recipient_read']['thread'] == THREAD
    assert recorded['disposition']['action'] == 'complete'


def test_resolve_rejects_wrong_message_and_wrong_thread(monkeypatch):
    wait = waits.register(THREAD, 'external', {}, fired_payload='hello')
    client = FakeClient(goal=None)
    client.message_client_id = 'different-message'
    client.turn_texts = [waits.wake_text(wait)]
    waits.update(wait['id'], lambda w: w['delivery'].update(
        state='queued', client_message_id='expected-message'))
    monkeypatch.setattr(wait_cli, '_client', lambda: client)
    result = CliRunner().invoke(app, ['wait', 'resolve', wait['id'], '--action', 'complete'])
    assert result.exit_code != 0
    assert waits.lookup(wait['id'])['recipient_read'] is None
    monkeypatch.setenv('CODEX_THREAD_ID', 'wrong-thread')
    result = CliRunner().invoke(app, ['wait', 'resolve', wait['id'], '--action', 'complete'])
    assert result.exit_code != 0
    assert waits.lookup(wait['id'])['recipient_read'] is None


def test_resolve_does_not_override_retirement_during_admission_scan(monkeypatch):
    wait = waits.register(THREAD, 'external', {}, fired_payload='hello')
    waits.update(wait['id'], lambda w: w['delivery'].update(
        state='unknown', client_message_id='exact-message'))
    def scan(client, snapshot, cursor):
        def retire(current):
            current['state'] = 'cancelled'
            current['delivery']['state'] = 'retired'
        waits.update(wait['id'], retire)
        return 'turn-1'
    monkeypatch.setattr(waits, '_scan_wake_history', scan)
    monkeypatch.setattr(wait_cli, '_client', lambda: FakeClient(goal=None))
    result = CliRunner().invoke(app, ['wait', 'resolve', wait['id'], '--action', 'complete'])
    assert result.exit_code != 0
    recorded = waits.lookup(wait['id'])
    assert recorded['state'] == 'cancelled'
    assert recorded['recipient_read'] is None


def test_active_turn_stages_then_daemon_verifies_and_records(monkeypatch):
    wait = waits.register(THREAD, 'external', {}, fired_payload='hello')
    class DelayedHistory(FakeClient):
        visible = False
        def request(self, method, params=None):
            if method == 'thread/turns/list' and not self.visible:
                return {'data': [], 'nextCursor': None}
            return super().request(method, params)
    client = DelayedHistory(goal=None)
    client.message_client_id = 'exact-message'
    client.turn_texts = [waits.wake_text(wait)]
    waits.update(wait['id'], lambda w: w['delivery'].update(
        state='queued', client_message_id='exact-message', hook_turn_id='turn-1'))
    def no_history_while_active():
        pytest.fail('resolve must not wait on active turn history')
    monkeypatch.setattr(wait_cli, '_client', no_history_while_active)
    result = CliRunner().invoke(app, ['wait', 'resolve', wait['id'], '--action', 'complete'])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)['state'] == 'pending_admission'
    pending = waits.lookup(wait['id'])
    assert pending['recipient_read'] is None and pending['disposition'] is None
    assert pending['pending_recipient']['turn_id'] == 'turn-1'
    waits.tick(lambda: client, now=2000000000)
    assert waits.lookup(wait['id'])['recipient_read'] is None
    client.visible = True
    waits.tick(lambda: client, now=2000000061)
    recorded = waits.lookup(wait['id'])
    assert recorded['delivery']['state'] == 'delivered'
    assert recorded['recipient_read']['thread'] == THREAD
    assert recorded['disposition']['action'] == 'complete'
    assert recorded.get('pending_recipient') is None


def _submitted_wake(index: int, *, staged: bool = False, state: str = "queued"):
    thread = f"00000000-0000-0000-0000-{index:012d}"
    wait = waits.register(thread, "external", {}, fired_payload="ready", now=1000)
    waits.update(
        wait["id"],
        lambda w: w["delivery"].update(
            state=state, client_message_id=f"message-{index}", hook_turn_id=f"turn-{index}",
            attempts=1, at=1000,
        ),
    )
    if staged:
        waits.stage_recipient(wait["id"], thread, action="complete")
    return waits.lookup(wait["id"])


class UnacceptedTurnClient(FakeClient):
    """Finish each wake turn without recording its user message."""

    def __init__(self, status="completed"):
        super().__init__(goal=None)
        self.status = status

    def request(self, method, params=None):
        if method == "thread/turns/list":
            self.calls.append((method, params))
            turn = f"turn-{self.methods().count('thread/queue/add')}"
            return {"data": [{"id": turn, "status": self.status, "items": []}],
                    "nextCursor": None}
        return super().request(method, params)


def _deliver_unaccepted(wait_id, client, now):
    """Queue one wake, bind its turn as the hook does, then reconcile it."""
    waits.deliver(waits.lookup(wait_id), lambda: client, now=now)
    message_id = waits.lookup(wait_id)["delivery"]["client_message_id"]
    turn = f"turn-{client.methods().count('thread/queue/add')}"
    assert waits.record_wake_route_turn(
        wait_id, THREAD, turn, client_message_id=message_id
    )
    return message_id, waits.deliver(waits.lookup(wait_id), lambda: client, now=now + 100)


def test_unaccepted_wake_is_requeued_with_a_new_message_then_bounded():
    wait = waits.register(THREAD, "external", {}, fired_payload="ready")
    client = UnacceptedTurnClient()
    base = 2_000_000_000
    message_ids, results = [], []
    for index in range(waits.MAX_UNACCEPTED_TURNS):
        message_id, result = _deliver_unaccepted(wait["id"], client, base + index * 1000)
        message_ids.append(message_id)
        results.append(result)
    assert results == ["requeued"] * (waits.MAX_UNACCEPTED_TURNS - 1) + ["undeliverable"]
    assert len(set(message_ids)) == waits.MAX_UNACCEPTED_TURNS
    current = waits.lookup(wait["id"])
    assert current["state"] == "undeliverable"
    assert current["delivery"]["state"] == "failed"
    assert "before accepting its input" in current["delivery"]["last_error"]
    assert client.methods().count("thread/queue/add") == waits.MAX_UNACCEPTED_TURNS


def test_requeued_wake_is_delivered_once_accepted():
    wait = waits.register(THREAD, "external", {}, fired_payload="ready")
    _, result = _deliver_unaccepted(wait["id"], UnacceptedTurnClient(), 2_000_000_000)
    assert result == "requeued"
    accepting = FakeClient(goal=None)
    waits.deliver(waits.lookup(wait["id"]), lambda: accepting, now=2_000_001_000)
    waits.deliver(waits.lookup(wait["id"]), lambda: accepting, now=2_000_001_100)
    assert waits.lookup(wait["id"])["state"] == "delivered"
    assert accepting.methods().count("thread/queue/add") == 1


def test_interrupted_wake_turn_is_not_requeued():
    wait = waits.register(THREAD, "external", {}, fired_payload="ready")
    client = UnacceptedTurnClient(status="interrupted")
    _, result = _deliver_unaccepted(wait["id"], client, 2_000_000_000)
    assert result == "undeliverable"
    assert client.methods().count("thread/queue/add") == 1


class ReceiptHistoryClient(FakeClient):
    def __init__(self, visible=()):
        super().__init__(goal=None)
        self.visible = {wait["thread_id"]: wait["delivery"] for wait in visible}

    def request(self, method, params=None):
        assert method in {"thread/items/list", "thread/turns/list"}
        self.calls.append((method, params))
        delivery = self.visible.get(params["threadId"])
        if delivery is None:
            return {"data": [], "nextCursor": None}
        message = {"type": "userMessage", "clientId": delivery["client_message_id"]}
        if method == "thread/items/list":
            return {
                "data": [{"turnId": delivery["hook_turn_id"], "item": message}],
                "nextCursor": None,
            }
        return {
            "data": [{"id": delivery["hook_turn_id"], "items": [message]}],
            "nextCursor": None,
        }


def test_staged_receipts_finish_behind_overload_and_preserve_general_progress(monkeypatch):
    general = [_submitted_wake(i, state="unknown") for i in range(100)]
    staged = [_submitted_wake(i, staged=True) for i in range(100, 194)]
    elapsed = [0.0]
    monkeypatch.setattr(waits.time, "monotonic", lambda: elapsed[0])

    class SlowHistoryClient(ReceiptHistoryClient):
        def request(self, method, params=None):
            elapsed[0] += 1.2 if method == "thread/turns/list" else 0.006
            return super().request(method, params)

    client = SlowHistoryClient(staged)
    timeouts = []

    def fast(timeout):
        timeouts.append(timeout)
        return client

    passes = 0
    while elapsed[0] < 300 and passes * waits.WAKE_RECIPIENT_SCAN_LIMIT < len(staged):
        waits.tick(lambda: client, now=1100 + elapsed[0], receipt_client_factory=fast)
        passes += 1
        elapsed[0] += waits.TICK_SECONDS
    records = waits.load()
    assert elapsed[0] < 300
    assert sum(w.get("disposition") is not None for w in records) == len(staged)
    assert len(timeouts) == len(staged)
    assert all(0 < timeout <= waits.WAKE_RECIPIENT_RPC_TIMEOUT for timeout in timeouts)
    broad_reads = [
        params["threadId"] for method, params in client.calls if method == "thread/turns/list"
    ]
    assert broad_reads == [w["thread_id"] for w in general[:passes]]
    general_threads = {w["thread_id"] for w in general}
    assert all(w["delivery"]["attempts"] == 1 for w in records)
    assert all(w["state"] == "fired" and w["delivery"]["state"] == "unknown"
               for w in records if w["thread_id"] in general_threads)


def test_priority_timeout_respects_budget_and_leaves_general_scan(monkeypatch):
    general = _submitted_wake(0, state="unknown")
    next_general = _submitted_wake(1, state="unknown")
    slower = _submitted_wake(2, staged=True)
    later = _submitted_wake(3, staged=True, state="unknown")
    elapsed = [0.0]
    monkeypatch.setattr(waits.time, "monotonic", lambda: elapsed[0])

    class TimeoutClient(ReceiptHistoryClient):
        def request(self, method, params=None):
            elapsed[0] += waits.WAKE_RECIPIENT_SCAN_BUDGET
            raise TimeoutError("history read timed out")

    ordinary = ReceiptHistoryClient()
    fast = TimeoutClient()
    waits.tick(lambda: ordinary, now=1100, receipt_client_factory=lambda _: fast)
    delays = {w["id"]: w for w in waits.load()}
    assert [params["threadId"] for _, params in ordinary.calls] == [general["thread_id"]]
    assert delays[slower["id"]]["delivery"]["recipient_probe_at"] == 1100
    assert "last_error_phase" not in delays[slower["id"]]["delivery"]
    assert "reconciled_at" not in delays[slower["id"]]["delivery"]
    assert delays[slower["id"]]["delivery"]["state"] == "queued"
    assert delays[slower["id"]]["recipient_read"] is None
    assert "recipient_probe_at" not in delays[later["id"]]["delivery"]

    healthy = ReceiptHistoryClient([later])
    waits.tick(lambda: ordinary, now=1105, receipt_client_factory=lambda _: healthy)
    assert [params["threadId"] for _, params in ordinary.calls] == [
        general["thread_id"], next_general["thread_id"],
    ]
    assert waits.lookup(later["id"])["disposition"]["action"] == "complete"
    assert waits.lookup(slower["id"])["delivery"]["attempts"] == 1


def test_priority_needs_native_message_even_with_hook_and_recipient():
    _submitted_wake(0, state="unknown")
    pending = _submitted_wake(1, staged=True)
    wrong_message = {**pending, "delivery": {
        **pending["delivery"], "client_message_id": "unrelated",
    }}
    client = ReceiptHistoryClient([wrong_message])
    waits.tick(lambda: client, now=1100, receipt_client_factory=lambda _: client)
    stored = waits.lookup(pending["id"])
    assert stored["delivery"]["state"] == "queued"
    assert stored["pending_recipient"] == pending["pending_recipient"]
    assert stored["recipient_read"] is None and stored["disposition"] is None


@pytest.mark.parametrize("old_runtime", [False, True])
def test_inconclusive_exact_read_keeps_general_fallback_due(old_runtime):
    from agentroute.shared_server import SharedServerRpcError

    general = _submitted_wake(0, state="unknown")
    pending = _submitted_wake(1, staged=True, state="unknown")
    ordinary = ReceiptHistoryClient([pending])

    class InconclusiveClient(ReceiptHistoryClient):
        def request(self, method, params=None):
            assert method == "thread/items/list"
            if old_runtime:
                raise SharedServerRpcError(method, {"code": -32601, "message": "Method not found"})
            return {
                "data": [{"turnId": "wrong-turn", "item": {
                    "type": "userMessage", "clientId": pending["delivery"]["client_message_id"],
                }}],
                "nextCursor": None,
            }

    client = InconclusiveClient()
    waits.tick(lambda: ordinary, now=1100, receipt_client_factory=lambda _: client)
    stored = waits.lookup(pending["id"])
    assert stored["delivery"]["state"] == "unknown"
    assert "reconciled_at" not in stored["delivery"]
    assert stored["recipient_read"] is None and stored["disposition"] is None
    waits.tick(lambda: ordinary, now=1105, receipt_client_factory=lambda _: client)
    assert [params["threadId"] for _, params in ordinary.calls] == [
        general["thread_id"], pending["thread_id"]
    ]
    assert waits.lookup(pending["id"])["disposition"]["action"] == "complete"


@pytest.mark.parametrize("concurrent_change", ["retire", "replace"])
def test_priority_rechecks_submission_after_history_read(concurrent_change):
    _submitted_wake(0, state="unknown")
    pending = _submitted_wake(1, staged=True)

    class RacingClient(ReceiptHistoryClient):
        def request(self, method, params=None):
            def change(wait):
                if concurrent_change == "retire":
                    wait["state"] = "cancelled"
                    wait["delivery"]["state"] = "retired"
                else:
                    wait["delivery"]["client_message_id"] = "new-message"

            waits.update(pending["id"], change)
            return super().request(method, params)

    ordinary = ReceiptHistoryClient()
    native = RacingClient([pending])
    waits.tick(lambda: ordinary, now=1100, receipt_client_factory=lambda _: native)
    stored = waits.lookup(pending["id"])
    assert stored["delivery"]["state"] == ("retired" if concurrent_change == "retire" else "queued")
    assert stored["recipient_read"] is None and stored["disposition"] is None


def test_pending_receipt_never_promoted_for_mismatched_turn():
    wait = waits.register(THREAD, 'external', {}, fired_payload='hello')
    waits.update(wait['id'], lambda w: w['delivery'].update(
        state='queued', client_message_id='exact', hook_turn_id='turn-1'))
    waits.stage_recipient(wait['id'], THREAD, action='complete')
    def other_turn(w):
        w['state'] = 'delivered'
        w['delivery'].update(state='delivered', turn_id='turn-2')
    waits.update(wait['id'], other_turn)
    waits.finalize_pending_recipient(wait['id'])
    current = waits.lookup(wait['id'])
    assert current['recipient_read'] is None and current['disposition'] is None
    assert current['pending_recipient_error']


def test_pending_receipt_rejects_wrong_owner_and_conflicting_replay():
    wait = waits.register(THREAD, 'external', {}, fired_payload='hello')
    waits.update(wait['id'], lambda w: w['delivery'].update(
        state='unknown', client_message_id='exact', hook_turn_id='turn-1'))
    with pytest.raises(waits.WaitError, match='target'):
        waits.stage_recipient(wait['id'], 'other', action='complete')
    waits.stage_recipient(wait['id'], THREAD, action='complete')
    waits.stage_recipient(wait['id'], THREAD, action='complete')
    with pytest.raises(waits.WaitError, match='pending disposition'):
        waits.stage_recipient(wait['id'], THREAD, action='blocked')
    assert waits.lookup(wait['id'])['recipient_read'] is None


def test_unverified_hook_rejection_does_not_promote_pending_receipt():
    wait = waits.register(THREAD, 'external', {}, fired_payload='hello')
    waits.update(wait['id'], lambda w: w['delivery'].update(
        state='unknown', client_message_id='exact', hook_turn_id='turn-1'))
    waits.stage_recipient(wait['id'], THREAD, action='complete')
    waits.record_wake_route_block(wait['id'], THREAD, 'turn-1', 'route denied')
    waits.finalize_pending_recipient(wait['id'])
    current = waits.lookup(wait['id'])
    assert current['state'] == 'undeliverable'
    assert current['recipient_read'] is None and current['disposition'] is None


def test_pending_receipt_cannot_be_replaced_after_admission():
    wait = waits.register(THREAD, 'external', {}, fired_payload='hello')
    waits.update(wait['id'], lambda w: w['delivery'].update(
        state='queued', client_message_id='exact', hook_turn_id='turn-1'))
    waits.stage_recipient(wait['id'], THREAD, action='complete', reason='done')
    def admit(w):
        w['state'] = 'delivered'
        w['delivery'].update(state='delivered', turn_id='turn-1')
    waits.update(wait['id'], admit)
    with pytest.raises(waits.WaitError, match='pending disposition'):
        waits.record_recipient(wait['id'], THREAD, action='blocked')
    waits.finalize_pending_recipient(wait['id'])
    assert waits.lookup(wait['id'])['disposition']['action'] == 'complete'


def test_pending_receipt_recovers_after_daemon_restart():
    wait = waits.register(THREAD, 'external', {}, fired_payload='hello')
    waits.update(wait['id'], lambda w: w['delivery'].update(
        state='queued', client_message_id='exact', hook_turn_id='turn-1'))
    waits.stage_recipient(wait['id'], THREAD, action='complete')
    def admitted(w):
        w['state'] = 'delivered'
        w['delivery'].update(state='delivered', turn_id='turn-1')
    waits.update(wait['id'], admitted)
    assert waits.lookup(wait['id'])['recipient_read'] is None
    waits.tick(lambda: FakeClient(goal=None))
    result = waits.lookup(wait['id'])
    assert result['recipient_read']['thread'] == THREAD
    assert result['disposition']['action'] == 'complete'


def test_errored_pending_receipt_retains_evidence_but_can_be_archived():
    wait = waits.register(THREAD, 'external', {}, fired_payload='hello')
    waits.update(wait['id'], lambda w: w['delivery'].update(
        state='queued', client_message_id='exact', hook_turn_id='turn-1'))
    waits.stage_recipient(wait['id'], THREAD, action='complete')
    def admit_other(w):
        w['state'] = 'delivered'
        w['delivery'].update(state='delivered', turn_id='different')
    waits.update(wait['id'], admit_other)
    waits.finalize_pending_recipient(wait['id'])
    current = waits.lookup(wait['id'])
    assert current['pending_recipient_error']
    assert waits.archivable(current, waits.last_activity(current) + 60, 60)


def test_one_failing_delivery_does_not_block_the_other_waits(monkeypatch, capsys):
    broken = waits.register(
        "deadbeef-0000-7000-8000-000000000000", "external", {}, fired_payload="first"
    )
    healthy = waits.register(THREAD, "external", {}, fired_payload="second")

    def inbox(wait, now):
        if wait["id"] == broken["id"]:
            raise RuntimeError("tool is missing from PATH")
        return None

    monkeypatch.setattr(waits, "deliver_supervisor_inbox", inbox)
    waits.tick(lambda: FakeClient(goal=None))
    waits.tick(lambda: FakeClient(goal=None))

    assert waits.lookup(healthy["id"])["delivery"]["attempts"] == 1
    held = waits.lookup(broken["id"])
    assert (held["state"], held["delivery"]["attempts"]) == ("fired", 0)
    assert held["delivery"]["last_error"] == "RuntimeError: tool is missing from PATH"
    assert capsys.readouterr().out.count("tool is missing from PATH") == 1


def test_one_failing_check_does_not_block_the_other_waits(monkeypatch):
    broken = waits.register("deadbeef-0000-7000-8000-000000000000", "command", {"argv": ["true"]})
    healthy = waits.register(THREAD, "external", {}, fired_payload="ready")

    def evaluate(wait, runner):
        raise RuntimeError("hc is missing from PATH")

    monkeypatch.setattr(waits, "evaluate", evaluate)
    waits.tick(lambda: FakeClient(goal=None))

    assert waits.lookup(healthy["id"])["delivery"]["attempts"] == 1
    held = waits.lookup(broken["id"])
    assert (held["state"], held["last_check"]["error"]) == ("pending", "hc is missing from PATH")


def test_daemon_started_by_a_background_service_can_find_user_tools(monkeypatch):
    started = {}
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(waits, "daemon_running", lambda: False)
    monkeypatch.setattr(waits.subprocess, "Popen", lambda argv, **options: started.update(options))

    assert ENSURE_DAEMON()

    path = started["env"]["PATH"].split(os.pathsep)
    assert path[:2] == ["/usr/bin", "/bin"]
    assert str(waits.Path.home() / ".local" / "bin") in path


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["sh", "-c", 'echo "a b" | grep -q "a b"'], 0),
        (["sh", "-c", 'echo "a b" | grep -q "a c"'], 1),
        (['echo "a b" | grep -q "a b"'], 0),
        (["!", "test", "-e", "/missing path"], 0),
        (["echo", "a b", "|", "grep", "-q", "a b"], 0),
    ],
)
def test_wait_command_runs_what_the_caller_typed(arguments, expected):
    result = CliRunner().invoke(app, ["wait", "command", "--", *arguments])

    assert result.exit_code == 0, result.output
    command = waits.load()[0]["spec"]["command"]
    assert waits.run_command(["/bin/sh", "-c", command], 10, None)[0] == expected
