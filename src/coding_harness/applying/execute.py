"""Explicit host apply, isolated from model tools and journaled before every file effect."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from contextlib import ExitStack
from pathlib import Path, PurePosixPath

from filelock import FileLock, Timeout

from coding_harness.applying.filesystem import (
    Observation,
    Parent,
    PrivateSlots,
    observe,
    open_parent,
    stage,
)
from coding_harness.applying.native import AtomicRename, lock_project
from coding_harness.applying.prepare import plan_from_review
from coding_harness.applying.project import identity
from coding_harness.applying.recovery import (
    ApplyRecoveryRejected,
    inspect_recovery,
    observed_file,
    retained_observation,
)
from coding_harness.applying.review import inspect_apply, open_review_paths
from coding_harness.applying.windows_execute import perform_windows
from coding_harness.contracts.apply_operation import (
    POSIX_APPLY_WRITER,
    ApplyFileProgress,
    ApplyOperation,
    ApplyOperationView,
    ApplyPlanType,
    ResumedApplyPlan,
)
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.types import content_hash
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.docker_client import BoundedProcess
from coding_harness.state.apply import ApplyOperationRejected, ApplyOperations, require_apply_writer
from coding_harness.state.sqlite import SQLiteStore


def operation_lock(state: Path, operation_id: str) -> FileLock:
    if re.fullmatch(r"apply_[a-f0-9]{32}", operation_id) is None:
        raise ApplyOperationRejected("APPLY_OPERATION_ID_INVALID")
    directory = state / "locks" / "apply"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return FileLock(directory / (operation_id + ".lock"), timeout=0)


def settle_after_exit(state: Path, operation_id: str) -> None:
    """Only a free controller lock can settle a process that has already exited/reaped."""
    if not (state / "state.sqlite3").is_file():
        return
    with operation_lock(state, operation_id):
        store = SQLiteStore(state / "state.sqlite3")
        try:
            operations = ApplyOperations(store)
            current = operations.record(operation_id)
            if current.status == "APPLYING":
                if current.cancel_requested and not any(
                    f.state == "INTENT" for f in operations.journal(current)
                ):
                    operations.finish(operation_id, "CANCELLED", "APPLY_CANCEL_CONFIRMED")
                else:
                    operations.finish(operation_id, "APPLY_INCOMPLETE", "APPLY_CONTROLLER_EXITED")
        finally:
            store.close()


def _check_resume_path(
    plan: ApplyPlanType, index: int, parent: Parent, current: Observation, *, unchanged: bool
) -> None:
    if not isinstance(plan, ResumedApplyPlan):
        return
    prior = plan.recovery.entries[index]
    if (
        content_hash(json.dumps(identity(os.fstat(parent.descriptor))))
        != prior.parent_identity_hash
        or unchanged
        and observed_file(current) != prior.current
    ):
        raise ApplyOperationRejected("APPLY_RESUME_OBSERVATION_CHANGED")
    if (
        prior.retained_path is not None
        and observed_file(retained_observation(parent, plan.recovery.operation_id, index))
        != prior.retained
    ):
        raise ApplyOperationRejected("APPLY_RESUME_RETAINED_CHANGED")


def _perform(
    state: Path,
    operation: ApplyOperation,
    operations: ApplyOperations,
    root: int,
    atomic: AtomicRename,
) -> None:
    if sys.platform == "win32":
        raise ApplyOperationRejected("APPLY_ATOMIC_PLATFORM_UNSUPPORTED")
    plan = operation.plan
    project = Path(plan.project_root_ref)
    observed: list[tuple[tuple[int, int], Observation]] = []
    # Read all current affected paths before consuming approval or creating private slots.
    for index, entry in enumerate(plan.entries):
        with open_parent(root, project, plan.project_identity_hash, entry.path) as parent:
            item = observe(parent.descriptor, parent.leaf)
            if (item.digest, item.mode) != (entry.current_hash, entry.current_mode):
                raise ApplyOperationRejected("APPLY_PRECONDITION_CHANGED")
            _check_resume_path(plan, index, parent, item, unchanged=True)
            metadata = os.fstat(parent.descriptor)
            observed.append(((metadata.st_dev, metadata.st_ino), item))
    operations.begin(operation.operation_id)
    slots = PrivateSlots(operation.operation_id)
    try:
        with EvaluationDirectory(state / "runs" / plan.source_run_id / "changes/blobs") as blobs:
            for index, entry in enumerate(plan.entries):
                if operations.cancel_at_boundary(operation.operation_id):
                    return
                with open_parent(root, project, plan.project_identity_hash, entry.path) as parent:
                    metadata = os.fstat(parent.descriptor)
                    initial = observe(parent.descriptor, parent.leaf)
                    if ((metadata.st_dev, metadata.st_ino), initial) != observed[index]:
                        raise ApplyOperationRejected("APPLY_PRECONDITION_CHANGED")
                    _check_resume_path(plan, index, parent, initial, unchanged=True)
                    desired = (entry.new_hash, plan.target_modes[entry.path])
                    skip = (initial.digest, initial.mode) == desired
                    slot_name = f"{index:04d}.original"
                    slot_path = str(
                        PurePosixPath(entry.path).parent
                        / ".harness"
                        / operation.operation_id
                        / slot_name
                    )
                    operations.file_intent(
                        operation.operation_id,
                        ApplyFileProgress(
                            index=index,
                            path=entry.path,
                            expected_hash=entry.current_hash,
                            result_hash=entry.new_hash,
                            slot_path=None if skip else slot_path,
                            parent_identity_hash=content_hash(
                                json.dumps((metadata.st_dev, metadata.st_ino))
                            ),
                        ),
                    )
                    if skip:
                        operations.file_completed(operation.operation_id, "SKIPPED")
                        continue
                    directory = slots.directory(parent.descriptor)
                    if entry.new_hash is not None:
                        data = blobs.read(entry.new_hash, 2 * 1024 * 1024)
                        if hashlib.sha256(data).hexdigest() != entry.new_hash or b"\x00" in data:
                            raise ApplyOperationRejected("APPLY_CANDIDATE_CHANGED")
                        data.decode("utf-8")
                        mode = plan.target_modes[entry.path]
                        assert mode is not None
                        stage(directory, slot_name, data, mode)
                        staged = observe(directory, slot_name)
                        if (staged.digest, staged.mode) != desired:
                            raise ApplyOperationRejected("APPLY_STAGED_CONTENT_CHANGED")
                    parent.verify()
                    if observe(parent.descriptor, parent.leaf) != initial:
                        raise ApplyOperationRejected("APPLY_PRECONDITION_CHANGED")
                    if entry.operation == "create":
                        atomic.move(directory, slot_name, parent.descriptor, parent.leaf)
                    elif entry.operation == "delete":
                        atomic.move(parent.descriptor, parent.leaf, directory, slot_name)
                    else:
                        atomic.move(
                            directory, slot_name, parent.descriptor, parent.leaf, exchange=True
                        )
                    # Exchange retains the actual displaced inode, including a late user edit.
                    # Never delete it, even after a successful operation.
                    if entry.current_hash is not None:
                        try:
                            displaced = observe(directory, slot_name)
                            if (displaced.digest, displaced.mode) != (
                                entry.current_hash,
                                entry.current_mode,
                            ):
                                raise ApplyOperationRejected("APPLY_DISPLACED_FILE_CONFLICT")
                        except Exception:
                            parent.verify()
                            current = observe(parent.descriptor, parent.leaf)
                            if (current.digest, current.mode) == desired:
                                atomic.move(
                                    directory,
                                    slot_name,
                                    parent.descriptor,
                                    parent.leaf,
                                    exchange=entry.operation == "update",
                                )
                                os.fsync(directory)
                                os.fsync(parent.descriptor)
                            raise
                        descriptor = os.open(
                            slot_name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory
                        )
                        try:
                            os.fsync(descriptor)
                        finally:
                            os.close(descriptor)
                    os.fsync(directory)
                    os.fsync(parent.descriptor)
                    current = observe(parent.descriptor, parent.leaf)
                    parent.verify()
                    if (current.digest, current.mode) != desired:
                        raise ApplyOperationRejected("APPLY_POSTCONDITION_CHANGED")
                    operations.file_completed(operation.operation_id, "APPLIED")
        if operations.cancel_at_boundary(operation.operation_id):
            return
        # Recheck every final path together before recording completion.
        for index, entry in enumerate(plan.entries):
            with open_parent(root, project, plan.project_identity_hash, entry.path) as parent:
                current = observe(parent.descriptor, parent.leaf)
                if (current.digest, current.mode) != (
                    entry.new_hash,
                    plan.target_modes[entry.path],
                ):
                    raise ApplyOperationRejected("APPLY_FINAL_STATE_CHANGED")
                _check_resume_path(
                    plan, index, parent, current, unchanged=operation.slot_path(index) is None
                )
        final = inspect_apply(state, plan.source_run_id, project)
        if (
            final.project_identity_hash != plan.project_identity_hash
            or final.source_evidence_hash != plan.source_evidence_hash
            or any(e.status != "ALREADY_RESULT_AT_REVIEW" for e in final.entries)
        ):
            raise ApplyOperationRejected("APPLY_FINAL_STATE_CHANGED")
        operations.finish(operation.operation_id, "APPLIED")
    finally:
        slots.close()


def execute_apply(state: Path, operation_id: str) -> ApplyOperationView:
    state = state.absolute()
    if ".." in state.parts or not (state / "state.sqlite3").is_file():
        raise ApplyOperationRejected("APPLY_CONTROL_STATE_UNAVAILABLE")
    with operation_lock(state, operation_id):
        store = SQLiteStore(state / "state.sqlite3")
        operations = ApplyOperations(store)
        try:
            operation = operations.record(operation_id)
            require_apply_writer(operation.plan)
            if operation.status in {"APPLIED", "CANCELLED"}:
                return operations.view(operation_id)
            if operation.status == "APPLYING":
                return operations.finish(
                    operation_id, "APPLY_INCOMPLETE", "APPLY_CONTROLLER_EXITED"
                )
            if operation.status != "WAITING_APPROVAL":
                raise ApplyOperationRejected("APPLY_OPERATION_REQUIRES_NEW_DECISION")
            if operation.cancel_requested:
                if operations.approval(operation).consumed_at is not None:
                    raise ApplyOperationRejected("APPLY_CANCELLATION_UNCONFIRMED")
                return operations.finish(operation_id, "CANCELLED", "APPLY_CANCEL_CONFIRMED")
            approval = operations.approval(operation)
            store._approval_time(approval, operations.clock())
            if approval.decision != "APPROVED":
                raise ApprovalRejected(
                    "WAITING_APPROVAL" if approval.decision == "PENDING" else "APPROVAL_DENIED"
                )
            if approval.consumed_at is not None:
                raise ApprovalRejected("APPROVAL_ALREADY_CONSUMED")
            atomic = (
                AtomicRename() if operation.plan.writer_contract == POSIX_APPLY_WRITER else None
            )
            if len(operation.plan.entries) > 100:
                raise ApplyOperationRejected("APPLY_EXECUTION_FILE_LIMIT")
            project = Path(operation.plan.project_root_ref)
            with ExitStack() as locks:
                native = None
                root = None
                if atomic is not None:
                    directory = locks.enter_context(EvaluationDirectory(project))
                    root = directory.descriptor
                    assert root is not None
                    lock_project(root)
                else:
                    control, project, native = locks.enter_context(
                        open_review_paths(state, project)
                    )
                    assert native is not None
                    state = control
                    try:
                        locks.enter_context(native.files.project_lock(native.identity_hash()))
                    except BlockingIOError:
                        raise ApplyOperationRejected("APPLY_PROJECT_LOCK_BUSY") from None
                try:
                    fresh = plan_from_review(
                        inspect_apply(state, operation.plan.source_run_id, project),
                        project,
                        writer_contract=operation.plan.writer_contract,
                    )
                    if isinstance(operation.plan, ResumedApplyPlan):
                        proof = inspect_recovery(
                            state, operation.plan.recovery.operation_id, project
                        )
                        if (
                            proof.decision_evidence_hash
                            != operation.plan.decision.decision_evidence_hash
                        ):
                            raise ApplyOperationRejected("APPLY_RESUME_DECISION_EVIDENCE_CHANGED")
                        if fresh.model_dump(
                            exclude={"schema_version"}
                        ) != operation.plan.model_dump(
                            exclude={"schema_version", "recovery", "decision"}
                        ):
                            raise ApplyOperationRejected("APPLY_PRECONDITION_CHANGED")
                    elif fresh != operation.plan:
                        raise ApplyOperationRejected("APPLY_PRECONDITION_CHANGED")
                    if native is None:
                        assert root is not None and atomic is not None
                        _perform(state, operation, operations, root, atomic)
                    else:
                        perform_windows(state, operation, operations, native)
                except Exception as exc:
                    current = operations.record(operation_id)
                    code = (
                        str(exc)
                        if isinstance(exc, (ApplyOperationRejected, ApplyRecoveryRejected))
                        else "APPLY_IO_OR_CONTROL_FAILURE"
                    )
                    if current.status == "APPLYING":
                        if (
                            code == "APPLY_CANCEL_REQUESTED"
                            and current.cancel_requested
                            and not any(f.state == "INTENT" for f in operations.journal(current))
                        ):
                            return operations.finish(
                                operation_id, "CANCELLED", "APPLY_CANCEL_CONFIRMED"
                            )
                        operations.finish(operation_id, "APPLY_INCOMPLETE", code)
                    elif (
                        current.status == "WAITING_APPROVAL"
                        and current.cancel_requested
                        and operations.approval(current).consumed_at is None
                    ):
                        return operations.finish(
                            operation_id, "CANCELLED", "APPLY_CANCEL_CONFIRMED"
                        )
                    elif (
                        current.status == "WAITING_APPROVAL"
                        and code != "APPLY_WINDOWS_ATOMIC_REPLACE_UNSUPPORTED"
                        and not isinstance(exc, ApprovalRejected)
                    ):
                        operations.finish(operation_id, "CONFLICT", code)
                    raise
            return operations.view(operation_id)
        finally:
            store.close()


def _read_view(state: Path, operation_id: str) -> ApplyOperationView:
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        return ApplyOperations(store).view(operation_id)
    finally:
        store.close()


async def apply_in_worker(state: Path, operation_id: str) -> ApplyOperationView:
    state = await asyncio.to_thread(state.absolute)
    if not await asyncio.to_thread((state / "state.sqlite3").is_file):
        raise ApplyOperationRejected("APPLY_CONTROL_STATE_UNAVAILABLE")
    if re.fullmatch(r"apply_[a-f0-9]{32}", operation_id) is None:
        raise ApplyOperationRejected("APPLY_OPERATION_ID_INVALID")
    try:
        verified = await asyncio.to_thread(_read_view, state, operation_id)
    except KeyError:
        raise ApplyOperationRejected("APPLY_OPERATION_NOT_FOUND") from None
    require_apply_writer(verified.operation.plan)
    try:
        result = await BoundedProcess(sys.executable).call(
            ["-I", "-m", "coding_harness.applying.execute", str(state), operation_id],
            timeout_seconds=60,
            limit=65536,
        )
    except BaseException:
        # BoundedProcess has killed and reaped its child before this executes. Metadata only;
        # a different active controller prevents settlement through the same operation lock.
        try:
            settle_after_exit(state, operation_id)
        except Exception:
            pass
        raise
    if result.returncode or result.truncated or result.stderr:
        try:
            await asyncio.to_thread(settle_after_exit, state, operation_id)
        except Timeout:
            raise ApplyOperationRejected("APPLY_OPERATION_CONTROLLER_ACTIVE") from None
        view = await asyncio.to_thread(_read_view, state, operation_id)
        if view.operation.status in {"APPLIED", "APPLY_INCOMPLETE", "CONFLICT", "CANCELLED"}:
            return view
        try:
            payload = json.loads(result.stdout)
            code = payload["error_code"]
            if not isinstance(code, str) or re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code) is None:
                raise ValueError("Invalid code")
        except (ValueError, KeyError, TypeError):
            code = "APPLY_WORKER_UNAVAILABLE"
        raise ApplyOperationRejected(code)
    payload = json.loads(result.stdout)
    view = await asyncio.to_thread(_read_view, state, operation_id)
    if payload != {
        "operation_id": operation_id,
        "identity_hash": view.operation.identity_hash,
        "status": view.status,
    }:
        raise ApplyOperationRejected("APPLY_WORKER_BINDING_MISMATCH")
    return view


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("state_dir", type=Path)
    parser.add_argument("operation_id")
    args = parser.parse_args()
    try:
        view = execute_apply(args.state_dir, args.operation_id)
        print(
            json.dumps(
                {
                    "operation_id": args.operation_id,
                    "identity_hash": view.operation.identity_hash,
                    "status": view.status,
                }
            )
        )
        return 0
    except (ApplyOperationRejected, ApprovalRejected) as exc:
        code = str(exc)
    except Timeout:
        code = "APPLY_OPERATION_CONTROLLER_ACTIVE"
    except Exception:
        code = "APPLY_WORKER_UNAVAILABLE"
    print(json.dumps({"error_code": code}))
    return 7


if __name__ == "__main__":
    raise SystemExit(main())
