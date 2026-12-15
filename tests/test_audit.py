import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest

from agentroute.audit import AuditDatabaseBusy, AuditStore
from agentroute.config import default_config
from agentroute.models import RouteContext, Tier
from agentroute.router import Router


def test_audit_defaults_to_prompt_hash_only(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    decision = Router(default_config()).route(
        RouteContext(session_id="session-1", latest_prompt="@smart diagnose it")
    )

    store.record(decision, Tier.NORMAL)
    row = store.latest("session-1")

    assert row is not None
    assert row["prompt"] is None
    assert len(row["prompt_hash"]) == 64
    assert store.previous_tier("session-1") is Tier.SMART
    assert row["classifier_version"] == "hybrid-v10"
    assert row["classification_source"] == "manual"
    assert row["comparison_tier"] == "normal"
    assert len(row["selection_receipt_hash"]) == 64
    receipt = json.loads(row["selection_receipt"])
    assert receipt["selected"]["model"] == "gpt-6.2-sol"
    assert receipt["version"] == "selection-v1"


def test_previous_route_is_scoped_per_child(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    router = Router(default_config())
    root = router.route(RouteContext(session_id="session-1", latest_prompt="@normal root"))
    child_a = router.route(
        RouteContext(
            session_id="session-1",
            route_scope="subagent",
            agent_id="/root/a",
            latest_prompt="@smart child a",
        )
    )
    child_b = router.route(
        RouteContext(
            session_id="session-1",
            route_scope="subagent",
            agent_id="/root/b",
            latest_prompt="@fast child b",
        )
    )
    store.record(root, Tier.NORMAL)
    store.record(child_a, Tier.NORMAL)
    store.record(child_b, Tier.NORMAL)

    assert store.previous_tier("session-1") is Tier.NORMAL
    assert store.previous_tier("session-1", "subagent", "/root/a") is Tier.SMART
    assert store.previous_tier("session-1", "subagent", "/root/b") is Tier.FAST
    assert store.previous_backend("session-1", "subagent", "/root/a") == "gpt"


def test_manual_override_records_signal_without_asserting_previous_quality(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    router = Router(default_config())
    automatic = router.route(
        RouteContext(session_id="session-1", latest_prompt="routine work")
    )
    store.record(automatic, Tier.NORMAL)
    manual = router.route(
        RouteContext(
            session_id="session-1",
            latest_prompt="@smart actually use the stronger model",
            previous_task_tier=automatic.tier,
        )
    )
    store.record(manual, Tier.NORMAL)

    previous = store.history("session-1", limit=2)[1]

    assert previous["outcome_label"] is None
    assert previous["next_manual_override_tier"] == "smart"
    assert previous["next_manual_override_at"] is not None


def test_manual_override_signal_is_scoped_to_the_same_agent(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    router = Router(default_config())
    root_id = store.record(
        router.route(RouteContext(session_id="s", latest_prompt="routine root work")),
        Tier.NORMAL,
    )
    child_id = store.record(
        router.route(
            RouteContext(
                session_id="s",
                route_scope="subagent",
                agent_id="/root/child",
                latest_prompt="routine child work",
            )
        ),
        Tier.NORMAL,
    )
    store.record(
        router.route(
            RouteContext(
                session_id="s",
                route_scope="subagent",
                agent_id="/root/child",
                latest_prompt="@smart continue child work",
            )
        ),
        Tier.NORMAL,
    )

    rows = {row["id"]: row for row in store.history(limit=10)}
    assert rows[root_id]["next_manual_override_tier"] is None
    assert rows[child_id]["next_manual_override_tier"] == "smart"


def test_audit_schema_has_calibration_columns(tmp_path):
    path = tmp_path / "audit.db"
    store = AuditStore(path)
    with store.connection() as connection:
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(routing_decisions)")
        }

    assert "classifier_version" in columns
    assert "outcome_label" in columns
    assert "agent_requested_tier" in columns
    assert "agent_request_reason_hash" in columns
    assert "classification_source" in columns
    assert "classifier_confidence" in columns
    assert "classifier_reasoning_effort" in columns
    assert "reasoning_effort_source" in columns
    assert "classifier_reason_hash" in columns
    assert "selection_receipt" in columns
    assert "selection_receipt_hash" in columns
    assert "previous_context_sent" in columns
    assert "resolved_task_inherited" in columns
    assert "classifier_latency_ms" in columns
    assert "classifier_request_hash" in columns
    assert "classifier_usage" in columns
    assert "classifier_status" in columns
    assert "classifier_error_type" in columns
    assert "turn_id" in columns
    assert "answer_input_tokens" in columns
    assert "usage_recorded_at" in columns
    assert "reported_answer_model" in columns
    assert "answer_model_mismatch" in columns
    assert "answer_backend" in columns
    assert "route_application_state" in columns
    assert "route_application_reason" in columns
    assert "actual_backend" in columns
    assert "actual_model_provider" in columns
    assert "actual_model" in columns
    assert "actual_reasoning_effort" in columns
    assert "turn_completed_at" in columns
    assert "turn_duration_ms" in columns
    assert "turn_outcome" in columns
    assert "completion_source" in columns
    assert "usage_status" in columns
    assert "sticky_backend" in columns
    assert "strip_provider_state" in columns
    assert "next_manual_override_tier" in columns
    assert "next_manual_override_at" in columns


def test_completion_normalizes_legacy_stop_model_and_records_duration(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    decision = Router(default_config()).route(
        RouteContext(session_id="session-1", turn_id="turn-1", latest_prompt="show status")
    )
    decision.backend = "deepseek"
    decision.model = "deepseek-flash"
    store.record(decision, Tier.NORMAL)

    assert store.record_completion(
        "session-1",
        "turn-1",
        "gpt-5.6-terra",
        {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
    )
    row = store.latest("session-1")

    assert row["answer_model"] == "deepseek-flash"
    assert row["reported_answer_model"] == "gpt-5.6-terra"
    assert row["answer_model_mismatch"] == 1
    assert row["turn_completed_at"] is not None
    assert row["turn_duration_ms"] >= 0


def test_completion_is_recorded_without_token_usage(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    decision = Router(default_config()).route(
        RouteContext(session_id="session-1", turn_id="turn-1", latest_prompt="show status")
    )
    store.record(decision, Tier.NORMAL)

    assert store.record_completion("session-1", "turn-1", decision.model)
    row = store.latest("session-1")

    assert row["turn_completed_at"] is not None
    assert row["turn_duration_ms"] >= 0
    assert row["usage_recorded_at"] is None
    assert row["turn_outcome"] == "completed"
    assert row["usage_status"] == "missing"
    assert row["route_application_state"] == "unknown"


def test_completion_records_rejected_route_and_attributes_actual_backend(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    decision = Router(default_config()).route(
        RouteContext(session_id="session-1", turn_id="turn-1", latest_prompt="@azure @max work")
    )
    decision.backend = "azure"
    decision.model_provider = "agentroute-azure"
    decision.model = "gpt-6-astra"
    decision.reasoning_effort = "xhigh"
    store.record(decision, Tier.NORMAL)

    receipt = {
        "status": "rejected",
        "requested": {
            "model": "gpt-6-astra",
            "provider": "agentroute-azure",
            "reasoning_effort": "xhigh",
        },
        "actual": {
            "model": "gpt-6-luna",
            "provider": "openai",
            "reasoning_effort": "high",
        },
        "reason": "destination changes admitted node REPL review requirement",
    }

    assert store.record_completion(
        "session-1",
        "turn-1",
        "gpt-6-luna",
        {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
        application_receipt=receipt,
        actual_backend="gpt",
    )
    row = store.latest("session-1")

    assert row["route_application_state"] == "rejected"
    assert row["route_application_reason"] == receipt["reason"]
    assert row["model"] == "gpt-6-astra"
    assert row["backend"] == "azure"
    assert row["answer_model"] == "gpt-6-luna"
    assert row["answer_backend"] == "gpt"
    assert row["actual_model_provider"] == "openai"
    assert row["actual_reasoning_effort"] == "high"
    assert row["answer_model_mismatch"] == 1


def test_completion_refuses_application_receipt_for_different_request(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    decision = Router(default_config()).route(
        RouteContext(session_id="session-1", turn_id="turn-1", latest_prompt="show status")
    )
    store.record(decision, Tier.NORMAL)
    receipt = {
        "status": "applied",
        "requested": {"model": "wrong-model", "provider": "openai"},
        "actual": {"model": decision.model, "provider": "openai"},
    }

    store.record_completion(
        "session-1", "turn-1", decision.model, application_receipt=receipt
    )
    row = store.latest("session-1")

    assert row["route_application_state"] == "unknown"
    assert row["route_application_reason"] == (
        "Codex application receipt did not match the stored route request"
    )


def test_existing_stale_stop_receipt_is_normalized_during_upgrade(tmp_path):
    path = tmp_path / "audit.db"
    store = AuditStore(path)
    decision = Router(default_config()).route(
        RouteContext(session_id="session-1", turn_id="turn-1", latest_prompt="show status")
    )
    decision.backend = "deepseek"
    decision.model = "deepseek-flash"
    identifier = store.record(decision, Tier.NORMAL)
    observed = decision.model_copy(update={"session_id": "observed-session"})
    observed_id = store.record(observed, Tier.NORMAL)
    with store.connection() as connection:
        connection.execute(
            "UPDATE routing_decisions SET answer_model = ?, actual_model = ?, "
            "actual_model_provider = 'openai', usage_recorded_at = created_at WHERE id = ?",
            ("gpt-5.6-terra", "gpt-5.6-terra", observed_id),
        )
        connection.execute(
            "UPDATE routing_decisions SET answer_model = ?, answer_total_tokens = ?, "
            "usage_recorded_at = created_at WHERE id = ?",
            ("gpt-5.6-terra", 110, identifier),
        )
        connection.execute("PRAGMA user_version = 0")

    reopened = AuditStore(path)
    row = reopened.latest("session-1")

    assert row["answer_model"] == "deepseek-flash"
    assert row["reported_answer_model"] == "gpt-5.6-terra"
    assert row["answer_model_mismatch"] == 1
    assert row["turn_completed_at"] == row["usage_recorded_at"]
    assert row["turn_duration_ms"] == 0
    observed_row = reopened.latest("observed-session")
    assert observed_row["answer_model"] == "gpt-5.6-terra"
    assert observed_row["reported_answer_model"] is None


def test_upgraded_store_opens_during_another_write_transaction(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    with store.connection() as connection:
        connection.execute("BEGIN IMMEDIATE")

        reopened = AuditStore(store.path, timeout=0)
        assert reopened.rows_since() == []


@pytest.mark.parametrize(
    ("message", "code", "contention"),
    [
        ("database is locked", None, True),
        ("database table is locked: routing_decisions", None, True),
        ("database schema is locked: main", None, True),
        ("attempt to write a readonly database", None, False),
        ("no such table: database is locked", None, False),
        ("database is locked", 8, False),
        ("database is locked", 5 | (2 << 8), True),
    ],
)
def test_audit_wraps_only_lock_contention(tmp_path, message, code, contention):
    store = AuditStore(tmp_path / "audit.db")
    original = sqlite3.OperationalError(message)
    if code is not None:
        original.sqlite_errorcode = code

    with pytest.raises(sqlite3.OperationalError) as caught, store.connection():
        raise original

    if contention:
        assert isinstance(caught.value, AuditDatabaseBusy)
        assert caught.value.__cause__ is original
    else:
        assert caught.value is original


def test_route_commit_waits_for_reader_and_saves_metadata_atomically(tmp_path, monkeypatch):
    store = AuditStore(tmp_path / "audit.db", timeout=1.0)
    decision = Router(default_config()).route(
        RouteContext(session_id="session-1", turn_id="turn-1", latest_prompt="@yolo show status")
    )
    commit_attempted = Event()
    connect = sqlite3.connect

    def track_commit(statement):
        if statement == "COMMIT":
            commit_attempted.set()

    def connect_writer(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(track_commit)
        return connection

    with ThreadPoolExecutor(max_workers=1) as pool, closing(connect(store.path)) as reader:
        assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        reader.execute("BEGIN")
        reader.execute("SELECT id FROM routing_decisions").fetchall()
        monkeypatch.setattr("agentroute.audit.sqlite3.connect", connect_writer)
        write = pool.submit(
            store.record, decision, Tier.NORMAL,
            task_summary="show   status", goal_route=("goal-1", "hash-1"),
        )
        try:
            assert commit_attempted.wait(timeout=2)
            assert not write.done()
        finally:
            reader.rollback()
        assert write.result(timeout=2) == store.latest("session-1")["id"]

    row = store.latest("session-1")
    assert row["selected_tier"] == "yolo" and row["task_summary"] == "show status"
    assert store.goal_route_is_current("session-1", "root", None, "goal-1", "hash-1")


def test_route_commit_timeout_rolls_back_override_and_goal_state(tmp_path):
    store = AuditStore(tmp_path / "audit.db", timeout=0.02)
    router = Router(default_config())
    context = RouteContext(session_id="session-1", turn_id="first", latest_prompt="show status")
    store.record(router.route(context), Tier.NORMAL)
    decision = router.route(context.model_copy(
        update={"turn_id": "retry", "latest_prompt": "@yolo show status"}
    ))
    with closing(sqlite3.connect(store.path)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT id FROM routing_decisions").fetchall()
        with pytest.raises(AuditDatabaseBusy, match="committing the audit transaction"):
            store.record(decision, Tier.NORMAL, goal_route=("goal-1", "hash-1"))

    assert len(store.history("session-1")) == 1
    before_retry = store.latest("session-1")
    assert before_retry["turn_outcome"] == "pending"
    assert before_retry["next_manual_override_tier"] is None
    assert not store.goal_route_is_current("session-1", "root", None, "goal-1", "hash-1")
    store.record(decision, Tier.NORMAL, goal_route=("goal-1", "hash-1"))
    assert [row["turn_id"] for row in store.history("session-1")] == ["retry", "first"]


def test_concurrent_upgrades_and_records_leave_only_last_turn_pending(tmp_path):
    path = tmp_path / "audit.db"
    router = Router(default_config())
    decisions = [
        router.route(RouteContext(
            session_id="shared-session", turn_id=f"turn-{index}", latest_prompt="@normal status"
        ))
        for index in range(8)
    ]

    def record(decision):
        return AuditStore(path).record(decision, Tier.NORMAL)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(record, decisions))

    rows = AuditStore(path).history(limit=8)
    assert len(rows) == 8
    assert [row["turn_outcome"] for row in rows] == ["pending", *(["superseded"] * 7)]


def test_legacy_insert_supersedes_turn_recorded_after_its_predecessor_read(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    router = Router(default_config())
    original = router.route(RouteContext(
        session_id="shared-session", turn_id="first", latest_prompt="check status"
    ))
    original_id = store.record(original, Tier.NORMAL)
    unrelated = original.model_copy(update={"route_scope": "subagent", "agent_id": "child"})
    unrelated_id = store.record(unrelated, Tier.NORMAL)

    with store.connection() as old_connection:
        # An old runtime reads the predecessor outside the insert transaction.
        previous_id = old_connection.execute(
            "SELECT id FROM routing_decisions WHERE session_id = ? AND route_scope = 'root' "
            "ORDER BY id DESC LIMIT 1",
            (original.session_id,),
        ).fetchone()["id"]
        assert previous_id == original_id
        intervening = original.model_copy(update={"turn_id": "intervening"})
        intervening_id = store.record(intervening, Tier.NORMAL)

        # The old runtime only changes the stale predecessor it had read.
        old_connection.execute(
            "UPDATE routing_decisions SET turn_outcome = 'superseded', "
            "completion_source = 'next_prompt', usage_status = 'missing' WHERE id = ?",
            (previous_id,),
        )
        old_id = old_connection.execute(
            """
            INSERT INTO routing_decisions (
                created_at, session_id, turn_id, provider, current_tier, selected_tier, model,
                confidence, raw_score, reason_codes, contributions, prompt_hash, manual_override,
                inherited, switched
            )
            SELECT created_at, session_id, 'legacy', provider, current_tier, selected_tier, model,
                   confidence, raw_score, reason_codes, contributions, prompt_hash, manual_override,
                   inherited, switched
            FROM routing_decisions WHERE id = ?
            """,
            (previous_id,),
        ).lastrowid

    rows = {row["id"]: row for row in store.history(limit=4)}
    assert rows[old_id]["turn_outcome"] == "pending"
    assert rows[unrelated_id]["turn_outcome"] == "pending"
    assert rows[intervening_id]["turn_outcome"] == "superseded"
    assert rows[intervening_id]["completion_source"] == "next_prompt"
    assert rows[intervening_id]["usage_status"] == "missing"
    assert rows[intervening_id]["turn_completed_at"] is None
