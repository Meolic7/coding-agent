"""Authorize same-run recovery from settled model and tool history in SQLite."""

import json
from dataclasses import dataclass

from coding_harness.contracts.errors import ExecutionUncertain, HarnessError
from coding_harness.contracts.history import history_hash, partition_history
from coding_harness.contracts.recovery import attempts_hash, observation_hash
from coding_harness.contracts.types import (
    Event,
    ModelBudgetProfile,
    RecoveryReport,
    Run,
    RunStatus,
    ToolAttempt,
    content_hash,
)
from coding_harness.models.budget import validate_profile_budget
from coding_harness.state.sqlite import SQLiteStore


class RecoveredRunRejected(ValueError):
    """Fixed recovery continuation diagnostics."""


@dataclass(frozen=True)
class RecoveredRun:
    run: Run
    observation: RecoveryReport
    observation_hash: str
    control_hash: str
    elapsed: float
    failures: int
    postcheck_attempt_id: str | None
    final_message_id: str | None
    dispatch_live: bool


_CONTROLLER_START = {"run.started", "run.approval_continuing", "run.recovery_continuing"}
_INTERRUPTION = {"recovery.started", "recovery.observed", "run.recovery_required"}


def _recovered_elapsed(run: Run, events: list[Event], observed: Event) -> float:
    start = next((e for e in reversed(events) if e.kind in _CONTROLLER_START), None)
    if start is None or start.seq >= observed.seq:
        raise RecoveredRunRejected("RECOVERY_CONTROLLER_HISTORY_INVALID")
    stop = next(
        (e for e in events if start.seq < e.seq <= observed.seq and e.kind in _INTERRUPTION), None
    )
    if stop is None or stop.timestamp < start.timestamp:
        raise RecoveredRunRejected("RECOVERY_CONTROLLER_CLOCK_INVALID")
    # A graceful loop stop has already persisted its monotonic elapsed time.
    if stop.kind == "run.recovery_required":
        return run.active_seconds_elapsed
    return run.active_seconds_elapsed + (stop.timestamp - start.timestamp).total_seconds()


def _tool_boundary(attempts: list[ToolAttempt], events: list[Event]) -> tuple[int, str | None]:
    finished = {
        event.payload.get("attempt_id"): event
        for event in events
        if event.kind in {"tool.completed", "tool.failed", "tool.denied", "tool.not_executed"}
        and isinstance(event.payload.get("attempt_id"), str)
    }
    after = {
        attempt_id: event.seq
        for event in events
        if event.kind == "workspace.measured"
        and event.payload.get("stage") == "after"
        and isinstance(attempt_id := event.payload.get("parent_attempt_id"), str)
    }
    failures = 0
    postcheck = None
    for attempt in attempts:
        result = attempt.result
        done = finished.get(attempt.attempt_id)
        if (
            result is None
            or result.status not in {"succeeded", "failed", "denied", "not_executed"}
            or attempt.status != result.status.upper()
            or result.tool_call_id != attempt.tool_call_id
            or result.error is not None
            and result.error.layer == "budget"
            or done is None
            or done.payload.get("tool_call_id") != attempt.tool_call_id
            or done.payload.get("status") != result.status
            or postcheck is not None
        ):
            raise RecoveredRunRejected("RECOVERY_TOOL_RESULTS_UNSETTLED")
        failures = 0 if result.status == "succeeded" else failures + 1
        if (
            attempt.action.tool_name == "run_command"
            and result.status in {"succeeded", "failed"}
            and after.get(attempt.attempt_id, 0) <= done.seq
        ):
            postcheck = attempt.attempt_id
    return failures, postcheck


class RecoveredRuns:
    def __init__(
        self,
        store: SQLiteStore,
        model_profile: ModelBudgetProfile | None = None,
        *,
        allow_live: bool = False,
    ) -> None:
        self.store = store
        self.model_profile = model_profile
        self.allow_live = allow_live

    def inspect(self, run_id: str, expected_observation: str) -> RecoveredRun:
        with self.store.snapshot():
            run = self.store.read_run(run_id)
            if (
                run.run_id != run_id
                or run.execution_mode != "docker"
                or run.purpose != "agent"
                or run.status != RunStatus.RECOVERY_REQUIRED
                or run.cancel_requested
                or run.approval_checkpoint is not None
                or self.store.recovery_decision(run_id) is not None
            ):
                raise RecoveredRunRejected("RECOVERY_RUN_NOT_CONTINUABLE")
            if self.store.db.execute(
                "SELECT 1 FROM evaluation_bindings WHERE run_id=?", (run_id,)
            ).fetchone():
                raise RecoveredRunRejected("RECOVERY_REGISTERED_EVALUATION")
            events = self.store.events(run_id)
            observed = next((e for e in reversed(events) if e.kind == "recovery.observed"), None)
            if observed is None or observation_hash(observed) != expected_observation:
                raise RecoveredRunRejected("RECOVERY_OBSERVATION_STALE")
            if any(
                e.kind
                in {
                    "recovery.checkpoint_restarted",
                    "workspace.export_intent",
                    "workspace.exported",
                    "workspace.cleaned",
                    "workspace.monitor_failed",
                }
                for e in events
            ):
                raise RecoveredRunRejected("RECOVERY_WORKSPACE_HISTORY_CLOSED")
            report = RecoveryReport.model_validate(observed.payload)
            if report.workspace != "AVAILABLE" or set(report.blockers) - {
                "EXPLICIT_REPLAN_REQUIRED"
            }:
                raise RecoveredRunRejected("RECOVERY_WORKSPACE_OBSERVATION_INCOMPLETE")

            messages = self.store.messages(run_id)
            try:
                _, pending = partition_history(messages, run_id)
            except ExecutionUncertain:
                raise RecoveredRunRejected("RECOVERY_HISTORY_INVALID") from None
            assistants = [message for message in messages if message.role == "assistant"]
            started = [e.payload.get("model_turn_id") for e in events if e.kind == "model.started"]
            completed = [
                (e.payload.get("message_id"), e.payload.get("tool_count"))
                for e in events
                if e.kind == "model.completed"
            ]
            usages = self.store.usages(run_id)
            requests = self.store.model_requests(run_id)
            if (
                not assistants
                or len(assistants) != run.model_turns
                or len(usages) != run.model_turns
                or started != [message.model_turn_id for message in assistants]
                or completed != [(m.message_id, len(m.tool_calls)) for m in assistants]
            ):
                raise RecoveredRunRejected("RECOVERY_MODEL_HISTORY_UNSETTLED")
            final = assistants[-1] if not assistants[-1].tool_calls else None
            if final is not None and (
                messages[-1] != final or pending or not final.content.strip()
            ):
                raise RecoveredRunRejected("RECOVERY_FINAL_REPLY_INVALID")
            if self.model_profile is None:
                if requests:
                    raise RecoveredRunRejected("RECOVERY_MODEL_HISTORY_UNSETTLED")
            elif len(requests) != run.model_turns or any(
                request.run_id != run_id
                or request.model_turn_id != message.model_turn_id
                or request.status != "SETTLED"
                or request.error_code is not None
                or request.reservation.profile != self.model_profile
                or request.usage != usage
                for request, message, usage in zip(requests, assistants, usages, strict=True)
            ):
                raise RecoveredRunRejected("RECOVERY_MODEL_HISTORY_UNSETTLED")
            next_profile = self.model_profile if final is None else None
            if next_profile is not None and not self.allow_live:
                raise RecoveredRunRejected("RECOVERY_LIVE_OPT_IN_REQUIRED")
            try:
                if next_profile is not None:
                    validate_profile_budget(next_profile, run.budget)
                self.store.check_model_budget(run_id, next_profile=next_profile)
            except HarnessError as exc:
                code = (
                    "RECOVERY_BUDGET_EXHAUSTED" if exc.error.layer == "budget" else exc.error.code
                )
                raise RecoveredRunRejected(code) from None

            attempts = self.store.attempts(run_id)
            failures, postcheck = _tool_boundary(attempts, events)
            if (
                not attempts
                and final is None
                or [a.result for a in attempts]
                != [m.tool_result for m in messages if m.role == "tool"]
                or {a.tool_call_id for a in attempts}.intersection(c.tool_call_id for c in pending)
                or run.tool_calls < sum(a.status != "NOT_EXECUTED" for a in attempts)
            ):
                raise RecoveredRunRejected("RECOVERY_TOOL_HISTORY_INVALID")
            elapsed = _recovered_elapsed(run, events, observed)
            needed_turns = run.model_turns + int(final is None)
            if (
                elapsed >= run.budget.max_active_seconds
                or failures >= run.budget.max_repeated_failures
                or needed_turns > run.budget.max_model_turns
                or run.tool_calls + len(pending) > run.budget.max_tool_calls
            ):
                raise RecoveredRunRejected("RECOVERY_BUDGET_EXHAUSTED")
            digest = content_hash(
                json.dumps(
                    [
                        run.model_dump_json(),
                        history_hash(messages),
                        attempts_hash(attempts),
                        [usage.model_dump_json() for usage in usages],
                        [request.model_dump_json() for request in requests],
                        expected_observation,
                    ]
                )
            )
            return RecoveredRun(
                run,
                report,
                expected_observation,
                digest,
                elapsed,
                failures,
                postcheck,
                final.message_id if final is not None else None,
                next_profile is not None,
            )

    def begin(self, expected: RecoveredRun, volume_hash: str) -> None:
        run_id = expected.run.run_id
        with self.store.transaction():
            actual = self.inspect(run_id, expected.observation_hash)
            if (
                actual.control_hash != expected.control_hash
                or actual.elapsed != expected.elapsed
                or actual.postcheck_attempt_id is not None
                or actual.dispatch_live != expected.dispatch_live
            ):
                raise RecoveredRunRejected("RECOVERY_STATE_CHANGED")
            run = actual.run.model_copy(
                update={
                    "status": RunStatus.RUNNING,
                    "phase": "recovery_continuation",
                    "error": None,
                    "active_seconds_elapsed": actual.elapsed,
                    "repeated_tool_failures": actual.failures,
                }
            )
            self.store._save_run(run)
            self.store._event(
                run_id,
                "run.recovery_continuing",
                {
                    "observation_hash": expected.observation_hash,
                    "control_hash": expected.control_hash,
                    "volume_hash": volume_hash,
                    "elapsed_seconds": actual.elapsed,
                    "repeated_tool_failures": actual.failures,
                    "postcheck_attempt_id": expected.postcheck_attempt_id,
                    "final_message_id": actual.final_message_id,
                    "dispatch_live": actual.dispatch_live,
                },
            )
