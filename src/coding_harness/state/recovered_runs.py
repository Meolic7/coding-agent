"""Authorize same-run recovery from settled model and tool history in SQLite."""

import json
import re
from dataclasses import dataclass

from coding_harness.context.history import session_prefix
from coding_harness.contracts.compaction import StructuredCompactionRecord
from coding_harness.contracts.errors import REPAIRABLE_MODEL_CODES, ExecutionUncertain, HarnessError
from coding_harness.contracts.history import history_hash, partition_history
from coding_harness.contracts.recovery import attempts_hash, observation_hash
from coding_harness.contracts.tool_failures import ToolFailureStreak
from coding_harness.contracts.types import (
    Event,
    ExecutionIdentity,
    ModelBudgetProfile,
    ModelRequestRecord,
    RecoveryReport,
    Run,
    RunStatus,
    ToolAttempt,
    Usage,
    content_hash,
)
from coding_harness.contracts.workspace import EXPORT_ATTEMPT_LAYOUT
from coding_harness.models.budget import validate_profile_budget
from coding_harness.state.sqlite import SQLiteStore


class RecoveredRunRejected(ValueError):
    """Fixed recovery continuation diagnostics."""


@dataclass(frozen=True)
class RecoveredExport:
    image_id: str
    snapshot_id: str
    manifest_hash: str
    changeset_hash: str
    summary_artifact_id: str | None
    export_hash: str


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
    frozen: RecoveredExport | None
    export_attempts: tuple[str, ...]


_CONTROLLER_START = {"run.started", "run.approval_continuing", "run.recovery_continuing"}
_INTERRUPTION = {"recovery.started", "recovery.observed", "run.recovery_required"}


def _parent_ledger(
    events: list[Event],
    requests: list[ModelRequestRecord],
    usages: list[Usage],
    run_id: str,
    profile: ModelBudgetProfile | None,
    vision_profile_hash: str | None = None,
) -> tuple[list[ModelRequestRecord], list[Usage]]:
    """Validate helper receipts by turn id. Parallel siblings may settle in reverse order."""
    helpers = {r.model_turn_id: r for r in requests if r.helper_id is not None}
    if not helpers and not any(e.kind.startswith("investigation.model_") for e in events):
        return requests, usages
    started: set[str] = set()
    finished: set[str] = set()
    ordinary: list[Usage] = []
    index = 0
    for event in events:
        if event.kind in {"investigation.model_started", "investigation.model_settled"}:
            tid = event.payload.get("model_turn_id")
            record = helpers.get(tid) if isinstance(tid, str) else None
            if (
                not isinstance(tid, str)
                or record is None
                or record.helper_id != event.payload.get("helper_id")
                or record.run_id != run_id
                or (
                    record.reservation.profile.identity_hash != vision_profile_hash
                    if record.helper_id and record.helper_id.startswith("vision_")
                    else record.reservation.profile != profile
                )
            ):
                raise RecoveredRunRejected("RECOVERY_MODEL_HISTORY_UNSETTLED")
            if event.kind == "investigation.model_started":
                if tid in started:
                    raise RecoveredRunRejected("RECOVERY_MODEL_HISTORY_UNSETTLED")
                started.add(tid)
                continue
            error = event.payload.get("error_code")
            if (
                tid not in started
                or tid in finished
                or index >= len(usages)
                or record.status != ("FAILED" if error else "SETTLED")
                or record.error_code != error
                or record.usage != usages[index]
                or event.payload.get("usage") != usages[index].model_dump(mode="json")
            ):
                raise RecoveredRunRejected("RECOVERY_MODEL_HISTORY_UNSETTLED")
            finished.add(tid)
        elif event.kind in {"model.completed", "model.failed"} or (
            event.kind == "context.compacted" and "model_turn_id" in event.payload
        ):
            if index >= len(usages):
                raise RecoveredRunRejected("RECOVERY_MODEL_HISTORY_UNSETTLED")
            ordinary.append(usages[index])
        else:
            continue
        index += 1
    if started != helpers.keys() or finished != started or index != len(usages):
        raise RecoveredRunRejected("RECOVERY_MODEL_HISTORY_UNSETTLED")
    return [r for r in requests if r.helper_id is None], ordinary


def _recovered_elapsed(
    run: Run, events: list[Event], observed: Event, exported: Event | None
) -> float:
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
    if exported is not None:
        if not start.seq < exported.seq < stop.seq:
            raise RecoveredRunRejected("RECOVERY_CONTROLLER_HISTORY_INVALID")
        if not start.timestamp <= exported.timestamp <= stop.timestamp:
            raise RecoveredRunRejected("RECOVERY_CONTROLLER_CLOCK_INVALID")
        stop = exported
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
    streak = ToolFailureStreak()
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
        streak.record(attempt.action, result)
        if (
            attempt.action.tool_name == "run_command"
            and result.status in {"succeeded", "failed"}
            and after.get(attempt.attempt_id, 0) <= done.seq
        ):
            postcheck = attempt.attempt_id
    return streak.count, postcheck


def _export_boundary(
    events: list[Event], observed: Event, report: RecoveryReport, final_message_id: str | None
) -> tuple[RecoveredExport | None, tuple[str, ...]]:
    intents = [event for event in events if event.kind == "workspace.export_intent"]
    exports = [event for event in events if event.kind == "workspace.exported"]
    if not intents and not exports:
        return None, ()
    if final_message_id is None or not intents or len(exports) > 1:
        raise RecoveredRunRejected("RECOVERY_WORKSPACE_HISTORY_CLOSED")
    exported = exports[0] if exports else None
    prepared = [event for event in events if event.kind == "workspace.prepared"]
    completed = [
        event
        for event in events
        if event.kind == "model.completed" and event.payload.get("message_id") == final_message_id
    ]
    closed = (
        "RECOVERY_FROZEN_EXPORT_AUDIT_MISMATCH"
        if exported is not None
        else "RECOVERY_WORKSPACE_HISTORY_CLOSED"
    )
    volume_name = f"harness-{report.run_id}"
    if (
        len(prepared) != 1
        or len(completed) != 1
        or prepared[0].seq >= completed[0].seq
        or prepared[0].payload.get("volume_name") != volume_name
        or any(item.state not in {"ABSENT", "STOPPED"} for item in report.observations)
    ):
        raise RecoveredRunRejected(closed)
    if exported is not None and (
        not intents[-1].seq < exported.seq < observed.seq
        or exported.payload.get("complete") is not True
        or exported.payload.get("reasons") != []
    ):
        raise RecoveredRunRejected(closed)

    attempts: list[str] = []
    created: list[Event] = []
    activations = [event for event in events if event.kind == "run.recovery_continuing"]
    for index, intent in enumerate(intents):
        last = attempts[-1] if attempts else None
        attempt_id = intent.payload.get("attempt_id")
        preserved = intent.payload.get("preserved")
        layout = intent.payload.get("layout")
        phases = [
            event
            for event in events
            if event.kind == "run.phase_changed" and event.seq < intent.seq
        ]
        if (
            not isinstance(attempt_id, str)
            or re.fullmatch(r"attempt_[a-f0-9]{32}", attempt_id) is None
            or attempt_id in attempts
            or intent.payload.get("retry_of") != last
            or layout != EXPORT_ATTEMPT_LAYOUT
            and (layout is not None or last is not None)
            or last is None
            and "preserved" in intent.payload
            or last is not None
            and preserved not in ([], ["candidate.tar"], ["changes"], ["candidate.tar", "changes"])
            or intent.payload.get("volume_name") != volume_name
            or not phases
            or phases[-1].payload.get("phase") != "finalizing"
            or not completed[0].seq < phases[-1].seq < intent.seq < observed.seq
        ):
            raise RecoveredRunRejected(closed)
        if exported is None and layout is None:
            raise RecoveredRunRejected("RECOVERY_LEGACY_EXPORT_RETRY_UNAVAILABLE")
        if last is not None:
            resumed = [event for event in activations if event.seq < phases[-1].seq]
            if (
                not resumed
                or resumed[-1].seq <= intents[index - 1].seq
                or resumed[-1].payload.get("export_attempts") != attempts
                or resumed[-1].payload.get("final_message_id") != final_message_id
                or resumed[-1].payload.get("dispatch_live") is not False
            ):
                raise RecoveredRunRejected(closed)
        attempts.append(attempt_id)
        cutoff = (
            intents[index + 1].seq
            if index + 1 < len(intents)
            else (exported.seq if exported is not None else observed.seq)
        )
        helpers = [
            event
            for event in events
            if event.kind == "workspace.execution_created"
            and event.payload.get("attempt_id") == attempt_id
        ]
        matching = [item for item in report.observations if item.attempt_id == attempt_id]
        needs_identity = exported is not None and index == len(intents) - 1
        if len(helpers) > 1 or needs_identity and not helpers or len(matching) != 1:
            raise RecoveredRunRejected(closed)
        observation = matching[0]
        if observation.state == "STOPPED" and (
            observation.identity is None or observation.exit_code is not None
        ):
            raise RecoveredRunRejected(closed)
        identity = observation.identity
        if helpers:
            created.append(helpers[0])
            expected = ExecutionIdentity.model_validate(helpers[0].payload)
            if not intent.seq < helpers[0].seq < cutoff or identity not in (None, expected):
                raise RecoveredRunRejected(closed)
            identity = expected
        if identity is not None and (
            identity.backend != "docker"
            or identity.attempt_id != attempt_id
            or identity.run_id != report.run_id
            or identity.container_name != f"harness-{attempt_id}"
            or re.fullmatch(r"[a-f0-9]{64}", identity.execution_id) is None
        ):
            raise RecoveredRunRejected(closed)

    if exported is None:
        return None, tuple(attempts)
    summaries = [
        event
        for event in events
        if event.kind == "artifact.created" and event.payload.get("kind") == "run-summary"
    ]
    if len(summaries) > 1 or summaries and not exported.seq < summaries[0].seq < observed.seq:
        raise RecoveredRunRejected("RECOVERY_FROZEN_SUMMARY_AUDIT_MISMATCH")
    summary = summaries[0].payload.get("artifact_id") if summaries else None
    if summaries and (
        not isinstance(summary, str) or re.fullmatch(r"artifact_[a-f0-9]{32}", summary) is None
    ):
        raise RecoveredRunRejected("RECOVERY_FROZEN_SUMMARY_AUDIT_MISMATCH")
    image = prepared[0].payload.get("image_id")
    snapshot = prepared[0].payload.get("snapshot_id")
    manifest = prepared[0].payload.get("manifest_hash")
    changes = exported.payload.get("changeset_hash")
    if (
        not isinstance(image, str)
        or re.fullmatch(r"sha256:[a-f0-9]{64}", image) is None
        or not isinstance(snapshot, str)
        or re.fullmatch(r"snapshot_[a-f0-9]{32}", snapshot) is None
        or not isinstance(manifest, str)
        or re.fullmatch(r"[a-f0-9]{64}", manifest) is None
        or not isinstance(changes, str)
        or re.fullmatch(r"[a-f0-9]{64}", changes) is None
    ):
        raise RecoveredRunRejected("RECOVERY_FROZEN_EXPORT_AUDIT_MISMATCH")
    export_hash = content_hash(
        json.dumps(
            [
                event.model_dump_json()
                for event in [prepared[0], *intents, *created, exported, *summaries]
            ]
        )
    )
    return RecoveredExport(
        image,
        snapshot,
        manifest,
        changes,
        summary if isinstance(summary, str) else None,
        export_hash,
    ), ()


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
                    "workspace.cleaned",
                    "workspace.monitor_failed",
                }
                for e in events
            ):
                raise RecoveredRunRejected("RECOVERY_WORKSPACE_HISTORY_CLOSED")
            report = RecoveryReport.model_validate(observed.payload)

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
            main_requests, main_usages = _parent_ledger(
                events, requests, usages, run_id, self.model_profile, run.vision_profile_hash
            )
            message_turns = {message.message_id: message.model_turn_id for message in assistants}
            settled_turns: list[str | None] = []
            corrections = {
                m.model_turn_id: m.message_id
                for m in messages
                if m.role == "user" and m.model_turn_id is not None
            }
            rejected_turns: dict[str, str] = {}
            summaries: dict[str, StructuredCompactionRecord] = {}
            previous_summary: str | None = None
            context_messages = session_prefix(self.store, run) + messages
            for event in events:
                if event.kind == "model.failed":
                    tid = event.payload.get("model_turn_id")
                    code = event.payload.get("error_code")
                    if (
                        not isinstance(tid, str)
                        or tid not in corrections
                        or tid in rejected_turns
                        or not isinstance(code, str)
                        or code not in REPAIRABLE_MODEL_CODES
                        or corrections[tid] != event.payload.get("correction_id")
                    ):
                        raise RecoveredRunRejected("RECOVERY_MODEL_HISTORY_UNSETTLED")
                    rejected_turns[tid] = code
                    settled_turns.append(tid)
                if event.kind == "model.completed":
                    message_id = event.payload.get("message_id")
                    settled_turns.append(
                        message_turns.get(message_id) if isinstance(message_id, str) else None
                    )
                if event.kind != "context.compacted" or "model_turn_id" not in event.payload:
                    continue
                summary = StructuredCompactionRecord.model_validate(event.payload.get("record"))
                source = context_messages[: summary.source_messages]
                if (
                    summary.run_id != run_id
                    or summary.model_turn_id != event.payload["model_turn_id"]
                    or summary.model_turn_id in summaries
                    or summary.record_hash != event.payload.get("record_hash")
                    or summary.previous_record_hash != previous_summary
                    or len(source) != summary.source_messages
                    or summary.history_hash != history_hash(source)
                ):
                    raise RecoveredRunRejected("RECOVERY_MODEL_HISTORY_UNSETTLED")
                previous_summary = summary.record_hash
                summaries[summary.model_turn_id] = summary
                settled_turns.append(summary.model_turn_id)
            if (
                (not assistants and not rejected_turns)
                or rejected_turns.keys() != corrections.keys()
                or len(assistants) + len(summaries) + len(rejected_turns) != len(main_usages)
                or len(usages) != run.model_turns
                or started != settled_turns
                or completed != [(m.message_id, len(m.tool_calls)) for m in assistants]
            ):
                raise RecoveredRunRejected("RECOVERY_MODEL_HISTORY_UNSETTLED")
            final = assistants[-1] if assistants and not assistants[-1].tool_calls else None
            if final is not None and (
                messages[-1] != final or pending or not final.content.strip()
            ):
                raise RecoveredRunRejected("RECOVERY_FINAL_REPLY_INVALID")
            frozen, export_attempts = _export_boundary(
                events, observed, report, final.message_id if final else None
            )
            allowed_blockers = {"EXPLICIT_REPLAN_REQUIRED"}
            if frozen is not None and report.workspace == "MISSING":
                allowed_blockers.add("WORKSPACE_MISSING")
            elif report.workspace != "AVAILABLE":
                raise RecoveredRunRejected("RECOVERY_WORKSPACE_OBSERVATION_INCOMPLETE")
            if set(report.blockers) - allowed_blockers:
                raise RecoveredRunRejected("RECOVERY_WORKSPACE_OBSERVATION_INCOMPLETE")
            if self.model_profile is None:
                if requests or summaries:
                    raise RecoveredRunRejected("RECOVERY_MODEL_HISTORY_UNSETTLED")
            elif len(requests) != run.model_turns or any(
                request.run_id != run_id
                or request.model_turn_id != turn_id
                or (request.status, request.error_code)
                != (
                    ("FAILED", rejected_turns[turn_id])
                    if turn_id in rejected_turns
                    else ("SETTLED", None)
                )
                or request.reservation.profile != self.model_profile
                or request.usage != usage
                or (
                    (linked := summaries.get(request.model_turn_id)) is not None
                    and (
                        linked.prompt_hash != request.reservation.prompt_hash
                        or linked.profile_hash != self.model_profile.identity_hash
                        or linked.model != self.model_profile.model
                        or linked.usage != request.usage
                    )
                )
                for request, turn_id, usage in zip(
                    main_requests, settled_turns, main_usages, strict=True
                )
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
                or (frozen is not None or export_attempts)
                and postcheck is not None
                or [a.result for a in attempts]
                != [m.tool_result for m in messages if m.role == "tool"]
                or {a.tool_call_id for a in attempts}.intersection(c.tool_call_id for c in pending)
                or run.tool_calls < sum(a.status != "NOT_EXECUTED" for a in attempts)
            ):
                raise RecoveredRunRejected("RECOVERY_TOOL_HISTORY_INVALID")
            exported = (
                next(e for e in events if e.kind == "workspace.exported")
                if frozen is not None
                else None
            )
            elapsed = _recovered_elapsed(run, events, observed, exported)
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
                        frozen.export_hash if frozen else None,
                        export_attempts,
                        *([list(summaries.values())[-1].record_hash] if summaries else []),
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
                frozen,
                export_attempts,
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
                or actual.frozen is not None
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
                    "export_attempts": list(actual.export_attempts),
                },
            )

    def finish_frozen(self, expected: RecoveredRun, summary_artifact: str, patch_hash: str) -> Run:
        run_id = expected.run.run_id
        with self.store.transaction():
            actual = self.inspect(run_id, expected.observation_hash)
            frozen = actual.frozen
            if (
                actual != expected
                or frozen is None
                or re.fullmatch(r"artifact_[a-f0-9]{32}", summary_artifact) is None
                or re.fullmatch(r"[a-f0-9]{64}", patch_hash) is None
                or frozen.summary_artifact_id not in (None, summary_artifact)
            ):
                raise RecoveredRunRejected("RECOVERY_STATE_CHANGED")
            final = self.store.messages(run_id)[-1]
            if final.message_id != actual.final_message_id:
                raise RecoveredRunRejected("RECOVERY_STATE_CHANGED")
            run = actual.run.model_copy(
                update={
                    "status": RunStatus.COMPLETED,
                    "phase": "done",
                    "final_output": final.content,
                    "error": None,
                    "active_seconds_elapsed": actual.elapsed,
                    "repeated_tool_failures": actual.failures,
                }
            )
            if frozen.summary_artifact_id is None:
                self.store._event(
                    run_id,
                    "artifact.created",
                    {"artifact_id": summary_artifact, "kind": "run-summary"},
                )
            self.store._save_run(run)
            self.store._event(
                run_id,
                "recovery.frozen_export_finalized",
                {
                    "observation_hash": actual.observation_hash,
                    "control_hash": actual.control_hash,
                    "export_hash": frozen.export_hash,
                    "final_message_id": actual.final_message_id,
                    "patch_hash": patch_hash,
                    "artifact_id": summary_artifact,
                },
            )
            self.store._event(run_id, "run.completed", {"status": "COMPLETED", "error_code": None})
            return run
