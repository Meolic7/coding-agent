"""Bind the source's recovery evidence and allocate a fresh run in one SQL transaction."""

import json
import re

from coding_harness.contracts.checkpoint import (
    CheckpointRejected,
    CheckpointRestart,
    CheckpointSource,
    RecoveryCheckpoint,
    WorkspaceCapture,
    WorkspaceCheckpointSource,
)
from coding_harness.contracts.recovery import attempts_hash, observation_hash
from coding_harness.contracts.types import (
    Budget,
    Event,
    Message,
    RecoveryReport,
    Run,
    RunStatus,
    Session,
    content_hash,
    new_id,
)
from coding_harness.state.sqlite import SQLiteStore


class Checkpoints:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store

    def _original_source(self, run: Run, events: list[Event]) -> CheckpointSource:
        run_id = run.run_id
        if (
            run.execution_mode != "docker"
            or run.purpose != "agent"
            or run.status != RunStatus.RECOVERY_REQUIRED
        ):
            raise CheckpointRejected("CHECKPOINT_SOURCE_NOT_RECOVERABLE")
        prepared = [e for e in events if e.kind == "workspace.prepared"]
        observed = next((e for e in reversed(events) if e.kind == "recovery.observed"), None)
        if observed is None:
            raise CheckpointRejected("CHECKPOINT_RECOVERY_OBSERVATION_REQUIRED")
        if (
            len(prepared) != 1
            or prepared[0].seq >= observed.seq
            or prepared[0].payload.get("volume_name") != f"harness-{run_id}"
            or any(e.run_id != run_id for e in events)
        ):
            raise CheckpointRejected("CHECKPOINT_BASELINE_NOT_RECORDED")
        session = self.store.read_session(run.session_id)
        if session.session_id != run.session_id or session.purge_started_at:
            raise CheckpointRejected("CHECKPOINT_SESSION_MISMATCH")
        attempts = self.store.attempts(run_id)
        if any(attempt.result is None and attempt.status != "UNKNOWN" for attempt in attempts):
            raise CheckpointRejected("CHECKPOINT_RECOVERY_STATE_DIVERGED")
        return CheckpointSource.model_validate(
            {
                "run_id": run_id,
                "project_id": session.project_id,
                "snapshot_id": prepared[0].payload.get("snapshot_id"),
                "manifest_hash": prepared[0].payload.get("manifest_hash"),
                "observation_hash": observation_hash(observed),
                "control_hash": content_hash(
                    json.dumps(
                        [
                            run.model_dump_json(),
                            prepared[0].model_dump_json(),
                            attempts_hash(attempts),
                            events[-1].seq,
                        ]
                    )
                ),
            }
        )

    def source(self, run_id: str, *, current_workspace: bool = False) -> CheckpointSource:
        with self.store.snapshot():
            run = self.store.read_run(run_id)
            if run.run_id != run_id:
                raise CheckpointRejected("CHECKPOINT_SOURCE_NOT_RECOVERABLE")
            events = self.store.events(run_id)
            original = self._original_source(run, events)
            if not current_workspace:
                return original
            capture = self._capture(original, events)
            return WorkspaceCheckpointSource.model_validate(
                {
                    **original.model_dump(),
                    "snapshot_id": capture.snapshot.snapshot_id,
                    "manifest_hash": capture.snapshot.manifest_hash,
                    "basis": "recovered_workspace",
                    "capture_hash": content_hash(capture.model_dump_json()),
                    "archive_hash": capture.snapshot.snapshot_hash,
                }
            )

    def _capture(self, original: CheckpointSource, events: list[Event]) -> WorkspaceCapture:
        recorded = [e for e in events if e.kind == "recovery.workspace_captured"]
        if not recorded:
            raise CheckpointRejected("RECOVERY_WORKSPACE_NOT_CAPTURED")
        if len(recorded) != 1:
            raise CheckpointRejected("RECOVERY_WORKSPACE_CAPTURE_AUDIT_MISMATCH")
        event = recorded[0]
        capture = WorkspaceCapture.model_validate(event.payload)
        earlier = [e for e in events if e.seq < event.seq]
        if (
            capture.baseline.run_id != original.run_id
            or capture.baseline.project_id != original.project_id
            or capture.baseline.snapshot_id != original.snapshot_id
            or capture.baseline.manifest_hash != original.manifest_hash
            or len(earlier) < 3
            or not self._capture_events_match(capture, earlier)
            or not any(
                e.kind == "recovery.observed"
                and observation_hash(e) == capture.baseline.observation_hash
                for e in earlier[:-2]
            )
        ):
            raise CheckpointRejected("RECOVERY_WORKSPACE_CAPTURE_AUDIT_MISMATCH")
        return capture

    def capture_input(
        self, run_id: str, expected_observation: str, image_id: str
    ) -> tuple[CheckpointSource, RecoveryReport]:
        with self.store.snapshot():
            base = self.source(run_id)
            events = self.store.events(run_id)
            run = self.store.read_run(run_id)
            if run.cancel_requested or self.restart(run_id) is not None:
                raise CheckpointRejected("RECOVERY_WORKSPACE_SOURCE_CLOSED")
            if any(e.kind == "recovery.workspace_captured" for e in events):
                raise CheckpointRejected("RECOVERY_WORKSPACE_ALREADY_CAPTURED")
            if base.observation_hash != expected_observation:
                raise CheckpointRejected("RECOVERY_OBSERVATION_STALE")
            prepared = next(e for e in events if e.kind == "workspace.prepared")
            if prepared.payload.get("image_id") != image_id:
                raise CheckpointRejected("RECOVERY_WORKSPACE_IMAGE_MISMATCH")
            observed = next(e for e in reversed(events) if e.kind == "recovery.observed")
            report = RecoveryReport.model_validate(observed.payload)
            if report.workspace != "AVAILABLE" or set(report.blockers) - {
                "EXPLICIT_REPLAN_REQUIRED"
            }:
                raise CheckpointRejected("RECOVERY_WORKSPACE_OBSERVATION_INCOMPLETE")
            return base, report

    @staticmethod
    def _capture_events_match(capture: WorkspaceCapture, events: list[Event]) -> bool:
        intent, created = events[-2:]
        helper = capture.helper
        return (
            helper.backend == "docker"
            and helper.run_id == capture.baseline.run_id
            and helper.container_name == f"harness-{helper.attempt_id}"
            and capture.snapshot.snapshot_id != capture.baseline.snapshot_id
            and intent.kind == "workspace.recovery_capture_intent"
            and intent.payload
            == {
                "attempt_id": helper.attempt_id,
                "observation_hash": capture.baseline.observation_hash,
                "snapshot_id": capture.snapshot.snapshot_id,
            }
            and created.kind == "workspace.execution_created"
            and created.payload == helper.model_dump(mode="json")
        )

    def save_capture(self, capture: WorkspaceCapture) -> CheckpointSource:
        run_id = capture.baseline.run_id
        with self.store.transaction():
            run = self.store.read_run(run_id)
            events = self.store.events(run_id)
            if (
                run.cancel_requested
                or any(e.kind == "recovery.workspace_captured" for e in events)
                or len(events) < 3
                or not self._capture_events_match(capture, events)
                or self._original_source(run, events[:-2]) != capture.baseline
            ):
                raise CheckpointRejected("RECOVERY_WORKSPACE_SOURCE_CHANGED")
            self.store._event(
                run_id, "recovery.workspace_captured", capture.model_dump(mode="json")
            )
            return self.source(run_id, current_workspace=True)

    def restart(self, run_id: str) -> tuple[CheckpointRestart, Run] | None:
        with self.store.snapshot():
            recorded = [
                e for e in self.store.events(run_id) if e.kind == "recovery.checkpoint_restarted"
            ]
            if not recorded:
                return None
            if len(recorded) != 1:
                raise CheckpointRejected("CHECKPOINT_RESTART_AUDIT_MISMATCH")
            record = CheckpointRestart.model_validate(recorded[0].payload)
            child = self.store.read_run(record.child_run_id)
            source = self.store.read_run(run_id)
            linked = [
                e for e in self.store.events(child.run_id) if e.kind == "run.checkpoint_origin"
            ]
            if (
                recorded[0].run_id != run_id
                or record.checkpoint.source.run_id != run_id
                or child.run_id != record.child_run_id
                or child.run_id == run_id
                or child.session_id == source.session_id
                or child.execution_mode != "docker"
                or child.purpose != "agent"
                or content_hash(child.task_text) != record.task_hash
                or child.model_config_hash != record.model_config_hash
                or self.store.read_session(child.session_id).project_id
                != record.checkpoint.source.project_id
                or len(linked) != 1
                or linked[0].run_id != child.run_id
                or linked[0].payload != recorded[0].payload
            ):
                raise CheckpointRejected("CHECKPOINT_RESTART_AUDIT_MISMATCH")
            return record, child

    def allocate(
        self,
        checkpoint: RecoveryCheckpoint,
        request_hash: str,
        task: str,
        budget: Budget,
        model_hash: str,
        policy_revision: str,
        image_id: str,
    ) -> tuple[CheckpointRestart, Run]:
        run_id = checkpoint.source.run_id
        if re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None:
            raise CheckpointRejected("CHECKPOINT_RUN_ID_INVALID")
        with self.store.transaction():
            if self.restart(run_id) is not None:
                raise CheckpointRejected("CHECKPOINT_RESTART_ALREADY_ALLOCATED")
            current_workspace = isinstance(checkpoint.source, WorkspaceCheckpointSource)
            if self.source(run_id, current_workspace=current_workspace) != checkpoint.source or (
                isinstance(checkpoint.source, WorkspaceCheckpointSource)
                and checkpoint.snapshot_hash != checkpoint.source.archive_hash
            ):
                raise CheckpointRejected("CHECKPOINT_SOURCE_CHANGED")
            session = Session(session_id=new_id("session"), project_id=checkpoint.source.project_id)
            child = Run(
                run_id=new_id("run"),
                session_id=session.session_id,
                task_text=task,
                execution_mode="docker",
                policy_revision=policy_revision,
                model_config_hash=model_hash,
                budget=budget,
            )
            record = CheckpointRestart(
                checkpoint=checkpoint,
                child_run_id=child.run_id,
                request_hash=request_hash,
                task_hash=content_hash(task),
                model_config_hash=model_hash,
                image_id=image_id,
            )
            self.store.db.execute(
                "INSERT INTO sessions VALUES(?, ?)", (session.session_id, session.model_dump_json())
            )
            self.store.db.execute(
                "INSERT INTO runs VALUES(?, ?, ?)",
                (child.run_id, child.session_id, child.model_dump_json()),
            )
            self.store._message(Message(run_id=child.run_id, role="user", content=task))
            self.store._event(child.run_id, "run.created", {"execution_mode": "docker"})
            evidence = record.model_dump(mode="json")
            self.store._event(child.run_id, "run.checkpoint_origin", evidence)
            self.store._event(run_id, "recovery.checkpoint_restarted", evidence)
            return record, child
