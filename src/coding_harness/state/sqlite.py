from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from coding_harness.contracts.types import (
    ErrorInfo,
    Event,
    ExecutionIdentity,
    Message,
    RecoveryReport,
    Run,
    RunStatus,
    Session,
    ToolAttempt,
    ToolResult,
    Usage,
    utc_now,
)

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
_TERMINAL = {
    RunStatus.COMPLETED,
    RunStatus.FAILED,
    RunStatus.BUDGET_EXCEEDED,
    RunStatus.RECOVERY_REQUIRED,
}


class SQLiteStore:
    """Each mutation and its audit events commit together; no await inside transactions."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5)
        path.chmod(0o600)
        try:
            exists = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
            if exists:
                versions = [
                    row[0] for row in self.db.execute("SELECT version FROM schema_migrations")
                ]
                if any(version != 1 for version in versions):
                    raise ValueError("Unsupported state schema version")
        except BaseException:
            self.close()
            raise
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(_SCHEMA)
        self.db.execute(
            "INSERT OR IGNORE INTO schema_migrations VALUES(1, ?)", (utc_now().isoformat(),)
        )

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _event(self, run_id: str, kind: str, payload: dict[str, object] | None = None) -> None:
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

    def create_run(self, run: Run) -> None:
        with self.transaction():
            self.db.execute(
                "INSERT INTO runs VALUES(?, ?, ?)",
                (
                    run.run_id,
                    run.session_id,
                    run.model_dump_json(),
                ),
            )
            self._event(run.run_id, "run.created", {"execution_mode": run.execution_mode})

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

    def transition(self, run_id: str, status: RunStatus, **updates: object) -> Run:
        with self.transaction():
            old = self.read_run(run_id)
            valid = (
                old.status == RunStatus.CREATED
                and status == RunStatus.RUNNING
                or old.status == RunStatus.RUNNING
                and status in _TERMINAL
            )
            if not valid or set(updates) - {"phase", "error", "final_output"}:
                raise ValueError("Illegal run transition")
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

    def append_message(self, message: Message) -> None:
        with self.transaction():
            self._message(message)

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

    def record_model_failure(self, run_id: str, turn_id: str, error_code: str) -> None:
        with self.transaction():
            run = self.read_run(run_id)
            usage = Usage()
            self.db.execute(
                "INSERT INTO usages(run_id, data) VALUES(?, ?)", (run_id, usage.model_dump_json())
            )
            self._save_run(run.model_copy(update={"model_turns": run.model_turns + 1}))
            self._event(
                run_id,
                "model.failed",
                {
                    "model_turn_id": turn_id,
                    "error_code": error_code,
                    "usage": usage.model_dump(),
                },
            )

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

    def finish_attempt(self, attempt_id: str, result: ToolResult) -> None:
        with self.transaction():
            attempt = self._attempt(attempt_id)
            if attempt.result is not None or result.tool_call_id != attempt.tool_call_id:
                raise ValueError("Duplicate or mismatched tool result")
            if attempt.status == "UNKNOWN":
                raise ValueError("Unknown execution requires an explicit recovery decision")
            if result.status in {"succeeded", "failed"} and attempt.status != "STARTED":
                raise ValueError("Execution result without started attempt")
            self._save_attempt(
                attempt.model_copy(
                    update={
                        "status": result.status.upper(),
                        "result": result,
                    }
                )
            )
            self._message(Message(run_id=attempt.run_id, role="tool", tool_result=result))
            self._event(
                attempt.run_id,
                "tool.completed" if result.status == "succeeded" else f"tool.{result.status}",
                {
                    "attempt_id": attempt_id,
                    "tool_call_id": result.tool_call_id,
                    "status": result.status,
                    "exit_code": result.exit_code,
                    "truncated": result.truncated,
                    "error_code": result.error.code if result.error else None,
                },
            )

    def attempts(self, run_id: str) -> list[ToolAttempt]:
        return [
            ToolAttempt.model_validate_json(row[0])
            for row in self.db.execute(
                "SELECT data FROM tool_attempts WHERE run_id=? ORDER BY ordinal", (run_id,)
            )
        ]

    def record_recovery(self, report: RecoveryReport) -> Run:
        """Commit observations and uncertainty together; never synthesize a tool result."""
        with self.transaction():
            run = self.read_run(report.run_id)
            if run.status not in {RunStatus.RUNNING, RunStatus.RECOVERY_REQUIRED}:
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
            recovered = run.model_copy(
                update={"status": RunStatus.RECOVERY_REQUIRED, "phase": "recovery", "error": error}
            )
            self._save_run(recovered)
            self._event(run.run_id, "recovery.observed", report.model_dump(mode="json"))
            if run.status != RunStatus.RECOVERY_REQUIRED:
                self._event(run.run_id, "run.recovery_required", {"error_code": error.code})
            return recovered
