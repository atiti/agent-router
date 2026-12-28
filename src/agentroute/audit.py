from __future__ import annotations

import json
import sqlite3
import time
from calendar import monthrange
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import data_dir
from .models import RouteDecision, Tier


def _bounded_string(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    return normalized[:limit] or None


class AuditDatabaseBusy(sqlite3.OperationalError):
    """SQLite contention in the audit database after the wait budget ran out."""


AUDIT_SCHEMA_VERSION = 2
SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS routing_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_id TEXT,
    provider TEXT NOT NULL,
    backend TEXT NOT NULL DEFAULT 'gpt',
    model_provider TEXT NOT NULL DEFAULT 'openai',
    sticky_backend TEXT,
    strip_provider_state INTEGER NOT NULL DEFAULT 0,
    route_scope TEXT NOT NULL DEFAULT 'root',
    agent_id TEXT,
    current_tier TEXT NOT NULL,
    selected_tier TEXT NOT NULL,
    model TEXT NOT NULL,
    reasoning_effort TEXT,
    confidence REAL NOT NULL,
    raw_score REAL NOT NULL,
    reason_codes TEXT NOT NULL,
    contributions TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    prompt TEXT,
    manual_override INTEGER NOT NULL,
    inherited INTEGER NOT NULL,
    switched INTEGER NOT NULL,
    classifier_version TEXT NOT NULL DEFAULT 'legacy',
    classification_source TEXT NOT NULL DEFAULT 'heuristic',
    classifier_confidence REAL,
    classifier_task_type TEXT,
    classifier_reasoning_effort TEXT,
    reasoning_effort_source TEXT NOT NULL DEFAULT 'tier_default',
    classifier_reason_hash TEXT,
    proposed_tier TEXT,
    comparison_tier TEXT,
    task_context_used INTEGER NOT NULL DEFAULT 0,
    previous_context_sent INTEGER NOT NULL DEFAULT 0,
    resolved_task_inherited INTEGER NOT NULL DEFAULT 0,
    classifier_latency_ms REAL,
    classifier_request_hash TEXT,
    classifier_usage TEXT NOT NULL DEFAULT '{}',
    classifier_status TEXT NOT NULL DEFAULT 'skipped',
    classifier_error_type TEXT,
    risk_floor_applied INTEGER NOT NULL DEFAULT 0,
    agent_requested_tier TEXT,
    agent_request_reason_hash TEXT,
    selection_receipt TEXT NOT NULL DEFAULT '{}',
    selection_receipt_hash TEXT,
    outcome_label TEXT,
    outcome_notes TEXT,
    next_manual_override_tier TEXT,
    next_manual_override_at TEXT,
    answer_model TEXT,
    answer_backend TEXT,
    answer_input_tokens INTEGER,
    answer_cached_input_tokens INTEGER,
    answer_cache_write_input_tokens INTEGER,
    answer_output_tokens INTEGER,
    answer_reasoning_output_tokens INTEGER,
    answer_total_tokens INTEGER,
    usage_recorded_at TEXT,
    reported_answer_model TEXT,
    answer_model_mismatch INTEGER NOT NULL DEFAULT 0,
    route_application_state TEXT NOT NULL DEFAULT 'unknown',
    route_application_reason TEXT,
    actual_backend TEXT,
    actual_model_provider TEXT,
    actual_model TEXT,
    actual_reasoning_effort TEXT,
    turn_completed_at TEXT,
    turn_duration_ms REAL,
    turn_outcome TEXT NOT NULL DEFAULT 'pending',
    completion_source TEXT,
    usage_status TEXT NOT NULL DEFAULT 'pending'
    ,capacity_status TEXT NOT NULL DEFAULT 'disabled'
    ,capacity_detail TEXT
    ,capacity_trigger TEXT
    ,capacity_requested_backend TEXT
    ,capacity_account_id TEXT
    ,capacity_blocked INTEGER NOT NULL DEFAULT 0
)
""",
    """
CREATE TABLE IF NOT EXISTS goal_routing_state (
    session_id TEXT NOT NULL,
    route_scope TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    objective_hash TEXT NOT NULL,
    PRIMARY KEY (session_id, route_scope, agent_id)
)
""",
    "CREATE INDEX IF NOT EXISTS idx_routing_session ON routing_decisions(session_id, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_routing_created_at ON routing_decisions(created_at, id ASC)",
)

MIGRATIONS = {
    "task_summary": "TEXT",
    "execution_receipt": "TEXT NOT NULL DEFAULT '{}'",
    "turn_id": "TEXT",
    "backend": "TEXT NOT NULL DEFAULT 'gpt'",
    "model_provider": "TEXT NOT NULL DEFAULT 'openai'",
    "sticky_backend": "TEXT",
    "strip_provider_state": "INTEGER NOT NULL DEFAULT 0",
    "route_scope": "TEXT NOT NULL DEFAULT 'root'",
    "agent_id": "TEXT",
    "classifier_version": "TEXT NOT NULL DEFAULT 'legacy'",
    "classification_source": "TEXT NOT NULL DEFAULT 'heuristic'",
    "classifier_confidence": "REAL",
    "classifier_task_type": "TEXT",
    "classifier_reasoning_effort": "TEXT",
    "reasoning_effort_source": "TEXT NOT NULL DEFAULT 'tier_default'",
    "classifier_reason_hash": "TEXT",
    "proposed_tier": "TEXT",
    "comparison_tier": "TEXT",
    "task_context_used": "INTEGER NOT NULL DEFAULT 0",
    "previous_context_sent": "INTEGER NOT NULL DEFAULT 0",
    "resolved_task_inherited": "INTEGER NOT NULL DEFAULT 0",
    "classifier_latency_ms": "REAL",
    "classifier_request_hash": "TEXT",
    "classifier_usage": "TEXT NOT NULL DEFAULT '{}'",
    "classifier_status": "TEXT NOT NULL DEFAULT 'skipped'",
    "classifier_error_type": "TEXT",
    "risk_floor_applied": "INTEGER NOT NULL DEFAULT 0",
    "agent_requested_tier": "TEXT",
    "agent_request_reason_hash": "TEXT",
    "selection_receipt": "TEXT NOT NULL DEFAULT '{}'",
    "selection_receipt_hash": "TEXT",
    "outcome_label": "TEXT",
    "outcome_notes": "TEXT",
    "next_manual_override_tier": "TEXT",
    "next_manual_override_at": "TEXT",
    "answer_model": "TEXT",
    "answer_backend": "TEXT",
    "answer_input_tokens": "INTEGER",
    "answer_cached_input_tokens": "INTEGER",
    "answer_cache_write_input_tokens": "INTEGER",
    "answer_output_tokens": "INTEGER",
    "answer_reasoning_output_tokens": "INTEGER",
    "answer_total_tokens": "INTEGER",
    "usage_recorded_at": "TEXT",
    "reported_answer_model": "TEXT",
    "answer_model_mismatch": "INTEGER NOT NULL DEFAULT 0",
    "route_application_state": "TEXT NOT NULL DEFAULT 'unknown'",
    "route_application_reason": "TEXT",
    "actual_backend": "TEXT",
    "actual_model_provider": "TEXT",
    "actual_model": "TEXT",
    "actual_reasoning_effort": "TEXT",
    "turn_completed_at": "TEXT",
    "turn_duration_ms": "REAL",
    "turn_outcome": "TEXT NOT NULL DEFAULT 'pending'",
    "completion_source": "TEXT",
    "usage_status": "TEXT NOT NULL DEFAULT 'pending'",
    "capacity_status": "TEXT NOT NULL DEFAULT 'disabled'",
    "capacity_detail": "TEXT",
    "capacity_trigger": "TEXT",
    "capacity_requested_backend": "TEXT",
    "capacity_account_id": "TEXT",
    "capacity_blocked": "INTEGER NOT NULL DEFAULT 0",
}


class AuditStore:
    def __init__(self, path: Path | None = None, *, timeout: float = 5.0) -> None:
        self.path = path or data_dir() / "audit.db"
        self.timeout = timeout
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.connection() as connection:
                if connection.execute("PRAGMA user_version").fetchone()[0] >= AUDIT_SCHEMA_VERSION:
                    return
                # Serialize upgrades and recheck after acquiring the write lock.
                connection.execute("BEGIN IMMEDIATE")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version >= AUDIT_SCHEMA_VERSION:
                    return
                if version == 1:
                    # The existing columns suffice. Do not rewrite old audit receipts.
                    self._install_route_trigger(connection)
                    return
                for statement in SCHEMA:
                    connection.execute(statement)
                columns = {
                    row["name"]
                    for row in connection.execute("PRAGMA table_info(routing_decisions)").fetchall()
                }
                for name, declaration in MIGRATIONS.items():
                    if name not in columns:
                        connection.execute(
                            f"ALTER TABLE routing_decisions ADD COLUMN {name} {declaration}"
                        )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_routing_turn "
                    "ON routing_decisions(session_id, turn_id)"
                )
                # Runtime releases before v23 sent the frozen session-start model to Stop hooks.
                # Preserve that observed value for diagnostics, but attribute usage to the routed
                # model that actually produced the step. Authenticated application receipts
                # already identify the actual model and provider.
                connection.execute(
                    "UPDATE routing_decisions SET reported_answer_model = answer_model, "
                    "answer_model_mismatch = 1, answer_model = model "
                    "WHERE usage_recorded_at IS NOT NULL AND answer_model IS NOT NULL "
                    "AND answer_model != model AND reported_answer_model IS NULL "
                    "AND (actual_model IS NULL OR actual_model_provider IS NULL)"
                )
                connection.execute(
                    "UPDATE routing_decisions SET turn_completed_at = usage_recorded_at, "
                    "turn_duration_ms = MAX(0, "
                    "(julianday(usage_recorded_at) - julianday(created_at)) * 86400000.0) "
                    "WHERE usage_recorded_at IS NOT NULL AND turn_completed_at IS NULL"
                )
                connection.execute(
                    "UPDATE routing_decisions SET turn_outcome = 'completed', "
                    "completion_source = COALESCE(completion_source, 'legacy_usage'), "
                    "usage_status = 'recorded' WHERE usage_recorded_at IS NOT NULL "
                    "AND turn_outcome = 'pending'"
                )
                connection.execute(
                    "UPDATE routing_decisions SET turn_outcome = 'completed', "
                    "completion_source = COALESCE(completion_source, 'stop_hook'), "
                    "usage_status = 'missing' WHERE turn_completed_at IS NOT NULL "
                    "AND usage_recorded_at IS NULL AND turn_outcome = 'pending'"
                )
                connection.execute(
                    "UPDATE routing_decisions SET classifier_status = 'succeeded' "
                    "WHERE classification_source IN ('local_llm', 'private_llm', 'cloud_llm') "
                    "AND classifier_status = 'skipped'"
                )
                connection.execute(
                    "UPDATE routing_decisions SET classifier_status = 'fallback' "
                    "WHERE classification_source = 'heuristic_fallback' "
                    "AND classifier_status = 'skipped'"
                )
                # Older releases treated a next-turn manual tier choice as proof that the
                # previous route was wrong. Preserve it as a behavioral signal instead.
                connection.execute(
                    "UPDATE routing_decisions SET "
                    "next_manual_override_tier = substr(outcome_notes, 29), "
                    "next_manual_override_at = COALESCE(next_manual_override_at, created_at), "
                    "outcome_label = NULL "
                    "WHERE outcome_label = 'overridden' "
                    "AND outcome_notes LIKE 'next turn manually selected %' "
                    "AND next_manual_override_tier IS NULL"
                )
                # A newer prompt in the same route proves the older turn is no longer active,
                # but it does not prove an exact completion time. Keep latency unknown instead
                # of inflating it with user idle time.
                connection.execute(
                    "UPDATE routing_decisions AS old SET turn_outcome = 'superseded', "
                    "completion_source = COALESCE(completion_source, 'next_prompt'), "
                    "usage_status = 'missing' WHERE turn_outcome = 'pending' "
                    "AND turn_completed_at IS NULL AND EXISTS ("
                    "SELECT 1 FROM routing_decisions AS newer WHERE newer.id > old.id "
                    "AND newer.turn_outcome != 'rejected' "
                    "AND newer.session_id = old.session_id "
                    "AND newer.route_scope = old.route_scope "
                    "AND (newer.agent_id = old.agent_id OR "
                    "(newer.agent_id IS NULL AND old.agent_id IS NULL)))"
                )
                # Older hooks can still insert after the upgrade. Supersede within the insert
                # transaction even if those hooks read their predecessor before another writer.
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_routing_pending_route
                    ON routing_decisions (session_id, route_scope, agent_id, id)
                    WHERE turn_outcome = 'pending' AND turn_completed_at IS NULL
                    """
                )
                self._install_route_trigger(connection)
        except sqlite3.OperationalError as error:
            # A sandboxed or read-only caller can still query an existing store.
            if "readonly" not in str(error).lower():
                raise

    @staticmethod
    def _install_route_trigger(connection: sqlite3.Connection) -> None:
        connection.execute("DROP TRIGGER IF EXISTS supersede_pending_routing_decisions")
        connection.execute(
            """
            CREATE TRIGGER supersede_pending_routing_decisions
            AFTER INSERT ON routing_decisions
            WHEN NEW.turn_outcome != 'rejected'
            BEGIN
                UPDATE routing_decisions
                SET turn_outcome = 'superseded',
                    completion_source = COALESCE(completion_source, 'next_prompt'),
                    usage_status = 'missing'
                WHERE session_id = NEW.session_id AND route_scope = NEW.route_scope
                    AND agent_id IS NEW.agent_id AND id < NEW.id
                    AND turn_outcome = 'pending' AND turn_completed_at IS NULL;
            END
            """
        )
        connection.execute(f"PRAGMA user_version = {AUDIT_SCHEMA_VERSION}")

    @contextmanager
    def connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=self.timeout)
        connection.row_factory = sqlite3.Row
        stage = "accessing the audit database"
        try:
            if write:
                deadline = time.monotonic() + self.timeout
                stage = "reserving the audit writer"
                connection.execute("BEGIN IMMEDIATE")
                stage = "writing the audit transaction"
                remaining_ms = max(0, int((deadline - time.monotonic()) * 1_000))
                connection.execute(f"PRAGMA busy_timeout = {remaining_ms}")
            yield connection
            stage = "committing the audit transaction"
            if write:
                remaining_ms = max(0, int((deadline - time.monotonic()) * 1_000))
                connection.execute(f"PRAGMA busy_timeout = {remaining_ms}")
            connection.commit()
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorcode", None)
            if code is None:
                # Python 3.10 exposes SQLite's error text without a result code.
                locked = str(error).partition(":")[0] in {
                    "database is locked",
                    "database table is locked",
                    "database schema is locked",
                }
            else:
                # SQLite primary result codes for BUSY and LOCKED.
                locked = (code & 0xFF) in {5, 6}
            if locked:
                raise AuditDatabaseBusy(f"{error} while {stage}") from error
            raise
        finally:
            connection.close()

    def record(
        self,
        decision: RouteDecision,
        current_tier: Tier,
        prompt: str | None = None,
        application_state: str = "pending",
        *,
        task_summary: str | None = None,
        goal_route: tuple[str, str] | None = None,
    ) -> int:
        reason_codes = json.dumps([code.value for code in decision.reason_codes])
        contributions = json.dumps(
            [item.model_dump(mode="json") for item in decision.contributions]
        )
        classifier_usage = json.dumps(
            decision.classifier_usage, sort_keys=True, separators=(",", ":")
        )
        selection_receipt = json.dumps(
            decision.selection_receipt, sort_keys=True, separators=(",", ":")
        )
        summary = self._task_summary(task_summary) if task_summary is not None else None
        # Failed parsing is diagnostic only. It neither replaces the pending
        # turn nor labels the previous automatic choice as a user correction.
        rejected = application_state == "not_requested" and bool(
            (decision.selection_receipt.get("explicit_model") or {}).get("rejection")
        )
        with self.connection(write=True) as connection:
            if decision.manual_override and not rejected:
                previous = connection.execute(
                    "SELECT id, manual_override FROM routing_decisions "
                    "WHERE session_id = ? AND route_scope = ? AND agent_id IS ? "
                    "AND turn_outcome != 'rejected' ORDER BY id DESC LIMIT 1",
                    (decision.session_id, decision.route_scope, decision.agent_id),
                ).fetchone()
                if previous is not None and not previous["manual_override"]:
                    connection.execute(
                        "UPDATE routing_decisions SET next_manual_override_tier = ?, "
                        "next_manual_override_at = ? WHERE id = ?",
                        (
                            str(decision.tier),
                            datetime.now(timezone.utc).isoformat(),
                            previous["id"],
                        ),
                    )
            cursor = connection.execute(
                """
                INSERT INTO routing_decisions (
                    created_at, session_id, turn_id, provider, backend, model_provider,
                    route_scope, agent_id, sticky_backend, strip_provider_state,
                    current_tier, selected_tier,
                    model, reasoning_effort, confidence, raw_score, reason_codes,
                    contributions, prompt_hash, prompt, manual_override, inherited, switched,
                    classifier_version, proposed_tier, comparison_tier, task_context_used,
                    previous_context_sent, resolved_task_inherited, classifier_latency_ms,
                    classifier_request_hash, classifier_usage, classifier_status,
                    classifier_error_type, risk_floor_applied,
                    agent_requested_tier, agent_request_reason_hash,
                    classification_source, classifier_confidence, classifier_task_type,
                    classifier_reasoning_effort, reasoning_effort_source,
                    classifier_reason_hash, selection_receipt, selection_receipt_hash
                    ,capacity_status, capacity_detail, capacity_trigger,
                    capacity_requested_backend, capacity_account_id, capacity_blocked,
                    route_application_state, task_summary, turn_outcome, usage_status
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    datetime.now(timezone.utc).isoformat(),
                    decision.session_id,
                    decision.turn_id,
                    decision.provider,
                    decision.backend,
                    decision.model_provider,
                    decision.route_scope,
                    decision.agent_id,
                    decision.sticky_backend,
                    int(decision.strip_provider_state),
                    str(current_tier),
                    str(decision.tier),
                    decision.model,
                    decision.reasoning_effort,
                    decision.confidence,
                    decision.raw_score,
                    reason_codes,
                    contributions,
                    decision.prompt_hash,
                    prompt,
                    int(decision.manual_override),
                    int(decision.inherited),
                    int(decision.switched),
                    decision.classifier_version,
                    str(decision.proposed_tier) if decision.proposed_tier is not None else None,
                    str(decision.comparison_tier) if decision.comparison_tier is not None else None,
                    int(decision.task_context_used),
                    int(decision.previous_context_sent),
                    int(decision.resolved_task_inherited),
                    decision.classifier_latency_ms,
                    decision.classifier_request_hash,
                    classifier_usage,
                    decision.classifier_status,
                    decision.classifier_error_type,
                    int(decision.risk_floor_applied),
                    (
                        str(decision.agent_requested_tier)
                        if decision.agent_requested_tier is not None
                        else None
                    ),
                    decision.agent_request_reason_hash,
                    decision.classification_source,
                    decision.classifier_confidence,
                    decision.classifier_task_type,
                    decision.classifier_reasoning_effort,
                    decision.reasoning_effort_source,
                    decision.classifier_reason_hash,
                    selection_receipt,
                    decision.selection_receipt_hash,
                    decision.capacity_status,
                    decision.capacity_detail,
                    decision.capacity_trigger,
                    decision.capacity_requested_backend,
                    decision.capacity_account_id,
                    int(decision.capacity_blocked),
                    application_state,
                    summary,
                    "rejected" if rejected else "pending",
                    "missing" if rejected else "pending",
                ),
            )
            if goal_route is not None:
                self._remember_goal_route(
                    connection, decision.session_id, decision.route_scope, decision.agent_id,
                    *goal_route,
                )
            return int(cursor.lastrowid)

    def record_interruption(
        self,
        session_id: str,
        turn_id: str,
        route_scope: str = "root",
        agent_id: str | None = None,
    ) -> bool:
        """Mark one exact turn interrupted from Codex's Interrupt hook."""
        interrupted_at = datetime.now(timezone.utc)
        agent_clause = "agent_id IS NULL" if agent_id is None else "agent_id = ?"
        params: list[object] = [session_id, turn_id, route_scope]
        if agent_id is not None:
            params.append(agent_id)
        with self.connection() as connection:
            row = connection.execute(
                "SELECT id, created_at, turn_outcome, turn_completed_at, turn_duration_ms "
                "FROM routing_decisions WHERE session_id = ? AND turn_id = ? "
                "AND turn_outcome != 'rejected' "
                f"AND route_scope = ? AND {agent_clause} ORDER BY id DESC LIMIT 1",
                tuple(params),
            ).fetchone()
            if row is None or row["turn_outcome"] in {"completed", "failed"}:
                return False
            if row["turn_duration_ms"] is not None:
                duration_ms = float(row["turn_duration_ms"])
            else:
                started_at = datetime.fromisoformat(str(row["created_at"]))
                duration_ms = max(
                    0.0,
                    (interrupted_at - started_at.astimezone(timezone.utc)).total_seconds()
                    * 1000,
                )
            cursor = connection.execute(
                "UPDATE routing_decisions SET turn_completed_at = COALESCE(turn_completed_at, ?), "
                "turn_duration_ms = COALESCE(turn_duration_ms, ?), turn_outcome = 'interrupted', "
                "completion_source = 'interrupt_hook', "
                "usage_status = CASE WHEN usage_status = 'pending' THEN 'missing' "
                "ELSE usage_status END WHERE id = ?",
                (interrupted_at.isoformat(), duration_ms, row["id"]),
            )
            return cursor.rowcount == 1

    def record_execution(
        self,
        session_id: str,
        turn_id: str,
        receipt: dict,
        route_scope: str,
        agent_id: str | None,
    ) -> None:
        """Replace a turn's bounded aggregate receipt; repeated Stop events are idempotent."""
        if not receipt:
            return
        with self.connection() as connection:
            connection.execute(
                "UPDATE routing_decisions SET execution_receipt = ? WHERE id = ("
                "SELECT id FROM routing_decisions WHERE session_id = ? AND turn_id = ? "
                "AND turn_outcome != 'rejected' "
                "AND route_scope = ? AND agent_id IS ? ORDER BY id DESC LIMIT 1)",
                (json.dumps(receipt, sort_keys=True), session_id, turn_id, route_scope, agent_id),
            )

    def record_completion(
        self,
        session_id: str,
        turn_id: str,
        model: str,
        usage: dict[str, int] | None = None,
        outcome: str = "completed",
        completion_source: str = "stop_hook",
        route_scope: str | None = None,
        agent_id: str | None = None,
        application_receipt: dict[str, object] | None = None,
        actual_backend: str | None = None,
    ) -> bool:
        """Record first completion time and optional usage for one exact routed turn."""
        completed_at = datetime.now(timezone.utc)
        scope_clause = ""
        params: list[object] = [session_id, turn_id]
        if route_scope is not None:
            scope_clause += " AND route_scope = ?"
            params.append(route_scope)
        if agent_id is not None:
            scope_clause += " AND agent_id = ?"
            params.append(agent_id)
        with self.connection() as connection:
            row = connection.execute(
                "SELECT id, created_at, model, model_provider, reasoning_effort, "
                "turn_completed_at, turn_duration_ms, turn_outcome, completion_source, "
                "route_application_state, route_application_reason, actual_backend, "
                "actual_model_provider, actual_model, actual_reasoning_effort "
                "FROM routing_decisions WHERE session_id = ? AND turn_id = ? "
                "AND turn_outcome != 'rejected' "
                f"{scope_clause} ORDER BY id DESC LIMIT 1",
                tuple(params),
            ).fetchone()
            if row is None:
                return False
            routed_model = str(row["model"])
            routed_provider = str(row["model_provider"])
            routed_effort = str(row["reasoning_effort"] or "")
            reported_model = model or None
            state, reason, actual_model, actual_provider, actual_effort = self._route_application(
                application_receipt, routed_model, routed_provider, routed_effort
            )
            if application_receipt is None:
                state = str(row["route_application_state"])
                if state == "pending":
                    state = "unknown"
                reason = row["route_application_reason"]
                actual_backend = row["actual_backend"] or actual_backend
                actual_provider = row["actual_model_provider"]
                actual_model = row["actual_model"]
                actual_effort = row["actual_reasoning_effort"]
            receipt_model_observed = actual_model is not None and actual_provider is not None
            answer_model = actual_model if receipt_model_observed else routed_model
            answer_backend = actual_backend if receipt_model_observed else None
            mismatch = bool(
                (reported_model and reported_model != routed_model)
                or (
                    receipt_model_observed
                    and (actual_model != routed_model or actual_provider != routed_provider)
                )
            )
            first_completed_at = row["turn_completed_at"] or completed_at.isoformat()
            if row["turn_duration_ms"] is not None:
                duration_ms = float(row["turn_duration_ms"])
            else:
                started_at = datetime.fromisoformat(str(row["created_at"]))
                duration_ms = max(
                    0.0,
                    (completed_at - started_at.astimezone(timezone.utc)).total_seconds() * 1000,
                )
            interrupted_outcome = (
                row["turn_outcome"] == "interrupted"
                and row["completion_source"] == "interrupt_hook"
            )
            stored_outcome = "interrupted" if interrupted_outcome else outcome
            stored_completion_source = (
                "interrupt_hook" if interrupted_outcome else completion_source
            )
            cursor = connection.execute(
                """
                UPDATE routing_decisions SET
                    answer_model = ?, answer_backend = ?,
                    reported_answer_model = ?, answer_model_mismatch = ?,
                    route_application_state = ?, route_application_reason = ?,
                    actual_backend = ?, actual_model_provider = ?, actual_model = ?,
                    actual_reasoning_effort = ?,
                    turn_completed_at = ?, turn_duration_ms = ?,
                    turn_outcome = ?, completion_source = ?, usage_status = ?
                WHERE id = ?
                """,
                (
                    answer_model,
                    answer_backend,
                    reported_model,
                    int(mismatch),
                    state,
                    reason,
                    answer_backend,
                    actual_provider,
                    actual_model,
                    actual_effort,
                    first_completed_at,
                    duration_ms,
                    stored_outcome,
                    stored_completion_source,
                    "recorded" if usage is not None else "missing",
                    row["id"],
                ),
            )
            if usage is not None:
                connection.execute(
                    """
                    UPDATE routing_decisions SET
                        answer_input_tokens = ?, answer_cached_input_tokens = ?,
                        answer_cache_write_input_tokens = ?, answer_output_tokens = ?,
                        answer_reasoning_output_tokens = ?, answer_total_tokens = ?,
                        usage_recorded_at = ?
                    WHERE id = ?
                    """,
                    (
                        usage.get("input_tokens", 0),
                        usage.get("cached_input_tokens", 0),
                        usage.get("cache_write_input_tokens", 0),
                        usage.get("output_tokens", 0),
                        usage.get("reasoning_output_tokens", 0),
                        usage.get("total_tokens", 0),
                        completed_at.isoformat(),
                        row["id"],
                    ),
                )
            return cursor.rowcount == 1

    @staticmethod
    def _route_application(
        receipt: dict[str, object] | None,
        requested_model: str,
        requested_provider: str,
        requested_effort: str,
    ) -> tuple[str, str | None, str | None, str | None, str | None]:
        """Validate Codex's turn-scoped report against the exact stored route request."""
        if not isinstance(receipt, dict):
            return "unknown", None, None, None, None

        requested = receipt.get("requested")
        actual = receipt.get("actual")
        requested = requested if isinstance(requested, dict) else {}
        actual = actual if isinstance(actual, dict) else {}
        reported_model = _bounded_string(actual.get("model"), 256)
        reported_provider = _bounded_string(actual.get("provider"), 128)
        reported_effort = _bounded_string(actual.get("reasoning_effort"), 64)
        status = str(receipt.get("status", "unknown"))
        reason = _bounded_string(receipt.get("reason"), 512)

        request_matches = (
            requested.get("model") == requested_model
            and requested.get("provider") == requested_provider
            and (
                not requested_effort
                or requested.get("reasoning_effort") == requested_effort
            )
        )
        if not request_matches:
            return (
                "unknown",
                "Codex application receipt did not match the stored route request",
                reported_model,
                reported_provider,
                reported_effort,
            )

        allowed = {"applied", "mismatch", "rejected", "target_unavailable"}
        if status not in allowed:
            return "unknown", reason, reported_model, reported_provider, reported_effort
        if status == "mismatch":
            return (
                "mismatch",
                reason or "Codex applied settings differ from the requested route",
                reported_model,
                reported_provider,
                reported_effort,
            )
        if status == "applied":
            matches = (
                reported_model == requested_model
                and reported_provider == requested_provider
                and (
                    not requested_effort
                    or reported_effort == requested_effort
                )
            )
            if not matches:
                return (
                    "mismatch",
                    reason or "Codex applied settings differ from the requested route",
                    reported_model,
                    reported_provider,
                    reported_effort,
                )
        return status, reason, reported_model, reported_provider, reported_effort

    def record_usage(
        self, session_id: str, turn_id: str, model: str, usage: dict[str, int]
    ) -> bool:
        """Backward-compatible wrapper for callers that have an answer usage receipt."""
        return self.record_completion(session_id, turn_id, model, usage)

    def latest(self, session_id: str | None = None) -> sqlite3.Row | None:
        query = "SELECT * FROM routing_decisions"
        params: tuple[object, ...] = ()
        if session_id:
            query += " WHERE session_id = ?"
            params = (session_id,)
        query += " ORDER BY id DESC LIMIT 1"
        with self.connection() as connection:
            return connection.execute(query, params).fetchone()

    def goal_route_is_current(
        self,
        session_id: str,
        route_scope: str,
        agent_id: str | None,
        goal_id: str,
        objective_hash: str,
    ) -> bool:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT goal_id, objective_hash FROM goal_routing_state "
                "WHERE session_id = ? AND route_scope = ? AND agent_id = ?",
                (session_id, route_scope, agent_id or ""),
            ).fetchone()
        return row is not None and tuple(row) == (goal_id, objective_hash)

    def remember_goal_route(
        self,
        session_id: str,
        route_scope: str,
        agent_id: str | None,
        goal_id: str,
        objective_hash: str,
    ) -> None:
        with self.connection() as connection:
            self._remember_goal_route(
                connection, session_id, route_scope, agent_id, goal_id, objective_hash,
            )

    @staticmethod
    def _remember_goal_route(
        connection: sqlite3.Connection,
        session_id: str,
        route_scope: str,
        agent_id: str | None,
        goal_id: str,
        objective_hash: str,
    ) -> None:
        connection.execute(
            "INSERT OR REPLACE INTO goal_routing_state "
            "(session_id, route_scope, agent_id, goal_id, objective_hash) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, route_scope, agent_id or "", goal_id, objective_hash),
        )

    def latest_route(
        self, session_id: str, route_scope: str = "root", agent_id: str | None = None
    ) -> sqlite3.Row | None:
        """Return the last route, excluding selector errors. History retains all attempts."""
        return self._latest_for_route(session_id, route_scope, agent_id)

    def history(self, session_id: str | None = None, limit: int = 20) -> list[sqlite3.Row]:
        query = "SELECT * FROM routing_decisions"
        params: tuple[object, ...]
        if session_id:
            query += " WHERE session_id = ?"
            params = (session_id, limit)
        else:
            params = (limit,)
        query += " ORDER BY id DESC LIMIT ?"
        with self.connection() as connection:
            return list(connection.execute(query, params).fetchall())

    def rows_since(
        self, since: datetime | None = None, session_id: str | None = None
    ) -> list[sqlite3.Row]:
        """Return audit rows in chronological order for local reporting.

        Analytics deliberately queries only route metadata and token counters. Prompt text is not
        selected or emitted by the reporting commands.
        """
        clauses: list[str] = []
        params: list[object] = []
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(since.astimezone(timezone.utc).isoformat())
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        query = "SELECT * FROM routing_decisions"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at ASC, id ASC"
        with self.connection() as connection:
            return list(connection.execute(query, tuple(params)).fetchall())

    def spend_rows(self, now: datetime) -> list[sqlite3.Row]:
        """Read pricing inputs for decisions near the current UTC month."""
        month = now.astimezone(timezone.utc).date().replace(day=1)
        next_month = month + timedelta(days=monthrange(month.year, month.month)[1])
        # Include adjacent local dates for legacy timestamps with an offset.
        # The spend calculation applies the exact UTC boundary.
        bounds = (month - timedelta(days=1), next_month + timedelta(days=1))
        with self.connection() as connection:
            return connection.execute(
                """
                SELECT created_at, backend, model, answer_model, usage_recorded_at,
                       answer_input_tokens, answer_cached_input_tokens,
                       answer_cache_write_input_tokens, answer_output_tokens, execution_receipt
                FROM routing_decisions
                WHERE created_at >= ? AND created_at < ? AND usage_recorded_at IS NOT NULL
                ORDER BY created_at ASC, id ASC
                """,
                tuple(day.isoformat() for day in bounds),
            ).fetchall()

    def _latest_for_route(
        self, session_id: str, route_scope: str = "root", agent_id: str | None = None
    ) -> sqlite3.Row | None:
        predicate = "agent_id IS NULL" if agent_id is None else "agent_id = ?"
        params: tuple[object, ...] = (session_id, route_scope)
        if agent_id is not None:
            params += (agent_id,)
        with self.connection() as connection:
            return connection.execute(
                "SELECT * FROM routing_decisions "
                f"WHERE session_id = ? AND route_scope = ? AND {predicate} "
                "AND turn_outcome != 'rejected' ORDER BY id DESC LIMIT 1",
                params,
            ).fetchone()

    def downgrade_streak(
        self, session_id: str, route_scope: str = "root", agent_id: str | None = None
    ) -> int:
        """Consecutive immediately preceding prompts whose lower-tier proposal was held."""
        row = self._latest_for_route(session_id, route_scope, agent_id)
        if row is None:
            return 0
        try:
            state = json.loads(row["selection_receipt"] or "{}").get("task_stickiness") or {}
        except ValueError:
            return 0
        return int(state.get("streak", 0)) if state.get("held") else 0

    @staticmethod
    def _task_summary(prompt: str) -> str:
        return " ".join(prompt.split())[:160]

    def set_task_summary(self, decision_id: int, prompt: str) -> None:
        summary = self._task_summary(prompt)
        with self.connection() as connection:
            connection.execute(
                "UPDATE routing_decisions SET task_summary = ? WHERE id = ?",
                (summary, decision_id),
            )

    def sample(self, count: int = 20, days: int = 7) -> list[sqlite3.Row]:
        """Unlabelled completed automatic decisions, spread evenly across classifier sources."""
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM routing_decisions WHERE created_at >= ? AND outcome_label IS NULL "
                "AND manual_override = 0 AND turn_outcome = 'completed' "
                "AND route_application_state = 'applied' "
                "AND classification_source NOT IN ('session_affinity', 'inheritance', "
                "'interrupted_turn_affinity', 'manual') ORDER BY RANDOM()",
                (since,),
            ).fetchall()
        groups: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            groups.setdefault(row["classification_source"], []).append(row)
        picked: list[sqlite3.Row] = []
        while len(picked) < count and any(groups.values()):
            for source in sorted(groups):
                if groups[source] and len(picked) < count:
                    picked.append(groups[source].pop())
        return sorted(picked, key=lambda row: row["id"])

    def previous_tier(
        self, session_id: str, route_scope: str = "root", agent_id: str | None = None
    ) -> Tier | None:
        row = self._latest_for_route(session_id, route_scope, agent_id)
        return Tier.parse(row["selected_tier"]) if row else None

    def worker_binding_continues(
        self, session_id: str, agent_id: str, backend: str, model: str, root_id: int, child_id: int
    ) -> bool:
        """Verify the last inherited choice through intervening root and worker turns."""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT id, route_scope, turn_id, model, actual_model, backend, actual_backend, "
                "sticky_backend, route_application_state, turn_outcome, capacity_blocked, "
                "manual_override, selection_receipt, execution_receipt, reason_codes "
                "FROM routing_decisions WHERE session_id=? AND turn_outcome!='rejected' "
                "AND ((route_scope='root' AND agent_id IS NULL) OR "
                "(route_scope='subagent' AND agent_id=?)) ORDER BY id DESC",
                (session_id, agent_id),
            )
            # An execution receipt can still reference the original parent turn.
            # Require that turn to be inside the same uninterrupted provider choice.
            parents: set[str] = set()
            references: set[str] = set()
            bound = False
            seen_child = False
            for row in rows:
                if row["capacity_blocked"]:
                    return False
                try:
                    choice = json.loads(row["selection_receipt"])
                    if not isinstance(choice, dict):
                        return False
                    if row["route_scope"] == "root":
                        if (
                            (not parents and row["id"] != root_id)
                            or not row["turn_id"] or choice.get("explicit_provider") != backend
                            or row["sticky_backend"] != backend or row["backend"] != backend
                            or row["actual_backend"] not in (None, backend)
                            or row["route_application_state"] not in ("pending", "applied")
                            or row["turn_outcome"] not in ("completed", "pending", "superseded")
                        ):
                            return False
                        parents.add(row["turn_id"])
                        if bound:
                            return references <= parents
                        continue
                    if bound:
                        continue
                    if (
                        (not seen_child and row["id"] != child_id)
                        or row["manual_override"] or row["sticky_backend"]
                        or row["turn_outcome"] != "completed"
                        or row["route_application_state"] != "applied"
                        or choice.get("explicit_model") or choice.get("provider_reset")
                    ):
                        return False
                    seen_child = True
                    if choice.get("inherited_provider_choice"):
                        if choice["inherited_provider_choice"] != backend:
                            return False
                        if (
                            row["backend"] != backend
                            or row["actual_backend"] not in (None, backend)
                            or (row["actual_model"] or row["model"]) != model
                        ):
                            return False
                        bound = True
                        continue
                    codes = json.loads(row["reason_codes"])
                    origin = json.loads(row["execution_receipt"]).get("root_turn_id")
                    if (
                        not isinstance(codes, list) or "PROVIDER_SELECTION" not in codes
                        or "PROVIDER_INHERITANCE" not in codes
                        or "REASONING_EFFORT_OVERRIDE" in codes
                        or row["actual_backend"] not in (None, row["backend"])
                        or not isinstance(origin, str) or not origin
                    ):
                        return False
                    references.add(origin)
                except (ValueError, TypeError, AttributeError):
                    return False
        return False

    def confirmed_predecessor(self, session_id: str, pending_id: int) -> sqlite3.Row | None:
        """Never skip a reset or a newer decision to find a preferred route."""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM routing_decisions WHERE session_id=? AND route_scope='root' "
                "AND agent_id IS NULL AND turn_outcome!='rejected' ORDER BY id DESC LIMIT 2",
                (session_id,),
            ).fetchall()
        if len(rows) != 2 or rows[0]["id"] != pending_id:
            return None
        prior = rows[1]
        if (
            prior["turn_outcome"] == "completed" and prior["route_application_state"] == "applied"
            and not prior["capacity_blocked"] and prior["sticky_backend"] == prior["backend"]
            and prior["actual_backend"] in (None, prior["backend"])
        ):
            return prior
        return None

    def previous_backend(
        self, session_id: str, route_scope: str = "root", agent_id: str | None = None
    ) -> str | None:
        row = self._latest_for_route(session_id, route_scope, agent_id)
        return str(row["backend"]) if row and row["backend"] else None

    def previous_reasoning_effort(
        self, session_id: str, route_scope: str = "root", agent_id: str | None = None
    ) -> str | None:
        row = self._latest_for_route(session_id, route_scope, agent_id)
        return str(row["reasoning_effort"]) if row and row["reasoning_effort"] else None

    def route_preference(
        self, session_id: str, route_scope: str = "root", agent_id: str | None = None
    ) -> str | None:
        """Return the active explicit backend preference for this routing scope."""
        predicate = "agent_id IS NULL" if agent_id is None else "agent_id = ?"
        params: tuple[object, ...] = (session_id, route_scope)
        if agent_id is not None:
            params += (agent_id,)
        with self.connection() as connection:
            row = connection.execute(
                "SELECT sticky_backend FROM routing_decisions "
                f"WHERE session_id = ? AND route_scope = ? AND {predicate} "
                "AND turn_outcome != 'rejected' ORDER BY id DESC LIMIT 1",
                params,
            ).fetchone()
        return str(row["sticky_backend"]) if row and row["sticky_backend"] else None

    def previous_capacity(
        self, session_id: str, route_scope: str = "root", agent_id: str | None = None
    ) -> tuple[str | None, str | None]:
        row = self._latest_for_route(session_id, route_scope, agent_id)
        if not row:
            return None, None
        return (
            str(row["capacity_status"]) if row["capacity_status"] else None,
            str(row["capacity_requested_backend"] or row["backend"])
            if row["capacity_requested_backend"] or row["backend"]
            else None,
        )

    def subscription_profile_affinity(self, session_id: str) -> str | None:
        """Return the most recently selected ChatGPT account for a session.

        The historical method name remains stable for callers and old audit rows.
        """
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT selection_receipt FROM routing_decisions "
                "WHERE session_id = ? ORDER BY id DESC LIMIT 100",
                (session_id,),
            ).fetchall()
        for row in rows:
            try:
                receipt = json.loads(row["selection_receipt"] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            account = receipt.get("chatgpt_account") or receipt.get("subscription_profile")
            if isinstance(account, dict) and account.get("name"):
                return str(account["name"])
        return None

    def provider_state_is_mixed(
        self, session_id: str, route_scope: str = "root", agent_id: str | None = None
    ) -> bool:
        predicate = "agent_id IS NULL" if agent_id is None else "agent_id = ?"
        params: tuple[object, ...] = (session_id, route_scope)
        if agent_id is not None:
            params += (agent_id,)
        with self.connection() as connection:
            row = connection.execute(
                "SELECT strip_provider_state FROM routing_decisions "
                f"WHERE session_id = ? AND route_scope = ? AND {predicate} "
                "AND turn_outcome != 'rejected' ORDER BY id DESC LIMIT 1",
                params,
            ).fetchone()
        return bool(row and row["strip_provider_state"])

    def label(self, decision_id: int, outcome: str, notes: str | None = None) -> bool:
        with self.connection() as connection:
            cursor = connection.execute(
                "UPDATE routing_decisions SET outcome_label = ?, outcome_notes = ? WHERE id = ?",
                (outcome, notes, decision_id),
            )
            return cursor.rowcount == 1
