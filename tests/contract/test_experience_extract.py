"""Synthetic audit fixtures. No project code, network, or model execution."""

import io
import tarfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from pydantic import JsonValue

from coding_harness.contracts.types import (
    Budget,
    Decision,
    ExecutionIdentity,
    RunCancellation,
    RunStatus,
    ToolAttempt,
    ToolResult,
    content_hash,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.memory.experience_extract import Observation, extract
from coding_harness.memory.sources import admit_command, frozen_files
from coding_harness.runtime.workspaces import _control_io_path, create_snapshot, export_archive
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.contract
BASE = "sha256:" + "1" * 64
OTHER = "sha256:" + "2" * 64
SECRET = "NO_SECRET_IN_OBSERVATION"
CMD = ["python", "-m", "pytest", "-q", "tests"]
SOURCE = "src/calculator.py"


class Trace:
    def __init__(self, state: Path, store: SQLiteStore, project: Path, task: str = SECRET) -> None:
        self.state = state
        self.store = store
        self.project_id = content_hash(str(project.resolve()))
        self.run = Application.initialize_run(
            store, task, Budget(), content_hash("model"), self.project_id, "docker"
        )
        self.rid = self.run.run_id
        self.root = state / "runs" / self.rid
        self.files = {SOURCE: "old", "tests/test_value.py": "# test"}
        project.mkdir(exist_ok=True)
        for name, text in self.files.items():
            path = project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        store.transition(self.rid, RunStatus.RUNNING)
        snapshot = create_snapshot(project, self.root / "snapshot")
        store.event(
            self.rid,
            "workspace.prepared",
            {
                "image_id": BASE,
                "manifest_hash": snapshot.manifest_hash,
                "snapshot_id": snapshot.snapshot_id,
            },
        )

    def attempt(self, tool: str, result: ToolResult, args: dict[str, JsonValue]) -> str:
        action = normalize(tool, args)
        aid = new_id("attempt")
        self.store.prepare_attempt(
            ToolAttempt(
                attempt_id=aid,
                run_id=self.rid,
                tool_call_id=result.tool_call_id,
                action=action,
                status="PREPARED",
                decision=Decision(
                    effect="ALLOW",
                    reason_code="FIXTURE",
                    action_hash=action.arguments_hash,
                    policy_revision=self.run.policy_revision,
                ),
            )
        )
        self.store.start_attempt(
            aid,
            ExecutionIdentity(
                backend="docker", execution_id="fixture", run_id=self.rid, attempt_id=aid
            ),
        )
        self.store.finish_attempt(aid, result)
        return aid

    def command(
        self, argv: list[str], code: int = 0, simulated: bool = False, cwd: str = "."
    ) -> str:
        return self.attempt(
            "run_command",
            ToolResult(
                tool_call_id=new_id("call"),
                status="succeeded" if code == 0 else "failed",
                exit_code=code,
                stdout_preview=SECRET,
                stderr_preview=f"ModuleNotFoundError: {SECRET}",
                data={"simulated": simulated},
            ),
            {"argv": [*argv], "cwd": cwd, "verification": SECRET},
        )

    def edit(self, path: str = SOURCE, mismatch: bool = False) -> str:
        before = self.files.get(path)
        value = SECRET + " updated"
        self.files[path] = value
        return self.attempt(
            "edit_file",
            ToolResult(
                tool_call_id=new_id("call"),
                status="succeeded",
                data={
                    "simulated": False,
                    "content_hash": content_hash("bad" if mismatch else value),
                },
            ),
            {
                "operation": "update" if before else "create",
                "path": path,
                "expected_hash": content_hash(before) if before else None,
                "content": value,
            },
        )

    def listing(self, truncated: bool = False) -> str:
        return self.attempt(
            "list_files",
            ToolResult(
                tool_call_id=new_id("call"),
                status="succeeded",
                data={"simulated": False, "paths": [*sorted(self.files)]},
                truncated=truncated,
            ),
            {"path": "."},
        )

    def finish(self, status: RunStatus = RunStatus.COMPLETED) -> None:
        if status == RunStatus.FAILED:
            self.store.transition(self.rid, status)
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as tar:
            for name, text in self.files.items():
                entry = tarfile.TarInfo(name)
                payload = text.encode("utf-8")
                entry.size = len(payload)
                tar.addfile(entry, io.BytesIO(payload))
        stream.seek(0)
        change = export_archive(stream, self.root / "snapshot", self.root / "changes")
        assert change.complete
        self.store.event(
            self.rid,
            "workspace.exported",
            {"complete": True, "changeset_hash": change.changeset_hash},
        )
        if status == RunStatus.CANCELLED:
            self.store.request_cancel(self.rid)
            self.store.record_cancel(
                RunCancellation(run_id=self.rid, stopped=True, cleanup_status="NOT_REQUIRED")
            )
        elif status != RunStatus.FAILED:
            self.store.transition(self.rid, status)

    def recall(self) -> list[Observation]:
        return extract(self.store, self.state, self.project_id, self.rid)


@pytest.fixture
def trace(tmp_path: Path) -> Iterator[Trace]:
    state = tmp_path / "control"
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        yield Trace(state, store, tmp_path / "project")


@pytest.mark.parametrize(
    ("argv", "kind"),
    [
        (CMD, "test"),
        (["python", "-m", "build", "--no-isolation", "--wheel"], "build"),
        (["npm", "run", "build"], "build"),
        (["pnpm", "test"], "test"),
        (["go", "test", "./..."], "test"),
        (["cargo", "test", "--locked"], "test"),
        (["node", "--test"], "test"),
    ],
)
def test_success_and_deterministic_replay(trace: Trace, argv: list[str], kind: str) -> None:
    aid = trace.command(argv)
    trace.finish()
    (item,) = trace.recall()
    assert item.kind == kind and item.attempt_ids == (aid,)
    assert " ".join(argv) in item.summary and SECRET not in repr(item)
    if argv == CMD:
        legacy = admit_command(trace.store, trace.state, trace.project_id, trace.rid, aid)
        assert legacy.source_manifest_hash == item.manifest_hash
    trace.store.event(trace.rid, "experience.learned", {"count": 1})
    with closing(SQLiteStore.read_only(trace.state / "state.sqlite3")) as reader:
        assert extract(reader, trace.state, trace.project_id, trace.rid) == [item]


def test_recovery_requires_compatible_argv_and_frozen_edit(trace: Trace) -> None:
    fail = trace.command(CMD, 1)
    edit = trace.edit()
    trace.store.event(trace.rid, "environment.selected", {"image": OTHER})
    success = trace.command(CMD)
    listing = trace.listing()
    trace.finish()
    before, _, final = frozen_files(trace.root)
    items = {item.kind: item for item in trace.recall()}
    assert items.keys() == {"change", "recovery", "structure"}
    assert items["recovery"].attempt_ids == (fail, edit, success)
    assert "ModuleNotFoundError" in items["recovery"].terms
    assert SOURCE in items["recovery"].summary
    assert items["structure"].attempt_ids == (listing,)
    assert items["change"].attempt_ids == (edit,)
    assert SECRET not in repr(items)
    for item in items.values():
        assert item.manifest_hash == manifest_hash([entry.model_dump() for entry in final])
        assert item.manifest_hash != before.manifest_hash
        assert item.image_id == BASE
    trace.store.db.execute(
        "UPDATE events SET data=json_set(data,'$.payload.image',?) WHERE run_id=? "
        "AND json_extract(data,'$.kind')='environment.selected'",
        (BASE, trace.rid),
    )
    assert trace.recall()[0].evidence_hash != items["recovery"].evidence_hash


@pytest.mark.parametrize("status", [RunStatus.COMPLETED, RunStatus.FAILED])
def test_failed_command_preserves_only_markers(trace: Trace, status: RunStatus) -> None:
    trace.command(["npm", "test"], 1)
    trace.finish(status)
    (item,) = trace.recall()
    assert item.kind == "failure" and "ModuleNotFoundError" in item.summary
    assert SECRET not in repr(item)


def test_unrelated_success_does_not_imply_recovery(trace: Trace) -> None:
    trace.command(CMD, 1)
    trace.command(["node", "--test"])
    trace.finish()
    assert [x.kind for x in trace.recall()] == ["test"]


@pytest.mark.parametrize(
    "argv",
    [
        ["sh", "-c", "pytest -q"],
        ["npm", "run", SECRET],
        ["pytest", "-k", SECRET],
        ["pytest", "https://invalid"],
        ["pytest", "nonexistent.py"],
        ["python", "-c", SECRET],
    ],
)
def test_never_copy_arbitrary_arguments(trace: Trace, argv: list[str]) -> None:
    trace.command(argv)
    trace.finish()
    assert not trace.recall()


def test_no_historical_success_for_later_mutation_or_corrupt_edit(trace: Trace) -> None:
    trace.command(CMD)
    trace.edit(mismatch=True)
    trace.listing(truncated=True)
    trace.finish()
    assert not trace.recall()


def test_private_paths_skipped_even_if_present_in_export(trace: Trace) -> None:
    trace.edit("src/password_backup.py")
    trace.listing()
    trace.finish()
    assert trace.recall()
    assert "password_backup" not in repr(trace.recall())


@pytest.mark.parametrize(
    "status",
    [RunStatus.CANCELLED, RunStatus.RECOVERY_REQUIRED, RunStatus.BUDGET_EXCEEDED, RunStatus.FAILED],
)
def test_ineligible_run_does_not_teach_success(trace: Trace, status: RunStatus) -> None:
    trace.command(CMD)
    trace.finish(status)
    assert not trace.recall()


def test_wrong_project_simulated_or_trial(trace: Trace) -> None:
    trace.command(CMD, simulated=True)
    trace.finish()
    assert not trace.recall()
    assert not extract(trace.store, trace.state, "0" * 64, trace.rid)
    assert not extract(trace.store, trace.state, trace.project_id, "../escape")


def test_trial_and_tamper(trace: Trace) -> None:
    trace.command(CMD)
    trace.finish()
    assert trace.recall()
    trace.store.event(trace.rid, "run.registered_trial", {})
    assert not trace.recall()


@pytest.mark.parametrize(
    "kind", ["tool.started", "policy.decided", "tool.completed", "workspace.exported"]
)
def test_audit_corruption_revokes_evidence(trace: Trace, kind: str) -> None:
    trace.command(CMD)
    trace.finish()
    assert trace.recall()
    trace.store.db.execute(
        "UPDATE events SET data=json_set(data,'$.payload',json('{}')) WHERE run_id=? "
        "AND json_extract(data,'$.kind')=?",
        (trace.rid, kind),
    )
    assert not trace.recall()


def test_corrupted_frozen_bytes_revoke_evidence(trace: Trace) -> None:
    trace.command(CMD)
    trace.finish()
    assert trace.recall()
    blob = trace.root / "snapshot/blobs" / content_hash("old")
    _control_io_path(blob).write_bytes(b"bad")
    assert not trace.recall()
