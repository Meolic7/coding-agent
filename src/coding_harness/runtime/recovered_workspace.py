"""Freeze the recovered task volume as checked file bytes for an independent run."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from coding_harness.config import SandboxConfig
from coding_harness.contracts.checkpoint import (
    CheckpointRejected,
    CheckpointSnapshot,
    RecoveryCheckpoint,
    WorkspaceCapture,
)
from coding_harness.contracts.errors import ExecutionUncertain, HarnessError
from coding_harness.contracts.types import ExecutionRequest, new_id
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.docker_client import DockerCLI, DockerRPCError, DockerTransport
from coding_harness.runtime.docker_plan import create_plan
from coding_harness.runtime.docker_recovery import (
    DockerReconciler,
    ObservationUnavailable,
    OwnershipMismatch,
)
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.doctor import DockerReport
from coding_harness.runtime.workspace_jobs import checkpoint_directory, run_job
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.checkpoints import Checkpoints
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import normalize


async def capture_workspace(
    state_dir: Path,
    store: SQLiteStore,
    run_id: str,
    observation_hash: str,
    config: SandboxConfig,
    docker: DockerReport,
    *,
    client: DockerTransport | None = None,
) -> RecoveryCheckpoint:
    request = ExecutionRequest(
        run_id=run_id,
        attempt_id=new_id("attempt"),
        tool_call_id=new_id("control"),
        action=normalize("run_command", {"argv": ["true"]}),
    )
    create_plan(config, docker, run_id, request.attempt_id, ["true"], readonly=True)
    assert docker.image_id is not None
    transport = client or DockerCLI()
    reconciler = DockerReconciler(transport)
    operations = Checkpoints(store)
    runs = state_dir / "runs"
    with run_lock(state_dir / "locks", run_id):
        base, observed = operations.capture_input(run_id, observation_hash, docker.image_id)
        helpers = {
            attempt_id
            for e in store.events(run_id)
            if e.kind == "workspace.recovery_capture_intent"
            and isinstance(attempt_id := e.payload.get("attempt_id"), str)
        }
        try:
            async with asyncio.timeout(120):
                before = await reconciler.workspace_inventory(observed, helpers)
                runner = DockerRunner(
                    config, docker, run_id, transport, LocalArtifacts(runs, run_id), readonly=True
                )
                snapshots = runs / run_id / "recovery-workspaces"
                snapshots.mkdir(mode=0o700, exist_ok=True)
                with EvaluationDirectory(snapshots), TemporaryDirectory(dir=snapshots) as temporary:
                    staging = Path(temporary)
                    archive = staging / "workspace.tar"
                    snapshot_id = new_id("snapshot")
                    store.event(
                        run_id,
                        "workspace.recovery_capture_intent",
                        {
                            "attempt_id": request.attempt_id,
                            "observation_hash": observation_hash,
                            "snapshot_id": snapshot_id,
                        },
                    )
                    identity = await runner.prepare_execution(request)
                    try:
                        store.event(run_id, "workspace.execution_created", identity.model_dump())
                        await transport.copy_out(
                            ["cp", f"{identity.execution_id}:/workspace/.", "-"], archive
                        )
                        after = await reconciler.workspace_inventory(observed, helpers, identity)
                    finally:
                        await runner.result_committed(identity)
                    if before != after:
                        raise ObservationUnavailable
                    response = await run_job(
                        "capture",
                        archive,
                        checkpoint_directory(runs, base),
                        staging / "snapshot",
                        base.project_id,
                        base.snapshot_id,
                        base.manifest_hash,
                        snapshot_id,
                    )
                    receipt = CheckpointSnapshot.model_validate(response.get("snapshot"))
                    if receipt.snapshot_id != snapshot_id:
                        raise CheckpointRejected("RECOVERY_WORKSPACE_SNAPSHOT_MISMATCH")
                    destination = snapshots / snapshot_id
                    destination.mkdir(mode=0o700)
                    (staging / "snapshot").rename(destination / "snapshot")
        except (ObservationUnavailable, OwnershipMismatch):
            raise CheckpointRejected("RECOVERY_WORKSPACE_NOT_QUIESCENT") from None
        except (
            OSError,
            TimeoutError,
            ValueError,
            DockerRPCError,
            ExecutionUncertain,
            HarnessError,
        ):
            raise CheckpointRejected("RECOVERY_WORKSPACE_CAPTURE_FAILED") from None

        source = operations.save_capture(
            WorkspaceCapture(
                baseline=base,
                snapshot=receipt,
                helper=identity,
                inventory_hash=after.inventory_hash,
            )
        )
        return RecoveryCheckpoint(
            source=source,
            snapshot_hash=receipt.snapshot_hash,
            file_count=receipt.file_count,
            total_bytes=receipt.total_bytes,
        )
