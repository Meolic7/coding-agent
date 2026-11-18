"""Remove one explicitly approved retained version through an anchored worker."""

import argparse
import asyncio
import errno
import json
import os
import re
import signal
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from filelock import FileLock, Timeout

from coding_harness.applying.filesystem import PrivateSlots, open_parent
from coding_harness.applying.native import AtomicRename, lock_project
from coding_harness.applying.project import ApplyReviewRejected, identity, version
from coding_harness.applying.recovery import observed_file
from coding_harness.applying.review import open_review_paths
from coding_harness.applying.rollback_files import open_retained
from coding_harness.applying.version_cleanup import inspect_version_cleanup
from coding_harness.applying.windows_project import (
    WindowsProjectReader,
    windows_identity,
    windows_observed_file,
)
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.types import content_hash
from coding_harness.contracts.version_cleanup import (
    CLEANUP_ID_PATTERN,
    VersionCleanupOperation,
    VersionCleanupView,
)
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.docker_client import BoundedProcess
from coding_harness.state.apply import ApplyOperationRejected
from coding_harness.state.rollback import RollbackRejected
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.version_cleanup import VersionCleanupOperations, VersionCleanupRejected


def cleanup_lock(state: Path, cleanup_id: str) -> FileLock:
    if re.fullmatch(CLEANUP_ID_PATTERN, cleanup_id) is None:
        raise VersionCleanupRejected("VERSION_CLEANUP_ID_INVALID")
    directory = state / "locks" / "version-cleanup"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return FileLock(directory / (cleanup_id + ".lock"), timeout=0)


@contextmanager
def _read_lease(fd: int) -> Iterator[Callable[[], None]]:
    if sys.platform == "win32":
        raise VersionCleanupRejected("VERSION_CLEANUP_PLATFORM_UNSUPPORTED")
    import fcntl

    broken = False

    def breaking(_signal: int, _frame: object) -> None:
        nonlocal broken
        broken = True

    previous = signal.signal(signal.SIGIO, breaking)
    try:
        try:
            fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
        except OSError as exc:
            code = (
                "VERSION_CLEANUP_FILE_BUSY"
                if exc.errno in {errno.EAGAIN, errno.EACCES}
                else "VERSION_CLEANUP_LEASE_UNSUPPORTED"
            )
            raise VersionCleanupRejected(code) from None

        def verify() -> None:
            if broken or fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_RDLCK:
                raise VersionCleanupRejected("VERSION_CLEANUP_LEASE_INTERRUPTED")

        try:
            yield verify
        finally:
            fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
    finally:
        signal.signal(signal.SIGIO, previous)


def _unlink_posix(
    root: int,
    project: Path,
    operation: VersionCleanupOperation,
    operations: VersionCleanupOperations,
) -> None:
    if sys.platform == "win32":
        raise VersionCleanupRejected("VERSION_CLEANUP_PLATFORM_UNSUPPORTED")
    approved = operation.plan.version
    reference = operation.plan.review
    atomic = AtomicRename()
    with (
        open_parent(
            root, project, reference.project_identity_hash, approved.project_path
        ) as parent,
        open_retained(parent, reference.operation_id, approved.index) as retained,
        ExitStack() as resources,
    ):
        if retained.directory is None:
            raise VersionCleanupRejected("VERSION_CLEANUP_OBSERVATION_CHANGED")
        try:
            fd = os.open(
                retained.leaf,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=retained.directory,
            )
        except FileNotFoundError:
            raise VersionCleanupRejected("VERSION_CLEANUP_OBSERVATION_CHANGED") from None
        resources.callback(os.close, fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise VersionCleanupRejected("VERSION_CLEANUP_OBSERVATION_CHANGED")
        leased = resources.enter_context(_read_lease(fd))
        before, _ = retained.read()
        if observed_file(before) != approved.version or before.version != version(os.fstat(fd)):
            raise VersionCleanupRejected("VERSION_CLEANUP_OBSERVATION_CHANGED")

        identity_hash = content_hash(json.dumps(identity(os.fstat(parent.descriptor))))
        leased()
        operations.begin(reference.source_run_id, operation, identity_hash)
        slots = PrivateSlots(operation.cleanup_id)
        resources.callback(slots.close)
        destination = slots.directory(parent.descriptor)
        with open_retained(parent, operation.cleanup_id, 0) as quarantine:
            if quarantine.directory is None or identity(os.fstat(quarantine.directory)) != identity(
                os.fstat(destination)
            ):
                raise VersionCleanupRejected("VERSION_CLEANUP_QUARANTINE_CHANGED")
            retained.verify()
            leased()
            if retained.read()[0] != before:
                raise VersionCleanupRejected("VERSION_CLEANUP_OBSERVATION_CHANGED")
            atomic.move(retained.directory, retained.leaf, destination, quarantine.leaf)
            os.fsync(destination)
            os.fsync(retained.directory)
            try:
                moved, _ = quarantine.read()
                pinned = os.fstat(fd)
                if (
                    before.version is None
                    or moved.version is None
                    or moved.version != version(pinned)
                    or moved.version[:-1] != before.version[:-1]
                    or (moved.digest, moved.mode) != (before.digest, before.mode)
                    or pinned.st_nlink != 1
                ):
                    raise VersionCleanupRejected("VERSION_CLEANUP_CAPTURED_VERSION_CHANGED")
                leased()
                quarantine.verify()
                if (
                    version(os.stat(quarantine.leaf, dir_fd=destination, follow_symlinks=False))
                    != moved.version
                ):
                    raise VersionCleanupRejected("VERSION_CLEANUP_QUARANTINE_CHANGED")
            except Exception:
                try:
                    retained.verify()
                    quarantine.verify()
                    atomic.move(destination, quarantine.leaf, retained.directory, retained.leaf)
                    os.fsync(retained.directory)
                    os.fsync(destination)
                except (OSError, ApplyOperationRejected, RollbackRejected):
                    # An occupied name or uncertain directory leaves both versions available.
                    pass
                raise
            leased()
            os.unlink(quarantine.leaf, dir_fd=destination)
            os.fsync(destination)
            os.fsync(retained.directory)
            if (
                os.fstat(fd).st_nlink != 0
                or quarantine.read()[0].digest is not None
                or retained.read()[0].digest is not None
            ):
                raise VersionCleanupRejected("VERSION_CLEANUP_ABSENCE_UNCONFIRMED")


def _unlink_windows(
    native: WindowsProjectReader,
    operation: VersionCleanupOperation,
    operations: VersionCleanupOperations,
) -> None:
    selected = operation.plan.version
    with native.observe(selected.project_path) as target:
        if target.parent_version is None:
            raise VersionCleanupRejected("VERSION_CLEANUP_PARENT_CHANGED")
        parent_identity = windows_identity(target.parent_version)
        with native.observe(selected.slot_path, move=True) as retained:
            if (
                retained.handle is None
                or retained.parent is None
                or retained.version is None
                or retained.parent_version is None
                or windows_observed_file(retained) != selected.version
            ):
                raise VersionCleanupRejected("VERSION_CLEANUP_OBSERVATION_CHANGED")
            slot_parent = windows_identity(retained.parent_version)
            operations.begin(operation.plan.review.source_run_id, operation, parent_identity)
            native.files.remove_open_file(retained.parent, retained.handle, retained.version)
        with WindowsProjectReader(native.files, native.root).observe(
            selected.slot_path, verify_on_exit=True
        ) as current:
            if (
                current.version is not None
                or current.parent_version is None
                or windows_identity(current.parent_version) != slot_parent
            ):
                raise VersionCleanupRejected("VERSION_CLEANUP_ABSENCE_UNCONFIRMED")


def settle_cleanup_after_exit(state: Path, run_id: str, cleanup_id: str) -> VersionCleanupView:
    if not (state / "state.sqlite3").is_file():
        raise KeyError(cleanup_id)
    with cleanup_lock(state, cleanup_id), closing(SQLiteStore(state / "state.sqlite3")) as store:
        operations = VersionCleanupOperations(store)
        view = operations.view(run_id, cleanup_id)
        if view.status == "CLEANING":
            return operations.finish(
                run_id, cleanup_id, error_code="VERSION_CLEANUP_CONTROLLER_EXITED"
            )
        return view


def execute_version_cleanup(state: Path, run_id: str, cleanup_id: str) -> VersionCleanupView:
    before = inspect_version_cleanup(state, run_id, cleanup_id)
    if before.status in {"CLEANED", "CLEANUP_INCOMPLETE"}:
        return before
    if not before.execution_available:
        raise VersionCleanupRejected("VERSION_CLEANUP_PLATFORM_UNSUPPORTED")
    operation, review = before.operation, before.operation.plan.review
    project = Path(review.project_root_ref)
    with open_review_paths(state, project) as (control, canonical, native):
        if str(canonical) != review.project_root_ref:
            raise VersionCleanupRejected("VERSION_CLEANUP_OBSERVATION_CHANGED")
        with (
            cleanup_lock(control, cleanup_id),
            closing(SQLiteStore(control / "state.sqlite3")) as store,
            ExitStack() as pins,
        ):
            operations = VersionCleanupOperations(store)
            view = operations.view(run_id, cleanup_id)
            if view.status == "CLEANING":
                return operations.finish(
                    run_id, cleanup_id, error_code="VERSION_CLEANUP_CONTROLLER_EXITED"
                )
            if view.status != "NOT_STARTED":
                return view
            if view.operation != operation:
                raise VersionCleanupRejected("VERSION_CLEANUP_AUDIT_MISMATCH")
            if view.approval.status != "APPROVED":
                raise ApprovalRejected(
                    view.approval.status
                    if view.approval.status == "WAITING_APPROVAL"
                    else "APPROVAL_" + view.approval.status
                )
            try:
                if native is None:
                    directory = pins.enter_context(EvaluationDirectory(canonical))
                    assert directory.descriptor is not None
                    lock_project(directory.descriptor)
                    _unlink_posix(directory.descriptor, canonical, operation, operations)
                else:
                    if native.identity_hash() != review.project_identity_hash:
                        raise VersionCleanupRejected("VERSION_CLEANUP_OBSERVATION_CHANGED")
                    try:
                        pins.enter_context(native.files.project_lock(review.project_identity_hash))
                    except BlockingIOError:
                        raise VersionCleanupRejected("VERSION_CLEANUP_PROJECT_BUSY") from None
                    _unlink_windows(native, operation, operations)
                return operations.finish(run_id, cleanup_id)
            except Exception as exc:
                if operations.view(run_id, cleanup_id).status == "CLEANING":
                    code = (
                        str(exc)
                        if isinstance(
                            exc, (VersionCleanupRejected, ApplyOperationRejected, RollbackRejected)
                        )
                        else "VERSION_CLEANUP_IO_FAILURE"
                    )
                    return operations.finish(run_id, cleanup_id, error_code=code)
                raise


async def cleanup_version_in_worker(
    state: Path, run_id: str, cleanup_id: str
) -> VersionCleanupView:
    state = await asyncio.to_thread(state.absolute)
    before = await asyncio.to_thread(inspect_version_cleanup, state, run_id, cleanup_id)
    if before.status in {"CLEANED", "CLEANUP_INCOMPLETE"}:
        return before
    try:
        result = await BoundedProcess(sys.executable).call(
            [
                "-I",
                "-m",
                "coding_harness.applying.version_cleanup_execute",
                str(state),
                run_id,
                cleanup_id,
            ],
            timeout_seconds=30,
            limit=16384,
        )
    except BaseException:
        try:
            await asyncio.to_thread(settle_cleanup_after_exit, state, run_id, cleanup_id)
        except Exception:
            pass
        raise
    if result.returncode or result.truncated or result.stderr:
        try:
            view = await asyncio.to_thread(settle_cleanup_after_exit, state, run_id, cleanup_id)
            if view.status in {"CLEANED", "CLEANUP_INCOMPLETE"}:
                return view
        except (KeyError, Timeout):
            pass
        try:
            code = json.loads(result.stdout)["error_code"]
            if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code):
                raise VersionCleanupRejected(code)
        except (KeyError, TypeError, json.JSONDecodeError):
            pass
        raise VersionCleanupRejected("VERSION_CLEANUP_WORKER_UNAVAILABLE")
    view = await asyncio.to_thread(inspect_version_cleanup, state, run_id, cleanup_id)
    try:
        if json.loads(result.stdout) == {"cleanup_id": cleanup_id, "status": view.status}:
            return view
    except (UnicodeError, json.JSONDecodeError):
        pass
    raise VersionCleanupRejected("VERSION_CLEANUP_WORKER_BINDING_MISMATCH")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    parser.add_argument("run_id")
    parser.add_argument("cleanup_id")
    args = parser.parse_args()
    try:
        result = execute_version_cleanup(args.state, args.run_id, args.cleanup_id)
        print(json.dumps({"cleanup_id": result.operation.cleanup_id, "status": result.status}))
        return 0
    except (
        VersionCleanupRejected,
        ApplyOperationRejected,
        ApplyReviewRejected,
        RollbackRejected,
        ApprovalRejected,
    ) as exc:
        code = str(exc)
    except KeyError:
        code = "VERSION_CLEANUP_OPERATION_NOT_FOUND"
    except Timeout:
        code = "VERSION_CLEANUP_CONTROLLER_ACTIVE"
    except Exception:
        code = "VERSION_CLEANUP_IO_FAILURE"
    print(json.dumps({"error_code": code}))
    return 6


if __name__ == "__main__":
    raise SystemExit(main())
