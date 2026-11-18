"""Windows review observations bind a separate persisted host apply proposal."""

import json
import os
from contextlib import closing, contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from test_apply_review import source, sql_facts
from test_windows_apply_review import project_handles
from typer.testing import CliRunner

from coding_harness.applying import prepare, review
from coding_harness.applying.execute import execute_apply
from coding_harness.applying.project import ApplyReviewRejected
from coding_harness.cli.main import app
from coding_harness.contracts.apply_operation import (
    WINDOWS_APPLY_WRITER,
    WINDOWS_ATOMIC_APPLY_WRITER,
    ApplyPlan,
)
from coding_harness.contracts.types import content_hash
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.state.apply import ApplyOperationRejected, ApplyOperations
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


@pytest.fixture
def windows_paths(tmp_path, monkeypatch):
    state, run, project, _ = source(tmp_path)
    alias = tmp_path / "alias to project"
    files = project_handles()
    files.add(1, "old.txt", 4, raw=b"delete\n")

    @contextmanager
    def project_at(path):
        yield (project, 1) if path == alias else (path, 1)

    files.project = project_at
    host = SimpleNamespace(name="nt")
    monkeypatch.setattr(review, "os", host)
    monkeypatch.setattr(prepare, "os", host)
    monkeypatch.setattr(review, "WindowsFiles", lambda: files)

    async def worker(_, arguments, **kwargs):
        assert arguments[-1] == str(alias) and kwargs["timeout_seconds"] == 30
        files.positions.clear()
        result = review.inspect_apply(state, run.run_id, alias)
        payload = {"review": result.model_dump(mode="json"), "review_hash": result.review_hash}
        return DockerOutput(0, json.dumps(payload).encode(), b"")

    monkeypatch.setattr(review.BoundedProcess, "call", worker)
    return state, run, project, alias, files


def test_windows_prepare_and_decision_do_not_enable_linux_or_consume_approval(windows_paths):
    state, run, project, alias, _ = windows_paths
    original_run = sql_facts(state, run.run_id)[0]
    invoke = CliRunner().invoke
    prefix = ["--state-dir", str(state)]
    checked = review.inspect_apply(state, run.run_id, alias)
    plan = prepare.plan_from_review(checked, project, writer_contract=WINDOWS_APPLY_WRITER)
    view = prepare._persist_plan(state, plan, 900)
    assert view.status == "WAITING_APPROVAL" and not view.execution_available
    operation_id = view.operation.operation_id
    approval_id = view.operation.approval_id
    assert invoke(app, [*prefix, "approve", run.run_id, approval_id, "--json"]).exit_code == 0
    result = invoke(app, [*prefix, "apply", operation_id, "--json"])
    assert result.exit_code == 4
    unsupported = (
        "APPLY_WINDOWS_ATOMIC_REPLACE_UNSUPPORTED"
        if os.name == "nt"
        else "APPLY_WRITER_PLATFORM_UNSUPPORTED"
    )
    assert json.loads(result.stdout)["error_code"] == unsupported
    with pytest.raises(ApplyOperationRejected, match=unsupported):
        execute_apply(state, operation_id)

    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        operations = ApplyOperations(store)
        with pytest.raises(ApplyOperationRejected, match=unsupported):
            operations.begin(operation_id)
        persisted = operations.view(operation_id)
        operation, approval = persisted.operation, persisted.approval.approval
        plan = operation.plan
        assert plan.writer_contract == WINDOWS_APPLY_WRITER and plan.project_root_ref == str(
            project
        )
        assert plan.project_id == content_hash(str(project)) and plan.project_identity_hash
        assert plan.target_modes == dict.fromkeys(["new.txt", "old.txt", "src/main.py"])
        assert approval.binding == operation.binding and approval.action == operation.action
        assert approval.binding.baseline_hash == content_hash(
            plan.model_dump_json(
                include={"writer_contract", "project_id", "project_identity_hash", "entries"}
            )
        )
        assert approval.consumed_at is None and persisted.status == "APPROVED_NOT_APPLIED"
        assert not persisted.execution_available and persisted.file_journal == []
        assert persisted.files_written == 0 and store.read_run(run.run_id) == original_run
    assert (project / "src/main.py").read_bytes() == b"old\r\n"
    assert (project / "old.txt").is_file() and not (project / "new.txt").exists()


async def test_replaced_root_before_windows_preparation_creates_no_request(
    windows_paths, monkeypatch
):
    state, run, _, alias, files = windows_paths
    trusted_review = prepare.review_in_worker

    async def changed(*args):
        result = await trusted_review(*args)
        files.nodes[1] = replace(files.nodes[1], file_id=b"z" * 16)
        return result

    monkeypatch.setattr(prepare, "review_in_worker", changed)
    with pytest.raises(ApplyReviewRejected, match="APPLY_PREPARATION_TARGET_CHANGED"):
        await prepare.prepare_apply(state, run.run_id, alias)
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        assert store.db.execute("SELECT COUNT(*) FROM apply_operations").fetchone() == (0,)
        assert store.approvals(run.run_id) == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("current_mode", 0o600),
        ("current_executable", True),
        ("result_executable", True),
        ("operation", "create"),
        ("current_hash", "a" * 64),
    ],
)
def test_windows_plan_rejects_incompatible_file_observations(windows_paths, field, value):
    state, run, project, alias, _ = windows_paths
    result = review.inspect_apply(state, run.run_id, alias)
    plan = prepare.plan_from_review(result, project, writer_contract=WINDOWS_APPLY_WRITER)
    payload = plan.model_dump(mode="json")
    update = next(entry for entry in payload["entries"] if entry["operation"] == "update")
    update[field] = value
    with pytest.raises(ValidationError, match="Windows apply plan contains"):
        ApplyPlan.model_validate(payload)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows review and proposal worker")
async def test_native_windows_preparation_creates_only_a_pending_plan(tmp_path):
    state, run, project, _ = source(tmp_path)
    view = await prepare.prepare_apply(state, run.run_id, project)
    assert view.status == "WAITING_APPROVAL" and view.execution_available
    assert view.operation.plan.writer_contract == WINDOWS_ATOMIC_APPLY_WRITER
    assert view.approval.approval.binding == view.operation.binding
    assert (project / "src/main.py").read_bytes() == b"old\r\n"
    assert not (project / "new.txt").exists() and not (project / "src/.harness").exists()
