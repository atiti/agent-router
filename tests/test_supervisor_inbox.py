import json
from unittest.mock import Mock

import pytest
import typer

from agentroute import herdr_team as h
from agentroute import progress_evidence
from agentroute import supervisor_inbox as inbox
from agentroute.config import default_config
from agentroute.models import ReasonCode, RouteContext, Tier
from agentroute.router import Router

THREAD = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def team(tmp_path, monkeypatch):
    monkeypatch.setattr(h, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(inbox, "codex_home", lambda: tmp_path / "codex")
    monkeypatch.setattr(progress_evidence, "state_dir", lambda: tmp_path / "progress")
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    data = {"id": "demo", "namespace": "markster", "packet": "packet", "item": "item",
            "core_session": "ar123", "tui_session": "agentroute", "brief": "Deliver safely",
            "inbox_consumer": {"version": 1, "evidence": ["fixture-consumer"]},
            "members": {"boss": {"thread": THREAD, "attempt": "a", "launch": "started",
                                 "spec": {"role": "supervisor", "task": "Resolve owner overlaps"}},
                        "worker": {"thread": OTHER, "attempt": "b", "launch": "started",
                                   "spec": {"role": "worker"}}}, "messages": {}}
    with h.locked("demo"):
        h.save("demo", data)
    return data


def snapshot():
    return json.loads(inbox.path_for(THREAD).read_text())


def test_offline_supervisor_event_persists_without_pane_input(team, monkeypatch):
    monkeypatch.setattr(h, "own_terminal", lambda *_: None)
    core = Mock()
    monkeypatch.setattr(h, "core", core)
    h.send("demo", "boss", "owner-overlap", "Need exact file handover")
    value = snapshot()
    assert value["role"] == "supervisor"
    assert value["thread_id"] == THREAD
    assert value["live_children"][0]["state"] == "unknown"
    assert value["live_children"][0]["reconcile_required"]
    assert value["events"][0]["state"] == "persisted"
    assert value["events"][0]["actionable"]
    assert h.load("demo")["messages"]["owner-overlap"]["state"] == "queued"
    core.assert_not_called()
    assert inbox.path_for(THREAD).stat().st_mode & 0o777 == 0o600


def test_supervisor_never_prompts_and_legacy_unknown_never_retries(team, monkeypatch):
    lookup, core = Mock(), Mock()
    monkeypatch.setattr(h, "own_terminal", lookup)
    monkeypatch.setattr(h, "core", core)
    h.send("demo", "boss", "overlap", "owner overlap")
    assert snapshot()["events"][0]["delivery"]["state"] == "pending"
    with h.locked("demo") as data:
        data["messages"]["overlap"]["state"] = "unknown"
        data["messages"]["overlap"]["coordination_event"]["delivery"]["state"] = "unknown"
        h.save("demo", data)
    h.send("demo", "boss", "overlap", "owner overlap")
    core.assert_not_called()
    lookup.assert_not_called()
    assert len(snapshot()["events"]) == 1
    assert snapshot()["events"][0]["delivery"]["state"] == "unknown"
    with pytest.raises(typer.BadParameter, match="different content"):
        h.send("demo", "boss", "overlap", "new content")


def test_consume_ack_and_disposition_are_distinct_and_bound(team, monkeypatch):
    monkeypatch.setattr(h, "own_terminal", lambda *_: None)
    h.send("demo", "boss", "overlap", "owner overlap")
    with monkeypatch.context() as other:
        other.setenv("CODEX_THREAD_ID", OTHER)
        with pytest.raises(typer.BadParameter, match="bound supervisor"):
            inbox.inbox("demo", "boss")
    inbox.inbox("demo", "boss")
    assert snapshot()["events"][0]["state"] == "delivered"
    inbox.inbox_ack("demo", "overlap", "boss")
    assert snapshot()["events"][0]["state"] == "acked"
    assert snapshot()["events"][0]["actionable"]
    inbox.disposition("demo", "overlap", "owner_handoff", "Exact-file owner retained",
                      ["worker handover receipt"], "boss", None, None,
                      "existing-worker", "Existing worker finishes its claimed files")
    entry = h.load("demo")["messages"]["overlap"]["coordination_event"]
    assert not snapshot()["events"]
    assert entry["state"] == "dispositioned" and not entry["actionable"]
    assert entry["disposition"]["action"] == "owner_handoff"
    inbox.inbox_ack("demo", "overlap", "boss")
    assert not snapshot()["events"]


def test_wait_requires_delivered_question_and_resume_condition(team, monkeypatch):
    monkeypatch.setattr(h, "own_terminal", lambda *_: None)
    h.send("demo", "boss", "approval", "Need user approval")
    with pytest.raises(typer.BadParameter, match="delivered question"):
        inbox.disposition("demo", "approval", "awaiting_user", "Deployment approval",
                          ["reviewed plan"], "boss", None, None)
    inbox.disposition("demo", "approval", "awaiting_user", "Deployment approval",
                      ["reviewed plan"], "boss", "user-message-5", "User approves plan")
    assert snapshot()["events"][0]["wait"] == {
        "owner": "user", "delivery_state": "delivered", "question_ref": "user-message-5",
        "resume_condition": "User approves plan"}


def test_projection_repairs_interrupted_publish_and_noop_keeps_generation(team, monkeypatch):
    monkeypatch.setattr(h, "own_terminal", lambda *_: None)
    original = inbox.publish
    with monkeypatch.context() as fail:
        fail.setattr(inbox, "publish", Mock(side_effect=OSError("disk interrupted")))
        with pytest.raises(OSError):
            h.send("demo", "boss", "repair", "retained intent")
    assert "repair" in h.load("demo")["messages"]
    h.send("demo", "boss", "repair", "retained intent")
    before = snapshot()["generation"]
    with h.locked("demo") as data:
        original(data)
    assert snapshot()["generation"] == before
    assert len(snapshot()["events"]) == 1


def test_routing_ignores_forged_or_unbound_thread_role(team):
    assert inbox.routing_context(THREAD)["objective"] == "Resolve owner overlaps"
    data = h.load("demo")
    data["members"]["boss"]["spec"]["role"] = "worker"
    # Deliberately leave stale snapshot, as after a stopped owner/rebind.
    h.path_for("demo").write_text(json.dumps(data))
    assert inbox.routing_context(THREAD) is None
    assert inbox.routing_context(OTHER) is None
    assert inbox.routing_context("../escape") is None


def test_supervisor_floor_respects_explicit_route_and_policy():
    config = default_config()
    config.routing.switching.downgrade_confidence = 0
    context = RouteContext(session_id=THREAD, latest_prompt="list files",
                           current_tier=Tier.FAST, coordination_role="supervisor",
                           ongoing_objective="Deliver a cross-repository release")
    routed = Router(config).route(context)
    assert routed.tier >= Tier.SMART
    assert ReasonCode.SUPERVISOR_CAPABILITY_FLOOR in routed.reason_codes
    worker = Router(config).route(context.model_copy(update={"coordination_role": "worker"}))
    assert worker.tier < Tier.SMART
    manual = Router(config).route(context.model_copy(update={"latest_prompt": "@fast list files"}))
    assert manual.tier == Tier.FAST
    config.policy.max_tier = "normal"
    assert Router(config).route(context).tier == Tier.NORMAL


def test_wait_resume_keeps_receipt_and_cannot_rewrite_wait(team, monkeypatch):
    monkeypatch.setattr(h, "own_terminal", lambda *_: None)
    h.send("demo", "boss", "approval", "Need approval")
    args = ("demo", "approval", "awaiting_user", "Approval", ["plan"], "boss")
    inbox.disposition(*args, "question-1", "Exact approval")
    with pytest.raises(typer.BadParameter, match="already dispositioned"):
        inbox.disposition(*args, "question-2", "New condition")
    inbox.inbox_resume("demo", "approval", ["user-approved-plan-1"], "boss")
    entry = h.load("demo")["messages"]["approval"]["coordination_event"]
    assert len(snapshot()["events"]) == 1
    assert snapshot()["events"][0]["kind"] == "wait_resolved"
    assert snapshot()["events"][0]["resolves_event"] == "approval"
    assert snapshot()["events"][0]["actionable"]
    assert "wait" not in entry
    assert entry["wait_resolution"]["wait"]["question_ref"] == "question-1"
    assert entry["wait_resolution"]["evidence"] == ["user-approved-plan-1"]
    inbox.inbox_resume("demo", "approval", ["user-approved-plan-1"], "boss")
    assert len(snapshot()["events"]) == 1


def test_absent_thread_cannot_consume_unbound_recipient(team, monkeypatch):
    monkeypatch.delenv("CODEX_THREAD_ID")
    with pytest.raises(typer.BadParameter, match="bound supervisor"):
        inbox.recipient(team, "nonexistent")


def test_legacy_anchor_migrates_from_live_registry_before_ledger_save(team, monkeypatch, tmp_path):
    data = h.load("demo")
    del data["members"]["boss"]
    data["anchor_terminal"] = "native-supervisor"
    directory = tmp_path / "registry"
    directory.mkdir()
    import os
    (directory / f"{THREAD}.json").write_text(json.dumps({
        "terminal_id": "native-supervisor", "pid": os.getpid()}))
    monkeypatch.setattr(h.tui, "registry_path", lambda *_: directory / "unused.json")
    with h.locked("demo"):
        # The same native thread is now represented by an anchor; retire old test projection.
        inbox.path_for(THREAD).unlink()
        h.save("demo", data)
    assert h.load("demo")["anchor_thread"] == THREAD
    assert snapshot()["member"] == "supervisor"
    assert inbox.routing_context(THREAD)["role"] == "supervisor"


def test_informational_reports_do_not_create_coordination_debt(team, monkeypatch):
    monkeypatch.setattr(h, "own_terminal", lambda *_: None)
    h.send("demo", "boss", "info", "Progress report", actionable=False)
    assert not snapshot()["events"]
    assert h.load("demo")["messages"]["info"]["coordination_event"]["actionable"] is False
    h.send("demo", "boss", "info", "Progress report", actionable=False)
    with pytest.raises(typer.BadParameter, match="different content"):
        h.send("demo", "boss", "info", "Progress report", actionable=True)


def test_projection_compacts_history_and_exposes_pending_overflow(team):
    data = h.load("demo")
    for n in range(300):
        key = f"history-{n}"
        message = {"member": "boss", "from": "coordinator", "text": "x" * 50000,
                   "state": "queued"}
        entry = inbox.event(key, message, "demo")
        entry.update(state="dispositioned", actionable=False)
        message["coordination_event"] = entry
        data["messages"][key] = message
    with h.locked("demo"):
        h.save("demo", data)
    assert snapshot()["events"] == []
    assert snapshot()["overflow"]["events"] == 0
    for n in range(130):
        key = f"pending-{n}"
        message = {"member": "boss", "from": "coordinator", "text": "🪂" * 50000,
                   "state": "queued"}
        message["coordination_event"] = inbox.event(key, message, "demo")
        data["messages"][key] = message
    with h.locked("demo"):
        h.save("demo", data)
    value = snapshot()
    assert len(value["events"]) <= 128
    assert value["overflow"]["events"] == 130-len(value["events"])
    assert inbox.path_for(THREAD).stat().st_size <= 262144
    assert len(value["events"][0]["message"].encode()) <= 1024
    for entry in value["events"]:
        data["messages"][entry["id"]]["coordination_event"].update(
            state="dispositioned", actionable=False)
    with h.locked("demo"):
        h.save("demo", data)
    assert snapshot()["events"][0]["id"] == f"pending-{len(value['events'])}"
    assert len(data["messages"]) == 430


def test_observation_refresh_retains_generation_but_stale_child_needs_reconcile(team):
    import time
    data = h.load("demo")
    child = data["members"]["worker"]
    child["terminal_observation"] = {"at": time.time(), "terminal_state": "live",
                                     "reported_state": "working"}
    with h.locked("demo"):
        h.save("demo", data)
    value = snapshot()
    assert value["live_children"][0]["state"] == "running"
    assert value["live_children"][0]["source"] == "herdr-core"
    child["terminal_observation"]["at"] = time.time()
    with h.locked("demo"):
        h.save("demo", data)
    assert snapshot()["generation"] == value["generation"]
    child["terminal_observation"]["at"] -= 121
    with h.locked("demo"):
        h.save("demo", data)
    assert snapshot()["live_children"][0]["state"] == "unknown"
    assert snapshot()["live_children"][0]["reconcile_required"]
    assert snapshot()["generation"] > value["generation"]


def test_coordination_handoff_requires_owner_and_executable_next_action(team, monkeypatch):
    monkeypatch.setattr(h, "own_terminal", lambda *_: None)
    h.send("demo", "boss", "overlap", "owner overlap")
    with pytest.raises(typer.BadParameter, match="owner and exact next action"):
        inbox.disposition("demo", "overlap", "owner_handoff", "asked the worker",
                          ["message receipt"], "boss", None, None)


def test_blocked_anchor_never_attempts_pane_prompt_and_preserves_event(team, monkeypatch):
    data = h.load("demo")
    del data["members"]["boss"]
    data.update(anchor_terminal="native-supervisor", anchor_thread=THREAD)
    inbox.path_for(THREAD).unlink()
    with h.locked("demo"):
        h.save("demo", data)
    monkeypatch.setattr(h.tui, "panes", lambda *_: [{"terminal_id": "native-supervisor",
        "pane_id": "w1:p1", "agent": "codex", "agent_status": "blocked"}])
    command = Mock()
    monkeypatch.setattr(h.tui, "command", command)
    h.send("demo", "supervisor", "blocked-prompt", "Need handover")
    assert snapshot()["events"][0]["delivery"]["state"] == "pending"
    assert h.load("demo")["messages"]["blocked-prompt"]["state"] == "queued"
    command.assert_not_called()


def test_hook_applies_bound_role_objective_and_excludes_native_subagents(team, tmp_path):
    import io

    from agentroute.audit import AuditStore
    from agentroute.hook import codex_user_prompt_submit
    config = default_config()
    config.routing.switching.downgrade_confidence = 0
    store = AuditStore(tmp_path / "audit.jsonl")
    transcript = tmp_path / "portable-rollout.jsonl"
    transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": THREAD}}) + "\n")
    payload = {"session_id": THREAD, "turn_id": "short", "model": "gpt-5.6-terra",
               "prompt": "list files", "transcript_path": str(transcript)}
    out = io.StringIO()
    assert codex_user_prompt_submit(io.StringIO(json.dumps(payload)), out,
                                    config=config, store=store) == 0
    rows = list(store.rows_since())
    assert "SUPERVISOR_CAPABILITY_FLOOR" in rows[-1]["reason_codes"]
    payload.update(agent_id="bounded-child", turn_id="child")
    assert codex_user_prompt_submit(io.StringIO(json.dumps(payload)), io.StringIO(),
                                    config=config, store=store) == 0
    assert "SUPERVISOR_CAPABILITY_FLOOR" not in list(store.rows_since())[-1]["reason_codes"]


def test_monitor_health_supersession_and_cooldown_keep_latest_actionable(team, monkeypatch):
    from agentroute import herdr_lifecycle as lifecycle
    data = h.load("demo")
    data["members"]["supervisor"] = data["members"].pop("boss")
    data["monitor"] = {"live_review_recipients": ["supervisor"]}
    inbox.path_for(THREAD).unlink()
    with h.locked("demo"):
        h.save("demo", data)
    monkeypatch.setattr(h, "own_terminal", lambda *_: None)
    alerts = ["worker: blocked"]
    monkeypatch.setattr(lifecycle, "poll", lambda *_: {
        "team": "demo", "checked_at": 1, "alerts": list(alerts),
        "notification_alerts": list(alerts)})
    lifecycle.monitor("demo", False, True, 900, 300, 30)
    first = snapshot()["events"][0]["id"]
    alerts.append("worker: checkpoint overdue")
    lifecycle.monitor("demo", False, True, 900, 300, 30)
    value = snapshot()
    assert len(value["events"]) == 1 and value["events"][0]["id"] != first
    old = h.load("demo")["messages"][first]["coordination_event"]
    assert old["disposition"]["action"] == "superseded"
    assert old["disposition"]["evidence"]
    latest = value["events"][0]["id"]
    alerts.clear()
    lifecycle.monitor("demo", False, True, 900, 300, 30)
    assert not snapshot()["events"]
    assert h.load("demo")["messages"][latest]["coordination_event"]["disposition"][
        "action"] == "resolved"
    alerts.append("worker: blocked")
    lifecycle.monitor("demo", False, True, 900, 300, 30)
    assert snapshot()["events"][0]["id"] != first


def test_projection_rejects_symlink_and_repairs_directory_mode(team):
    path = inbox.path_for(THREAD)
    path.parent.chmod(0o755)
    with h.locked("demo") as data:
        h.save("demo", data)
    assert path.parent.stat().st_mode & 0o777 == 0o700
    path.unlink()
    path.symlink_to(path.parent / "elsewhere.json")
    with h.locked("demo") as data, pytest.raises(ValueError, match="symlinks"):
        h.save("demo", data)


def test_archived_children_do_not_overflow_and_wait_history_cannot_hide_actionable(team):
    data = h.load("demo")
    data["members"].pop("worker")
    for n in range(140):
        data["members"][f"old-{n}"] = {"spec": {"role": "worker"},
                                       "cleanup": {"state": "archived"}}
        key = f"wait-{n}"
        message = {"member": "boss", "from": "worker", "text": "Waiting", "state": "queued"}
        entry = inbox.event(key, message, "demo")
        entry.update(state="dispositioned", actionable=False, wait={"owner": "user",
            "delivery_state": "delivered", "question_ref": key, "resume_condition": "User answers"})
        message["coordination_event"] = entry
        data["messages"][key] = message
    message = {"member": "boss", "from": "worker", "text": "New overlap", "state": "queued"}
    message["coordination_event"] = inbox.event("new-overlap", message, "demo")
    data["messages"]["new-overlap"] = message
    with h.locked("demo"):
        h.save("demo", data)
    value = snapshot()
    assert value["live_children"] == []
    assert value["overflow"]["children"] == 0
    assert value["events"][0]["id"] == "new-overlap"
    assert value["overflow"]["events"] == 0
    assert value["overflow"]["waiting_events"] > 0
    data["members"]["current"] = {"spec": {"role": "worker"}, "launch": "started"}
    with h.locked("demo"):
        h.save("demo", data)
    assert [child["id"] for child in snapshot()["live_children"]] == ["current"]


def test_enrollment_is_explicit_bound_and_role_routing_does_not_depend_on_it(team, monkeypatch):
    with h.locked("demo") as data:
        data.pop("inbox_consumer")
        inbox.path_for(THREAD).unlink()
        h.save("demo", data)
    monkeypatch.setattr(h, "own_terminal", Mock())
    h.send("demo", "boss", "before-enable", "actionable report")
    assert not inbox.path_for(THREAD).exists()
    assert inbox.routing_context(THREAD)["role"] == "supervisor"
    assert h.load("demo")["messages"]["before-enable"]["delivery_hold"] == (
        "native_inbox_enrollment_required")
    with pytest.raises(typer.BadParameter, match="Version 1"):
        inbox.inbox_enable("demo", 2, ["native-receipt"])
    inbox.inbox_enable("demo", 1, ["native-build-sha+canary-receipt"])
    assert snapshot()["events"][0]["id"] == "before-enable"
    generation = snapshot()["generation"]
    inbox.inbox_enable("demo", 1, ["native-build-sha+canary-receipt"])
    assert snapshot()["generation"] == generation
    with pytest.raises(typer.BadParameter, match="different binding/evidence"):
        inbox.inbox_enable("demo", 1, ["different-native"])
    h.own_terminal.assert_not_called()


def test_execution_ready_preparation_and_assigned_coordination_feed_stop_guard(team, monkeypatch):
    items = {"parent": {"id": "parent", "next_step": {"state": "active"}},
             "prep": {"id": "prep", "next_action": "Prepare authorized source"},
             "overlap": {"id": "overlap", "next_step": {"state": "coordination_required"}}}
    ready = ["prep"]

    def packet_command(data, action, *args):
        if action == "next":
            return json.dumps([{"packet": "unrelated", "id": "ignored"}] + [
                {"packet": "packet", "id": key} for key in ready])
        key = args[-1]
        return json.dumps({"protocol_version": 1, "namespace": "markster", "packet": "packet",
            "item": key, "revision": 1, "actionable": key != "parent",
            "claimable": key == "prep", "coordination_required": key == "overlap",
            "assignment": {"session": "existing-worker"} if key == "overlap" else None,
            "next_step": {"id": "prepare", "action": "Resolve exact file owner", "state":
                "coordination_required" if key == "overlap" else "ready"},
            "outcome_wait": {"state": "awaiting_user", "question_ref": "delivered-question"}})

    monkeypatch.setattr(h, "packet_command", packet_command)
    with h.locked("demo") as data:
        inbox.sync_packet_steps(data, items, 1)
        h.save("demo", data)
    value = snapshot()
    assert len(value["events"]) == 2
    assert all(entry["kind"] == "packet_step" for entry in value["events"])
    assert {child["id"] for child in value["live_children"] if child["state"] == "queued"} == {
        "packet:packet/prep@1", "packet:packet/overlap@1"}
    messages = h.load("demo")["messages"]
    assert any(message["execution"]["outcome_wait"]["question_ref"] == "delivered-question"
               for message in messages.values())
    # Actual readiness/ownership change supersedes the event; a recorded disposition alone
    # cannot erase the queued executable step guard.
    ready.clear()
    items["overlap"]["next_step"]["state"] = "active"
    with h.locked("demo") as data:
        inbox.sync_packet_steps(data, items, 2)
        h.save("demo", data)
    assert not snapshot()["events"]
    assert not any(child["state"] == "queued" for child in snapshot()["live_children"])


def test_due_owned_step_wakes_supervisor_without_creating_an_unclaimed_child(team, monkeypatch):
    assignment = {"session": "existing-worker", "at": "2026-11-25T10:00:00Z"}
    owned = {"id": "owned", "revision": 7, "status": "active", "assignment": assignment,
             "next_step": {"id": "verify", "state": "active", "action": "Verify deployment"}}
    items = {"owned": owned}
    now = 1795608000  # 12:00 UTC
    pending = []

    def packet_command(data, action, *args):
        if action == "next":
            return "[]"
        return json.dumps({"protocol_version": 1, "namespace": "markster", "packet": "packet",
                           "item": "owned", "revision": owned["revision"], "actionable": True,
                           "claimable": False, "assignment": assignment,
                           "pending_operations": pending, "next_step": owned["next_step"]})

    monkeypatch.setattr(h, "packet_command", packet_command)

    def tick(at):
        with h.locked("demo") as data:
            inbox.sync_packet_steps(data, items, at, {"boss"})
            h.save("demo", data)

    tick(now)
    row, = snapshot()["events"]
    assert row["kind"] == "owner_followup"
    assert "existing-worker" in row["message"] and "released the claim" in row["message"]
    assert not any(child["state"] == "queued" for child in snapshot()["live_children"])
    inbox.inbox_ack("demo", row["id"], "boss")
    owned["revision"] += 1
    owned["checkpoint"] = {"at": "2026-11-25T12:00:30Z", "session": "existing-worker"}
    owned["next_review"] = "2099-01-01T00:00:00Z"
    owned["next_step"]["action"] = "Verify the same deployment again"
    tick(now + 60)
    assert [entry["id"] for entry in snapshot()["events"]] == [row["id"]]
    owned["revision"] += 1
    owned["operations"] = {"test": {"state": "verified", "fingerprint": "commit-a",
                                    "target": "regression test", "evidence": ["test receipt"]}}
    from agentroute import progress_evidence
    monkeypatch.setattr(progress_evidence, "_receipts", lambda *args: {"source-verified run"})
    tick(now + 120)
    assert not snapshot()["events"]
    tick(now + 1921)
    later, = snapshot()["events"]
    assert later["id"] != row["id"]
    assert "Passing CI for the observed Git revision" in later["message"]
    pending.append("deploy-unknown")
    tick(now + 1981)
    assert not snapshot()["events"]


def test_ledger_directory_fsync_precedes_native_publish(team, monkeypatch):
    order = []
    original = inbox.atomic_write
    monkeypatch.setattr(h.os, "fsync", lambda descriptor: order.append("fsync"))
    monkeypatch.setattr(inbox, "publish_roles", lambda _: order.append("roles"))
    monkeypatch.setattr(inbox, "publish", lambda _: order.append("publish"))
    with h.locked("demo") as data:
        h.save("demo", data)
    assert order == ["fsync", "fsync", "roles", "publish"]
    monkeypatch.setattr(inbox, "atomic_write", original)


@pytest.mark.parametrize("field", ["evidence", "question_ref", "resume_condition"])
def test_whitespace_wait_receipts_are_rejected(team, monkeypatch, field):
    monkeypatch.setattr(h, "own_terminal", lambda *_: None)
    h.send("demo", "boss", "wait", "approval")
    args = {"team": "demo", "event_id": "wait", "action": "awaiting_user",
            "reason": "Need approval",
            "evidence": ["plan"], "member": "boss", "question_ref": "question",
            "resume_condition": "Explicit approval"}
    args[field] = [" "] if field == "evidence" else " "
    with pytest.raises(typer.BadParameter):
        inbox.disposition(**args)
    with pytest.raises(typer.BadParameter):
        inbox.inbox_resume("demo", "wait", [" "], "boss")


def test_legacy_ack_command_handles_native_queued_event_without_faking_transport(team, monkeypatch):
    from agentroute import herdr_lifecycle as lifecycle
    monkeypatch.setenv("AGENTROUTE_HERDR_TEAM", "demo")
    monkeypatch.setenv("AGENTROUTE_HERDR_MEMBER", "boss")
    h.send("demo", "boss", "native-receipt", "coordination")
    lifecycle.ack("demo", "native-receipt")
    message = h.load("demo")["messages"]["native-receipt"]
    assert message["state"] == "queued"
    assert message["coordination_event"]["state"] == "acked"
    assert snapshot()["events"][0]["actionable"]


def test_reeligible_packet_step_has_fresh_epoch_even_when_consumer_misses_gap(team, monkeypatch):
    ready = True
    item = {"id": "prep", "next_action": "Finish authorized source"}

    def packet_command(data, action, *args):
        if action == "next":
            return json.dumps([{"packet": "packet", "id": "prep"}] if ready else [])
        return json.dumps({"protocol_version": 1, "namespace": "markster", "packet": "packet",
            "item": "prep", "revision": 1, "actionable": True, "claimable": True,
            "coordination_required": False, "assignment": None,
            "next_step": {"id": "source", "action": "Finish authorized source", "state": "ready"}})

    monkeypatch.setattr(h, "packet_command", packet_command)
    with h.locked("demo") as data:
        inbox.sync_packet_steps(data, {"prep": item}, 1)
        h.save("demo", data)
    first = snapshot()["events"][0]["id"]
    child = snapshot()["live_children"][-1]["id"]
    inbox.disposition("demo", first, "owner_handoff", "Existing worker retained",
                      ["existing-worker receipt"], "boss", None, None,
                      "existing-worker", "Finish claimed source")
    ready = False  # Claimed by a worker, not yet observed by the native consumer.
    with h.locked("demo") as data:
        inbox.sync_packet_steps(data, {"prep": item}, 2)
        h.save("demo", data)
    ready = True  # Released for a fresh coordination decision, with the same step identity.
    with h.locked("demo") as data:
        inbox.sync_packet_steps(data, {"prep": item}, 3)
        h.save("demo", data)
    second = snapshot()["events"][0]["id"]
    assert first != second
    assert child != snapshot()["live_children"][-1]["id"]
    assert h.load("demo")["packet_readiness"]["epochs"]["prep"] == 2
    with h.locked("demo") as data:
        inbox.sync_packet_steps(data, {"prep": item}, 4)
        h.save("demo", data)
    assert [entry["id"] for entry in snapshot()["events"]] == [second]
    assert h.load("demo")["packet_readiness"]["epochs"]["prep"] == 2


def test_operator_admission_resolution_is_bound_private_immutable_and_does_not_edit_cursor(team):
    root = inbox.codex_home()
    cursor = root / "supervisor-inbox-cursors" / f"{THREAD}.json"
    inbox.atomic_write(cursor, {"generation": 7, "suspended": False,
                                "reservation": "token_1-Ab", "in_flight": False})
    before = cursor.read_bytes()
    inbox.admission_reconcile("demo", "boss", "token_1-Ab", "not_admitted",
                              ["verified-no-admission"], "exact-synthetic-user-decision")
    path = root / "supervisor-admission-resolutions" / THREAD / "token_1-Ab.json"
    first = path.read_bytes()
    value = json.loads(first)
    assert value["thread_id"] == THREAD and value["reservation"] == "token_1-Ab"
    assert value["decision"] == "not_admitted" and value["authority"]
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert cursor.read_bytes() == before
    inbox.atomic_write(cursor, {"generation": 7, "suspended": False, "reservation": None,
                                "in_flight": False, "last_resolution": "token_1-Ab"})
    inbox.admission_reconcile("demo", "boss", "token_1-Ab", "not_admitted",
                              ["verified-no-admission"], "exact-synthetic-user-decision")
    assert path.read_bytes() == first
    with pytest.raises(typer.BadParameter, match="immutable"):
        inbox.admission_reconcile("demo", "boss", "token_1-Ab", "completed",
                                  ["verified-terminal"], "different-decision")
    for token in ("../escape", "a/b", "x" * 161):
        with pytest.raises(typer.BadParameter, match="token"):
            inbox.admission_reconcile("demo", "boss", token, "interrupted", ["receipt"], "decision")
    with pytest.raises(typer.BadParameter, match="recipient"):
        inbox.admission_reconcile("demo", "worker", "token", "interrupted", ["receipt"], "decision")
    with pytest.raises(typer.BadParameter, match="nonempty"):
        inbox.admission_reconcile("demo", "boss", "token", "interrupted", [" "], "decision")
    with pytest.raises(typer.BadParameter, match="nonempty"):
        inbox.admission_reconcile("demo", "boss", "token", "interrupted", ["receipt"], " ")


def test_admission_resolution_rejects_unrelated_unresolved_and_insecure_cursor(team):
    cursor = inbox.codex_home() / "supervisor-inbox-cursors" / f"{THREAD}.json"
    value = {"generation": 8, "suspended": False, "reservation": None,
             "admission_token": "active-token", "in_flight": True}
    inbox.atomic_write(cursor, value)
    args = ("demo", "boss", "unrelated-token", "interrupted", ["receipt"], "exact-user-decision")
    with pytest.raises(typer.BadParameter, match="current unresolved"):
        inbox.admission_reconcile(*args)
    cursor.chmod(0o644)
    with pytest.raises(typer.BadParameter, match="private"):
        inbox.admission_reconcile("demo", "boss", "active-token", "interrupted",
                                  ["receipt"], "exact-user-decision")
    cursor.chmod(0o600)
    value.update(in_flight=False)
    inbox.atomic_write(cursor, value)
    with pytest.raises(typer.BadParameter, match="current unresolved"):
        inbox.admission_reconcile("demo", "boss", "active-token", "interrupted",
                                  ["receipt"], "exact-user-decision")
    value.update(in_flight=True)
    inbox.atomic_write(cursor, value)
    inbox.admission_reconcile("demo", "boss", "active-token", "interrupted",
                              ["receipt"], "exact-user-decision")


def test_only_due_explicit_external_worker_waits_create_stable_review_events(team):
    wait = {"state": "waiting_external", "reason": "Provider check queued",
            "owner": "existing-worker",
            "resume_when": "Exact known watch completes", "event_ref": "watch-handle-1"}
    items = {
        "due": {"id": "due", "status": "blocked", "next_review": "1970-01-01T00:00:02+00:00",
                "next_step": {"state": "waiting_external", "wait": wait}},
        "future": {"id": "future", "status": "blocked", "next_review": "2099-01-01T00:00:00+00:00",
                   "outcome_wait": wait},
        "legacy": {"id": "legacy", "status": "blocked", "next_review": "1970-01-01T00:00:01Z"},
        "user": {"id": "user", "status": "blocked", "next_review": "1970-01-01T00:00:01Z",
                 "outcome_wait": {**wait, "state": "awaiting_user"}},
        "done": {"id": "done", "status": "done", "next_review": "1970-01-01T00:00:01Z",
                 "outcome_wait": wait},
        "prep": {"id": "prep", "status": "blocked", "next_review": "1970-01-01T00:00:01Z",
                 "outcome_wait": wait, "next_step": {"state": "ready"}}}
    with h.locked("demo") as data:
        inbox.sync_due_reviews(data, items, 1)
        h.save("demo", data)
    assert not snapshot()["events"]
    with h.locked("demo") as data:
        inbox.sync_due_reviews(data, items, 2)
        h.save("demo", data)
    first = snapshot()["events"][0]
    assert len(snapshot()["events"]) == 1 and first["kind"] == "deadline_review"
    assert "no effect" in first["message"]
    inbox.disposition("demo", first["id"], "resolved", "Reviewed exact watch",
                      ["watch-receipt"], "boss")
    with h.locked("demo") as data:
        inbox.sync_due_reviews(data, items, 3)
        h.save("demo", data)
    assert not snapshot()["events"]  # No repeated inference for the same reviewed deadline.
    items["due"]["next_review"] = "1970-01-01T00:00:04Z"
    items["due"]["next_step"]["wait"] = {**wait, "reason": "Still waiting on the same watch"}
    with h.locked("demo") as data:
        inbox.sync_due_reviews(data, items, 4)
        h.save("demo", data)
    assert not snapshot()["events"]
    items["due"]["next_step"]["wait"]["event_ref"] = "watch-handle-2"
    with h.locked("demo") as data:
        inbox.sync_due_reviews(data, items, 5)
        h.save("demo", data)
    assert snapshot()["events"][0]["id"] != first["id"]


def test_future_worker_review_cannot_defer_stalled_handoff_forever(team):
    item = {"id": "handoff", "status": "active", "revision": 1,
            "assignment": {"session": OTHER, "at": "1970-01-01T00:00:00Z"},
            "next_step": {"id": "accept", "state": "waiting_worker",
                          "wait": {"owner": OTHER, "event_ref": "result-1"}},
            "next_review": "2099-01-01T00:00:00Z"}
    with h.locked("demo") as data:
        inbox.sync_due_reviews(data, {"handoff": item}, 120)
        assert not data["messages"]
        inbox.sync_due_reviews(data, {"handoff": item}, 1801)
        key, = data["messages"]
        item.update(revision=2, next_review="2099-02-01T00:00:00Z")
        inbox.sync_due_reviews(data, {"handoff": item}, 1861)
        assert list(data["messages"]) == [key]
        assert item["assignment"]["session"] == OTHER


def test_malformed_explicit_review_deadline_has_one_stable_diagnostic(team):
    items = {"invalid": {"id": "invalid", "status": "blocked", "next_review": "not-a-date",
                         "outcome_wait": {"state": "waiting_external"}},
             "naive": {"id": "naive", "status": "blocked", "next_review": "2026-01-01T00:00:00",
                       "next_step": {"state": "waiting_worker", "wait": {}}}}
    with h.locked("demo") as data:
        inbox.sync_due_reviews(data, items, 1)
        h.save("demo", data)
    initial = snapshot()
    assert len(initial["events"]) == 2
    assert all(entry["kind"] == "deadline_diagnostic" for entry in initial["events"])
    with h.locked("demo") as data:
        inbox.sync_due_reviews(data, items, 2)
        h.save("demo", data)
    assert snapshot()["generation"] == initial["generation"]


def test_native_receipts_require_exact_bound_admitted_turn_and_preserve_action(team, monkeypatch):
    h.send("demo", "boss", "first", "First report")
    h.send("demo", "boss", "second", "Second report")
    root = inbox.codex_home() / "supervisor-delivery-receipts" / THREAD
    receipt = root / "token-1.json"
    record = {"version": 1, "thread_id": OTHER, "turn_id": "turn-1",
              "admission_token": "token-1", "event_ids": ["first"]}
    inbox.atomic_write(receipt, record)
    root.parent.chmod(0o700)
    with h.locked("demo") as data:
        assert inbox.apply_admission_receipts(data) == 0
        assert data["messages"]["first"]["coordination_event"]["state"] == "persisted"
    record["thread_id"] = THREAD
    inbox.atomic_write(receipt, record)
    with h.locked("demo") as data:
        assert inbox.apply_admission_receipts(data) == 1
        entry = data["messages"]["first"]["coordination_event"]
        assert entry["state"] == "delivered" and entry["actionable"]
        assert entry["delivery"]["turn_id"] == "turn-1"
        assert data["messages"]["second"]["coordination_event"]["state"] == "persisted"
        assert inbox.apply_admission_receipts(data) == 0
        h.save("demo", data)
    assert snapshot()["events"][0]["state"] == "delivered"
    record.update(admission_token="token-2", turn_id="turn-2", event_ids=["second"])
    inbox.atomic_write(root / "token-2.json", record)
    with h.locked("demo") as data:
        assert inbox.apply_admission_receipts(data) == 1
        assert data["messages"]["second"]["coordination_event"]["delivery"]["turn_id"] == "turn-2"


def test_native_receipts_reject_insecure_and_unbound_files(team):
    h.send("demo", "boss", "first", "Report")
    path = inbox.codex_home() / "supervisor-delivery-receipts" / THREAD / "token.json"
    inbox.atomic_write(path, {"version": 1, "thread_id": THREAD, "turn_id": "turn",
                              "admission_token": "different", "event_ids": ["first"]})
    path.parent.parent.chmod(0o700)
    with h.locked("demo") as data:
        assert inbox.apply_admission_receipts(data) == 0
    inbox.atomic_write(path, {"version": 1, "thread_id": THREAD, "turn_id": "turn",
                              "admission_token": "token", "event_ids": ["first"]})
    path.chmod(0o644)
    with h.locked("demo") as data:
        assert inbox.apply_admission_receipts(data) == 0


def test_fired_wait_uses_native_owner_inbox_and_receipt_once(team, monkeypatch, tmp_path):
    from agentroute import waits
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    monkeypatch.setattr(h, "own_terminal", lambda *args: {"state": "live", "address": "t1"})
    w = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    waits.check_pending(now=1002)
    client = Mock()
    assert waits.deliver(waits.find(w["id"])[0], client, now=1002) == "inbox_pending"
    entry = h.load("demo")["messages"]["wait-" + w["id"]]
    assert entry["target_thread"] == THREAD
    assert snapshot()["events"][0]["id"] == "wait-" + w["id"]
    assert waits.deliver(waits.find(w["id"])[0], client, now=1003) == "inbox_pending"
    assert len(h.load("demo")["messages"]) == 1
    client.assert_not_called()
    # Recipient may read its own result while native admission receipt is pending.
    assert waits.record_recipient(w["id"], THREAD)["recipient_read"]
    root = inbox.codex_home() / "supervisor-delivery-receipts" / THREAD
    root.mkdir(parents=True, mode=0o700)
    (root.parent).chmod(0o700)
    receipt = root / "token123.json"
    receipt.write_text(json.dumps({"version": 1, "thread_id": THREAD, "turn_id": "turn-1",
                                   "admission_token": "token123",
                                   "event_ids": ["wait-" + w["id"]]}))
    receipt.chmod(0o600)
    assert waits.deliver(waits.find(w["id"])[0], client, now=1004) == "delivered"
    assert waits.find(w["id"])[0]["delivery"]["turn_id"] == "turn-1"
    assert waits.find(w["id"])[0]["state"] == "delivered"


@pytest.mark.parametrize("manual_pause", [False, True])
def test_inbox_receipt_retries_goal_release(team, monkeypatch, tmp_path, manual_pause):
    from agentroute import waits
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    monkeypatch.setattr(h, "own_terminal", lambda *args: {"state": "live", "address": "t1"})
    w = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    waits.update(
        w["id"],
        lambda record: record["goal"].update(
            paused_by_wait=True,
            pause_snapshot={"status": "paused"},
            mutation_guard={"fixture": True},
        ),
    )
    monkeypatch.setattr(waits, "goal_log_unchanged", lambda *args: True)
    waits.check_pending(now=1002)
    client = Mock(side_effect=OSError("goal server unavailable"))
    assert waits.deliver(waits.find(w["id"])[0], client, now=1002) == "inbox_pending"
    entry = h.load("demo")["messages"]["wait-" + w["id"]]
    assert entry["target_thread"] == THREAD
    assert snapshot()["events"][0]["id"] == "wait-" + w["id"]
    assert waits.deliver(waits.find(w["id"])[0], client, now=1003) == "inbox_pending"
    assert len(h.load("demo")["messages"]) == 1
    client.assert_not_called()
    # Recipient may read its own result while native admission receipt is pending.
    assert waits.record_recipient(w["id"], THREAD)["recipient_read"]
    root = inbox.codex_home() / "supervisor-delivery-receipts" / THREAD
    root.mkdir(parents=True, mode=0o700)
    (root.parent).chmod(0o700)
    receipt = root / "token123.json"
    receipt.write_text(json.dumps({"version": 1, "thread_id": THREAD, "turn_id": "turn-1",
                                   "admission_token": "token123",
                                   "event_ids": ["wait-" + w["id"]]}))
    receipt.chmod(0o600)
    assert waits.deliver(waits.find(w["id"])[0], client, now=1004) == "delivered"
    assert waits.find(w["id"])[0]["delivery"]["turn_id"] == "turn-1"
    assert waits.find(w["id"])[0]["state"] == "delivered"


    assert waits.find(w["id"])[0]["goal"]["release"]["state"] == "retry"

    import contextlib

    if manual_pause:
        monkeypatch.setattr(waits, "goal_log_unchanged", lambda *args: False)
    rpc = Mock()
    rpc.request.side_effect = [
        {"goal": {"status": "paused"}},
        {"goal": {"status": "active"}},
    ]
    assert waits.tick(lambda: contextlib.nullcontext(rpc), now=1035) == 0
    methods = ["thread/goal/get"]
    if not manual_pause:
        methods.append("thread/goal/set")
    assert [call.args[0] for call in rpc.request.call_args_list] == methods
    expected = "ownership_unverified" if manual_pause else "resumed"
    assert waits.find(w["id"])[0]["goal"]["release"]["state"] == expected
    assert len(h.load("demo")["messages"]) == 1


def test_unenrolled_supervisor_never_falls_back_to_shared_or_terminal(team, monkeypatch, tmp_path):
    from agentroute import waits
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    with h.locked("demo") as data:
        data.pop("inbox_consumer")
        h.save("demo", data)
    w = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    waits.check_pending(now=1002)
    client = Mock()
    assert waits.deliver(waits.find(w["id"])[0], client, now=1002) == "owner_hold"
    assert "not enrolled" in waits.find(w["id"])[0]["delivery"]["last_error"]
    client.assert_not_called()


def test_wait_reconciles_disposition_without_native_receipt_race(team, monkeypatch, tmp_path):
    from agentroute import waits
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    monkeypatch.setattr(h, "own_terminal", lambda *args: {"state": "live", "address": "t1"})
    w = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    waits.check_pending(now=1002)
    assert waits.deliver(waits.find(w["id"])[0], Mock(), now=1002) == "inbox_pending"
    with h.locked("demo") as data:
        e = data["messages"]["wait-" + w["id"]]["coordination_event"]
        e.update(state="dispositioned", actionable=False)
        h.save("demo", data)
    assert waits.deliver(waits.find(w["id"])[0], Mock(), now=1003) == "delivered"
    assert waits.find(w["id"])[0]["delivery"]["turn_id"] is None


def test_projected_wait_never_falls_back_when_owner_ledger_disappears(team, monkeypatch, tmp_path):
    from agentroute import waits
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    monkeypatch.setattr(h, "own_terminal", lambda *args: {"state": "live", "address": "t1"})
    w = waits.register(THREAD, "timer", {}, timeout=1, now=1000)
    waits.check_pending(now=1002)
    client = Mock()
    assert waits.deliver(waits.find(w["id"])[0], client, now=1002) == "inbox_pending"
    h.path_for("demo").unlink()
    assert waits.deliver(waits.find(w["id"])[0], client, now=1003) == "owner_hold"
    client.assert_not_called()


def test_undated_worker_wait_notifies_only_a_live_supervisor_once(team):
    wait = {"reason": "Waiting on worker", "owner": "original",
            "resume_when": "Owner supplies acceptance evidence"}
    items = {"handoff": {"id": "handoff", "status": "ready", "revision": 7,
                         "next_step": {"state": "waiting_worker", "wait": wait}}}
    with h.locked("demo") as data:
        inbox.sync_due_reviews(data, items, 1, set())
        assert not data["messages"]
        inbox.sync_due_reviews(data, items, 2, {"boss"})
        key, message = next(iter(data["messages"].items()))
        assert message["member"] == "boss"
        assert message["coordination_event"]["kind"] == "deadline_diagnostic"
        assert "no scheduled review" in message["text"]
        assert "no retry or takeover authority" in message["text"]
        assert items["handoff"]["next_step"]["state"] == "waiting_worker"
        items["handoff"]["revision"] += 1
        inbox.sync_due_reviews(data, items, 3, {"boss"})
        assert list(data["messages"]) == [key]
        items["handoff"]["next_review"] = "2099-01-01T00:00:00Z"
        inbox.sync_due_reviews(data, items, 4, {"boss"})
        assert message["coordination_event"]["disposition"]["action"] == "superseded"


def test_corrected_diagnostic_does_not_consume_first_deadline_review(team):
    wait = {"owner": "worker", "reason": "Waiting", "resume_when": "Work result"}
    items = {"handoff": {"id": "handoff", "status": "ready", "revision": 1,
                         "next_step": {"id": "deliver", "state": "waiting_worker", "wait": wait}}}
    with h.locked("demo") as data:
        inbox.sync_due_reviews(data, items, 1, {"boss"})
        diagnostic, = data["messages"].values()
        assert diagnostic["coordination_event"]["kind"] == "deadline_diagnostic"
        items["handoff"]["next_review"] = "1970-01-01T00:00:04Z"
        inbox.sync_due_reviews(data, items, 2, {"boss"})
        assert diagnostic["coordination_event"]["state"] == "dispositioned"
        inbox.sync_due_reviews(data, items, 4, {"boss"})
        assert [message["coordination_event"]["kind"] for message in data["messages"].values()] == [
            "deadline_diagnostic", "deadline_review",
        ]
