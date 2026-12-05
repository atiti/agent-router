import json
import time
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from agentroute import maintenance as m
from agentroute import waits

THREAD = "01a20744-50ee-71a2-a6a3-3e26905fc41b"
KEY = ("private", "fixture", "handoff")


def item(now):
    return {
        "id": KEY[-1], "revision": 7, "status": "active",
        "next_step": {"state": "active"},
        "assignment": {"session": THREAD,
                       "at": datetime.fromtimestamp(now-4000, timezone.utc).isoformat()},
    }


def test_classification_distinguishes_user_hold_uncertain_effect_and_ready_owner():
    now = time.time()
    row = item(now)
    assert m.classify(row, now) == ("work_due", None)
    row["operations"] = {"deploy": {"state": "unknown"}}
    assert m.classify(row, now) == ("unresolved_operation", "verifier")
    row["next_step"] = {"state": "awaiting_user"}
    assert m.classify(row, now) == ("awaiting_user", None)
    row["next_step"], row["operations"], row["assignment"] = {"state": "active"}, {}, None
    assert m.classify(row, now) == ("no_assignment", None)


def test_plain_due_conversations_are_reported_without_steering(monkeypatch):
    row = item(time.time())
    monkeypatch.setattr(m, "packet_rows", lambda: iter([(KEY, {"items": [row]}, row)]))
    monkeypatch.setattr(m, "_rows", lambda *args: [{"id": THREAD}])
    monkeypatch.setattr(waits, "load", lambda: [])
    register = Mock()
    monkeypatch.setattr(waits, "register", register)
    assert m.reconcile_packets([], time.time())["counts"] == {"needs_idle_admission": 1}
    row["goal_review"] = {"advances_goal": False}
    assert m.reconcile_packets([], time.time())["counts"] == {"requires_replan": 1}
    register.assert_not_called()


def test_only_one_exact_live_enrolled_monitor_can_be_recovered(tmp_path, monkeypatch):
    a = {"id": "current", "namespace": "markster", "packet": "ivan",
         "inbox_consumer": {"version": 1}}
    b = {**a, "id": "old"}
    monkeypatch.setattr(m.herdr_team, "path_for", lambda team: tmp_path / team / "team.json")
    monkeypatch.setattr(m, "live_supervisors", lambda t: int(t["id"] == "current"))
    start = Mock()
    monkeypatch.setattr(m.herdr_lifecycle, "start_monitor", start)
    assert m.reconcile_monitors([a, b], False) == [{"team": "current", "state": "eligible"}]
    start.assert_not_called()
    assert m.reconcile_monitors([a, b], True) == [{"team": "current", "state": "start_requested"}]
    start.assert_called_once_with("current")
    monkeypatch.setattr(m, "live_supervisors", lambda _: 1)
    assert m.reconcile_monitors([a, b], True)[0]["state"] == "ambiguous"
    start.assert_called_once()


def test_periodic_tick_recovers_wait_reader_but_dry_run_does_not_write_status(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(m, "status_path", lambda: tmp_path / "status.json")
    monkeypatch.setattr(m, "packet_rows", lambda: iter(()))
    monkeypatch.setattr(m, "read_teams", lambda: [])
    monkeypatch.setattr(waits, "load", lambda: [{"state": "pending", "thread_id": THREAD}])
    monkeypatch.setattr(waits, "daemon_running", lambda: False)
    start = Mock(return_value=True)
    monkeypatch.setattr(waits, "ensure_daemon", start)
    m.run_once()
    start.assert_not_called()
    assert not m.status_path().exists()
    result = m.run_once(apply=True)
    assert result["waits"]["start_requested"]
    start.assert_called_once()
    assert json.loads(m.status_path().read_text())["waits"]["pending_or_fired"] == 1


def test_recovery_report_keeps_last_admission_across_idle_ticks(tmp_path, monkeypatch):
    from agentroute import config, quota_continuation

    settings = config.default_config()
    settings.capacity.auto_continue_on_exhaustion = True
    monkeypatch.setattr(config, "load_config", lambda: settings)
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    monkeypatch.setattr(m, "status_path", lambda: tmp_path / "status.json")
    monkeypatch.setattr(m, "packet_rows", lambda: iter(()))
    monkeypatch.setattr(m, "read_teams", lambda: [])
    monkeypatch.setattr(waits, "load", lambda: [])
    monkeypatch.setattr(waits, "daemon_running", lambda: False)
    admission = {"state": "admitted", "turn": "new-turn", "profile": "alternate", "model": "gpt"}
    reconcile = Mock(side_effect=[admission, {"state": "no_candidate"}])
    monkeypatch.setattr(quota_continuation, "reconcile", reconcile)

    first = m.run_once(apply=True)
    second = m.run_once(apply=True)

    assert first["quota_continuation"]["last_admission"] == {"at": first["checked_at"], **admission}
    assert second["quota_continuation"] == {
        "state": "no_candidate",
        "last_admission": first["quota_continuation"]["last_admission"],
    }


def test_existing_delivered_decision_is_reported_instead_of_requested_again(monkeypatch):
    row = item(time.time())
    row["next_step"] = {"state": "awaiting_user"}
    monkeypatch.setattr(m, "packet_rows", lambda: iter([(KEY, {}, row)]))
    monkeypatch.setattr(m, "_rows", lambda *args: [])
    monkeypatch.setattr(waits, "load", lambda: [])
    monkeypatch.setattr(m.decisions, "recorded", lambda key: [
        {"id": "old", "slot": "step", "revision": 6, "turn_id": "old"},
        {"id": "receipt", "slot": "step", "revision": 7, "turn_id": "turn"},
    ])
    verify = Mock(return_value={"id": "receipt", "state": "delivered"})
    monkeypatch.setattr(m.decisions, "verify_receipt", verify)
    report = m.reconcile_packets([], time.time())
    assert report["counts"] == {"decision_delivered": 1}
    verify.assert_called_once_with(KEY, "receipt", None)
    row["outcome_wait"] = {"state": "awaiting_user", "owner": "Operator",
                           "question_ref": "distinct-question"}
    report = m.reconcile_packets([], time.time())
    assert report["counts"] == {"awaiting_user": 1}
    entry, = report["items"]
    assert entry["feedback"]["step"]["state"] == "decision_delivered"
    assert entry["feedback"]["outcome"]["state"] == "answer_needed"
    assert entry["owner"] == THREAD and entry["binding"] == "unverified"


def test_unassigned_wait_keeps_its_review_condition():
    row = {"status": "blocked", "next_step": {"state": "waiting_worker"}}
    assert m.classify(row, time.time()) == ("wait_without_review", None)
    row["next_step"] = {}
    assert m.classify(row, time.time()) == ("blocker_needs_owner", "reviewer")


def test_monitor_lock_alone_does_not_count_as_supervisor_coverage(monkeypatch):
    row = item(time.time())
    monkeypatch.setattr(m, "packet_rows", lambda: iter([(KEY, {"items": [row]}, row)]))
    monkeypatch.setattr(m, "_rows", lambda *args: [{"id": THREAD}])
    monkeypatch.setattr(waits, "load", lambda: [])
    team = {"id": "fixture-team", "namespace": KEY[0], "packet": KEY[1],
            "inbox_consumer": {"version": 1}, "members": {},
            "monitor": {"live_review_recipients": []}}
    monitors = [{"team": team["id"], "state": "running"}]
    entry, = m.reconcile_packets([team], time.time(), monitors)["items"]
    assert not entry["monitored"]
    assert entry["state"] == "needs_idle_admission"
    team["monitor"]["live_review_recipients"].append("supervisor")
    entry, = m.reconcile_packets([team], time.time(), monitors)["items"]
    assert entry["monitored"]
    assert entry["state"] == "supervisor_followup"


@pytest.fixture
def wake_reconciliation(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    monkeypatch.setenv("WORK_PACKETS_ROOT", str(tmp_path / "dashboard-alias"))
    monkeypatch.setattr(m.Path, "home", lambda: tmp_path)
    path = tmp_path / "workspace/tasks/packets/private/fixture.json"
    path.parent.mkdir(parents=True)
    outcome = {
        "id": KEY[-1], "source": "source", "outcome_key": "outcome", "revision": 9,
        "status": "done", "assignment": None, "operations": {},
        "gates": {key: {"status": "passed"} for key in (
            "implementation", "checks", "merge", "deployment", "acceptance", "handoff", "cleanup"
        )},
        "criteria": [{"id": "acceptance", "evidence": ["verified"]}],
    }

    def write_outcome():
        path.write_text(json.dumps({"namespace": KEY[0], "id": KEY[1], "items": [outcome]}))

    write_outcome()
    def read_outcome(*args, **kwargs):
        return json.loads(path.read_text())["items"][0]

    monkeypatch.setattr(waits, "read_packet_item", read_outcome)
    spec = {**dict(zip(("namespace", "packet", "item"), KEY, strict=True)),
            "until": "complete", "retire_when_done": ["source", "outcome"]}
    wait = waits.register(THREAD, "packet", spec, now=1000)

    def unknown(w):
        w.update(state="fired", outcome={"reason": "condition", "at": 1001})
        w["delivery"].update(state="unknown", history_scan={"exhausted": True},
                             reconciliation="unknown_hold", last_error="api_key=never-display")

    waits.update(wait["id"], unknown)
    return wait["id"], outcome, write_outcome


def test_maintenance_retires_only_verified_completion_and_keeps_other_waits(wake_reconciliation):
    wait_id, _, _ = wake_reconciliation
    current = waits.register(THREAD, "timer", {}, now=1002)
    initial = waits.lookup(wait_id)
    dry_run = m.reconcile_wakes(waits.load(), [], 2000, False)
    assert dry_run["counts"]["needs_attention"] == 1
    assert dry_run["items"][0]["action"].startswith("Eligible for retirement")
    assert waits.lookup(wait_id) == initial

    result = m.reconcile_wakes(waits.load(), [], 2000, True)
    assert result["counts"] == {"recovered": 0, "retired": 1, "needs_attention": 0}
    assert "revision 9" in result["items"][0]["evidence"]
    assert "never-display" not in json.dumps(result)
    retired = waits.lookup(wait_id)
    assert retired["delivery"]["state"] == "retired"
    assert retired["outcome"] == initial["outcome"]
    assert retired["delivery"]["last_error"] == initial["delivery"]["last_error"]
    assert not waits.goal_release_pending(retired)
    assert waits.lookup(current["id"]) == current


@pytest.mark.parametrize("guard", [
    "open_effect", "claimed", "missing_gate", "different_identity", "pause", "note",
    "dashboard", "history_incomplete", "deadline", "legacy",
])
def test_maintenance_keeps_unresolved_cases_without_authority(wake_reconciliation, guard):
    wait_id, outcome, write_outcome = wake_reconciliation
    if guard == "open_effect":
        outcome["operations"]["deploy"] = {"state": "unknown"}
    elif guard == "claimed":
        outcome["assignment"] = {"session": THREAD}
    elif guard == "missing_gate":
        del outcome["gates"]["acceptance"]
    elif guard == "different_identity":
        outcome["outcome_key"] = "different"
    write_outcome()

    def change(wait):
        if guard == "pause":
            wait["goal"].update(paused_by_wait=True, mutation_guard={"guard": "keep"})
        elif guard == "note":
            wait["note"] = "Next step is deployment"
        elif guard == "dashboard":
            wait["spec"]["dashboard_request"] = "approval"
        elif guard == "history_incomplete":
            wait["delivery"]["history_scan"].update(exhausted=False, cursor="page-2")
        elif guard == "deadline":
            wait["outcome"]["reason"] = "deadline"
        elif guard == "legacy":
            del wait["spec"]["retire_when_done"]

    initial = waits.update(wait_id, change)
    bindings = [{"packet": "/".join(KEY), "owner": "worker", "thread": THREAD}]
    result = m.reconcile_wakes(waits.load(), bindings, 2000, True)
    assert result["counts"]["needs_attention"] == 1
    assert result["items"][0]["owner_thread"] == THREAD
    assert result["items"][0]["action"]
    assert waits.lookup(wait_id) == initial


def test_failed_wake_stays_visible_until_retired(wake_reconciliation):
    wait_id, _, _ = wake_reconciliation

    def fail(wait):
        wait["state"] = "undeliverable"
        wait["delivery"]["state"] = "failed"
        del wait["spec"]["retire_when_done"]

    original = waits.update(wait_id, fail)
    now = waits.last_activity(original) + waits.DEFAULT_RETENTION_SECONDS + 1
    assert waits.prune(now=now)["archived"] == 0
    assert m.reconcile_wakes(waits.load(), [], now, True)["counts"]["needs_attention"] == 1
    waits.retire_unknown(wait_id, "Owner verified this wake is obsolete")
    assert m.reconcile_wakes(waits.load(), [], now, True)["counts"]["retired"] == 1


def test_maintenance_requires_canonical_tracker_validation(wake_reconciliation, monkeypatch):
    wait_id, _, _ = wake_reconciliation

    def invalid(*args, **kwargs):
        raise waits.WaitError("canonical tracker rejected the completion evidence")

    monkeypatch.setattr(waits, "read_packet_item", invalid)
    initial = waits.lookup(wait_id)
    result = m.reconcile_wakes(waits.load(), [], 2000, True)
    assert result["counts"]["needs_attention"] == 1
    assert "canonical tracker rejected" in result["items"][0]["evidence"]
    assert waits.lookup(wait_id) == initial


def test_progress_survives_repeat_checkpoints_and_requires_new_git_evidence(tmp_path, monkeypatch):
    import subprocess

    from agentroute import progress_evidence

    monkeypatch.setattr(progress_evidence, "state_dir", lambda: tmp_path / "state")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)

    def commit(message):
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.test",
             "commit", "-q", "--allow-empty", "-m", message], check=True,
        )

    now = time.time()
    commit("Baseline")
    row = item(now)
    row["repositories"] = [{"path": str(repo)}]
    first = progress_evidence.observe(KEY, row, now)
    row.update(revision=8, checkpoint={"at": datetime.now(timezone.utc).isoformat()},
               next_review="2099-01-01T00:00:00Z")
    repeated = progress_evidence.observe(KEY, row, now + 1)
    assert repeated["generation"] == first["generation"]
    assert m.classify(row, now + 1, repeated) == ("work_due", None)
    commit("Empty checkpoint")
    empty = progress_evidence.observe(KEY, row, now + 1.5)
    assert empty["generation"] == first["generation"]
    (repo / "artifact.txt").write_text("Verified implementation")
    subprocess.run(["git", "-C", str(repo), "add", "artifact.txt"], check=True)
    commit("Verified progress")
    advanced = progress_evidence.observe(KEY, row, now + 2)
    assert advanced["generation"] != first["generation"]
    assert advanced["since"] == now + 2
    assert m.classify(row, now + 2, advanced) == ("recent_or_unverified", None)


def test_attestation_alone_does_not_count_as_source_verified_progress(monkeypatch):
    from agentroute import progress_evidence

    head = "a" * 40
    entry = item(time.time())
    spec = {"repo": "owner/repo", "run_id": 17}
    entry["operations"] = {"test": {"state": "verified", "evidence": ["test passed"]}}
    assert progress_evidence._receipts(entry, {"repo": head}) == set()
    entry["operations"]["test"]["evidence"] = ["agentroute:wait/w-12345678"]
    record = {"kind": "run", "thread_id": "another-thread", "spec": spec,
              "outcome": {"reason": "condition", "verified_head": head}}
    monkeypatch.setattr(waits, "lookup", lambda _: record)
    assert progress_evidence._receipts(entry, {"repo": head}) == set()
    record["thread_id"] = THREAD
    assert progress_evidence._receipts(entry, {"repo": "b" * 40}) == set()
    assert progress_evidence._receipts(entry, {"repo": head}) == {
        json.dumps(["owner/repo", 17, head])
    }


def test_worker_handoff_expiry_ignores_future_review():
    now = time.time()
    row = item(now)
    row["next_step"] = {"state": "waiting_worker"}
    row["next_review"] = "2099-01-01T00:00:00Z"
    assert m.classify(row, now, {"since": now - m.QUIET_SECONDS}) == (
        "worker_handoff_stalled", "verifier"
    )
