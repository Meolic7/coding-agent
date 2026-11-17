"""Build an independent rollback request from fresh bounded read-only recovery evidence."""

import asyncio
from pathlib import Path

from coding_harness.applying.recovery import recovery_review_in_worker
from coding_harness.contracts.apply_recovery import ApplyRecoveryReview
from coding_harness.contracts.rollback import (
    RollbackOperationView,
    RollbackPlan,
    changes_from_review,
)
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.sqlite import SQLiteStore


def _persist(state: Path, review: ApplyRecoveryReview, ttl_seconds: int) -> RollbackOperationView:
    reader = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        source, _, control_hash = ApplyOperations(reader).evidence(review.operation_id)
    finally:
        reader.close()
    if control_hash != review.control_evidence_hash:
        raise RollbackRejected("ROLLBACK_SOURCE_CHANGED_BEFORE_PREPARATION")
    try:
        changes = changes_from_review(source, review)
    except ValueError as exc:
        raise RollbackRejected(str(exc)) from None
    plan = RollbackPlan(source=source, review=review, changes=changes)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        return RollbackOperations(store).prepare(plan, ttl_seconds=ttl_seconds)
    finally:
        store.close()


async def prepare_rollback(
    state: Path, source_apply_id: str, project: Path, *, ttl_seconds: int = 900
) -> RollbackOperationView:
    review = await recovery_review_in_worker(state, source_apply_id, project)
    return await asyncio.to_thread(_persist, state, review, ttl_seconds)
