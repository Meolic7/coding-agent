from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

from coding_harness.context.history import conversation_turns
from coding_harness.contracts.compaction import StructuredCompactionRecord
from coding_harness.contracts.errors import (
    REPAIRABLE_MODEL_CODES,
    ApprovalRejected,
    CancellationRequested,
    ExecutionUncertain,
    HarnessError,
)
from coding_harness.contracts.history import history_hash, pending_tool_calls
from coding_harness.contracts.memory import (
    ConfirmedConstraint,
    ProjectMemory,
    bind_constraint_confirmation,
    constraint_confirmation,
    revalidate_constraint_confirmation,
)
from coding_harness.contracts.recovery import (
    CapturedResult,
    RecoveryDecision,
    RecoveryDecisionRejected,
    attempts_hash,
    observation_hash,
)
from coding_harness.contracts.types import (
    Approval,
    ApprovalBinding,
    Decision,
    ErrorInfo,
    Event,
    ExecutionIdentity,
    Message,
    ModelBudgetProfile,
    ModelRequestRecord,
    ModelReservation,
    ProposedAction,
    RecoveryReport,
    Run,
    RunCancellation,
    RunStatus,
    Session,
    ToolApprovalCheckpoint,
    ToolAttempt,
    ToolCall,
    ToolResult,
    Usage,
    action_hash,
    approval_operation,
    new_id,
    tool_operation_id,
    utc_now,
)
from coding_harness.state.accounting import maximum_cost, parent_follow_up_room, settle
from coding_harness.tools.result_text import compact_tool_text

TRASH_RETENTION = timedelta(days=7)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(session_id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
    run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages(
    ordinal INTEGER PRIMARY KEY, message_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL REFERENCES runs, tool_call_id TEXT UNIQUE, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tool_attempts(
    ordinal INTEGER PRIMARY KEY, attempt_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL REFERENCES runs, tool_call_id TEXT NOT NULL UNIQUE, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events(
    run_id TEXT NOT NULL REFERENCES runs, seq INTEGER NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(run_id, seq));
CREATE TABLE IF NOT EXISTS usages(
    ordinal INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs, data TEXT NOT NULL);
"""
_APPROVAL_SCHEMA = """
CREATE TABLE approvals(
    ordinal INTEGER PRIMARY KEY, approval_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL REFERENCES runs, operation_id TEXT NOT NULL, data TEXT NOT NULL,
    UNIQUE(run_id, operation_id));
"""
_MODEL_SCHEMA = """
CREATE TABLE model_requests(
    model_turn_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs, data TEXT NOT NULL);
CREATE INDEX model_requests_run ON model_requests(run_id);
"""
_MEMORY_SCHEMA = """
CREATE TABLE memories(
    memory_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
    source_run_id TEXT NOT NULL REFERENCES runs(run_id),
    source_attempt_id TEXT NOT NULL REFERENCES tool_attempts(attempt_id), data TEXT NOT NULL,
    UNIQUE(project_id, source_run_id, source_attempt_id));
CREATE INDEX memories_project ON memories(project_id);
"""
_EVALUATION_SCHEMA = """
CREATE TABLE evaluation_plans(plan_id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE evaluation_bindings(
    plan_id TEXT NOT NULL REFERENCES evaluation_plans, trial_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('agent', 'grader')),
    run_id TEXT NOT NULL UNIQUE REFERENCES runs,
    session_id TEXT NOT NULL UNIQUE REFERENCES sessions, data TEXT NOT NULL,
    PRIMARY KEY(plan_id, trial_id, role));
CREATE TABLE evaluation_events(
    plan_id TEXT NOT NULL REFERENCES evaluation_plans, seq INTEGER NOT NULL,
    kind TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(plan_id, seq));
"""
_APPLY_SCHEMA = """
CREATE TABLE apply_operations(
    operation_id TEXT PRIMARY KEY, source_run_id TEXT NOT NULL REFERENCES runs,
    project_id TEXT NOT NULL, plan_hash TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX apply_operations_source ON apply_operations(source_run_id);
CREATE TABLE apply_events(
    operation_id TEXT NOT NULL REFERENCES apply_operations, seq INTEGER NOT NULL,
    kind TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(operation_id, seq));
"""
_ROLLBACK_SCHEMA = """
CREATE TABLE rollback_operations(
    rollback_id TEXT PRIMARY KEY, source_apply_id TEXT NOT NULL REFERENCES apply_operations,
    source_run_id TEXT NOT NULL REFERENCES runs, project_id TEXT NOT NULL,
    plan_hash TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX rollback_operations_source ON rollback_operations(source_apply_id);
CREATE TABLE rollback_events(
    rollback_id TEXT NOT NULL REFERENCES rollback_operations, seq INTEGER NOT NULL,
    kind TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(rollback_id, seq));
"""
_TERMINAL = {
    RunStatus.COMPLETED,
    RunStatus.FAILED,
    RunStatus.BUDGET_EXCEEDED,
    RunStatus.RECOVERY_REQUIRED,
}


class SQLiteStore:
    """Each mutation and its audit events commit together; no await inside transactions."""

    @classmethod
    def read_only(cls, path: Path) -> SQLiteStore:
        """Consistent SQL snapshot without schema migration or control-state mutations."""
        if path.is_symlink() or not path.is_file():
            raise ValueError("Regular existing state database required")
        store = cls.__new__(cls)
        store.db = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=5
        )
        try:
            store.db.execute("PRAGMA query_only=ON")
            store.db.execute("BEGIN")
            if store._schema_versions() not in [
                list(range(1, last + 1)) for last in (3, 4, 5, 6, 7)
            ]:
                raise ValueError("Read-only reports require state schema 3 through 7")
            return store
        except BaseException:
            store.close()
            raise

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5)
        path.chmod(0o600)
        try:
            self._schema_versions()  # Reject unknown versions before PRAGMAs or schema writes.
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            with self.transaction():
                versions = self._schema_versions()
                for version in (1, 2, 3, 4, 5, 6, 7):
                    if version not in versions:
                        self._apply_migration(version)
                        self.db.execute(
                            "INSERT INTO schema_migrations VALUES(?, ?)",
                            (version, utc_now().isoformat()),
                        )
        except BaseException:
            self.close()
            raise

    def _schema_versions(self) -> list[int]:
        exists = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        versions = (
            [
                row[0]
                for row in self.db.execute("SELECT version FROM schema_migrations ORDER BY version")
            ]
            if exists
            else []
        )
        if versions not in [list(range(1, last + 1)) for last in range(8)]:
            raise ValueError("Unsupported state schema version or migration chain")
        return versions

    def _apply_migration(self, version: int) -> None:
        script = {
            1: _SCHEMA,
            2: _APPROVAL_SCHEMA,
            3: _MODEL_SCHEMA,
            4: _MEMORY_SCHEMA,
            5: _EVALUATION_SCHEMA,
            6: _APPLY_SCHEMA,
            7: _ROLLBACK_SCHEMA,
        }[version]
        # executescript implicitly commits; execute fixed statements inside our transaction.
        for statement in script.split(";"):
            if statement.strip():
                self.db.execute(statement)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        """Group related reads without committing a caller's existing transaction."""
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _event(self, run_id: str, kind: str, payload: dict[str, object] | None = None) -> Event:
        seq = self.db.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE run_id=?", (run_id,)
        ).fetchone()[0]
        event = Event.model_validate_json(
            json.dumps(
                {
                    "run_id": run_id,
                    "seq": seq,
                    "kind": kind,
                    "payload": payload or {},
                }
            )
        )
        self.db.execute(
            "INSERT INTO events VALUES(?, ?, ?)", (run_id, seq, event.model_dump_json())
        )
        return event

    def event(self, run_id: str, kind: str, payload: dict[str, object] | None = None) -> None:
        with self.transaction():
            self._event(run_id, kind, payload)

    def create_session(self, session: Session) -> None:
        with self.transaction():
            self.db.execute(
                "INSERT INTO sessions VALUES(?, ?)",
                (
                    session.session_id,
                    session.model_dump_json(),
                ),
            )

    def read_session(self, session_id: str) -> Session:
        row = self.db.execute(
            "SELECT data FROM sessions WHERE session_id=?", (session_id,)
        ).fetchone()
        if row is None:
            raise KeyError(session_id)
        return Session.model_validate_json(row[0])

    def create_run(self, run: Run) -> None:
        with self.transaction():
            if self.read_session(run.session_id).deleted_at is not None:
                raise ValueError("会话已删除，请新建对话。")
            self.db.execute(
                "INSERT INTO runs VALUES(?, ?, ?)",
                (
                    run.run_id,
                    run.session_id,
                    run.model_dump_json(),
                ),
            )
            self._event(run.run_id, "run.created", {"execution_mode": run.execution_mode})

    def delete_session(self, session_id: str) -> None:
        with self.transaction():
            session = self.read_session(session_id)
            if session.session_id != session_id:
                raise ValueError("会话标识不一致，请刷新后重试。")
            if session.deleted_at or session.purge_started_at:
                raise ValueError("会话已经移入回收站。")
            active = self.db.execute(
                "SELECT 1 FROM runs WHERE session_id=? AND json_extract(data,'$.status') "
                "IN ('CREATED','RUNNING','WAITING_APPROVAL') LIMIT 1",
                (session_id,),
            ).fetchone()
            if active:
                raise ValueError("会话还有进行中或等待审批的任务，请结束后再删除。")
            now = utc_now()
            self.save_session(
                session.model_copy(update={"deleted_at": now, "purge_after": now + TRASH_RETENTION})
            )

    def save_session(self, session: Session) -> None:
        if not self.db.in_transaction:
            raise RuntimeError("Session update requires a transaction")
        self.db.execute(
            "UPDATE sessions SET data=? WHERE session_id=?",
            (session.model_dump_json(), session.session_id),
        )

    def read_run(self, run_id: str) -> Run:
        row = self.db.execute("SELECT data FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return Run.model_validate_json(row[0])

    def _save_run(self, run: Run) -> None:
        self.db.execute(
            "UPDATE runs SET data=? WHERE run_id=?",
            (
                run.model_dump_json(),
                run.run_id,
            ),
        )

    def memories(self, project_id: str) -> list[ProjectMemory]:
        return [
            ProjectMemory.model_validate_json(row[0])
            for row in self.db.execute(
                "SELECT data FROM memories WHERE project_id=? ORDER BY memory_id", (project_id,)
            )
        ]

    def read_memory(self, project_id: str, memory_id: str) -> ProjectMemory:
        row = self.db.execute(
            "SELECT data FROM memories WHERE project_id=? AND memory_id=?", (project_id, memory_id)
        ).fetchone()
        if row is None:
            raise KeyError(memory_id)
        return ProjectMemory.model_validate_json(row[0])

    def create_memory(
        self, memory: ProjectMemory, *, confirmed_path: str | None = None
    ) -> ProjectMemory:
        constraint = memory.content if isinstance(memory.content, ConfirmedConstraint) else None
        if constraint is not None and constraint.path != confirmed_path:
            raise ValueError("An explicit matching path is required to confirm a constraint")
        with self.transaction():
            run = self.read_run(memory.source_run_id)
            session = self.read_session(run.session_id)
            if (
                run.status != RunStatus.COMPLETED
                or run.execution_mode != "docker"
                or run.purpose != "agent"
                or session.project_id != memory.project_id
                or session.purge_started_at is not None
                or self._attempt(memory.source_attempt_id).run_id != run.run_id
            ):
                raise ValueError("Memory source binding mismatch")
            existing = self.db.execute(
                "SELECT data FROM memories WHERE project_id=? "
                "AND source_run_id=? AND source_attempt_id=?",
                (memory.project_id, memory.source_run_id, memory.source_attempt_id),
            ).fetchone()
            if existing is not None:
                previous = ProjectMemory.model_validate_json(existing[0])
                if constraint and previous.kind == memory.kind:
                    memory = revalidate_constraint_confirmation(
                        memory, previous, self.events(run.run_id)
                    )
                    if previous.source_event_ids != memory.source_event_ids:
                        raise ValueError("Constraint event lineage changed")
                if (
                    previous.source_evidence_hash != memory.source_evidence_hash
                    or previous.kind != memory.kind
                    or previous.content != memory.content
                ):
                    raise ValueError("Memory source evidence changed")
                return previous  # Idempotency must preserve disabled and stale states.
            if constraint:
                confirmation = self._event(
                    run.run_id, "memory.constraint_confirmed", constraint_confirmation(memory)
                )
                memory = bind_constraint_confirmation(memory, confirmation)
            self.db.execute(
                "INSERT INTO memories VALUES(?,?,?,?,?)",
                (
                    memory.memory_id,
                    memory.project_id,
                    memory.source_run_id,
                    memory.source_attempt_id,
                    memory.model_dump_json(),
                ),
            )
            self._event(
                run.run_id,
                "memory.created",
                {
                    "memory_id": memory.memory_id,
                    "project_id": memory.project_id,
                    "source_evidence_hash": memory.source_evidence_hash,
                    "trust_level": memory.trust_level,
                },
            )
            return memory

    def disable_memory(self, project_id: str, memory_id: str) -> ProjectMemory:
        with self.transaction():
            memory = self.read_memory(project_id, memory_id)
            if not memory.disabled:
                memory = memory.model_copy(update={"disabled": True})
                self.db.execute(
                    "UPDATE memories SET data=? WHERE memory_id=?",
                    (
                        memory.model_dump_json(),
                        memory_id,
                    ),
                )
                self._event(memory.source_run_id, "memory.disabled", {"memory_id": memory_id})
            return memory

    def check_memory(
        self, project_id: str, memory_id: str, current_manifest_hash: str | None
    ) -> ProjectMemory:
        with self.transaction():
            memory = self.read_memory(project_id, memory_id)
            validity = (
                "UNKNOWN"
                if current_manifest_hash is None
                else "MATCHING"
                if current_manifest_hash == memory.source_manifest_hash
                else "POSSIBLY_STALE"
            )
            memory = ProjectMemory.model_validate(
                {
                    **memory.model_dump(),
                    "validity": validity,
                    "checked_at": utc_now(),
                    "checked_manifest_hash": current_manifest_hash,
                    "check_reason": "PROJECT_CHECK_UNAVAILABLE"
                    if current_manifest_hash is None
                    else "FILES_MATCH_SOURCE"
                    if validity == "MATCHING"
                    else "PROJECT_FILES_CHANGED",
                }
            )
            self.db.execute(
                "UPDATE memories SET data=? WHERE memory_id=?",
                (
                    memory.model_dump_json(),
                    memory_id,
                ),
            )
            self._event(
                memory.source_run_id,
                "memory.checked",
                {
                    "memory_id": memory_id,
                    "validity": memory.validity,
                    "checked_manifest_hash": current_manifest_hash,
                    "reason": memory.check_reason,
                },
            )
            return memory

    def delete_memory(self, project_id: str, memory_id: str) -> None:
        with self.transaction():
            memory = self.read_memory(project_id, memory_id)
            self.db.execute("DELETE FROM memories WHERE memory_id=?", (memory_id,))
            self._event(
                memory.source_run_id,
                "memory.deleted",
                {
                    "memory_id": memory_id,
                    "source_evidence_hash": memory.source_evidence_hash,
                },
            )

    def transition(self, run_id: str, status: RunStatus, **updates: object) -> Run:
        with self.transaction():
            old = self.read_run(run_id)
            valid = (
                old.status == RunStatus.CREATED
                and status == RunStatus.RUNNING
                or old.status == RunStatus.RUNNING
                and status in _TERMINAL
            )
            if not valid or set(updates) - {
                "phase",
                "error",
                "final_output",
                "active_seconds_elapsed",
                "repeated_tool_failures",
            }:
                raise ValueError("Illegal run transition")
            if status == RunStatus.COMPLETED and old.cancel_requested:
                raise CancellationRequested()
            new = Run.model_validate({**old.model_dump(), **updates, "status": status})
            self._save_run(new)
            self._event(
                run_id,
                "run.started" if status == RunStatus.RUNNING else f"run.{status.value.lower()}",
                {
                    "status": status.value,
                    "error_code": new.error.code if new.error else None,
                },
            )
            return new

    def set_phase(self, run_id: str, phase: str) -> None:
        with self.transaction():
            run = self.read_run(run_id)
            if run.status != RunStatus.RUNNING:
                raise ValueError("Cannot update inactive run")
            self._save_run(run.model_copy(update={"phase": phase}))
            self._event(run_id, "run.phase_changed", {"phase": phase})

    def _message(self, message: Message) -> None:
        result = message.tool_result
        self.db.execute(
            "INSERT INTO messages(message_id, run_id, tool_call_id, data) VALUES(?, ?, ?, ?)",
            (
                message.message_id,
                message.run_id,
                result.tool_call_id if result else None,
                message.model_dump_json(),
            ),
        )

    def publish_task_context(
        self, run_id: str, kind: str, note: str, metadata: dict[str, object]
    ) -> None:
        """Bind prepared workspace guidance and its trace to the same initial message."""
        with self.transaction():
            run = self.read_run(run_id)
            messages = self.messages(run_id)
            if run.model_turns or len(messages) != 1 or messages[0].role != "user":
                raise ValueError("Workspace guidance requires an undispatched task")
            if note:
                first = messages[0]
                updated = first.model_copy(update={"content": first.content + "\n\n" + note})
                self.db.execute(
                    "UPDATE messages SET data=? WHERE run_id=? AND message_id=?",
                    (updated.model_dump_json(), run_id, first.message_id),
                )
            self._event(run_id, kind, metadata)

    def append_message(self, message: Message) -> None:
        with self.transaction():
            self._message(message)

    def queue_instruction(self, run_id: str, text: str, nonce: str) -> bool:
        """Return True only when this nonce queues a new instruction."""
        if (
            not isinstance(text, str)
            or not text.strip()
            or not isinstance(nonce, str)
            or not re.fullmatch(r"[0-9a-f]{32}", nonce)
        ):
            raise ValueError("补充指令或发送编号无效。")
        message_id = f"instruction_{run_id}_{nonce}"
        with self.transaction():
            existing = self.db.execute(
                "SELECT json_extract(data,'$.payload.text') FROM events WHERE run_id=? "
                "AND json_extract(data,'$.kind')='user.instruction_queued' "
                "AND json_extract(data,'$.payload.message_id')=?",
                (run_id, message_id),
            ).fetchone()
            if existing:
                if existing[0] != text.strip():
                    raise ValueError("发送编号已被另一条补充指令使用。")
                return False
            run = self.read_run(run_id)
            if (
                run.cancel_requested
                or run.status not in {"CREATED", "RUNNING"}
                or run.phase == "finalizing"
            ):
                raise ValueError("此次运行正在收尾或已结束，请在对话中发送下一条消息。")
            self._event(
                run_id, "user.instruction_queued", {"message_id": message_id, "text": text.strip()}
            )
            return True

    def pending_instructions(self, run_id: str) -> list[Message]:
        rows = self.db.execute(
            "SELECT e.data FROM events e LEFT JOIN messages m "
            "ON m.message_id=json_extract(e.data,'$.payload.message_id') "
            "WHERE e.run_id=? AND json_extract(e.data,'$.kind')='user.instruction_queued' "
            "AND m.message_id IS NULL ORDER BY e.seq",
            (run_id,),
        )
        pending = []
        for (data,) in rows:
            event = Event.model_validate_json(data)
            pending.append(
                Message(
                    run_id=run_id,
                    message_id=str(event.payload["message_id"]),
                    role="user",
                    content=str(event.payload["text"]),
                    created_at=event.timestamp,
                )
            )
        return pending

    def take_instructions(self, run_id: str, *, finishing: bool = False) -> bool:
        """At a tool boundary, atomically deliver waiting messages or close the queue."""
        with self.transaction():
            run = self.read_run(run_id)
            if run.cancel_requested:
                raise CancellationRequested()
            pending = self.pending_instructions(run_id)
            for message in pending:
                self._message(message)
                self._event(
                    run_id, "user.instruction_delivered", {"message_id": message.message_id}
                )
            if finishing and not pending:
                self._save_run(run.model_copy(update={"phase": "finalizing"}))
                self._event(run_id, "run.phase_changed", {"phase": "finalizing"})
            return bool(pending)

    def messages(self, run_id: str) -> list[Message]:
        return [
            Message.model_validate_json(row[0])
            for row in self.db.execute(
                "SELECT data FROM messages WHERE run_id=? ORDER BY ordinal", (run_id,)
            )
        ]

    def record_turn(self, message: Message, usage: Usage) -> None:
        with self.transaction():
            run = self.read_run(message.run_id)
            usage = self._settle_model(run.run_id, message.model_turn_id, usage, completed=True)
            self._message(message)
            self.db.execute(
                "INSERT INTO usages(run_id, data) VALUES(?, ?)",
                (
                    run.run_id,
                    usage.model_dump_json(),
                ),
            )
            self._save_run(run.model_copy(update={"model_turns": run.model_turns + 1}))
            self._event(
                run.run_id,
                "model.completed",
                {
                    "message_id": message.message_id,
                    "tool_count": len(message.tool_calls),
                    "usage": usage.model_dump(),
                },
            )

    def record_model_failure(
        self,
        run_id: str,
        turn_id: str,
        error_code: str,
        usage: Usage | None = None,
        *,
        correction: Message | None = None,
    ) -> None:
        with self.transaction():
            run = self.read_run(run_id)
            usage = usage or Usage()
            usage = self._settle_model(
                run_id, turn_id, usage, completed=False, error_code=error_code
            )
            self.db.execute(
                "INSERT INTO usages(run_id, data) VALUES(?, ?)", (run_id, usage.model_dump_json())
            )

            self._save_run(run.model_copy(update={"model_turns": run.model_turns + 1}))
            if correction is not None:
                if (
                    correction.role != "user"
                    or correction.model_turn_id != turn_id
                    or correction.run_id != run_id
                    or error_code not in REPAIRABLE_MODEL_CODES
                ):
                    raise ValueError("Invalid tool JSON correction binding")
                self._message(correction)
            self._event(
                run_id,
                "model.failed",
                {
                    "model_turn_id": turn_id,
                    "error_code": error_code,
                    **({"correction_id": correction.message_id} if correction else {}),
                    "usage": usage.model_dump(),
                },
            )

    def record_structured_summary(
        self, summary: StructuredCompactionRecord
    ) -> StructuredCompactionRecord:
        with self.transaction():
            run = self.read_run(summary.run_id)
            record = next(
                (
                    item
                    for item in self.model_requests(run.run_id)
                    if item.model_turn_id == summary.model_turn_id
                ),
                None,
            )
            if (
                run.status != RunStatus.RUNNING
                or record is None
                or record.status != "RESERVED"
                or record.reservation.prompt_hash != summary.prompt_hash
                or record.reservation.profile.identity_hash != summary.profile_hash
                or record.reservation.profile.model != summary.model
            ):
                raise ValueError("Structured compaction does not match its model reservation")
            usage = self._settle_model(
                run.run_id, summary.model_turn_id, summary.usage, completed=True
            )
            summary = summary.model_copy(update={"usage": usage})
            self.db.execute(
                "INSERT INTO usages(run_id, data) VALUES(?, ?)",
                (run.run_id, usage.model_dump_json()),
            )
            self._save_run(run.model_copy(update={"model_turns": run.model_turns + 1}))
            self._event(
                run.run_id,
                "context.compacted",
                {
                    "model_turn_id": summary.model_turn_id,
                    "record_hash": summary.record_hash,
                    "record": summary.model_dump(mode="json"),
                },
            )
            return summary

    def start_model(
        self,
        run_id: str,
        turn_id: str,
        reservation: ModelReservation | None = None,
        *,
        reserve_follow_up: bool = False,
        helper_id: str | None = None,
    ) -> None:
        with self.transaction():
            run = self.read_run(run_id)
            if run.status != RunStatus.RUNNING:
                raise ValueError("Inactive model controller")
            if run.cancel_requested:
                raise CancellationRequested()
            records = self.model_requests(run_id)
            outstanding = sum(record.status == "RESERVED" for record in records)
            follow_up_turns = 2 if helper_id is not None else int(reserve_follow_up)
            if run.model_turns + outstanding + 1 + follow_up_turns > run.budget.max_model_turns:
                raise HarnessError(
                    ErrorInfo(
                        code="MODEL_TURN_BUDGET", layer="budget", message="Run budget exhausted"
                    )
                )
            if reservation is not None:
                profile = reservation.profile
                vision = bool(helper_id and helper_id.startswith("vision_"))
                expected = run.vision_profile_hash if vision else run.model_config_hash
                if profile.identity_hash != expected:
                    raise ValueError("Model reservation configuration mismatch")
                parent_profile = profile
                if vision:
                    main = next((r for r in records if r.helper_id is None), None)
                    if main is None:
                        raise ValueError("Visual review needs a parent turn")
                    parent_profile = main.reservation.profile
                if run.budget.max_total_tokens is None:
                    raise ValueError("Live model requires a token budget")
                price = profile.price
                if price is not None and not (
                    date.fromisoformat(price.valid_from)
                    <= utc_now().date()
                    <= date.fromisoformat(price.valid_until)
                ):
                    raise ValueError("Model price expired or not yet valid")
                if run.budget.max_cost_usd is not None and price is None:
                    raise ValueError("Money budget requires model prices")
                cost = maximum_cost(profile, reservation.reserved_inputs, reservation.outputs)
                record = ModelRequestRecord(
                    run_id=run_id,
                    model_turn_id=turn_id,
                    helper_id=helper_id,
                    reservation=reservation,
                    accounted_tokens=reservation.tokens,
                    accounted_cost_usd=cost,
                )
                self._check_model_budget(
                    run,
                    [*records, record],
                    parent_profile
                    if helper_id is not None
                    or reserve_follow_up
                    and reservation.estimated_input is None
                    else None,
                    follow_up_room=parent_follow_up_room(parent_profile, records)
                    if helper_id is not None
                    else None,
                )
                self.db.execute(
                    "INSERT INTO model_requests VALUES(?, ?, ?)",
                    (turn_id, run_id, record.model_dump_json()),
                )
                self._event(
                    run_id,
                    "model.reserved",
                    {
                        "model_turn_id": turn_id,
                        "tokens": record.accounted_tokens,
                        "cost_usd": cost,
                        "profile_hash": profile.identity_hash,
                        "prompt_hash": reservation.prompt_hash,
                    },
                )
            elif records or helper_id is not None:
                raise ValueError("Cannot omit an established model reservation")
            if helper_id is None:
                self._event(run_id, "model.started", {"model_turn_id": turn_id})
            else:
                self._event(
                    run_id,
                    "investigation.model_started",
                    {"helper_id": helper_id, "model_turn_id": turn_id},
                )

    def start_helper_model(
        self, run_id: str, helper_id: str, turn_id: str, reservation: ModelReservation
    ) -> None:
        self.start_model(run_id, turn_id, reservation, helper_id=helper_id)

    def finish_helper_model(
        self,
        run_id: str,
        helper_id: str,
        turn_id: str,
        usage: Usage | None,
        *,
        error_code: str | None = None,
    ) -> None:
        with self.transaction():
            run = self.read_run(run_id)
            usage = self._settle_model(
                run_id,
                turn_id,
                usage or Usage(),
                completed=error_code is None,
                error_code=error_code,
                helper_id=helper_id,
            )
            self.db.execute(
                "INSERT INTO usages(run_id,data) VALUES(?,?)", (run_id, usage.model_dump_json())
            )
            self._save_run(run.model_copy(update={"model_turns": run.model_turns + 1}))
            self._event(
                run_id,
                "investigation.model_settled",
                {
                    "helper_id": helper_id,
                    "model_turn_id": turn_id,
                    "usage": usage.model_dump(),
                    "error_code": error_code,
                },
            )

    def start_helper_tool(self, run_id: str, helper_id: str, call: ToolCall) -> None:
        with self.transaction():
            run = self.read_run(run_id)
            if run.cancel_requested:
                raise CancellationRequested()
            if run.status != RunStatus.RUNNING:
                raise ValueError("Inactive investigation controller")
            owner = self.db.execute(
                "SELECT json_extract(data,'$.helper_id'), json_extract(data,'$.status') "
                "FROM model_requests WHERE run_id=? AND model_turn_id=?",
                (run_id, call.model_turn_id),
            ).fetchone()
            if owner != (helper_id, "SETTLED"):
                raise ValueError("Helper tool call has no settled originating turn")
            duplicate = self.db.execute(
                "SELECT 1 FROM events WHERE run_id=? AND json_extract(data,'$.kind')=? "
                "AND json_extract(data,'$.payload.model_turn_id')=? "
                "AND json_extract(data,'$.payload.tool_call_id')=? LIMIT 1",
                (run_id, "investigation.tool_started", call.model_turn_id, call.tool_call_id),
            ).fetchone()
            if duplicate:
                raise ValueError("Investigation tool call has already been charged")
            if run.tool_calls + 1 + 2 > run.budget.max_tool_calls:
                raise HarnessError(
                    ErrorInfo(
                        code="TOOL_CALL_BUDGET",
                        layer="budget",
                        message="Remaining tool slots are reserved for the parent",
                    )
                )
            self._save_run(run.model_copy(update={"tool_calls": run.tool_calls + 1}))
            self._event(
                run_id,
                "investigation.tool_started",
                {
                    "helper_id": helper_id,
                    "model_turn_id": call.model_turn_id,
                    "tool_call_id": call.tool_call_id,
                    "tool_name": call.tool_name,
                    "arguments": call.arguments,
                },
            )

    def model_requests(self, run_id: str) -> list[ModelRequestRecord]:
        return [
            ModelRequestRecord.model_validate_json(row[0])
            for row in self.db.execute(
                "SELECT data FROM model_requests WHERE run_id=? ORDER BY rowid", (run_id,)
            )
        ]

    @staticmethod
    def _check_model_budget(
        run: Run,
        records: list[ModelRequestRecord],
        next_profile: ModelBudgetProfile | None = None,
        *,
        follow_up_room: tuple[int, int] | None = None,
    ) -> None:
        costs = [r.accounted_cost_usd for r in records]
        tokens = sum(r.accounted_tokens for r in records)
        if next_profile is not None:
            # Recovery has no built request yet. The actual reservation is checked at dispatch.
            inputs, outputs = follow_up_room or (
                (1, 1)
                if next_profile.max_input_tokens is not None
                else (next_profile.input_reservation, next_profile.max_output_tokens)
            )
            tokens += inputs + outputs
            costs.append(maximum_cost(next_profile, inputs, outputs))
        if (
            next_profile is not None and next_profile.identity_hash != run.model_config_hash
        ) or any(
            r.reservation.profile.identity_hash
            != (
                run.vision_profile_hash
                if r.helper_id and r.helper_id.startswith("vision_")
                else run.model_config_hash
            )
            for r in records
        ):
            raise ValueError("Model ledger configuration mismatch")
        code = None
        if run.budget.max_total_tokens is not None and tokens > run.budget.max_total_tokens:
            code = "MODEL_TOKEN_BUDGET"
        with localcontext() as context:
            context.prec = 60
            if run.budget.max_cost_usd is not None and (
                any(cost is None for cost in costs)
                or sum((Decimal(cost or "0") for cost in costs), Decimal(0))
                > Decimal(run.budget.max_cost_usd)
            ):
                code = "MODEL_COST_BUDGET"
        if code is not None:
            raise HarnessError(
                ErrorInfo(code=code, layer="budget", message="Model budget exhausted")
            )

    def check_model_budget(
        self, run_id: str, *, next_profile: ModelBudgetProfile | None = None
    ) -> None:
        self._check_model_budget(self.read_run(run_id), self.model_requests(run_id), next_profile)

    def _settle_model(
        self,
        run_id: str,
        turn_id: str | None,
        usage: Usage,
        *,
        completed: bool,
        error_code: str | None = None,
        helper_id: str | None = None,
    ) -> Usage:
        records = self.model_requests(run_id)
        if not records and helper_id is None:
            return usage  # Scripted/offline providers have no paid reservation.
        record = next((row for row in records if row.model_turn_id == turn_id), None)
        if record is None or record.status != "RESERVED" or record.helper_id != helper_id:
            raise ValueError("Missing or already settled model reservation")
        updated = settle(record, usage, completed=completed, error_code=error_code)
        self.db.execute(
            "UPDATE model_requests SET data=? WHERE model_turn_id=?",
            (updated.model_dump_json(), turn_id),
        )
        self._event(
            run_id,
            "model.accounted",
            {
                "model_turn_id": turn_id,
                "status": updated.status,
                "accounted_tokens": updated.accounted_tokens,
                "accounted_cost_usd": updated.accounted_cost_usd,
            },
        )
        assert updated.usage is not None
        return updated.usage

    def usages(self, run_id: str) -> list[Usage]:
        return [
            Usage.model_validate_json(row[0])
            for row in self.db.execute(
                "SELECT data FROM usages WHERE run_id=? ORDER BY ordinal", (run_id,)
            )
        ]

    def events(self, run_id: str) -> list[Event]:
        return [
            Event.model_validate_json(row[0])
            for row in self.db.execute(
                "SELECT data FROM events WHERE run_id=? ORDER BY seq", (run_id,)
            )
        ]

    def prepare_attempt(self, attempt: ToolAttempt) -> None:
        with self.transaction():
            run = self.read_run(attempt.run_id)
            if run.status != RunStatus.RUNNING:
                raise ValueError("Cannot schedule tool for inactive run")
            if run.cancel_requested and attempt.status != "NOT_EXECUTED":
                raise CancellationRequested()
            self.db.execute(
                "INSERT INTO tool_attempts(attempt_id, run_id, tool_call_id, data) "
                "VALUES(?, ?, ?, ?)",
                (attempt.attempt_id, run.run_id, attempt.tool_call_id, attempt.model_dump_json()),
            )
            if attempt.status != "NOT_EXECUTED":
                self._save_run(run.model_copy(update={"tool_calls": run.tool_calls + 1}))
            self._event(
                run.run_id,
                "tool.proposed",
                {
                    "attempt_id": attempt.attempt_id,
                    "tool_call_id": attempt.tool_call_id,
                    "tool_name": attempt.action.tool_name,
                    "arguments_hash": attempt.action.arguments_hash,
                },
            )
            self._event(run.run_id, "policy.decided", attempt.decision.model_dump())

    def _attempt(self, attempt_id: str) -> ToolAttempt:
        row = self.db.execute(
            "SELECT data FROM tool_attempts WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        if row is None:
            raise KeyError(attempt_id)
        return ToolAttempt.model_validate_json(row[0])

    def _save_attempt(self, attempt: ToolAttempt) -> None:
        self.db.execute(
            "UPDATE tool_attempts SET data=? WHERE attempt_id=?",
            (
                attempt.model_dump_json(),
                attempt.attempt_id,
            ),
        )

    def start_attempt(self, attempt_id: str, identity: ExecutionIdentity | None = None) -> None:
        with self.transaction():
            attempt = self._attempt(attempt_id)
            run = self.read_run(attempt.run_id)
            if run.cancel_requested:
                raise CancellationRequested()
            if run.status != RunStatus.RUNNING:
                raise ValueError("Inactive tool controller")
            if attempt.status != "PREPARED" or attempt.decision.effect != "ALLOW":
                raise ValueError("Attempt is not permitted to start")
            if identity and (
                identity.attempt_id != attempt_id or identity.run_id != attempt.run_id
            ):
                raise ValueError("Execution identity binding mismatch")
            self._save_attempt(
                attempt.model_copy(
                    update={
                        "status": "STARTED",
                        "execution_identity": identity,
                    }
                )
            )
            self._event(
                attempt.run_id,
                "tool.started",
                {
                    "attempt_id": attempt_id,
                    "execution_identity": identity.model_dump() if identity else None,
                },
            )

    def start_ptc_tool(
        self, parent_attempt_id: str, attempt_id: str, action: ProposedAction, decision: Decision
    ) -> None:
        """Charge a nested read without adding a second model-visible tool call."""
        with self.transaction():
            parent = self._attempt(parent_attempt_id)
            run = self.read_run(parent.run_id)
            if run.cancel_requested:
                raise CancellationRequested()
            if run.status != RunStatus.RUNNING:
                raise ValueError("Inactive PTC controller")
            if parent.status != "STARTED" or parent.action.tool_name != "read_ptc":
                raise ValueError("PTC requires an active read_ptc attempt")
            if action.tool_name not in {"search", "read_file"}:
                raise ValueError("Unsupported PTC action")
            for step, policy in ((parent.action, parent.decision), (action, decision)):
                if (
                    policy.effect != "ALLOW"
                    or policy.policy_revision != run.policy_revision
                    or policy.action_hash != step.arguments_hash
                    or action_hash(step.tool_name, step.arguments) != step.arguments_hash
                ):
                    raise ValueError("PTC policy decision binding mismatch")
            duplicate = self.db.execute(
                "SELECT 1 FROM events WHERE run_id=? "
                "AND json_extract(data,'$.kind') IN ('tool.proposed', 'ptc.started') "
                "AND json_extract(data,'$.payload.attempt_id')=? LIMIT 1",
                (run.run_id, attempt_id),
            ).fetchone()
            if not attempt_id or duplicate:
                raise ValueError("PTC requires a new attempt ID")
            if run.tool_calls >= run.budget.max_tool_calls:
                raise HarnessError(
                    ErrorInfo(
                        code="TOOL_CALL_BUDGET",
                        layer="budget",
                        message="No tool calls remain for a nested read",
                    )
                )
            self._save_run(run.model_copy(update={"tool_calls": run.tool_calls + 1}))
            self._event(
                run.run_id,
                "ptc.started",
                {
                    "parent_attempt_id": parent_attempt_id,
                    "attempt_id": attempt_id,
                    "tool_name": action.tool_name,
                    "arguments_hash": action.arguments_hash,
                    "arguments": action.arguments,
                },
            )

    def finish_attempt(
        self, attempt_id: str, result: ToolResult, *, observation: ToolResult | None = None
    ) -> None:
        with self.transaction():
            return self._finish_attempt(attempt_id, result, observation=observation)

    def _finish_attempt(
        self, attempt_id: str, result: ToolResult, *, observation: ToolResult | None = None
    ) -> None:
        attempt = self._attempt(attempt_id)
        if attempt.result is not None or result.tool_call_id != attempt.tool_call_id:
            raise ValueError("Duplicate or mismatched tool result")
        if attempt.status == "UNKNOWN":
            raise ValueError("Unknown execution requires an explicit recovery decision")
        if result.status in {"succeeded", "failed", "cancelled"} and attempt.status != "STARTED":
            raise ValueError("Execution result without started attempt")
        self._record_attempt_result(attempt, result, observation=observation)

    def _record_attempt_result(
        self, attempt: ToolAttempt, result: ToolResult, *, observation: ToolResult | None = None
    ) -> None:
        self._save_attempt(
            attempt.model_copy(
                update={
                    "status": result.status.upper(),
                    "result": result,
                    "recovery_reason": None,
                }
            )
        )
        self._message(
            Message(
                run_id=attempt.run_id,
                role="tool",
                tool_result=result,
                content=compact_tool_text(
                    attempt.action.tool_name, attempt.action.arguments, observation
                )
                if observation is not None
                else "",
            )
        )
        if attempt.action.tool_name == "update_plan" and result.status == "succeeded":
            self._event(attempt.run_id, "plan.updated", dict(attempt.action.arguments))
        path = attempt.action.arguments.get("path")
        if (
            attempt.action.tool_name == "read_file"
            and result.status == "succeeded"
            and isinstance(path, str)
            and path.startswith((".agents/skills/", ".global-skills/"))
            and path.endswith("/SKILL.md")
        ):
            self._record_skill_read(attempt, result, path)
        run = self.read_run(attempt.run_id)
        if (
            run.approval_checkpoint is not None
            and run.approval_checkpoint.attempt_id == attempt.attempt_id
        ):
            self._save_run(run.model_copy(update={"approval_checkpoint": None}))
        self._event(
            attempt.run_id,
            "tool.completed" if result.status == "succeeded" else f"tool.{result.status}",
            {
                "attempt_id": attempt.attempt_id,
                "tool_call_id": result.tool_call_id,
                "status": result.status,
                "exit_code": result.exit_code,
                "truncated": result.truncated,
                "error_code": result.error.code if result.error else None,
            },
        )

    def _record_skill_read(self, attempt: ToolAttempt, result: ToolResult, path: str) -> None:
        row = self.db.execute(
            "SELECT json_extract(data,'$.payload') FROM events WHERE run_id=? "
            "AND json_extract(data,'$.kind')='skills.discovered' LIMIT 1",
            (attempt.run_id,),
        ).fetchone()
        if not row:
            return
        catalog = json.loads(row[0])
        skill = next((entry for entry in catalog["skills"] if entry["path"] == path), None)
        start = attempt.action.arguments.get("start_line", 1)
        content = result.data.get("content")
        if not skill or not isinstance(content, str) or not isinstance(start, int):
            return
        if not any(
            line.strip() for line in content.splitlines()[max(0, skill["body_line"] - start) :]
        ):
            return
        self._event(
            attempt.run_id,
            "skill.loaded",
            {
                "name": skill["name"],
                "path": path,
                "tool_call_id": attempt.tool_call_id,
                "source": "explicit" if skill["name"] in catalog["explicit"] else "implicit",
                **({"scope": "global"} if skill["name"] in catalog.get("global_names", []) else {}),
                "content_hash": result.data.get("content_hash"),
            },
        )

    def latest_file_hash(self, run_id: str, path: str) -> str | None:
        run = self.read_run(run_id)
        lineage = conversation_turns(self, run) if run.inherit_session_history else [run]
        for ancestor in reversed(lineage):
            rows = self.db.execute(
                """SELECT json_extract(data, '$.action.tool_name'),
                          json_extract(data, '$.result.data.content_hash'),
                          json_extract(data, '$.result.data.snippets')
                   FROM tool_attempts
                   WHERE run_id=?
                   AND json_extract(data, '$.result.status')='succeeded'
                   AND ((json_extract(data, '$.action.tool_name') IN ('read_file', 'edit_file')
                         AND json_extract(data, '$.action.arguments.path')=?)
                     OR (json_extract(data, '$.action.tool_name')='read_ptc'
                         AND json_type(data, '$.result.data.snippets')='array'))
                   ORDER BY ordinal DESC""",
                (ancestor.run_id, path),
            )
            for tool, digest, snippets in rows:
                if tool != "read_ptc":
                    # A successful deletion has no hash and supersedes earlier receipts.
                    return digest if isinstance(digest, str) else None
                for snippet in reversed(json.loads(snippets)):
                    if not isinstance(snippet, dict) or snippet.get("path") != path:
                        continue
                    content, version = snippet.get("content"), snippet.get("content_hash")
                    if (
                        isinstance(content, str)
                        and content
                        and isinstance(version, str)
                        and re.fullmatch(r"[0-9a-f]{64}", version)
                    ):
                        return version
            if not ancestor.inherit_session_history:
                break
        return None

    def attempts(self, run_id: str) -> list[ToolAttempt]:
        return [
            ToolAttempt.model_validate_json(row[0])
            for row in self.db.execute(
                "SELECT data FROM tool_attempts WHERE run_id=? ORDER BY ordinal", (run_id,)
            )
        ]

    def _restore_captured_result(
        self, run: Run, report: RecoveryReport, attempt: ToolAttempt, captured: CapturedResult
    ) -> bool:
        result, identity = captured.result, captured.identity
        if (
            run.execution_mode != "docker"
            or run.purpose != "agent"
            or run.cancel_requested
            or self.recovery_decision(run.run_id) is not None
            or attempt.status not in {"STARTED", "UNKNOWN"}
            or attempt.result is not None
            or identity.backend != "docker"
            or identity.run_id != run.run_id
            or identity.attempt_id != attempt.attempt_id
            or attempt.execution_identity != identity
            or attempt.decision.effect != "ALLOW"
            or attempt.decision.policy_revision != run.policy_revision
            or attempt.decision.action_hash != captured.arguments_hash
            or action_hash(attempt.action.tool_name, attempt.action.arguments)
            != captured.arguments_hash
            or attempt.action.arguments_hash != captured.arguments_hash
            or result.tool_call_id != attempt.tool_call_id
            or result.status not in {"succeeded", "failed"}
            or result.error is not None
            or result.truncated
            or (
                attempt.action.tool_name == "run_command"
                and (
                    result.exit_code is None
                    or (result.exit_code == 0) != (result.status == "succeeded")
                )
            )
        ):
            return False
        observations = [o for o in report.observations if o.attempt_id == attempt.attempt_id]
        expected_exit = result.exit_code if attempt.action.tool_name == "run_command" else 0
        # A docker exec result is attested by the controller receipt. The shared
        # container's exit code belongs to its idle process, not this command.
        shared = len(observations) == 1 and observations[0].reason == "TASK_CONTAINER_SETTLED"
        settled = {"STOPPED", "STOPPED_BY_RECOVERY"} if shared else {"STOPPED"}
        if (
            len(observations) != 1
            or observations[0].state not in settled
            or observations[0].identity != identity
            or observations[0].result_persisted
            or (not shared and observations[0].exit_code != expected_exit)
            or "CONFLICTING_RESOURCE_RECORD" in report.blockers
        ):
            return False
        events = self.events(run.run_id)
        stopped_attempts = {
            o.attempt_id
            for e in events
            if e.kind == "recovery.observed"
            for o in RecoveryReport.model_validate(e.payload).observations
            if o.state == "STOPPED_BY_RECOVERY"
        }
        starts = [
            e
            for e in events
            if e.kind == "tool.started" and e.payload.get("attempt_id") == attempt.attempt_id
        ]
        if (
            (not shared and attempt.attempt_id in stopped_attempts)
            or len(starts) != 1
            or starts[0].payload.get("execution_identity") != identity.model_dump()
        ):
            return False
        try:
            _, pending = pending_tool_calls(self.messages(run.run_id), run.run_id)
        except ExecutionUncertain:
            return False
        if pending[0].tool_call_id != attempt.tool_call_id:
            return False
        self._event(
            run.run_id,
            "tool.result_recovered",
            {"attempt_id": attempt.attempt_id, "capture_hash": captured.digest},
        )
        self._record_attempt_result(attempt, result)
        return True

    def record_recovery(
        self, report: RecoveryReport, captured: CapturedResult | None = None
    ) -> Run:
        """Commit observations, uncertainty and any verified controller result."""
        with self.transaction():
            run = self.read_run(report.run_id)
            if run.status not in {
                RunStatus.RUNNING,
                RunStatus.RECOVERY_REQUIRED,
                RunStatus.WAITING_APPROVAL,
            }:
                raise ValueError("Run is not recoverable")
            known = {attempt.attempt_id: attempt for attempt in self.attempts(run.run_id)}
            identities: dict[str, ExecutionIdentity] = {}
            for observation in report.observations:
                identity = observation.identity
                if identity and (
                    identity.run_id != run.run_id or identity.attempt_id != observation.attempt_id
                ):
                    raise ValueError("Recovery identity binding mismatch")
                attempt = known.get(observation.attempt_id or "")
                if (
                    attempt is not None
                    and identity
                    and attempt.execution_identity not in (None, identity)
                ):
                    raise ValueError("Recovery changed a persisted execution identity")
                if attempt is not None and identity is not None:
                    if (
                        attempt.attempt_id in identities
                        and identities[attempt.attempt_id] != identity
                    ):
                        raise ValueError("Conflicting recovery observations")
                    identities[attempt.attempt_id] = identity
            for attempt in known.values():
                if attempt.result is not None:
                    continue
                if (
                    captured is not None
                    and captured.identity.attempt_id == attempt.attempt_id
                    and self._restore_captured_result(run, report, attempt, captured)
                ):
                    # Completing an approved tool may have cleared its checkpoint.
                    run = self.read_run(run.run_id)
                    continue
                if attempt.status not in {"PREPARED", "STARTED", "NOT_EXECUTED", "UNKNOWN"}:
                    raise ValueError("Invalid unresolved attempt")
                identity = identities.get(attempt.attempt_id, attempt.execution_identity)
                if attempt.status != "UNKNOWN" or identity != attempt.execution_identity:
                    self._save_attempt(
                        attempt.model_copy(
                            update={
                                "status": "UNKNOWN",
                                "recovery_reason": "RESULT_NOT_PERSISTED",
                                "execution_identity": identity,
                            }
                        )
                    )
                if attempt.status != "UNKNOWN":
                    self._event(
                        run.run_id,
                        "tool.unknown",
                        {"attempt_id": attempt.attempt_id, "reason": "RESULT_NOT_PERSISTED"},
                    )
            error = ErrorInfo(
                code="RECONCILIATION_REQUIRES_DECISION",
                layer="state",
                message="Inspect observations and choose a new plan; tools are not replayed",
            )
            abandoned = self.recovery_decision(run.run_id) is not None
            if abandoned:
                error = ErrorInfo(
                    code="RECOVERY_ABANDONED_UNCONFIRMED",
                    layer="state",
                    message="Work abandoned; unknown results and resources remain unresolved",
                )
            recovered = run.model_copy(
                update={
                    "status": RunStatus.RECOVERY_REQUIRED,
                    "phase": "recovery_abandoned" if abandoned else "recovery",
                    "error": error,
                }
            )
            self._save_run(recovered)
            self._event(run.run_id, "recovery.observed", report.model_dump(mode="json"))
            if run.status != RunStatus.RECOVERY_REQUIRED:
                self._event(run.run_id, "run.recovery_required", {"error_code": error.code})
            return recovered

    def recovery_decision(self, run_id: str) -> RecoveryDecision | None:
        self.read_run(run_id)
        decisions = [
            event for event in self.events(run_id) if event.kind == "recovery.decision_recorded"
        ]
        if len(decisions) > 1:
            raise RecoveryDecisionRejected("RECOVERY_DECISION_RECORD_INVALID")
        if not decisions:
            return None
        decision = RecoveryDecision.model_validate_json(json.dumps(decisions[0].payload))
        if decision.run_id != run_id or decision.reason != decision.reason.strip():
            raise RecoveryDecisionRejected("RECOVERY_DECISION_RECORD_INVALID")
        return decision

    def abandon_recovery(
        self, run_id: str, expected_observation_hash: str, reason: str
    ) -> RecoveryDecision:
        reason = reason.strip()
        if (
            re.fullmatch(r"[a-f0-9]{64}", expected_observation_hash) is None
            or not reason
            or len(reason) > 512
        ):
            raise RecoveryDecisionRejected("RECOVERY_DECISION_INPUT_INVALID")
        with self.transaction():
            run = self.read_run(run_id)
            if run.execution_mode != "docker" or run.status != RunStatus.RECOVERY_REQUIRED:
                raise RecoveryDecisionRejected("RUN_NOT_AWAITING_RECOVERY_DECISION")
            previous = self.recovery_decision(run_id)
            if previous is not None:
                if (
                    previous.observation_hash != expected_observation_hash
                    or previous.reason != reason
                ):
                    raise RecoveryDecisionRejected("RECOVERY_DECISION_ALREADY_RECORDED")
                return previous
            observed = next(
                (e for e in reversed(self.events(run_id)) if e.kind == "recovery.observed"), None
            )
            if observed is None:
                raise RecoveryDecisionRejected("RECOVERY_OBSERVATION_REQUIRED")
            if observation_hash(observed) != expected_observation_hash:
                raise RecoveryDecisionRejected("RECOVERY_OBSERVATION_STALE")
            attempts = self.attempts(run_id)
            if any(a.result is None and a.status != "UNKNOWN" for a in attempts):
                raise RecoveryDecisionRejected("RECOVERY_STATE_DIVERGED")
            decision = RecoveryDecision(
                decision_id=new_id("decision"),
                run_id=run_id,
                reason=reason,
                created_at=utc_now(),
                observation_seq=observed.seq,
                observation_hash=expected_observation_hash,
                source_history_hash=history_hash(self.messages(run_id)),
                source_attempts_hash=attempts_hash(attempts),
            )
            updated = run.model_copy(
                update={
                    "cancel_requested": True,
                    "phase": "recovery_abandoned",
                    "cleanup_status": "INCOMPLETE",
                    "error": ErrorInfo(
                        code="RECOVERY_ABANDONED_UNCONFIRMED",
                        layer="state",
                        message="Work abandoned; unknown execution has not been resolved",
                    ),
                }
            )
            self._save_run(updated)
            if not run.cancel_requested:
                self._event(run_id, "run.cancel_requested")
            self._event(run_id, "recovery.decision_recorded", decision.model_dump(mode="json"))
            return decision

    def approvals(self, run_id: str) -> list[Approval]:
        self.read_run(run_id)
        return [
            Approval.model_validate_json(row[0])
            for row in self.db.execute(
                "SELECT data FROM approvals WHERE run_id=? ORDER BY ordinal", (run_id,)
            )
        ]

    def _save_approval(self, approval: Approval) -> None:
        self.db.execute(
            "UPDATE approvals SET data=? WHERE approval_id=?",
            (approval.model_dump_json(), approval.approval_id),
        )

    def create_approval(self, approval: Approval) -> Approval:
        with self.transaction():
            return self._create_approval(approval)

    def _create_approval(self, approval: Approval) -> Approval:
        # Revalidate nested mutable dictionaries before making a durable authority record.
        approval = Approval.model_validate_json(approval.model_dump_json())
        if approval.decision != "PENDING" or approval.consumed_at or approval.decided_at:
            raise ApprovalRejected("APPROVAL_MUST_START_PENDING")
        self.read_run(approval.run_id)  # The source run can already be terminal (M5 apply).
        existing = self.db.execute(
            "SELECT data FROM approvals WHERE run_id=? AND operation_id=?",
            (approval.run_id, approval.operation_id),
        ).fetchone()
        if existing:
            current = Approval.model_validate_json(existing[0])
            if current.binding != approval.binding or current.action != approval.action:
                raise ApprovalRejected("APPROVAL_OPERATION_REUSED")
            return current
        self.db.execute(
            "INSERT INTO approvals(approval_id, run_id, operation_id, data) VALUES(?, ?, ?, ?)",
            (
                approval.approval_id,
                approval.run_id,
                approval.operation_id,
                approval.model_dump_json(),
            ),
        )
        self._event(
            approval.run_id,
            "approval.required",
            {
                "approval_id": approval.approval_id,
                **approval.binding.model_dump(),
                "expires_at": approval.expires_at.isoformat(),
            },
        )
        return approval

    @staticmethod
    def _approval_time(approval: Approval, at: datetime) -> None:
        if at.utcoffset() is None:
            raise ValueError("Approval clock requires a timezone")
        if at < approval.created_at:
            raise ApprovalRejected("APPROVAL_CLOCK_BEFORE_REQUEST")
        if at >= approval.expires_at:
            raise ApprovalRejected("APPROVAL_EXPIRED")

    def decide_approval(
        self, run_id: str, approval_id: str, approved: bool, at: datetime
    ) -> Approval:
        if type(approved) is not bool:
            raise ValueError("Approval decision requires a boolean")
        with self.transaction():
            row = self.db.execute(
                "SELECT data FROM approvals WHERE approval_id=?", (approval_id,)
            ).fetchone()
            if row is None:
                raise KeyError(approval_id)
            approval = Approval.model_validate_json(row[0])
            if approval.run_id != run_id:
                raise ApprovalRejected("APPROVAL_RUN_MISMATCH")
            if approval.consumed_at is not None:
                raise ApprovalRejected("APPROVAL_ALREADY_CONSUMED")
            self._approval_time(approval, at)
            decision = "APPROVED" if approved else "DENIED"
            if approval.decision != "PENDING":
                if approval.decision != decision:
                    raise ApprovalRejected("APPROVAL_ALREADY_DECIDED")
                return approval
            updated = Approval.model_validate(
                {
                    **approval.model_dump(),
                    "decision": decision,
                    "decided_at": at,
                }
            )
            self._save_approval(updated)
            self._event(
                run_id,
                "approval.decided",
                {
                    "approval_id": approval_id,
                    "operation_id": approval.operation_id,
                    "decision": decision,
                },
            )
            return updated

    def consume_approval(self, binding: ApprovalBinding, at: datetime) -> Approval:
        with self.transaction():
            return self._consume_approval(binding, at)

    def _consume_approval(self, binding: ApprovalBinding, at: datetime) -> Approval:
        row = self.db.execute(
            "SELECT data FROM approvals WHERE run_id=? AND operation_id=?",
            (binding.run_id, binding.operation_id),
        ).fetchone()
        if row is None:
            raise ApprovalRejected("APPROVAL_NOT_FOUND")
        approval = Approval.model_validate_json(row[0])
        if approval.binding != binding:
            raise ApprovalRejected("APPROVAL_BINDING_MISMATCH")
        if approval.consumed_at is not None:
            raise ApprovalRejected("APPROVAL_ALREADY_CONSUMED")
        self._approval_time(approval, at)
        if approval.decision != "APPROVED":
            raise ApprovalRejected(
                "WAITING_APPROVAL" if approval.decision == "PENDING" else "APPROVAL_DENIED"
            )
        consumed = Approval.model_validate({**approval.model_dump(), "consumed_at": at})
        self._save_approval(consumed)
        self._event(
            binding.run_id,
            "approval.consumed",
            {
                "approval_id": approval.approval_id,
                "operation_id": binding.operation_id,
                "arguments_hash": binding.arguments_hash,
            },
        )
        return consumed

    def pause_tool_approval(
        self,
        run_id: str,
        attempt_id: str,
        approval: Approval,
        active_seconds_elapsed: float,
        repeated_failures: int,
    ) -> Run:
        with self.transaction():
            run = self.read_run(run_id)
            attempt = self._attempt(attempt_id)
            batch_id, pending = pending_tool_calls(self.messages(run_id), run_id)
            if (
                run.status != RunStatus.RUNNING
                or run.approval_checkpoint is not None
                or attempt.run_id != run_id
                or attempt.status != "PREPARED"
                or attempt.execution_identity is not None
                or attempt.result is not None
                or attempt.decision.effect != "ASK"
                or approval.action != attempt.action
                or approval.run_id != run_id
                or approval.arguments_hash != attempt.action.arguments_hash
                or approval.policy_revision != run.policy_revision
                or approval.operation_id != tool_operation_id(run_id, attempt.tool_call_id)
                or approval.operation != approval_operation(attempt.action.tool_name)
                or pending[0].tool_call_id != attempt.tool_call_id
                or active_seconds_elapsed < run.active_seconds_elapsed
            ):
                raise ApprovalRejected("APPROVAL_CHECKPOINT_MISMATCH")
            if any(
                other.attempt_id != attempt_id and other.result is None
                for other in self.attempts(run_id)
            ):
                raise ApprovalRejected("APPROVAL_OTHER_EXECUTION_UNRESOLVED")
            if run.cancel_requested:
                raise CancellationRequested()
            saved = self._create_approval(approval)
            checkpoint = ToolApprovalCheckpoint(
                approval_id=saved.approval_id,
                attempt_id=attempt_id,
                tool_call_id=attempt.tool_call_id,
                batch_message_id=batch_id,
                history_hash=history_hash(self.messages(run_id)),
            )
            waiting = Run.model_validate(
                {
                    **run.model_dump(),
                    "status": RunStatus.WAITING_APPROVAL,
                    "phase": "waiting_approval",
                    "approval_checkpoint": checkpoint.model_dump(),
                    "active_seconds_elapsed": active_seconds_elapsed,
                    "repeated_tool_failures": repeated_failures,
                }
            )
            self._save_run(waiting)
            self._event(run_id, "run.waiting_approval", checkpoint.model_dump())
            return waiting

    def _approval_checkpoint(self, run: Run) -> tuple[ToolAttempt, Approval]:
        checkpoint = run.approval_checkpoint
        if checkpoint is None:
            raise ApprovalRejected("APPROVAL_CHECKPOINT_MISSING")
        messages = self.messages(run.run_id)
        batch_id, pending = pending_tool_calls(messages, run.run_id)
        attempt = self._attempt(checkpoint.attempt_id)
        approvals = [
            approval
            for approval in self.approvals(run.run_id)
            if approval.approval_id == checkpoint.approval_id
        ]
        if (
            history_hash(messages) != checkpoint.history_hash
            or batch_id != checkpoint.batch_message_id
            or pending[0].tool_call_id != checkpoint.tool_call_id
            or attempt.run_id != run.run_id
            or attempt.tool_call_id != checkpoint.tool_call_id
            or attempt.status != "PREPARED"
            or attempt.execution_identity is not None
            or attempt.result is not None
            or attempt.decision.effect != "ASK"
            or attempt.approval_id is not None
            or len(approvals) != 1
            or approvals[0].action != attempt.action
            or approvals[0].run_id != run.run_id
            or approvals[0].operation_id != tool_operation_id(run.run_id, attempt.tool_call_id)
            or approvals[0].arguments_hash != attempt.action.arguments_hash
            or approvals[0].policy_revision != run.policy_revision
        ):
            raise ApprovalRejected("APPROVAL_CHECKPOINT_MISMATCH")
        if any(
            other.attempt_id != attempt.attempt_id and other.result is None
            for other in self.attempts(run.run_id)
        ):
            raise ApprovalRejected("APPROVAL_OTHER_EXECUTION_UNRESOLVED")
        return attempt, approvals[0]

    def validate_approval_wait(self, run_id: str, at: datetime) -> Approval:
        """Validate without mutation; also usable on a read-only control-state snapshot."""
        run = self.read_run(run_id)
        if run.status != RunStatus.WAITING_APPROVAL:
            raise ApprovalRejected("RUN_NOT_WAITING_APPROVAL")
        if run.cancel_requested:
            raise CancellationRequested()
        _, approval = self._approval_checkpoint(run)
        self._approval_time(approval, at)
        if approval.consumed_at is not None:
            raise ApprovalRejected("APPROVAL_ALREADY_CONSUMED")
        if any(request.status == "RESERVED" for request in self.model_requests(run_id)):
            raise ApprovalRejected("MODEL_RESERVATION_UNSETTLED")
        return approval

    def begin_approval_continuation(self, run_id: str, at: datetime) -> Run:
        with self.transaction():
            approval = self.validate_approval_wait(run_id, at)
            run = self.read_run(run_id)
            if approval.decision == "PENDING":
                raise ApprovalRejected("WAITING_APPROVAL")
            active = run.model_copy(
                update={"status": RunStatus.RUNNING, "phase": "approval", "error": None}
            )
            self._save_run(active)
            self._event(run_id, "run.approval_continuing", {"approval_id": approval.approval_id})
            return active

    def return_to_approval_wait(self, run_id: str, active_seconds_elapsed: float) -> Run:
        with self.transaction():
            run = self.read_run(run_id)
            if run.status != RunStatus.RUNNING or run.approval_checkpoint is None:
                raise ApprovalRejected("APPROVAL_CHECKPOINT_MISSING")
            if active_seconds_elapsed < run.active_seconds_elapsed:
                raise ApprovalRejected("APPROVAL_CLOCK_REWIND")
            attempt = self._attempt(run.approval_checkpoint.attempt_id)
            if (
                attempt.status != "PREPARED"
                or attempt.execution_identity is not None
                or attempt.approval_id is not None
            ):
                raise ApprovalRejected("APPROVAL_EXECUTION_ALREADY_AUTHORIZED")
            waiting = Run.model_validate(
                {
                    **run.model_dump(),
                    "status": RunStatus.WAITING_APPROVAL,
                    "phase": "waiting_approval",
                    "active_seconds_elapsed": active_seconds_elapsed,
                    "error": ErrorInfo(
                        code="APPROVAL_RECHECK_REQUIRED",
                        layer="policy",
                        message="Review the pending action and current execution scope",
                    ),
                }
            )
            self._save_run(waiting)
            self._event(run_id, "run.waiting_approval", {"reason": "APPROVAL_RECHECK_REQUIRED"})
            return waiting

    def authorize_tool_approval(
        self,
        run_id: str,
        attempt_id: str,
        binding: ApprovalBinding,
        decision: Decision,
        at: datetime,
    ) -> Approval:
        with self.transaction():
            run = self.read_run(run_id)
            if run.status != RunStatus.RUNNING:
                raise ApprovalRejected("RUN_NOT_ACTIVE")
            if run.cancel_requested:
                raise CancellationRequested()
            attempt, approval = self._approval_checkpoint(run)
            if (
                attempt.attempt_id != attempt_id
                or approval.binding != binding
                or decision.effect not in {"ALLOW", "ASK"}
                or decision.policy_revision != run.policy_revision
                or decision.action_hash != attempt.action.arguments_hash
                or action_hash(attempt.action.tool_name, attempt.action.arguments)
                != attempt.action.arguments_hash
            ):
                raise ApprovalRejected("APPROVAL_BINDING_MISMATCH")
            consumed = self._consume_approval(binding, at)
            allowed = Decision(
                effect="ALLOW",
                reason_code="EXPLICIT_APPROVAL_AUTHORIZED",
                policy_revision=decision.policy_revision,
                action_hash=decision.action_hash,
            )
            self._save_attempt(
                attempt.model_copy(
                    update={"decision": allowed, "approval_id": consumed.approval_id}
                )
            )
            self._event(
                run_id,
                "tool.approval_authorized",
                {
                    "attempt_id": attempt_id,
                    "approval_id": consumed.approval_id,
                    "current_decision": decision.model_dump(),
                },
            )
            return consumed

    def request_cancel(self, run_id: str) -> Run:
        with self.transaction():
            run = self.read_run(run_id)
            if run.cancel_requested or run.status not in {
                RunStatus.CREATED,
                RunStatus.RUNNING,
                RunStatus.RECOVERY_REQUIRED,
                RunStatus.WAITING_APPROVAL,
            }:
                return run
            requested = run.model_copy(update={"cancel_requested": True})
            self._save_run(requested)
            self._event(run_id, "run.cancel_requested")
            return requested

    def record_cleanup(self, expected: Run, evidence: dict[str, object]) -> None:
        with self.transaction():
            current = self.read_run(expected.run_id)
            if (
                current != expected
                or current.execution_mode != "docker"
                or current.status
                not in {
                    RunStatus.COMPLETED,
                    RunStatus.FAILED,
                    RunStatus.BUDGET_EXCEEDED,
                    RunStatus.CANCELLED,
                }
            ):
                raise ValueError("Run changed before cleanup completion")
            self._save_run(current.model_copy(update={"cleanup_status": "CLEANED"}))
            self._event(current.run_id, "workspace.cleaned", evidence)

    def _cancel_approval_tail(self, run: Run) -> None:
        checkpoint = run.approval_checkpoint
        if checkpoint is None or history_hash(self.messages(run.run_id)) != checkpoint.history_hash:
            return
        attempt = self._attempt(checkpoint.attempt_id)
        if (
            attempt.status != "PREPARED"
            or attempt.decision.effect != "ASK"
            or attempt.execution_identity is not None
            or attempt.approval_id is not None
        ):
            return
        _, pending = pending_tool_calls(self.messages(run.run_id), run.run_id)
        if pending[0].tool_call_id != attempt.tool_call_id:
            raise ApprovalRejected("APPROVAL_CHECKPOINT_MISMATCH")
        for index, call in enumerate(pending):
            current = attempt
            if index:
                action = ProposedAction(
                    tool_name=call.tool_name,
                    arguments=call.arguments,
                    arguments_hash=action_hash(call.tool_name, call.arguments),
                )
                current = ToolAttempt(
                    attempt_id=new_id("attempt"),
                    run_id=run.run_id,
                    tool_call_id=call.tool_call_id,
                    action=action,
                    status="NOT_EXECUTED",
                    decision=Decision(
                        effect="DENY",
                        reason_code="CANCEL_REQUESTED",
                        policy_revision=run.policy_revision,
                        action_hash=action.arguments_hash,
                    ),
                )
                self.db.execute(
                    "INSERT INTO tool_attempts(attempt_id, run_id, tool_call_id, data) "
                    "VALUES(?,?,?,?)",
                    (current.attempt_id, run.run_id, call.tool_call_id, current.model_dump_json()),
                )
                self._event(
                    run.run_id,
                    "tool.proposed",
                    {
                        "attempt_id": current.attempt_id,
                        "tool_call_id": call.tool_call_id,
                        "tool_name": action.tool_name,
                        "arguments_hash": action.arguments_hash,
                    },
                )
                self._event(run.run_id, "policy.decided", current.decision.model_dump())
            self._finish_attempt(
                current.attempt_id,
                ToolResult(
                    tool_call_id=call.tool_call_id,
                    status="not_executed",
                    error=ErrorInfo(
                        code="CANCEL_REQUESTED",
                        layer="state",
                        message="Approval batch cancelled before execution",
                    ),
                ),
            )

    def record_cancel(self, report: RunCancellation) -> Run:
        with self.transaction():
            run = self.read_run(report.run_id)
            if not run.cancel_requested:
                raise ValueError("Cancellation requires a durable request")
            if report.stopped and (
                report.blockers or any(not item.stopped for item in report.executions)
            ):
                raise ValueError("Cancellation confirmation contradicts observations")
            if run.status not in {
                RunStatus.CREATED,
                RunStatus.RUNNING,
                RunStatus.RECOVERY_REQUIRED,
                RunStatus.WAITING_APPROVAL,
            }:
                return run
            self._cancel_approval_tail(run)
            for attempt in self.attempts(run.run_id):
                if attempt.result is None and attempt.status != "UNKNOWN":
                    self._save_attempt(
                        attempt.model_copy(
                            update={
                                "status": "UNKNOWN",
                                "recovery_reason": "CANCEL_RESULT_NOT_PERSISTED",
                            }
                        )
                    )
                    self._event(
                        run.run_id,
                        "tool.unknown",
                        {
                            "attempt_id": attempt.attempt_id,
                            "reason": "CANCEL_RESULT_NOT_PERSISTED",
                        },
                    )
            status = RunStatus.CANCELLED if report.stopped else RunStatus.RECOVERY_REQUIRED
            updated = run.model_copy(
                update={
                    "status": status,
                    "phase": "cancelled" if report.stopped else "cancel_pending",
                    "cleanup_status": report.cleanup_status,
                    "approval_checkpoint": None,
                    "error": ErrorInfo(
                        code="CANCEL_CONFIRMED" if report.stopped else "CANCEL_UNCONFIRMED",
                        layer="state",
                        message="Execution stopped"
                        if report.stopped
                        else "Reconcile execution before continuing",
                    ),
                }
            )
            self._save_run(updated)
            self._event(run.run_id, "cancel.observed", report.model_dump(mode="json"))
            self._event(
                run.run_id,
                "run.cancelled" if report.stopped else "run.recovery_required",
                {"error_code": updated.error.code if updated.error else None},
            )
            return updated
