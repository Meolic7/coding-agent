"""Prepare an immutable proposal from a fresh trusted read; never consumes approval or writes."""

import asyncio
import os
from pathlib import Path

from coding_harness.applying.project import ApplyReviewRejected
from coding_harness.applying.review import review_in_worker
from coding_harness.contracts.apply_operation import ApplyOperationView, ApplyPlan
from coding_harness.contracts.apply_review import ApplyReview
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.sqlite import SQLiteStore


def plan_from_review(review: ApplyReview, project: Path) -> ApplyPlan:
    if review.status != "REVIEWED_NOT_AUTHORIZED" or review.project_identity_hash is None:
        raise ApplyReviewRejected("APPLY_PREPARATION_REQUIRES_NONEMPTY_CONFLICT_FREE_REVIEW")
    modes = {
        entry.path: None
        if entry.new_hash is None
        else entry.current_mode
        if entry.current_hash is not None
        else 0o700
        if entry.result_executable
        else 0o600
        for entry in review.entries
    }
    return ApplyPlan(
        source_run_id=review.run_id,
        project_root_ref=str(project.absolute()),
        project_id=review.project_id,
        project_identity_hash=review.project_identity_hash,
        source_evidence_hash=review.source_evidence_hash,
        snapshot_id=review.snapshot_id,
        baseline_manifest_hash=review.baseline_manifest_hash,
        changeset_hash=review.changeset_hash,
        entries=review.entries,
        target_modes=modes,
    )


def _persist(
    state_dir: Path, review: ApplyReview, project: Path, ttl_seconds: int
) -> ApplyOperationView:
    plan = plan_from_review(review, project)
    store = SQLiteStore(state_dir / "state.sqlite3")
    try:
        return ApplyOperations(store).prepare(plan, ttl_seconds=ttl_seconds)
    finally:
        store.close()


async def prepare_apply(
    state_dir: Path, run_id: str, project: Path, *, ttl_seconds: int = 900
) -> ApplyOperationView:
    if os.name == "nt":
        raise ApplyReviewRejected("APPLY_PREPARATION_PLATFORM_UNSUPPORTED")
    review = await review_in_worker(state_dir, run_id, project)
    return await asyncio.to_thread(_persist, state_dir, review, project, ttl_seconds)
