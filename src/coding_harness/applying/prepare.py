"""Prepare an immutable proposal from a fresh trusted read; never consumes approval or writes."""

import asyncio
import os
from pathlib import Path

from coding_harness.applying.project import ApplyReviewRejected
from coding_harness.applying.review import open_review_paths, review_in_worker
from coding_harness.contracts.apply_operation import (
    POSIX_APPLY_WRITER,
    WINDOWS_APPLY_WRITER,
    ApplyOperationView,
    ApplyPlan,
    ApplyWriter,
)
from coding_harness.contracts.apply_review import ApplyReview
from coding_harness.contracts.types import content_hash
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.sqlite import SQLiteStore


def plan_from_review(
    review: ApplyReview, project: Path, *, writer_contract: ApplyWriter = POSIX_APPLY_WRITER
) -> ApplyPlan:
    if review.status != "REVIEWED_NOT_AUTHORIZED" or review.project_identity_hash is None:
        raise ApplyReviewRejected("APPLY_PREPARATION_REQUIRES_NONEMPTY_CONFLICT_FREE_REVIEW")
    modes: dict[str, int | None]
    if writer_contract == WINDOWS_APPLY_WRITER:
        modes = dict.fromkeys(entry.path for entry in review.entries)
    else:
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
        writer_contract=writer_contract,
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


def _persist_plan(state_dir: Path, plan: ApplyPlan, ttl_seconds: int) -> ApplyOperationView:
    store = SQLiteStore(state_dir / "state.sqlite3")
    try:
        return ApplyOperations(store).prepare(plan, ttl_seconds=ttl_seconds)
    finally:
        store.close()


def _prepare(
    state_dir: Path, review: ApplyReview, project: Path, ttl_seconds: int
) -> ApplyOperationView:
    if os.name != "nt":
        return _persist_plan(state_dir, plan_from_review(review, project), ttl_seconds)
    with open_review_paths(state_dir, project) as (control, canonical, native):
        assert native is not None
        if (
            review.project_id != content_hash(str(canonical))
            or review.project_identity_hash != native.identity_hash()
        ):
            raise ApplyReviewRejected("APPLY_PREPARATION_TARGET_CHANGED")
        plan = plan_from_review(review, canonical, writer_contract=WINDOWS_APPLY_WRITER)
        return _persist_plan(control, plan, ttl_seconds)


async def prepare_apply(
    state_dir: Path, run_id: str, project: Path, *, ttl_seconds: int = 900
) -> ApplyOperationView:
    review = await review_in_worker(state_dir, run_id, project)
    return await asyncio.to_thread(_prepare, state_dir, review, project, ttl_seconds)
