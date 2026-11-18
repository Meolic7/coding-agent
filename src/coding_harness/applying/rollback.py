"""Build an independent rollback request from fresh bounded read-only recovery evidence."""

import asyncio
import re
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from coding_harness.applying.project import ApplyReviewRejected
from coding_harness.applying.recovery import recovery_review_in_worker
from coding_harness.applying.review import open_review_paths
from coding_harness.applying.rollback_recovery import rollback_recovery_in_worker
from coding_harness.contracts.apply_recovery import ApplyRecoveryReview, WindowsObservedFile
from coding_harness.contracts.rollback import (
    DecidedRollbackContinuationPlan,
    DecidedRollbackPlan,
    RollbackContinuationPlan,
    RollbackOperationView,
    RollbackPlan,
    changes_from_review,
    continuation_changes,
    continuation_writer_for,
    rollback_writer_for,
)
from coding_harness.contracts.rollback_recovery import RollbackRecoveryReview
from coding_harness.contracts.types import content_hash
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.apply_recovery import ApplyRecoveryDecisions
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.rollback_recovery_decision import (
    RollbackRecoveryDecisionRejected,
    RollbackRecoveryDecisions,
)
from coding_harness.state.sqlite import SQLiteStore


@contextmanager
def _preparation_control(
    state: Path, project: Path, review: ApplyRecoveryReview | RollbackRecoveryReview
) -> Iterator[Path]:
    with ExitStack() as pins:
        if isinstance(review.entries[0].current, WindowsObservedFile):
            try:
                state, canonical, native = pins.enter_context(open_review_paths(state, project))
                if native is None:
                    raise RollbackRejected("ROLLBACK_WRITER_PLATFORM_UNSUPPORTED")
                if (
                    content_hash(str(canonical)) != review.project_id
                    or native.identity_hash() != review.project_identity_hash
                ):
                    raise RollbackRejected("ROLLBACK_PREPARATION_TARGET_CHANGED")
            except ApplyReviewRejected as exc:
                raise RollbackRejected(str(exc)) from None
        yield state


def _persist(
    state: Path,
    project: Path,
    review: ApplyRecoveryReview,
    ttl_seconds: int,
    recovery_decision_id: str | None = None,
) -> RollbackOperationView:
    with _preparation_control(state, project, review) as state:
        with closing(SQLiteStore.read_only(state / "state.sqlite3")) as reader, reader.snapshot():
            source, _, control_hash = ApplyOperations(reader).evidence(review.operation_id)
            decision = None
            if recovery_decision_id is not None:
                decision = ApplyRecoveryDecisions(reader).find(review.operation_id)
                if decision is None or decision.decision_id != recovery_decision_id:
                    raise RollbackRejected("ROLLBACK_RECOVERY_DECISION_NOT_FOUND")
        if control_hash != review.control_evidence_hash:
            raise RollbackRejected("ROLLBACK_SOURCE_CHANGED_BEFORE_PREPARATION")
        try:
            changes = changes_from_review(source, review, decision)
        except ValueError as exc:
            raise RollbackRejected(str(exc)) from None
        writer = rollback_writer_for(source)
        plan = (
            DecidedRollbackPlan(
                writer_contract=writer,
                source=source,
                review=review,
                changes=changes,
                decision=decision,
            )
            if decision is not None
            else RollbackPlan(writer_contract=writer, source=source, review=review, changes=changes)
        )
        with closing(SQLiteStore(state / "state.sqlite3")) as store:
            return RollbackOperations(store).prepare(plan, ttl_seconds=ttl_seconds)


async def prepare_rollback(
    state: Path,
    source_apply_id: str,
    project: Path,
    *,
    ttl_seconds: int = 900,
    recovery_decision_id: str | None = None,
) -> RollbackOperationView:
    if (
        recovery_decision_id is not None
        and re.fullmatch(r"apply_recovery_[a-f0-9]{32}", recovery_decision_id) is None
    ):
        raise RollbackRejected("ROLLBACK_RECOVERY_DECISION_ID_INVALID")
    review = await recovery_review_in_worker(state, source_apply_id, project)
    return await asyncio.to_thread(
        _persist, state, project, review, ttl_seconds, recovery_decision_id
    )


def _persist_continuation(
    state: Path,
    project: Path,
    review: RollbackRecoveryReview,
    ttl_seconds: int,
    recovery_decision_id: str | None = None,
) -> RollbackOperationView:
    with _preparation_control(state, project, review) as state:
        with closing(SQLiteStore.read_only(state / "state.sqlite3")) as reader, reader.snapshot():
            parent, journal, digest, matches = RollbackOperations(reader).recovery_evidence(
                review.rollback_id
            )
            decision = None
            if recovery_decision_id is not None:
                try:
                    decision = RollbackRecoveryDecisions(reader)._find(parent, journal, digest)
                except RollbackRecoveryDecisionRejected as exc:
                    raise RollbackRejected(str(exc)) from None
                if decision is None or decision.decision_id != recovery_decision_id:
                    raise RollbackRejected("ROLLBACK_CONTINUATION_DECISION_NOT_FOUND")
        if digest != review.control_evidence_hash or not matches:
            raise RollbackRejected("ROLLBACK_CONTINUATION_PARENT_CHANGED")
        try:
            changes = continuation_changes(parent.plan, review, decision)
        except ValueError as exc:
            raise RollbackRejected(str(exc)) from None
        writer = continuation_writer_for(parent.plan)
        plan = (
            DecidedRollbackContinuationPlan(
                writer_contract=writer,
                parent_plan=parent.plan,
                review=review,
                changes=changes,
                decision=decision,
            )
            if decision is not None
            else RollbackContinuationPlan(
                writer_contract=writer, parent_plan=parent.plan, review=review, changes=changes
            )
        )
        with closing(SQLiteStore(state / "state.sqlite3")) as store:
            return RollbackOperations(store).prepare(plan, ttl_seconds=ttl_seconds)


async def prepare_rollback_continuation(
    state: Path,
    parent_id: str,
    project: Path,
    *,
    ttl_seconds: int = 900,
    recovery_decision_id: str | None = None,
) -> RollbackOperationView:
    if (
        recovery_decision_id is not None
        and re.fullmatch(r"rollback_recovery_[a-f0-9]{32}", recovery_decision_id) is None
    ):
        raise RollbackRejected("ROLLBACK_CONTINUATION_DECISION_ID_INVALID")
    review = await rollback_recovery_in_worker(state, parent_id, project)
    return await asyncio.to_thread(
        _persist_continuation, state, project, review, ttl_seconds, recovery_decision_id
    )
