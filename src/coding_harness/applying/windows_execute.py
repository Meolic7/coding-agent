"""Journaled create and delete effects using local Windows handles."""

import hashlib
from contextlib import ExitStack
from pathlib import Path

from coding_harness.applying.review import inspect_apply
from coding_harness.applying.windows_project import (
    WindowsObservation,
    WindowsProjectReader,
    windows_identity,
    windows_observed_file,
)
from coding_harness.contracts.apply_operation import (
    ApplyFileProgress,
    ApplyOperation,
    ApplyPlanType,
    ResumedApplyPlan,
)
from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.windows_files import WindowsVersion
from coding_harness.runtime.workspaces import _newline
from coding_harness.state.apply import ApplyOperationRejected, ApplyOperations


def _stamp(observation: WindowsObservation) -> tuple[str, WindowsVersion | None, str | None, int]:
    if observation.parent_version is None:
        raise ApplyOperationRejected("APPLY_TARGET_PARENT_MISSING")
    return (
        windows_identity(observation.parent_version),
        observation.version,
        observation.digest,
        observation.size,
    )


def _check_resume_path(
    plan: ApplyPlanType,
    index: int,
    reader: WindowsProjectReader,
    current: WindowsObservation,
    *,
    unchanged: bool,
) -> None:
    if not isinstance(plan, ResumedApplyPlan):
        return
    prior = plan.recovery.entries[index]
    if (
        _stamp(current)[0] != prior.parent_identity_hash
        or unchanged
        and windows_observed_file(current) != prior.current
    ):
        raise ApplyOperationRejected("APPLY_RESUME_OBSERVATION_CHANGED")
    if prior.retained_path is not None:
        with reader.observe(prior.retained_path, verify_on_exit=True) as retained:
            if windows_observed_file(retained) != prior.retained:
                raise ApplyOperationRejected("APPLY_RESUME_RETAINED_CHANGED")


def perform_windows(
    state: Path,
    operation: ApplyOperation,
    operations: ApplyOperations,
    reader: WindowsProjectReader,
) -> None:
    plan, key = operation.plan, operation.operation_id
    files = reader.files
    observed = []
    for index, entry in enumerate(plan.entries):
        with reader.observe(entry.path) as item:
            if (item.digest, item.size) != (entry.current_hash, entry.current_size):
                raise ApplyOperationRejected("APPLY_PRECONDITION_CHANGED")
            _check_resume_path(plan, index, reader, item, unchanged=True)
            observed.append(_stamp(item))

    with (
        ExitStack() as slots,
        EvaluationDirectory(state / "runs" / plan.source_run_id / "changes/blobs") as blobs,
    ):
        operations.begin(key)
        private: dict[str, int] = {}
        for index, entry in enumerate(plan.entries):
            if operations.cancel_at_boundary(key):
                return
            slot_path = operation.slot_path(index)
            slot_name = f"{index:04d}.original"
            walk = WindowsProjectReader(files, reader.root)
            with walk.observe(entry.path, move=slot_path is not None) as target:
                current = _stamp(target)
                if current != observed[index]:
                    raise ApplyOperationRejected("APPLY_PRECONDITION_CHANGED")
                _check_resume_path(plan, index, walk, target, unchanged=True)
                parent_id = current[0]
                operations.file_intent(
                    key,
                    ApplyFileProgress(
                        index=index,
                        path=entry.path,
                        expected_hash=entry.current_hash,
                        result_hash=entry.new_hash,
                        slot_path=slot_path,
                        parent_identity_hash=parent_id,
                    ),
                )
                if slot_path is None:
                    operations.file_completed(key, "SKIPPED")
                    continue
                assert target.parent is not None
                if entry.operation == "create" and entry.new_hash is not None:
                    data = blobs.read(entry.new_hash, WorkspaceLimits().max_file_bytes)
                    if (
                        hashlib.sha256(data).hexdigest() != entry.new_hash
                        or _newline(data) == "BINARY"
                    ):
                        raise ApplyOperationRejected("APPLY_CANDIDATE_CHANGED")
                    try:
                        files.write_new(target.parent, target.name, data)
                    except FileExistsError:
                        raise ApplyOperationRejected("APPLY_TARGET_NAME_COLLISION") from None
                elif entry.operation == "delete" and target.version is not None:
                    assert target.handle is not None
                    slot = private.get(parent_id)
                    if slot is None:
                        namespace = slots.enter_context(
                            files.directory(target.parent, ".harness", create=True, exist_ok=True)
                        )
                        slot = slots.enter_context(files.directory(namespace, key, create=True))
                        private[parent_id] = slot
                    files.move_file(target.parent, target.handle, target.version, slot, slot_name)
                    retained = files.version(target.handle)
                    if (
                        windows_identity(retained) != windows_identity(target.version)
                        or retained.links != 1
                        or retained.size != target.size
                    ):
                        raise ApplyOperationRejected("APPLY_DISPLACED_FILE_CONFLICT")
                else:
                    raise ApplyOperationRejected("APPLY_WINDOWS_ATOMIC_REPLACE_UNSUPPORTED")
            after = WindowsProjectReader(files, reader.root)
            with after.observe(entry.path) as result:
                if _stamp(result)[0] != parent_id or result.digest != entry.new_hash:
                    raise ApplyOperationRejected("APPLY_POSTCONDITION_CHANGED")
            operations.file_completed(key, "APPLIED")

        if operations.cancel_at_boundary(key):
            return
        if isinstance(plan, ResumedApplyPlan):
            scanned = WindowsProjectReader(files, reader.root)
            for index, entry in enumerate(plan.entries):
                with scanned.observe(entry.path, verify_on_exit=True) as item:
                    _check_resume_path(
                        plan, index, scanned, item, unchanged=operation.slot_path(index) is None
                    )
        final = inspect_apply(state, plan.source_run_id, Path(plan.project_root_ref))
        if (
            final.project_identity_hash != plan.project_identity_hash
            or final.source_evidence_hash != plan.source_evidence_hash
            or any(e.status != "ALREADY_RESULT_AT_REVIEW" for e in final.entries)
        ):
            raise ApplyOperationRejected("APPLY_FINAL_STATE_CHANGED")
        operations.finish(key, "APPLIED")
