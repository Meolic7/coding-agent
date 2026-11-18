"""Review retained slots with trusted readers and request separate cleanup approval."""

import asyncio
import re
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Literal

from coding_harness.applying.recovery import recovery_review_in_worker
from coding_harness.applying.review import open_review_paths
from coding_harness.applying.rollback_recovery import rollback_recovery_in_worker
from coding_harness.contracts.apply_operation import ApplyOperation
from coding_harness.contracts.apply_recovery import (
    ApplyRecoveryReview,
    RecoveryFileObservation,
    WindowsObservedFile,
)
from coding_harness.contracts.rollback_recovery import RollbackRecoveryReview
from coding_harness.contracts.types import content_hash
from coding_harness.contracts.version_cleanup import (
    OPERATION_ID_PATTERN,
    RetainedVersion,
    VersionCleanupPlan,
    VersionCleanupReview,
    VersionCleanupView,
)
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.version_cleanup import (
    CleanupControl,
    VersionCleanupOperations,
    VersionCleanupRejected,
)


def _retained_version(
    control: CleanupControl, index: int, path: str, slot: str, observed: RecoveryFileObservation
) -> RetainedVersion:
    references = sorted(set(control.references.get(slot, [])))
    status: Literal["ELIGIBLE", "MISSING", "VERSION_CHANGED", "RECOVERY_REQUIRED", "IN_USE"]
    if observed.content_hash is None:
        status = "MISSING"
    elif not control.ready:
        status = "RECOVERY_REQUIRED"
    elif not control.matches_version(index, observed):
        status = "VERSION_CHANGED"
    elif references:
        status = "IN_USE"
    else:
        status = "ELIGIBLE"
    return RetainedVersion(
        index=index,
        project_path=path,
        slot_path=slot,
        version=observed,
        status=status,
        referenced_by=references,
    )


def _assemble(
    state: Path, proof: ApplyRecoveryReview | RollbackRecoveryReview
) -> VersionCleanupReview:
    operation_id = (
        proof.operation_id if isinstance(proof, ApplyRecoveryReview) else proof.rollback_id
    )
    proof_identity = (
        proof.operation_identity_hash
        if isinstance(proof, ApplyRecoveryReview)
        else proof.rollback_identity_hash
    )
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        control = VersionCleanupOperations(store).control(operation_id)
    operation, source = control.operation, control.source.plan
    if (
        isinstance(operation, ApplyOperation) != isinstance(proof, ApplyRecoveryReview)
        or operation.identity_hash != proof_identity
        or control.evidence_hash != proof.control_evidence_hash
        or source.project_id != proof.project_id
        or source.project_identity_hash != proof.project_identity_hash
    ):
        raise VersionCleanupRejected("VERSION_CLEANUP_OBSERVATION_CHANGED")
    versions = []
    if isinstance(proof, ApplyRecoveryReview):
        for entry in proof.entries:
            if entry.retained_path is not None and entry.retained is not None:
                versions.append(
                    _retained_version(
                        control, entry.index, entry.path, entry.retained_path, entry.retained
                    )
                )
    else:
        for result in proof.entries:
            if (
                result.rollback_index is not None
                and result.counter_path is not None
                and result.counter is not None
            ):
                versions.append(
                    _retained_version(
                        control,
                        result.rollback_index,
                        result.path,
                        result.counter_path,
                        result.counter,
                    )
                )
    review = VersionCleanupReview(
        operation_id=operation_id,
        source_run_id=source.source_run_id,
        operation_identity_hash=proof_identity,
        operation_status=operation.status,
        project_root_ref=source.project_root_ref,
        project_id=source.project_id,
        project_identity_hash=source.project_identity_hash,
        control_evidence_hash=control.evidence_hash,
        versions=versions,
    )
    if len(review.model_dump_json().encode()) > 1024 * 1024:
        raise VersionCleanupRejected("VERSION_CLEANUP_REVIEW_SIZE_LIMIT")
    return review


async def review_version_cleanup(
    state: Path, operation_id: str, project: Path
) -> VersionCleanupReview:
    if re.fullmatch(OPERATION_ID_PATTERN, operation_id) is None:
        raise VersionCleanupRejected("VERSION_CLEANUP_SOURCE_ID_INVALID")
    proof = (
        await recovery_review_in_worker(state, operation_id, project)
        if operation_id.startswith("apply_")
        else await rollback_recovery_in_worker(state, operation_id, project)
    )
    return await asyncio.to_thread(_assemble, state, proof)


def _persist(
    state: Path, project: Path, plan: VersionCleanupPlan, ttl_seconds: int
) -> VersionCleanupView:
    with ExitStack() as pins:
        if isinstance(plan.version.version, WindowsObservedFile):
            state, canonical, native = pins.enter_context(open_review_paths(state, project))
            if native is None or (
                content_hash(str(canonical)) != plan.review.project_id
                or native.identity_hash() != plan.review.project_identity_hash
            ):
                raise VersionCleanupRejected("VERSION_CLEANUP_OBSERVATION_CHANGED")
        with closing(SQLiteStore(state / "state.sqlite3")) as store:
            return VersionCleanupOperations(store).prepare(plan, ttl_seconds=ttl_seconds)


async def prepare_version_cleanup(
    state: Path,
    operation_id: str,
    project: Path,
    index: int,
    review_hash: str,
    *,
    ttl_seconds: int = 900,
) -> VersionCleanupView:
    if re.fullmatch(r"[a-f0-9]{64}", review_hash) is None:
        raise VersionCleanupRejected("VERSION_CLEANUP_REVIEW_HASH_INVALID")
    review = await review_version_cleanup(state, operation_id, project)
    if review.review_hash != review_hash:
        raise VersionCleanupRejected("VERSION_CLEANUP_OBSERVATION_CHANGED")
    if not any(item.index == index and item.status == "ELIGIBLE" for item in review.versions):
        raise VersionCleanupRejected("VERSION_CLEANUP_VERSION_NOT_ELIGIBLE")
    return await asyncio.to_thread(
        _persist, state, project, VersionCleanupPlan(review=review, index=index), ttl_seconds
    )


def inspect_version_cleanup(state: Path, run_id: str, cleanup_id: str) -> VersionCleanupView:
    if not (state / "state.sqlite3").is_file():
        raise KeyError(cleanup_id)
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        return VersionCleanupOperations(store).view(run_id, cleanup_id)
