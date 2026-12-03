"""Finish from durable exported bytes using bounded local verification."""

import hashlib
import re
from pathlib import Path

from coding_harness.contracts.types import DeliveryCheck, RunSummary
from coding_harness.evaluation.files import EvaluationDirectory, parse_control_json
from coding_harness.runtime.run_setup import RunSetup, load_setup
from coding_harness.runtime.run_summary import completed_summary
from coding_harness.runtime.workspace_jobs import run_job
from coding_harness.runtime.workspaces import WorkspaceError
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.locks import run_lock
from coding_harness.state.recovered_runs import RecoveredRun, RecoveredRunRejected, RecoveredRuns
from coding_harness.state.sqlite import SQLiteStore


def _verify_summary(directory: EvaluationDirectory, run_id: str, ref: str, expected: bytes) -> None:
    try:
        raw = directory.read_relative(ref, len(expected))
        metadata = parse_control_json(directory.read_relative(f"{ref}.json", 1024))
        if raw != expected or metadata != {
            "artifact_id": ref,
            "run_id": run_id,
            "kind": "run-summary",
            "size": len(expected),
            "content_hash": hashlib.sha256(expected).hexdigest(),
        }:
            raise ValueError("Summary mismatch")
    except (OSError, ValueError):
        raise RecoveredRunRejected("RECOVERY_FROZEN_SUMMARY_INVALID") from None


async def finish_recovered_export(
    state_dir: Path, store: SQLiteStore, setup: RunSetup, plan: RecoveredRun
) -> RunSummary:
    run_id = plan.run.run_id
    frozen = plan.frozen
    if frozen is None or setup.run_id != run_id or setup.image_id != frozen.image_id:
        raise RecoveredRunRejected("RECOVERY_FROZEN_EXPORT_AUDIT_MISMATCH")
    operations = RecoveredRuns(store, setup.model_profile)
    with run_lock(state_dir / "locks", run_id):
        if (
            operations.inspect(run_id, plan.observation_hash) != plan
            or load_setup(store, state_dir, run_id) != setup
        ):
            raise RecoveredRunRejected("RECOVERY_STATE_CHANGED")
        root = state_dir / "runs" / run_id
        try:
            receipt = (await run_job("verify-export", root)).get("export")
        except (OSError, TimeoutError, WorkspaceError):
            raise RecoveredRunRejected("RECOVERY_FROZEN_EXPORT_INVALID") from None
        if not isinstance(receipt, dict) or (
            receipt.get("snapshot_id") != frozen.snapshot_id
            or receipt.get("project_id") != setup.project_id
            or receipt.get("manifest_hash") != frozen.manifest_hash
            or receipt.get("changeset_hash") != frozen.changeset_hash
            or not isinstance(patch_hash := receipt.get("patch_hash"), str)
            or re.fullmatch(r"[a-f0-9]{64}", patch_hash) is None
        ):
            raise RecoveredRunRejected("RECOVERY_FROZEN_EXPORT_INVALID")
        if operations.inspect(run_id, plan.observation_hash) != plan:
            raise RecoveredRunRejected("RECOVERY_STATE_CHANGED")
        final = store.messages(run_id)[-1]
        body = completed_summary(
            store, plan.run, final.content, setup.image_id, frozen.changeset_hash
        )
        summary_ref = frozen.summary_artifact_id
        with EvaluationDirectory(state_dir / run_id / "artifacts") as directory:
            if summary_ref is None:
                summary_ref = LocalArtifacts(state_dir, run_id).save("run-summary", body)
            _verify_summary(directory, run_id, summary_ref, body)
        run = operations.finish_frozen(plan, summary_ref, patch_hash)
        return RunSummary(
            run=run,
            usage=store.usages(run_id),
            messages=store.messages(run_id),
            attempts=store.attempts(run_id),
            model_requests=store.model_requests(run_id),
            delivery_check=DeliveryCheck.from_events(store.events(run_id)),
            verification="NOT_GRADED",
        )
