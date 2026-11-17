"""Inspect an archived baseline without consulting the old project or task volume."""

import re
from pathlib import Path

from coding_harness.contracts.checkpoint import (
    CheckpointRejected,
    CheckpointSource,
    RecoveryCheckpoint,
)
from coding_harness.runtime.workspace_jobs import checkpoint_snapshot
from coding_harness.runtime.workspaces import WorkspaceError
from coding_harness.state.checkpoints import Checkpoints
from coding_harness.state.sqlite import SQLiteStore


def read_checkpoint_source(state_dir: Path, run_id: str) -> CheckpointSource:
    if re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None:
        raise CheckpointRejected("CHECKPOINT_RUN_ID_INVALID")
    database = state_dir / "state.sqlite3"
    if not database.is_file():
        raise CheckpointRejected("RUN_NOT_FOUND")
    store = SQLiteStore.read_only(database)
    try:
        return Checkpoints(store).source(run_id)
    finally:
        store.close()


async def inspect_checkpoint(state_dir: Path, run_id: str) -> RecoveryCheckpoint:
    source = read_checkpoint_source(state_dir, run_id)
    try:
        receipt = await checkpoint_snapshot(state_dir / "runs" / run_id / "snapshot", source)
    except (OSError, WorkspaceError, TimeoutError):
        raise CheckpointRejected("CHECKPOINT_SNAPSHOT_UNAVAILABLE") from None
    if receipt.snapshot_id != source.snapshot_id or receipt.manifest_hash != source.manifest_hash:
        raise CheckpointRejected("CHECKPOINT_SNAPSHOT_MISMATCH")
    if read_checkpoint_source(state_dir, run_id) != source:
        raise CheckpointRejected("CHECKPOINT_SOURCE_CHANGED")
    return RecoveryCheckpoint(
        source=source,
        snapshot_hash=receipt.snapshot_hash,
        file_count=receipt.file_count,
        total_bytes=receipt.total_bytes,
    )
