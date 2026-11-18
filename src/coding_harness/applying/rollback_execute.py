"""Explicit host rollback with independent approvals and durable per-file intent/result logs."""

import argparse
import asyncio
import json
import os
import re
import sys
from contextlib import ExitStack
from pathlib import Path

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
from coding_harness.applying.project import ProjectReader, identity
from coding_harness.applying.recovery import inspect_recovery, observed_file
from coding_harness.applying.review import open_review_paths
from coding_harness.applying.rollback_files import open_retained
from coding_harness.applying.rollback_recovery import inspect_rollback_recovery
from coding_harness.applying.windows_rollback import perform_windows_rollback
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.rollback import (
    BaseRollbackContinuationPlan,
    RollbackChange,
    RollbackOperation,
    RollbackOperationView,
    RollbackScope,
    uses_windows_rollback,
)
from coding_harness.contracts.types import content_hash
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.docker_client import BoundedProcess
from coding_harness.state.apply import ApplyOperationRejected
from coding_harness.state.rollback import (
    RollbackOperations,
    RollbackRejected,
    require_rollback_writer,
)
from coding_harness.state.sqlite import SQLiteStore


def rollback_lock(state: Path, rollback_id: str) -> FileLock:
    if re.fullmatch(r"rollback_[a-f0-9]{32}", rollback_id) is None:
        raise RollbackRejected("ROLLBACK_OPERATION_ID_INVALID")
    directory = state / "locks" / "rollback"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return FileLock(directory / (rollback_id + ".lock"), timeout=0)


def settle_rollback_after_exit(state: Path, rollback_id: str) -> None:
    if not (state / "state.sqlite3").is_file():
        return
    with rollback_lock(state, rollback_id):
        store = SQLiteStore(state / "state.sqlite3")
        try:
            operations = RollbackOperations(store)
            operation = operations.record(rollback_id)
            if operation.status == "ROLLING_BACK":
                if operation.cancel_requested and not any(
                    f.state == "INTENT" for f in operations.journal(operation)
                ):
                    operations.finish(
                        rollback_id, "ROLLBACK_CANCELLED", "ROLLBACK_CANCEL_CONFIRMED"
                    )
                else:
                    operations.finish(
                        rollback_id, "ROLLBACK_INCOMPLETE", "ROLLBACK_CONTROLLER_EXITED"
                    )
            elif operation.status == "WAITING_APPROVAL" and operation.cancel_requested:
                if operations._approval(operation).consumed_at is None:
                    operations.finish(
                        rollback_id, "ROLLBACK_CANCELLED", "ROLLBACK_CANCEL_CONFIRMED"
                    )
        finally:
            store.close()


def _parent_matches(parent_descriptor: int, expected: str) -> None:
    if content_hash(json.dumps(identity(os.fstat(parent_descriptor)))) != expected:
        raise RollbackRejected("ROLLBACK_PARENT_IDENTITY_CHANGED")


def _ancestors_match(scope: RollbackScope, parent: Parent) -> None:
    for anchor in scope.ancestor_counters:
        with open_retained(parent, anchor.rollback_id, anchor.index) as retained:
            if observed_file(retained.read()[0]) != anchor.expected:
                raise RollbackRejected("ROLLBACK_ANCESTOR_COUNTER_CHANGED")


def _one_file(
    operation: RollbackOperation,
    change: RollbackChange,
    index: int,
    operations: RollbackOperations,
    root: EvaluationDirectory,
    slots: PrivateSlots,
    atomic: AtomicRename,
) -> tuple[Observation, Observation]:
    if sys.platform == "win32":
        raise RollbackRejected("ROLLBACK_WRITER_PLATFORM_UNSUPPORTED")
    plan = operation.plan.source.plan
    assert root.descriptor is not None
    # Rebuild the bounded case-fold index at each dispatch, including absent creation paths.
    ProjectReader(root).read(change.path)
    with (
        open_parent(
            root.descriptor, Path(plan.project_root_ref), plan.project_identity_hash, change.path
        ) as parent,
        open_retained(parent, operation.plan.source.operation_id, change.source_index) as retained,
    ):
        _parent_matches(parent.descriptor, change.parent_identity_hash)
        current = observe(parent.descriptor, parent.leaf)
        original, data = retained.read()
        if observed_file(current) != change.expected or observed_file(original) != change.retained:
            raise RollbackRejected("ROLLBACK_PRECONDITION_CHANGED")
        _ancestors_match(operation.plan.scope[change.source_index], parent)
        operations.file_intent(operation.rollback_id, index)
        directory = slots.directory(parent.descriptor)
        name = f"{index:04d}.original"
        desired = (change.restore_hash, change.restore_mode)
        if change.restore_hash is not None:
            if b"\x00" in data:
                raise RollbackRejected("ROLLBACK_RESTORE_TEXT_ONLY")
            data.decode("utf-8")
            assert change.restore_mode is not None
            stage(directory, name, data, change.restore_mode)
        with open_retained(parent, operation.rollback_id, index) as counter:
            if counter.directory is None or identity(os.fstat(counter.directory)) != identity(
                os.fstat(directory)
            ):
                raise RollbackRejected("ROLLBACK_PRIVATE_DIRECTORY_CHANGED")
            if change.restore_hash is not None:
                staged = observe(directory, name)
                if (staged.digest, staged.mode) != desired:
                    raise RollbackRejected("ROLLBACK_STAGED_CONTENT_CHANGED")
            if observe(parent.descriptor, parent.leaf) != current or retained.read()[0] != original:
                raise RollbackRejected("ROLLBACK_PRECONDITION_CHANGED")
            _ancestors_match(operation.plan.scope[change.source_index], parent)
            parent.verify()
            counter.verify()
            if change.operation == "create":
                atomic.move(directory, name, parent.descriptor, parent.leaf)
            elif change.operation == "delete":
                atomic.move(parent.descriptor, parent.leaf, directory, name)
            else:
                atomic.move(directory, name, parent.descriptor, parent.leaf, exchange=True)
            if change.expected.content_hash is not None:
                try:
                    displaced = observe(directory, name)
                    if (displaced.digest, displaced.mode) != (
                        change.expected.content_hash,
                        change.expected.mode,
                    ):
                        raise RollbackRejected("ROLLBACK_DISPLACED_FILE_CONFLICT")
                except Exception:
                    parent.verify()
                    counter.verify()
                    now = observe(parent.descriptor, parent.leaf)
                    if (now.digest, now.mode) == desired:
                        atomic.move(
                            directory,
                            name,
                            parent.descriptor,
                            parent.leaf,
                            exchange=change.operation == "update",
                        )
                        os.fsync(directory)
                        os.fsync(parent.descriptor)
                    raise
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            os.fsync(directory)
            os.fsync(parent.descriptor)
            after, saved = observe(parent.descriptor, parent.leaf), observe(directory, name)
            if (after.digest, after.mode) != desired:
                raise RollbackRejected("ROLLBACK_POSTCONDITION_CHANGED")
            if retained.read()[0] != original:
                raise RollbackRejected("ROLLBACK_RETAINED_SOURCE_CHANGED")
            _ancestors_match(operation.plan.scope[change.source_index], parent)
            counter.verify()
            operations.file_restored(operation.rollback_id)
            return after, saved


def _perform(
    operation: RollbackOperation,
    operations: RollbackOperations,
    root: EvaluationDirectory,
    atomic: AtomicRename,
) -> None:
    slots = PrivateSlots(operation.rollback_id)
    try:
        results = {}
        for index, change in enumerate(operation.plan.changes):
            if operations.cancel_at_boundary(operation.rollback_id):
                return
            results[change.source_index] = (
                index,
                _one_file(operation, change, index, operations, root, slots, atomic),
            )
        source = operation.plan.source
        if operations.cancel_at_boundary(operation.rollback_id):
            return
        assert root.descriptor is not None
        # Check the whole original scope, retaining versions observed immediately after each effect.
        for entry in operation.plan.scope:
            ProjectReader(root).read(entry.path)
            with open_parent(
                root.descriptor,
                Path(source.plan.project_root_ref),
                source.plan.project_identity_hash,
                entry.path,
            ) as parent:
                _parent_matches(parent.descriptor, entry.parent_identity_hash)
                current = observe(parent.descriptor, parent.leaf)
                if entry.source_index in results:
                    index, (expected_current, expected_saved) = results[entry.source_index]
                    with open_retained(parent, operation.rollback_id, index) as counter:
                        if current != expected_current or counter.read()[0] != expected_saved:
                            raise RollbackRejected("ROLLBACK_FINAL_STATE_CHANGED")
                elif observed_file(current) != entry.current:
                    raise RollbackRejected("ROLLBACK_UNSELECTED_PATH_CHANGED")
                if entry.original is not None:
                    with open_retained(parent, source.operation_id, entry.source_index) as retained:
                        if observed_file(retained.read()[0]) != entry.original:
                            raise RollbackRejected("ROLLBACK_RETAINED_SOURCE_CHANGED")
                _ancestors_match(entry, parent)
                parent.verify()
        operations.finish(operation.rollback_id, "ROLLED_BACK")
    finally:
        slots.close()


def execute_rollback(state: Path, rollback_id: str) -> RollbackOperationView:
    state = state.absolute()
    if ".." in state.parts or not (state / "state.sqlite3").is_file():
        raise RollbackRejected("ROLLBACK_CONTROL_STATE_UNAVAILABLE")
    with rollback_lock(state, rollback_id):
        store = SQLiteStore(state / "state.sqlite3")
        try:
            operations = RollbackOperations(store)
            operation = operations.record(rollback_id)
            require_rollback_writer(operation.plan)
            if operation.status in {"ROLLED_BACK", "ROLLBACK_CANCELLED"}:
                return operations.view(rollback_id)
            if operation.status == "ROLLING_BACK":
                if operation.cancel_requested and not any(
                    f.state == "INTENT" for f in operations.journal(operation)
                ):
                    return operations.finish(
                        rollback_id, "ROLLBACK_CANCELLED", "ROLLBACK_CANCEL_CONFIRMED"
                    )
                return operations.finish(
                    rollback_id, "ROLLBACK_INCOMPLETE", "ROLLBACK_CONTROLLER_EXITED"
                )
            if operation.status != "WAITING_APPROVAL":
                raise RollbackRejected("ROLLBACK_OPERATION_REQUIRES_NEW_DECISION")
            if operation.cancel_requested:
                if operations._approval(operation).consumed_at is not None:
                    raise RollbackRejected("ROLLBACK_CANCELLATION_UNCONFIRMED")
                return operations.finish(
                    rollback_id, "ROLLBACK_CANCELLED", "ROLLBACK_CANCEL_CONFIRMED"
                )
            approval = operations._approval(operation)
            store._approval_time(approval, operations.clock())
            if approval.decision != "APPROVED":
                raise ApprovalRejected(
                    "WAITING_APPROVAL" if approval.decision == "PENDING" else "APPROVAL_DENIED"
                )
            if approval.consumed_at is not None:
                raise ApprovalRejected("APPROVAL_ALREADY_CONSUMED")
            project = Path(operation.plan.source.plan.project_root_ref)
            with ExitStack() as locks:
                atomic = None
                root = None
                native = None
                if uses_windows_rollback(operation.plan):
                    state, project, native = locks.enter_context(open_review_paths(state, project))
                    if native is None:
                        raise RollbackRejected("ROLLBACK_WRITER_PLATFORM_UNSUPPORTED")
                    try:
                        locks.enter_context(native.files.project_lock(native.identity_hash()))
                    except BlockingIOError:
                        raise RollbackRejected("ROLLBACK_PROJECT_LOCK_BUSY") from None
                else:
                    atomic = AtomicRename()
                    root = locks.enter_context(EvaluationDirectory(project))
                    assert root.descriptor is not None
                    lock_project(root.descriptor)
                try:
                    review = (
                        inspect_rollback_recovery(state, operation.plan.review.rollback_id, project)
                        if isinstance(operation.plan, BaseRollbackContinuationPlan)
                        else inspect_recovery(state, operation.plan.source.operation_id, project)
                    )
                    if review.model_dump(
                        exclude={"observed_at"}
                    ) != operation.plan.review.model_dump(exclude={"observed_at"}):
                        raise RollbackRejected("ROLLBACK_PRECONDITION_CHANGED")
                    if native is None:
                        assert root is not None and atomic is not None
                        # Check case aliases and selected versions before consuming approval.
                        for change in operation.plan.changes:
                            ProjectReader(root).read(change.path)
                        operations.begin(rollback_id)
                        _perform(operation, operations, root, atomic)
                    else:
                        perform_windows_rollback(operation, operations, native)
                except Exception as exc:
                    current = operations.record(rollback_id)
                    code = (
                        str(exc)
                        if isinstance(exc, (RollbackRejected, ApplyOperationRejected))
                        else "ROLLBACK_IO_OR_CONTROL_FAILURE"
                    )
                    if current.status == "ROLLING_BACK":
                        if current.cancel_requested and not any(
                            f.state == "INTENT" for f in operations.journal(current)
                        ):
                            return operations.finish(
                                rollback_id, "ROLLBACK_CANCELLED", "ROLLBACK_CANCEL_CONFIRMED"
                            )
                        operations.finish(rollback_id, "ROLLBACK_INCOMPLETE", code)
                    elif (
                        current.status == "WAITING_APPROVAL"
                        and current.cancel_requested
                        and operations._approval(current).consumed_at is None
                    ):
                        return operations.finish(
                            rollback_id, "ROLLBACK_CANCELLED", "ROLLBACK_CANCEL_CONFIRMED"
                        )
                    elif (
                        current.status == "WAITING_APPROVAL"
                        and code != "ROLLBACK_WINDOWS_REPLACEMENT_UNSUPPORTED"
                        and not isinstance(exc, ApprovalRejected)
                    ):
                        operations.finish(rollback_id, "ROLLBACK_CONFLICT", code)
                    raise
            return operations.view(rollback_id)
        finally:
            store.close()


def _read_view(state: Path, rollback_id: str) -> RollbackOperationView:
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        return RollbackOperations(store).view(rollback_id)
    finally:
        store.close()


async def rollback_in_worker(state: Path, rollback_id: str) -> RollbackOperationView:
    state = await asyncio.to_thread(state.absolute)
    if not await asyncio.to_thread((state / "state.sqlite3").is_file):
        raise RollbackRejected("ROLLBACK_OPERATION_NOT_FOUND")
    if re.fullmatch(r"rollback_[a-f0-9]{32}", rollback_id) is None:
        raise RollbackRejected("ROLLBACK_OPERATION_ID_INVALID")
    try:
        verified = await asyncio.to_thread(_read_view, state, rollback_id)
    except KeyError:
        raise RollbackRejected("ROLLBACK_OPERATION_NOT_FOUND") from None
    require_rollback_writer(verified.operation.plan)
    try:
        result = await BoundedProcess(sys.executable).call(
            ["-I", "-m", "coding_harness.applying.rollback_execute", str(state), rollback_id],
            timeout_seconds=60,
            limit=65536,
        )
    except BaseException:
        try:
            await asyncio.to_thread(settle_rollback_after_exit, state, rollback_id)
        except Exception:
            pass
        raise
    view = await asyncio.to_thread(_read_view, state, rollback_id)
    if result.returncode or result.truncated or result.stderr:
        try:
            await asyncio.to_thread(settle_rollback_after_exit, state, rollback_id)
        except Timeout:
            raise RollbackRejected("ROLLBACK_CONTROLLER_ACTIVE") from None
        view = await asyncio.to_thread(_read_view, state, rollback_id)
        if view.operation.status in {
            "ROLLED_BACK",
            "ROLLBACK_CONFLICT",
            "ROLLBACK_INCOMPLETE",
            "ROLLBACK_CANCELLED",
        }:
            return view
        try:
            code = json.loads(result.stdout)["error_code"]
            if not isinstance(code, str) or re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code) is None:
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            code = "ROLLBACK_WORKER_UNAVAILABLE"
        raise RollbackRejected(code)
    try:
        payload = json.loads(result.stdout)
        if payload != {
            "rollback_id": rollback_id,
            "identity_hash": view.operation.identity_hash,
            "status": view.status,
        }:
            raise ValueError()
    except (ValueError, TypeError):
        raise RollbackRejected("ROLLBACK_WORKER_BINDING_MISMATCH") from None
    return view


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    parser.add_argument("rollback_id")
    args = parser.parse_args()
    try:
        view = execute_rollback(args.state, args.rollback_id)
        print(
            json.dumps(
                {
                    "rollback_id": args.rollback_id,
                    "identity_hash": view.operation.identity_hash,
                    "status": view.status,
                }
            )
        )
        return 0
    except (RollbackRejected, ApplyOperationRejected, ApprovalRejected) as exc:
        code = str(exc)
    except Timeout:
        code = "ROLLBACK_CONTROLLER_ACTIVE"
    except Exception:
        code = "ROLLBACK_WORKER_UNAVAILABLE"
    print(json.dumps({"error_code": code}))
    return 7


if __name__ == "__main__":
    raise SystemExit(main())
