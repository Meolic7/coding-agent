"""Prepare an immutable proposal from a fresh trusted read; never consumes approval or writes."""

import asyncio
import os
import re
from contextlib import ExitStack
from pathlib import Path

from pydantic import ValidationError

from coding_harness.applying.project import ApplyReviewRejected
from coding_harness.applying.recovery import recovery_review_in_worker
from coding_harness.applying.recovery_decision import read_decision
from coding_harness.applying.review import open_review_paths, review_in_worker
from coding_harness.contracts.apply_operation import (
    POSIX_APPLY_WRITER,
    WINDOWS_APPLY_WRITER,
    WINDOWS_ATOMIC_APPLY_WRITER,
    ApplyOperationView,
    ApplyPlan,
    ApplyPlanType,
    ApplyWriter,
    ResumedApplyPlan,
)
from coding_harness.contracts.apply_recovery import ApplyRecoveryDecision, ApplyRecoveryReview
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
    if writer_contract != POSIX_APPLY_WRITER:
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


def _persist_plan(state_dir: Path, plan: ApplyPlanType, ttl_seconds: int) -> ApplyOperationView:
    store = SQLiteStore(state_dir / "state.sqlite3")
    try:
        return ApplyOperations(store).prepare(plan, ttl_seconds=ttl_seconds)
    finally:
        store.close()


def _prepare(
    state_dir: Path,
    review: ApplyReview,
    project: Path,
    ttl_seconds: int,
    resume: tuple[ApplyRecoveryReview, ApplyRecoveryDecision] | None = None,
) -> ApplyOperationView:
    with ExitStack() as pins:
        writer: ApplyWriter = POSIX_APPLY_WRITER
        if os.name == "nt":
            state_dir, project, native = pins.enter_context(open_review_paths(state_dir, project))
            assert native is not None
            if (
                review.project_id != content_hash(str(project))
                or review.project_identity_hash != native.identity_hash()
            ):
                raise ApplyReviewRejected("APPLY_PREPARATION_TARGET_CHANGED")
            writer = (
                WINDOWS_ATOMIC_APPLY_WRITER
                if any(
                    e.operation == "update" and e.current_hash != e.new_hash for e in review.entries
                )
                else WINDOWS_APPLY_WRITER
            )
        plan: ApplyPlanType = plan_from_review(review, project, writer_contract=writer)
        if resume is not None:
            recovery, decision = resume
            if all(
                (entry.current_hash, entry.current_mode)
                == (entry.new_hash, plan.target_modes[entry.path])
                for entry in plan.entries
            ):
                raise ApplyReviewRejected("APPLY_RESUME_NO_REMAINING_CHANGES")
            try:
                plan = ResumedApplyPlan.model_validate(
                    {
                        **plan.model_dump(exclude={"schema_version"}),
                        "recovery": recovery,
                        "decision": decision,
                    }
                )
            except ValidationError:
                raise ApplyReviewRejected("APPLY_RESUME_SCOPE_CHANGED") from None
        return _persist_plan(state_dir, plan, ttl_seconds)


async def prepare_apply(
    state_dir: Path, run_id: str, project: Path, *, ttl_seconds: int = 900
) -> ApplyOperationView:
    review = await review_in_worker(state_dir, run_id, project)
    return await asyncio.to_thread(_prepare, state_dir, review, project, ttl_seconds)


async def prepare_apply_resume(
    state_dir: Path, operation_id: str, project: Path, decision_id: str, *, ttl_seconds: int = 900
) -> ApplyOperationView:
    if re.fullmatch(r"apply_recovery_[a-f0-9]{32}", decision_id) is None:
        raise ApplyReviewRejected("APPLY_RECOVERY_DECISION_ID_INVALID")
    decision = await asyncio.to_thread(read_decision, state_dir, operation_id)
    if decision is None or decision.decision_id != decision_id:
        raise ApplyReviewRejected("APPLY_RECOVERY_DECISION_NOT_FOUND")
    recovery = await recovery_review_in_worker(state_dir, operation_id, project)
    if recovery.decision_evidence_hash != decision.decision_evidence_hash:
        raise ApplyReviewRejected("APPLY_RESUME_DECISION_EVIDENCE_CHANGED")
    review = await review_in_worker(state_dir, decision.source_run_id, project)
    return await asyncio.to_thread(
        _prepare, state_dir, review, project, ttl_seconds, (recovery, decision)
    )
