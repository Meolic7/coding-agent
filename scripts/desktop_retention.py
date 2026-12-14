"""Desktop retention is opt-in per resource. Never infer ownership from a Docker name."""

import asyncio
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from coding_harness.contracts.types import Event, Run, RunStatus, utc_now
from coding_harness.contracts.workspace import ChangeSet
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.docker_cleanup import (
    CleanupBlocked,
    _validate_run,
    _volume_creation_attempt,
    cleanup_docker_run,
)
from coding_harness.runtime.docker_client import DockerCLI, DockerOutput, DockerRPCError
from coding_harness.runtime.frozen_export import frozen_export_receipt
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.sqlite import SQLiteStore


@dataclass(frozen=True)
class Retention:
    containers: bool
    volume: bool
    reason: str
    attempt: str | None


_UNVERIFIED = Retention(False, False, "任务记录无法核验", None)


def _saved(
    store: SQLiteStore, run: Run, changes: ChangeSet, events: list[Event], project_id: str
) -> bool:
    operations = [
        row[0]
        for row in store.db.execute(
            "SELECT operation_id FROM apply_operations WHERE source_run_id=?", (run.run_id,)
        )
    ]
    if not changes.changes:
        return not operations
    if (
        not operations
        or store.db.execute(
            "SELECT 1 FROM rollback_operations WHERE source_run_id=?", (run.run_id,)
        ).fetchone()
    ):
        return False
    # A terminal audit entry alone is insufficient. Check the matching approved plan,
    # operation history and complete per-file journal, including any pending retries.
    completed = {
        e.payload.get("operation_id")
        for e in events
        if e.kind == "apply.finished" and e.payload.get("status") == "APPLIED"
    }
    for operation_id in operations:
        operation = ApplyOperations(store).record(operation_id)
        plan = operation.plan
        if (
            operation_id not in completed
            or operation.status != "APPLIED"
            or plan.source_run_id != run.run_id
            or plan.project_id != project_id
            or plan.changeset_hash != changes.changeset_hash
            or plan.snapshot_id != changes.snapshot_id
        ):
            return False
    return True


def _policy(state: Path, store: SQLiteStore, run: Run, *, verify_blobs: bool = False) -> Retention:
    rid = run.run_id
    events = store.events(rid)
    if (
        run.purpose != "agent"
        or run.approval_checkpoint is not None
        or run.cleanup_status in {"INCOMPLETE", "CLEANED"}
        or any(
            e.run_id != rid or e.seq != i or e.kind == "workspace.cleaned"
            for i, e in enumerate(events, 1)
        )
    ):
        return _UNVERIFIED
    attempt = _volume_creation_attempt(rid, events)
    try:
        _validate_run(run, store.attempts(rid), events)
    except CleanupBlocked:
        return Retention(False, False, "任务未结束或仍需恢复", attempt)
    (terminal,) = [e for e in events if e.kind == f"run.{run.status.value.lower()}"]
    if run.status != RunStatus.COMPLETED:
        return Retention(True, False, "未成功完成，保留工作区供恢复", attempt)
    if (
        not attempt
        or run.cancel_requested
        or run.error
        or terminal.payload.get("status") != "COMPLETED"
        or not run.created_at <= terminal.timestamp <= utc_now()
    ):
        return _UNVERIFIED
    if utc_now() - terminal.timestamp < timedelta(days=7):
        return Retention(True, False, "完成未满 7 天", attempt)
    (created,) = [e for e in events if e.kind == "workspace.volume_created"]
    (prepared,) = [e for e in events if e.kind == "workspace.prepared"]
    (exported,) = [e for e in events if e.kind == "workspace.exported"]
    if (
        not created.seq < prepared.seq < exported.seq < terminal.seq
        or prepared.payload.get("volume_name") != f"harness-{rid}"
        or exported.payload.get("complete") is not True
        or exported.payload.get("reasons") != []
    ):
        return Retention(True, False, "补丁未完整导出", attempt)
    root = state / "runs" / rid
    project_id = store.read_session(run.session_id).project_id
    with EvaluationDirectory(root / "changes") as directory:
        changes = ChangeSet.model_validate(directory.read_json("changes.json", 8 << 20))
    if (
        not changes.complete
        or changes.diff_truncated
        or changes.reasons
        or changes.snapshot_id != prepared.payload.get("snapshot_id")
        or changes.changeset_hash != exported.payload.get("changeset_hash")
        or changes.changeset_hash != manifest_hash([c.model_dump() for c in changes.changes])
    ):
        return Retention(True, False, "补丁无法核验", attempt)
    if not _saved(store, run, changes, events, project_id):
        return Retention(True, False, "补丁未写回或写回状态待确认", attempt)
    if verify_blobs:
        receipt = frozen_export_receipt(root)
        if (
            receipt["snapshot_id"] != changes.snapshot_id
            or receipt["manifest_hash"] != prepared.payload.get("manifest_hash")
            or receipt["project_id"] != project_id
            or receipt["changeset_hash"] != changes.changeset_hash
        ):
            return _UNVERIFIED
    return Retention(
        True, True, "已写回，保留满 7 天" if changes.changes else "无变更，保留满 7 天", attempt
    )


def retention(state: Path, run_ids: set[str]) -> dict[str, Retention]:
    """Only absent records may fall through to a separate benchmark ownership check."""
    path = state / "state.sqlite3"
    result: dict[str, Retention] = {}
    try:
        path.lstat()
    except FileNotFoundError:
        return result
    with closing(SQLiteStore.read_only(path)) as store:
        for rid in run_ids:
            try:
                run = store.read_run(rid)
            except KeyError:
                continue
            except (ValueError, TypeError):
                result[rid] = _UNVERIFIED
                continue
            result[rid] = _UNVERIFIED
            if rid == run.run_id and re.fullmatch(r"run_[a-f0-9]{32}", rid):
                try:
                    result[rid] = _policy(state, store, run)
                except (OSError, ValueError, KeyError, TypeError):
                    pass
    return result


class _VolumeOnly(DockerCLI):
    """The shared reconciler may discover a stopped container after preview. Never remove it."""

    def __init__(self, state: Path, run_id: str, endpoint: str) -> None:
        super().__init__()
        self.state, self.run_id = state, run_id
        self.endpoint = endpoint

    async def call(
        self,
        arguments: list[str],
        *,
        input_bytes: bytes | None = None,
        timeout_seconds: float = 10,
        limit: int = 1 << 20,
    ) -> DockerOutput:
        if arguments == ["volume", "rm", f"harness-{self.run_id}"]:
            # Recheck the persisted run, patch and host-write journal under the run lock.
            current = retention(self.state, {self.run_id}).get(self.run_id)
            if not current or not current.volume:
                raise CleanupBlocked("DESKTOP_RETENTION_CHANGED")
        elif arguments[0] not in {"inspect", "ps"} and arguments[:2] not in (
            ["volume", "inspect"],
            ["volume", "ls"],
        ):
            raise CleanupBlocked("DESKTOP_VOLUME_ONLY")
        return await super().call(
            ["--host", self.endpoint, *arguments],
            input_bytes=input_bytes,
            timeout_seconds=timeout_seconds,
            limit=limit,
        )


def _verified(state: Path, run_id: str) -> bool:
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        run = store.read_run(run_id)
        return run.run_id == run_id and _policy(state, store, run, verify_blobs=True).volume


async def retire_volume(state: Path, run_id: str, endpoint: str) -> bool:
    """Only the harness can retire a task workspace and write its cleanup receipt."""
    if not re.fullmatch(r"run_[a-f0-9]{32}", run_id):
        return False
    try:
        if not await asyncio.to_thread(_verified, state, run_id):
            return False
        with closing(SQLiteStore(state / "state.sqlite3")) as store:
            result = await cleanup_docker_run(
                state, store, _VolumeOnly(state, run_id, endpoint), run_id
            )
            return result.workspace == "REMOVED"
    except (OSError, TypeError, KeyError, ValueError, sqlite3.Error, DockerRPCError):
        return False
