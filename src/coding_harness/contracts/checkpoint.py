"""A recovered run's original baseline and the identity of its explicit successor."""

from typing import Annotated, Literal

from pydantic import Field

from coding_harness.contracts.types import Contract, ExecutionIdentity, content_hash

type Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type RunId = Annotated[str, Field(pattern=r"^run_[a-f0-9]{32}$")]
type SnapshotId = Annotated[str, Field(pattern=r"^snapshot_[a-f0-9]{32}$")]


class CheckpointSource(Contract):
    run_id: RunId
    project_id: Digest
    snapshot_id: SnapshotId
    manifest_hash: Digest
    observation_hash: Digest
    control_hash: Digest


class CheckpointSnapshot(Contract):
    snapshot_id: SnapshotId
    manifest_hash: Digest
    snapshot_hash: Digest
    file_count: int = Field(ge=0, le=10000)
    total_bytes: int = Field(ge=0, le=100 * 1024 * 1024)


class WorkspaceCapture(Contract):
    schema_version: Literal["recovery-workspace-v1"] = "recovery-workspace-v1"
    baseline: CheckpointSource
    snapshot: CheckpointSnapshot
    helper: ExecutionIdentity
    inventory_hash: Digest


class WorkspaceCheckpointSource(CheckpointSource):
    basis: Literal["recovered_workspace"]
    capture_hash: Digest
    archive_hash: Digest


class RecoveryCheckpoint(Contract):
    schema_version: Literal["recovery-checkpoint-v1"] = "recovery-checkpoint-v1"
    source: WorkspaceCheckpointSource | CheckpointSource
    snapshot_hash: Digest
    file_count: int = Field(ge=0, le=10000)
    total_bytes: int = Field(ge=0, le=100 * 1024 * 1024)

    @property
    def checkpoint_hash(self) -> str:
        return content_hash(self.model_dump_json())


class CheckpointRestart(Contract):
    schema_version: Literal["checkpoint-restart-v1"] = "checkpoint-restart-v1"
    checkpoint: RecoveryCheckpoint
    child_run_id: RunId
    request_hash: Digest
    task_hash: Digest
    model_config_hash: Digest
    image_id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")


class CheckpointRejected(ValueError):
    """Fixed checkpoint diagnostics."""
