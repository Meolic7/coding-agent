"""Journaled writes using local Windows handles and atomic replacement."""

import hashlib
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from coding_harness.applying.review import inspect_apply
from coding_harness.applying.windows_project import (
    WindowsObservation,
    WindowsProjectReader,
    windows_identity,
    windows_observed_file,
)
from coding_harness.contracts.apply_operation import (
    WINDOWS_ATOMIC_APPLY_WRITER,
    ApplyFileProgress,
    ApplyOperation,
    ApplyPlanType,
    ResumedApplyPlan,
)
from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.windows_atomic import (
    WindowsAtomicReplace,
    WindowsReplaceConflict,
    WindowsReplaceSource,
    WindowsReplaceUnsupported,
)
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


def _replace_file(
    atomic: WindowsAtomicReplace,
    reader: WindowsProjectReader,
    target: WindowsObservation,
    slot: int,
    index: int,
    data: bytes,
    digest: str,
) -> tuple[WindowsVersion, WindowsVersion]:
    assert target.parent is not None and target.version is not None and target.digest is not None
    candidate = f"{index:04d}.candidate"
    files = reader.files
    try:
        files.write_new(slot, candidate, data)
        with files.child(slot, candidate, directory=False) as handle:
            staged = files.version(handle)
            if reader.digest_file(handle, staged) != (digest, len(data)):
                raise ApplyOperationRejected("APPLY_CANDIDATE_CHANGED")
        return atomic.exchange(
            WindowsReplaceSource(target.parent, target.name, target.version, target.digest),
            WindowsReplaceSource(slot, candidate, staged, digest),
            slot,
            f"{index:04d}.original",
        )
    except FileExistsError:
        raise ApplyOperationRejected("APPLY_TARGET_NAME_COLLISION") from None
    except (WindowsReplaceConflict, WindowsReplaceUnsupported) as exc:
        raise ApplyOperationRejected(str(exc)) from None


def perform_windows(
    state: Path,
    operation: ApplyOperation,
    operations: ApplyOperations,
    reader: WindowsProjectReader,
) -> None:
    plan, key = operation.plan, operation.operation_id
    files = reader.files
    atomic = None
    if plan.writer_contract == WINDOWS_ATOMIC_APPLY_WRITER:
        try:
            atomic = WindowsAtomicReplace(files)
            atomic.require(reader.root)
        except WindowsReplaceUnsupported:
            raise ApplyOperationRejected("APPLY_WINDOWS_ATOMIC_REPLACE_UNSUPPORTED") from None
    observed: list[tuple[str, WindowsVersion | None, str | None, int] | None] = []
    missing_parents = {}
    for index, entry in enumerate(plan.entries):
        with reader.observe(entry.path) as item:
            if (item.digest, item.size) != (entry.current_hash, entry.current_size):
                raise ApplyOperationRejected("APPLY_PRECONDITION_CHANGED")
            _check_resume_path(plan, index, reader, item, unchanged=True)
            if (
                item.missing_directory
                and entry.operation == "create"
                and entry.current_hash is None
            ):
                missing_parents[entry.path.rpartition("/")[0]] = item.missing_directory
                observed.append(None)
            else:
                observed.append(_stamp(item))

    with (
        ExitStack() as slots,
        EvaluationDirectory(state / "runs" / plan.source_run_id / "changes/blobs") as blobs,
    ):
        operations.begin(key)
        # Create each missing component exclusively, relative to a verified, pinned parent.
        # Share these handles across siblings and keep them pinned through the final review.
        directories = {}
        for parent_path, (first_missing, ancestor_id) in missing_parents.items():
            if operations.cancel_at_boundary(key):
                return
            if first_missing not in directories:
                probe = WindowsProjectReader(files, reader.root)
                anchor = slots.enter_context(probe.observe(first_missing))
                if (
                    anchor.parent_version is None
                    or anchor.parent is None
                    or anchor.version is not None
                    or windows_identity(anchor.parent_version) != ancestor_id
                ):
                    raise ApplyOperationRejected("APPLY_PRECONDITION_CHANGED")
                directories[first_missing] = slots.enter_context(
                    files.directory(anchor.parent, anchor.name, create=True)
                )
            path = first_missing
            for component in parent_path.split("/")[len(first_missing.split("/")) :]:
                child_path = f"{path}/{component}"
                if child_path not in directories:
                    directories[child_path] = slots.enter_context(
                        files.directory(directories[path], component, create=True)
                    )
                path = child_path
        private: dict[str, int] = {}
        for index, entry in enumerate(plan.entries):
            if operations.cancel_at_boundary(key):
                return
            slot_path = operation.slot_path(index)
            slot_name = f"{index:04d}.original"
            updating = slot_path is not None and entry.operation == "update"
            walk = WindowsProjectReader(files, reader.root)
            moved = None
            with walk.observe(
                entry.path, move=slot_path is not None and not updating, pin_file=not updating
            ) as target:
                current = _stamp(target)
                expected = observed[index]
                if expected is None:
                    parent_handle = directories[entry.path.rpartition("/")[0]]
                    expected = (windows_identity(files.version(parent_handle)), None, None, 0)
                if current != expected:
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
                data = None
                if entry.new_hash is not None:
                    data = blobs.read(entry.new_hash, WorkspaceLimits().max_file_bytes)
                    if (
                        hashlib.sha256(data).hexdigest() != entry.new_hash
                        or _newline(data) == "BINARY"
                    ):
                        raise ApplyOperationRejected("APPLY_CANDIDATE_CHANGED")
                if entry.operation == "create":
                    assert data is not None
                    try:
                        files.write_new(target.parent, target.name, data)
                    except FileExistsError:
                        raise ApplyOperationRejected("APPLY_TARGET_NAME_COLLISION") from None
                else:
                    slot = private.get(parent_id)
                    if slot is None:
                        namespace = slots.enter_context(
                            files.directory(target.parent, ".harness", create=True, exist_ok=True)
                        )
                        slot = slots.enter_context(files.directory(namespace, key, create=True))
                        private[parent_id] = slot
                    if updating:
                        assert (
                            atomic is not None and entry.new_hash is not None and data is not None
                        )
                        moved = _replace_file(
                            atomic, walk, target, slot, index, data, entry.new_hash
                        )
                    else:
                        assert target.handle is not None and target.version is not None
                        files.move_file(
                            target.parent, target.handle, target.version, slot, slot_name
                        )
                        retained_version = files.version(target.handle)
                        if (
                            windows_identity(retained_version) != windows_identity(target.version)
                            or retained_version.links != 1
                            or retained_version.size != target.size
                        ):
                            raise ApplyOperationRejected("APPLY_DISPLACED_FILE_CONFLICT")
            after = WindowsProjectReader(files, reader.root)
            with after.observe(entry.path) as result:
                if _stamp(result)[0] != parent_id or result.digest != entry.new_hash:
                    raise ApplyOperationRejected("APPLY_POSTCONDITION_CHANGED")
                if moved is not None:
                    assert slot_path is not None
                    installed, displaced = moved
                    with after.observe(slot_path, verify_on_exit=True) as retained:
                        if (
                            result.version is None
                            or retained.version is None
                            or replace(result.version, changed=installed.changed) != installed
                            or replace(retained.version, changed=displaced.changed) != displaced
                            or retained.digest != entry.current_hash
                        ):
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
