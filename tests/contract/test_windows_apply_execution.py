"""Exercise approved Windows create/delete execution and its failure boundaries."""

import json
import os
import stat
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_apply_review import source

from coding_harness.applying import prepare, recovery, review, windows_execute
from coding_harness.applying.execute import apply_in_worker, execute_apply
from coding_harness.contracts.apply_operation import WINDOWS_ATOMIC_APPLY_WRITER
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.policy.approvals import ApprovalService
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.windows_atomic import WindowsReplaceConflict, WindowsReplaceUnsupported
from coding_harness.runtime.windows_files import WindowsEntry, WindowsVersion
from coding_harness.state import apply
from coding_harness.state.apply import ApplyOperationRejected, ApplyOperations
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
ORIGINAL = {"delete.txt": b"old\r\n", "keep.txt": b"unchanged\n"}
CANDIDATE = {"create.txt": b"new\r\n", "keep.txt": b"unchanged\n"}


class FilesystemHandles:
    def __init__(self):
        self.paths = {}
        self.positions = {}
        self.handle = 0
        self.locked = False
        self.before_create = lambda: None

    @contextmanager
    def opened(self, path):
        self.handle += 1
        handle = self.handle
        self.paths[handle] = path
        self.positions[handle] = 0
        try:
            yield handle
        finally:
            del self.paths[handle], self.positions[handle]

    @contextmanager
    def project(self, path):
        with self.opened(path) as handle:
            yield path, handle

    @contextmanager
    def project_lock(self, identity):
        assert len(identity) == 64 and not self.locked
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def version(self, handle):
        data = self.paths[handle].lstat()
        directory = stat.S_ISDIR(data.st_mode)
        attributes = 0x10 if directory else 0x20
        if stat.S_ISLNK(data.st_mode):
            attributes |= 0x400
        return WindowsVersion(
            attributes,
            data.st_dev,
            data.st_ino.to_bytes(16, "little"),
            data.st_size,
            data.st_mtime_ns,
            data.st_ctime_ns,
            data.st_nlink,
            directory,
        )

    def entries(self, handle):
        for path in self.paths[handle].iterdir():
            with self.opened(path) as child:
                version = self.version(child)
                yield WindowsEntry(
                    path.name,
                    version.attributes,
                    version.file_id,
                    version.size,
                    version.modified,
                    version.changed,
                )

    @contextmanager
    def child(self, parent, name, *, directory):
        path = self.paths[parent] / name
        if not path.exists():
            raise FileNotFoundError
        if directory is not None:
            assert path.is_dir() == directory
        with self.opened(path) as handle:
            yield handle

    def movable_file(self, parent, name):
        assert self.locked
        return self.child(parent, name, directory=False)

    def read(self, file, length):
        start = self.positions[file]
        data = self.paths[file].read_bytes()[start : start + length]
        self.positions[file] += len(data)
        return data

    @contextmanager
    def directory(self, parent, name, *, create=False, exist_ok=False):
        assert self.locked
        if create:
            (self.paths[parent] / name).mkdir(exist_ok=exist_ok)
        with self.child(parent, name, directory=True) as handle:
            yield handle

    def write_new(self, parent, name, data):
        assert self.locked
        self.before_create()
        with (self.paths[parent] / name).open("xb") as output:
            output.write(data)

    def move_file(self, parent, handle, expected, destination, name):
        assert self.locked and self.paths[handle].parent == self.paths[parent]
        assert expected == self.version(handle)
        target = self.paths[destination] / name
        if target.exists():
            raise FileExistsError
        self.paths[handle] = self.paths[handle].rename(target)


@pytest.fixture
def windows_host(monkeypatch):
    files = FilesystemHandles()
    host = SimpleNamespace(name="nt")
    monkeypatch.setattr(prepare, "os", host)
    monkeypatch.setattr(review, "os", host)
    monkeypatch.setattr(review, "WindowsFiles", lambda: files)
    monkeypatch.setattr(apply, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        recovery, "sys", SimpleNamespace(platform="win32", executable=sys.executable)
    )

    async def local_worker(_, args, **kwargs):
        if args[2] == "coding_harness.applying.review":
            reviewed = review.inspect_apply(Path(args[3]), args[4], Path(args[5]))
            payload = {
                "review": reviewed.model_dump(mode="json"),
                "review_hash": reviewed.review_hash,
            }
        elif args[2] == "coding_harness.applying.recovery":
            recovered = recovery.inspect_recovery(Path(args[3]), args[4], Path(args[5]))
            payload = {
                "review": recovered.model_dump(mode="json"),
                "observation_hash": recovered.observation_hash,
            }
        else:
            assert args[2] == "coding_harness.applying.execute" and kwargs["timeout_seconds"] == 60
            try:
                result = execute_apply(Path(args[3]), args[4])
            except ApprovalRejected as exc:
                return DockerOutput(7, json.dumps({"error_code": exc.code}).encode(), b"")
            payload = {
                "operation_id": result.operation.operation_id,
                "identity_hash": result.operation.identity_hash,
                "status": result.status,
            }
        return DockerOutput(0, json.dumps(payload).encode(), b"")

    monkeypatch.setattr(review.BoundedProcess, "call", local_worker)
    yield files
    assert not files.paths and not files.locked


def apply_fixture(tmp_path):
    return source(tmp_path, original=ORIGINAL, proposed=CANDIDATE)


def approve(state, view):
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        ApprovalService(store).decide(
            view.operation.plan.source_run_id, view.operation.approval_id, True
        )


def assert_applied(result, project):
    assert result.status == "APPLIED" and result.files_written == 2
    assert result.approval.approval.consumed_at and len(result.file_journal) == 2
    assert (project / "create.txt").read_bytes() == b"new\r\n"
    assert (project / "keep.txt").read_bytes() == b"unchanged\n"
    assert not (project / "delete.txt").exists()
    slot = result.file_journal[1].slot_path
    assert slot is not None
    retained = project / slot
    assert retained.read_bytes() == b"old\r\n"


async def test_windows_create_delete_consumes_only_explicit_approval(tmp_path, windows_host):
    state, run, project, _ = apply_fixture(tmp_path)
    view = await prepare.prepare_apply(state, run.run_id, project)
    assert view.execution_available
    key = view.operation.operation_id
    with pytest.raises(ApplyOperationRejected, match="WAITING_APPROVAL"):
        await apply_in_worker(state, key)
    assert (project / "delete.txt").exists()
    approve(state, view)
    result = await apply_in_worker(state, key)
    assert_applied(result, project)
    assert await apply_in_worker(state, key) == result


def update_fixture(tmp_path):
    return source(
        tmp_path,
        original={"src/数据.txt": b"old\r\n"},
        proposed={"src/数据.txt": b"new\r\n"},
    )


async def test_approved_creates_supply_shared_nested_parents(tmp_path, windows_host):
    proposed = {
        "examples/one.csv": b"1\n",
        "examples/nested/two.csv": b"2\n",
        "examples/nested/three.csv": b"3\n",
    }
    state, run, project, _ = source(tmp_path, original={}, proposed=proposed)
    view = await prepare.prepare_apply(state, run.run_id, project)
    key = view.operation.operation_id
    with pytest.raises(ApplyOperationRejected, match="WAITING_APPROVAL"):
        await apply_in_worker(state, key)
    assert not (project / "examples").exists()
    approve(state, view)
    result = await apply_in_worker(state, key)
    assert result.status == "APPLIED" and result.files_written == len(proposed)
    assert {path: (project / path).read_bytes() for path in proposed} == proposed
    assert await apply_in_worker(state, key) == result


class SimulatedExchange:
    def __init__(self, files):
        self.files = files
        self.available = True
        self.before_exchange = lambda: None
        self.after_exchange = lambda: None

    def require(self, directory):
        assert self.files.locked and self.files.paths[directory].is_dir()
        if not self.available:
            raise WindowsReplaceUnsupported("WINDOWS_ATOMIC_REPLACE_UNSUPPORTED")

    def exchange(self, current, staged, retained_parent, retained_name):
        files = self.files
        assert files.locked
        target = files.paths[current.parent] / current.name
        replacement = files.paths[staged.parent] / staged.name
        retained = files.paths[retained_parent] / retained_name
        assert target not in files.paths.values() and replacement not in files.paths.values()
        self.before_exchange()
        with files.opened(target) as handle:
            if files.version(handle) != current.version:
                raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_VERSION_CHANGED")
        with files.opened(replacement) as handle:
            assert files.version(handle) == staged.version
        assert not retained.exists()
        target.rename(retained)
        replacement.rename(target)
        self.after_exchange()
        with files.opened(target) as result, files.opened(retained) as original:
            return files.version(result), files.version(original)


@pytest.fixture
def simulated_exchange(windows_host, monkeypatch):
    exchange = SimulatedExchange(windows_host)
    monkeypatch.setattr(windows_execute, "WindowsAtomicReplace", lambda files: exchange)
    return exchange


async def assert_updated(tmp_path):
    state, run, project, _ = update_fixture(tmp_path)
    pending = await prepare.prepare_apply(state, run.run_id, project)
    assert (
        pending.execution_available
        and pending.operation.plan.writer_contract == WINDOWS_ATOMIC_APPLY_WRITER
    )
    target = project / "src/数据.txt"
    old_identity = target.stat().st_ino
    key = pending.operation.operation_id
    with pytest.raises(ApplyOperationRejected, match="WAITING_APPROVAL"):
        await apply_in_worker(state, key)
    approve(state, pending)
    result = await apply_in_worker(state, key)
    assert result.status == "APPLIED" and result.files_written == 1
    assert result.approval.approval.consumed_at and result.file_journal[0].state == "APPLIED"
    retained = project / result.operation.slot_path(0)
    assert retained.stat().st_ino == old_identity
    assert retained.read_bytes() == b"old\r\n" and target.read_bytes() == b"new\r\n"
    assert not retained.with_suffix(".candidate").exists()
    checked = await recovery.recovery_review_in_worker(state, key, project)
    assert checked.entries[0].assessment == "RECORDED_RESULT_OBSERVED"
    assert checked.entries[0].retained_state == "BASELINE"
    assert await apply_in_worker(state, key) == result


async def test_windows_atomically_updates_after_independent_approval(tmp_path, simulated_exchange):
    await assert_updated(tmp_path)


async def test_windows_transaction_capability_is_required_before_consumption(
    tmp_path, simulated_exchange
):
    state, run, project, _ = update_fixture(tmp_path)
    pending = await prepare.prepare_apply(state, run.run_id, project)
    approve(state, pending)
    simulated_exchange.available = False
    key = pending.operation.operation_id
    with pytest.raises(ApplyOperationRejected, match="APPLY_WINDOWS_ATOMIC_REPLACE_UNSUPPORTED"):
        await apply_in_worker(state, key)
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        view = ApplyOperations(store).view(key)
        assert view.status == "APPROVED_NOT_APPLIED" and view.approval.approval.consumed_at is None
        assert view.file_journal == [] and not (project / "src/.harness").exists()


@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
async def test_windows_update_retains_conflict_or_uncertain_result(
    tmp_path, simulated_exchange, phase
):
    state, run, project, _ = update_fixture(tmp_path)
    pending = await prepare.prepare_apply(state, run.run_id, project)
    approve(state, pending)
    key = pending.operation.operation_id
    target = project / "src/数据.txt"
    retained = project / pending.operation.slot_path(0)
    if phase == "before_commit":
        simulated_exchange.before_exchange = lambda: target.write_bytes(b"late edit\r\n")
        with pytest.raises(ApplyOperationRejected, match="WINDOWS_REPLACEMENT_VERSION_CHANGED"):
            await apply_in_worker(state, key)
        assert target.read_bytes() == b"late edit\r\n" and not retained.exists()
    else:

        class ControllerExited(BaseException):
            pass

        def after_commit():
            raise ControllerExited

        simulated_exchange.after_exchange = after_commit
        with pytest.raises(ControllerExited):
            await apply_in_worker(state, key)
        assert target.read_bytes() == b"new\r\n" and retained.read_bytes() == b"old\r\n"
    checked = await recovery.recovery_review_in_worker(state, key, project)
    assert checked.operation_status == "APPLY_INCOMPLETE" and checked.recorded_files_written is None
    assert checked.entries[0].journal_state == "INTENT"


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows atomic text update")
async def test_native_windows_applies_an_approved_atomic_update(tmp_path):
    await assert_updated(tmp_path)


@pytest.mark.parametrize("race", ["create", "delete"])
async def test_late_user_changes_are_preserved_and_leave_a_settled_journal(
    tmp_path, windows_host, race
):
    state, run, project, _ = apply_fixture(tmp_path)
    view = await prepare.prepare_apply(state, run.run_id, project)
    approve(state, view)
    target = project / f"{race}.txt"
    windows_host.before_create = lambda: target.write_bytes(b"user bytes\r\n")
    code = "APPLY_TARGET_NAME_COLLISION" if race == "create" else "APPLY_PRECONDITION_CHANGED"
    with pytest.raises(apply.ApplyOperationRejected, match=code):
        execute_apply(state, view.operation.operation_id)
    assert target.read_bytes() == b"user bytes\r\n"
    assert (project / "delete.txt").is_file() and not (project / ".harness").exists()
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        result = ApplyOperations(store).view(view.operation.operation_id)
        assert result.status == "APPLY_INCOMPLETE" and len(result.file_journal) == 1
        assert result.file_journal[0].state == ("INTENT" if race == "create" else "APPLIED")


async def test_interrupted_windows_delete_retains_the_exact_old_file(tmp_path, windows_host):
    state, run, project, _ = apply_fixture(tmp_path)
    view = await prepare.prepare_apply(state, run.run_id, project)
    approve(state, view)
    move = windows_host.move_file

    class ControllerInterrupted(BaseException):
        pass

    def interrupted(*args):
        move(*args)
        raise ControllerInterrupted

    windows_host.move_file = interrupted
    with pytest.raises(ControllerInterrupted):
        await apply_in_worker(state, view.operation.operation_id)
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        result = ApplyOperations(store).view(view.operation.operation_id)
        assert result.status == "APPLY_INCOMPLETE" and result.files_written is None
        assert [entry.state for entry in result.file_journal] == ["APPLIED", "INTENT"]
        slot = result.file_journal[-1].slot_path
        assert slot is not None and (project / slot).read_bytes() == b"old\r\n"
    assert not (project / "delete.txt").exists()
    assert (project / "create.txt").read_bytes() == b"new\r\n"


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows handle-relative file effects")
async def test_native_windows_approved_create_delete_from_the_installed_worker(tmp_path):
    state, run, project, _ = apply_fixture(tmp_path)
    prepared = await prepare.prepare_apply(state, run.run_id, project)
    approve(state, prepared)
    result = await apply_in_worker(state, prepared.operation.operation_id)
    assert_applied(result, project)
