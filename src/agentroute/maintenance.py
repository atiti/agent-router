"""Reconcile existing waits and owner-bound work on a bounded local schedule."""

from __future__ import annotations

import fcntl
import io
import json
import os
import subprocess
import time
from collections import Counter, defaultdict
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

import typer

from . import dashboard_actions as actions
from . import dashboard_decisions as decisions
from . import dashboard_packet_routes as routes
from . import herdr_lifecycle, herdr_team, progress_evidence, waits
from .config import codex_home
from .dashboard import _rows, _wait_view, packets_root, redact
from .progress_evidence import timestamp as stamp
from .shared_server import state_dir
from .supervisor_inbox import atomic_write, supervisors

MAX_MONITOR_STARTS = 1
MAX_WAKE_RETIREMENTS = 5
QUIET_SECONDS = 30 * 60
TERMINAL_STATES = {"done", "cancelled"}
WAIT_STATES = {"waiting_worker", "waiting_external", "coordination_required"}


def status_path() -> Path:
    return state_dir() / "maintenance" / "status.json"


@contextmanager
def exclusive(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def held(path: Path) -> bool:
    try:
        with path.open("r") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


def read_teams() -> list[dict]:
    teams = []
    for path in sorted((state_dir() / "herdr-teams").glob("*/team.json")):
        try:
            team = routes.read_record(path)
            if team.get("id") == path.parent.name:
                teams.append(team)
        except (OSError, ValueError):
            continue
    return teams


def live_supervisors(team: dict) -> int:
    count = 0
    for member in supervisors(team):
        record = (team.get("members") or {}).get(member)
        if record:
            terminal = herdr_team.own_terminal(team, record)
            if terminal and terminal.get("state") == "live":
                count += 1
        elif team.get("anchor_terminal"):
            if any(pane.get("terminal_id") == team["anchor_terminal"]
                   for pane in herdr_team.tui.panes(team["tui_session"])):
                count += 1
    return count


def reconcile_monitors(teams: list[dict], apply: bool) -> list[dict]:
    groups = defaultdict(list)
    for team in teams:
        groups[(team.get("namespace"), team.get("packet"))].append(team)
    result = []
    starts = 0
    for names, bound in groups.items():
        try:
            running = [team for team in bound
                       if held(herdr_team.path_for(team["id"]).with_suffix(".monitor.lock"))]
            if running:
                for team in running:
                    seen = (team.get("monitor") or {}).get("checked_at")
                    fresh = isinstance(seen, (int, float)) and 0 <= time.time() - seen <= 120
                    result.append({"team": team["id"],
                                   "state": "running" if fresh else "heartbeat_overdue"})
                continue
            live = [(team, live_supervisors(team)) for team in bound
                    if (team.get("inbox_consumer") or {}).get("version") == 1]
            total = sum(count for _, count in live)
            if total != 1:
                result.append({"packet": "/".join(str(i) for i in names),
                               "state": "ambiguous" if total else "no_live_enrolled_supervisor"})
                continue
            team = next(team["id"] for team, count in live if count == 1)
            if apply and starts < MAX_MONITOR_STARTS:
                with redirect_stdout(io.StringIO()):
                    herdr_lifecycle.start_monitor(team)
                starts += 1
                result.append({"team": team, "state": "start_requested"})
            else:
                result.append({"team": team, "state": "eligible"})
        except (OSError, ValueError, RuntimeError, typer.BadParameter, subprocess.SubprocessError):
            result.append({"packet": "/".join(str(i) for i in names), "state": "inspection_failed"})
    return result


def classify(item: dict, now: float, progress: dict | None = None) -> tuple[str, str | None]:
    step = item.get("next_step") or {}
    state = step.get("state")
    outcome = item.get("outcome_wait") or {}
    if state == "awaiting_user" or (
        outcome.get("state") == "awaiting_user" and state not in {"ready", "active"}
    ):
        return "awaiting_user", None
    if any(op.get("state") in {"prepared", "unknown"}
           for op in (item.get("operations") or {}).values()):
        return "unresolved_operation", "verifier"
    if (item.get("goal_review") or {}).get("advances_goal") is False:
        return "requires_replan", "reviewer"
    blocker = step.get("wait") if state == "waiting_external" else (
        outcome if outcome.get("state") == "waiting_external" and state not in {"ready", "active"}
        else None
    )
    if (state == "waiting_external" or blocker is not None) and not (
        blocker and blocker.get("event_ref")
    ):
        return "blocker_needs_source", "verifier"
    if progress is not None and (state == "waiting_worker" or (
        outcome.get("state") == "waiting_worker" and state not in {"ready", "active"}
    )) and now - progress["since"] >= QUIET_SECONDS:
        return "worker_handoff_stalled", "verifier"
    raw_date = item.get("next_review")
    review = stamp(raw_date)
    if raw_date is not None and review is None:
        return "invalid_review_date", "verifier"
    if state not in {"ready", "active"} and review is not None and review > now:
        return "scheduled", None
    if state in WAIT_STATES or (outcome.get("state") in WAIT_STATES
                                and state not in {"ready", "active"}):
        return ("review_due", "verifier") if review is not None else ("wait_without_review", None)
    if item.get("status") == "blocked" and state not in {"ready", "active"}:
        return "blocker_needs_owner", "reviewer"
    if not item.get("assignment"):
        return "no_assignment", None
    if state not in {"ready", "active"} or item.get("status") not in {"active", "blocked"}:
        return "no_executable_step", None
    since = progress["since"] if progress else stamp((item.get("assignment") or {}).get("at"))
    if since is None or now - since < QUIET_SECONDS:
        return "recent_or_unverified", None
    return "work_due", None


def packet_rows():
    root = packets_root() / "tasks" / "packets"
    for path in sorted(root.glob("*/*.json")):
        try:
            packet = json.loads(path.read_text())
            namespace, packet_id = packet.get("namespace"), packet.get("id")
            if (namespace, packet_id) != (path.parent.name, path.stem):
                continue
            for item in packet.get("items") or []:
                if item.get("status") not in TERMINAL_STATES:
                    yield (namespace, packet_id, item["id"]), packet, item
        except (OSError, ValueError, KeyError, TypeError):
            continue


def reconcile_packets(teams: list[dict], now: float, monitors: list[dict] | None = None,
                      *, apply: bool = False) -> dict:
    monitored = {row.get("team") for row in (monitors or []) if row["state"] == "running"}
    supervised_packets = {
        (team["namespace"], team["packet"])
        for team in teams
        if team["id"] in monitored and (team.get("inbox_consumer") or {}).get("version") == 1
        and (team.get("monitor") or {}).get("live_review_recipients")
    }
    managed = {record.get("thread") for team in teams
               for record in (team.get("members") or {}).values()}
    managed.update(thread for team in teams for thread in supervisors(team).values())
    wait_records = waits.load()
    pending = {w["thread_id"] for w in wait_records if w["state"] in {"pending", "fired"}}
    watched = {w["id"]: w for w in wait_records if w["state"] == "pending" and w.get("id")
               and w.get("kind") != "timer" and not (w.get("last_check") or {}).get("error")}
    # Only known, non-archived local conversations are candidates. An owner label
    # can resolve through a verified binding, but never through a review fallback.
    local = {row["id"] for row in _rows(codex_home() / "state_5.sqlite",
                                      "SELECT id FROM threads WHERE archived = 0")}
    counts = Counter()
    details = []
    for key, packet, item in packet_rows():
        progress = progress_evidence.observe(key, item, now, persist=apply)
        reason, role = classify(item, now, progress)
        owner = (item.get("assignment") or {}).get("session")
        step = item.get("next_step") or {}
        outcome = item.get("outcome_wait") or {}
        required = {slot: wait for slot, wait in (("step", step.get("wait") or {}),
                                                   ("outcome", outcome))
                    if (step.get("state") if slot == "step" else outcome.get("state"))
                    == "awaiting_user"}
        feedback = {slot: {"owner": wait.get("owner"), "question_ref": wait.get("question_ref"),
                           "resume_when": wait.get("resume_when"), "state": "answer_needed"}
                    for slot, wait in required.items()}
        if feedback:
            try:
                for receipt in decisions.recorded(key):
                    slot = receipt.get("slot")
                    if slot not in feedback or feedback[slot]["state"] == "decision_delivered":
                        continue
                    if (receipt.get("revision") != item.get("revision")
                            or not receipt.get("turn_id")):
                        continue
                    try:
                        verified = decisions.verify_receipt(key, receipt["id"], None)
                    except actions.ActionError:
                        continue
                    feedback[slot].update(state="decision_delivered", decision_id=verified["id"])
                if reason == "awaiting_user" and all(
                    entry["state"] == "decision_delivered" for entry in feedback.values()
                ):
                    reason = "decision_delivered"
            except (OSError, ValueError, KeyError, TypeError):
                reason = "decision_receipt_unreadable"

        thread = None
        binding = "unassigned"
        if owner:
            try:
                route = routes.route(key, item)
                thread = route["thread"] if route["kind"] == "owner" else None
                binding = "verified" if thread and (thread in local or thread in managed) else (
                    "unverified"
                )
            except routes.HERDR_ERRORS:
                binding = "check_failed"
        monitored_packet = key[:2] in supervised_packets
        if step.get("state") == "waiting_external" or (
            outcome.get("state") == "waiting_external"
            and step.get("state") not in {"ready", "active"}
        ):
            blocker = step.get("wait") or outcome
            ref = str(blocker.get("event_ref") or "").removeprefix("agentroute:wait/")
            watch = watched.get(ref) or {}
            if (not thread or watch.get("thread_id") != thread) and (
                now - progress["since"] >= QUIET_SECONDS
            ):
                reason, role = "blocker_needs_source", "verifier"
        if reason in {"work_due", "review_due"}:
            if reason == "work_due" and (
                set(item.get("dependencies", [])) -
                {x["id"] for x in packet["items"] if x.get("status") == "done"}
            ):
                reason = "dependencies_pending"
            elif monitored_packet:
                reason = "supervisor_followup"
            elif binding == "check_failed":
                reason = "owner_check_failed"
            elif binding != "verified":
                reason = "no_verified_conversation"
            elif thread in pending:
                reason = "already_has_wait"
            else:
                # Plain conversations need atomic idle-only admission before automatic wake.
                reason = "needs_idle_admission"
        counts[reason] += 1
        details.append({"packet": "/".join(key), "state": reason, "thread": thread,
                        "revision": item.get("revision"), "owner": owner, "binding": binding,
                        "monitored": monitored_packet, "suggested_role": role,
                        "last_verified_progress": progress.get("last_evidence"),
                        "progress_since": progress["since"],
                        "progress_due": reason == "worker_handoff_stalled" or (
                            reason in {"needs_idle_admission", "supervisor_followup",
                                       "already_has_wait", "no_verified_conversation",
                                       "owner_check_failed"}
                            and now - progress["since"] >= QUIET_SECONDS
                        ),
                        "blocker_needs_source": reason == "blocker_needs_source",
                        "feedback": feedback})
    return {"counts": dict(counts), "items": details}


def wait_packet_key(wait: dict) -> tuple[str, str, str] | None:
    spec = wait.get("spec") or {}
    fields = ("namespace", "packet", "item")
    if wait.get("kind") != "packet":
        parts = spec.get("dashboard_packet")
        if not isinstance(parts, list) or len(parts) != len(fields):
            return None
        spec = dict(zip(fields, parts, strict=True))
    try:
        return actions.packet_key(spec)
    except actions.ActionError:
        return None


def retirement_candidate(wait: dict) -> tuple[tuple[str, str, str], dict]:
    """Require explicit completion-only intent and current authoritative packet evidence."""
    spec, delivery = wait["spec"], wait["delivery"]
    identity = spec.get("retire_when_done")
    if (wait["kind"] != "packet" or spec.get("until") != "complete"
            or not isinstance(identity, list) or len(identity) != 2 or not all(identity)
            or (wait.get("outcome") or {}).get("reason") != "condition"
            or wait.get("note") or wait.get("recipient_read") or wait.get("disposition")
            or (wait.get("goal") or {}).get("paused_by_wait")
            or any(field.startswith("dashboard_") for field in spec)
            or delivery.get("mode") == "native_supervisor_inbox"):
        raise waits.WaitError("wake requires separate follow-up or lacks completion-only intent")
    if delivery["state"] == "unknown" and not (delivery.get("history_scan") or {}).get("exhausted"):
        raise waits.WaitError("receipt scan has not reached the end of history")
    key = wait_packet_key(wait)
    if key is None:
        raise waits.WaitError("wake lacks an exact packet binding")
    item = actions.read_item(key, root=Path.home() / "workspace")
    if [item.get("source"), item.get("outcome_key")] != identity:
        raise waits.WaitError("packet outcome identity changed")
    if not herdr_lifecycle.completed(item):
        raise waits.WaitError("completion is unverified or still has an owner or open effect")
    return key, item


def retire_completed_wake(wait: dict, apply: bool) -> str:
    key, item = retirement_candidate(wait)
    verified = waits.read_packet_item(wait["spec"], timeout=3)
    if verified != item:
        raise waits.WaitError("packet changed during completion verification")
    reason = f"Verified completion of {'/'.join(key)} at revision {verified['revision']}."
    if apply:
        def evidence(current: dict) -> str:
            if retirement_candidate(current) != (key, verified):
                raise waits.WaitError("packet changed before retirement")
            return reason

        # Goal registration takes this lock before the wait registry lock.
        with waits.goal_transition_lock(wait["thread_id"]):
            waits.retire_unknown(wait["id"], evidence)
    return reason


def reconcile_wakes(records: list[dict], packets: list[dict], now: float, apply: bool) -> dict:
    bindings = {row["packet"]: row for row in packets}
    rows = []
    retirements = 0
    for wait in records:
        delivery = wait.get("delivery") or {}
        phase = delivery.get("last_error_phase")
        failure, evidence = "", ""
        if delivery.get("mode") == "reconciled_admission":
            state = "recovered"
            action = "Wake admission was verified in the target conversation."
            evidence = "A matching user message was found in the thread history."
        elif delivery.get("state") == "retired":
            state = "retired"
            action = "No further wake delivery is scheduled."
            evidence = (delivery.get("retirement") or {}).get("reason", "")
        elif wait["state"] == "undeliverable" or (wait["state"] == "fired" and (
            delivery.get("state") == "unknown" or delivery.get("last_error")
        )):
            state = "needs_attention"
            if delivery.get("state") == "unknown":
                scan = delivery.get("history_scan") or {}
                failure = "Wake admission is unconfirmed"
                if scan.get("exhausted"):
                    evidence = "The history scan ended without a matching wake receipt."
                elif scan.get("cursor"):
                    evidence = "Receipt search will continue from the last checked page."
                if (phase == "reconcile"
                        and delivery.get("failed_at", 0) >= delivery.get("reconciled_at", 0)):
                    evidence += " A recent history read failed."
                action = ("Check the target conversation and the work it was waiting on. "
                          "Retire the wake after confirming it is obsolete."
                          if delivery.get("reconciliation") == "unknown_hold" else
                          "Check that AgentRoute can read the target conversation so receipt "
                          "reconciliation can begin.")
            else:
                failure = "Wake could not be delivered" if wait["state"] == "undeliverable" else (
                    "Wake is waiting for its target conversation"
                )
                action = ("Check the target conversation or supervisor binding and the work "
                          "it was waiting on.")
                if wait["state"] == "undeliverable":
                    action += " Retire the wake after confirming it is obsolete."
            if ((wait.get("spec") or {}).get("retire_when_done")
                    and retirements < MAX_WAKE_RETIREMENTS
                    and delivery.get("state") in {"unknown", "failed"}):
                try:
                    evidence = retire_completed_wake(wait, apply)
                    retirements += 1
                    if apply:
                        state, failure = "retired", ""
                        action = "No further wake delivery is scheduled."
                    else:
                        action = "Eligible for retirement on the next maintenance pass."
                except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
                    evidence = f"{evidence} {error}".strip()
        else:
            continue
        key = wait_packet_key(wait)
        packet = "/".join(key) if key else ""
        owner = bindings.get(packet) or {}
        view = _wait_view(wait)
        rows.append((waits.last_activity(wait), {
            "id": wait["id"], "thread_id": wait["thread_id"],
            "description": redact(view["description"].removeprefix(wait["id"] + " ")),
            "note": view["note"], "state": state, "failure": failure, "action": action,
            "owner": redact(str(owner.get("owner") or "")), "owner_thread": owner.get("thread"),
            "packet": packet, "evidence": redact(evidence),
        }))
    rows.sort(key=lambda row: (row[1]["state"] != "needs_attention", -row[0]))
    counts = Counter(row["state"] for _, row in rows)
    return {
        "counts": {state: counts[state] for state in ("recovered", "retired", "needs_attention")},
        "items": [row for _, row in rows],
        "checked_at": now,
    }


def run_once(apply: bool = False) -> dict:
    now = time.time()
    with exclusive(status_path().with_suffix(".lock")) as acquired:
        if not acquired:
            return {"state": "already_running"}
        teams = read_teams()
        monitors = reconcile_monitors(teams, apply)
        report = {"checked_at": now, "apply": apply, "monitors": monitors,
                  "packets": reconcile_packets(teams, now, monitors, apply=apply)}
        wait_records = waits.load()
        report["wake_maintenance"] = reconcile_wakes(
            wait_records, report["packets"]["items"], now, apply
        )
        if apply and report["wake_maintenance"]["counts"]["retired"]:
            wait_records = waits.load()
        pending = sum(w["state"] in {"pending", "fired"} for w in wait_records)
        goal_releases = sum(waits.goal_release_pending(w) for w in wait_records)
        started = waits.ensure_daemon() if apply and (pending or goal_releases) else False
        report["waits"] = {
            "pending_or_fired": pending,
            "pending_goal_releases": goal_releases,
            "start_requested": started,
            "running": waits.daemon_running(),
        }
        if apply:
            from .audit import AuditStore
            from .config import load_config
            from .quota_continuation import reconcile

            config = load_config()
            recovery = (
                reconcile(config, AuditStore())
                if config.capacity.auto_continue_on_exhaustion
                else {"state": "disabled"}
            )
            try:
                previous = json.loads(status_path().read_text()).get("quota_continuation", {})
                last_admission = previous.get("last_admission")
            except (OSError, ValueError, AttributeError):
                last_admission = None
            if recovery["state"] == "admitted":
                last_admission = {"at": now, **recovery}
            report["quota_continuation"] = {**recovery, "last_admission": last_admission}
            try:
                report["waits"]["archived"] = waits.prune()["archived"]
            except (OSError, ValueError) as error:
                report["waits"]["prune_error"] = str(error)[:300]
            atomic_write(status_path(), report)
        return report

