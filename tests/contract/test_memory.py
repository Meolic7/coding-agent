"""Synthetic Docker evidence only. These tests never execute/import the target project."""

import io
import json
import os
import sqlite3
import tarfile

import pytest
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.contracts.types import (
    Budget,
    Decision,
    ExecutionIdentity,
    RunStatus,
    ToolAttempt,
    ToolResult,
    content_hash,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.memory.service import ProjectMemories
from coding_harness.memory.sources import MemoryRejected
from coding_harness.runtime.workspaces import create_snapshot, export_archive
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import normalize

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="Secure file reads require POSIX"),
]
runner = CliRunner()
IMAGE = "sha256:" + "1" * 64
FILES = {
    "src/value.py": b"raise RuntimeError('never execute target')\n",
    "tests/test_value.py": b"# inert\n",
}


def attempt(store, run, tool="run_command", args=None, exit_code=0, tool_call_id=None):
    action = normalize(tool, args or {"argv": ["python", "-m", "pytest", "-q", "tests"]})
    selected = ToolAttempt(
        attempt_id=new_id("attempt"),
        run_id=run.run_id,
        tool_call_id=tool_call_id or new_id("call"),
        action=action,
        decision=Decision(
            effect="ALLOW",
            reason_code="SYNTHETIC_TEST_ONLY",
            policy_revision=run.policy_revision,
            action_hash=action.arguments_hash,
        ),
        status="PREPARED",
    )
    store.prepare_attempt(selected)
    store.start_attempt(
        selected.attempt_id,
        ExecutionIdentity(
            backend="docker",
            execution_id="synthetic-not-executed",
            run_id=run.run_id,
            attempt_id=selected.attempt_id,
        ),
    )
    store.finish_attempt(
        selected.attempt_id,
        ToolResult(
            tool_call_id=selected.tool_call_id,
            status="succeeded" if exit_code == 0 else "failed",
            exit_code=exit_code,
            stdout_preview="DO_NOT_RETAIN_OUTPUT_CANARY",
        ),
    )
    return selected


def source(
    tmp_path,
    *,
    mode="docker",
    purpose="agent",
    status=RunStatus.COMPLETED,
    argv=None,
    exit_code=0,
    final=None,
    later=False,
):
    project, state = tmp_path / "项目", tmp_path / "state"
    project.mkdir()
    for path, data in FILES.items():
        destination = project / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    store = SQLiteStore(state / "state.sqlite3")
    run = Application.initialize_run(
        store,
        "SYNTHETIC memory source, no real execution",
        Budget(),
        content_hash("config"),
        content_hash(str(project)),
        mode,
        purpose=purpose,
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    root = state / "runs" / run.run_id
    snapshot = create_snapshot(project, root / "snapshot")
    store.event(
        run.run_id,
        "workspace.prepared",
        {
            "snapshot_id": snapshot.snapshot_id,
            "manifest_hash": snapshot.manifest_hash,
            "image_id": IMAGE,
        },
    )
    selected = attempt(
        store,
        run,
        args={"argv": argv or ["python", "-m", "pytest", "-q", "tests"]},
        exit_code=exit_code,
    )
    if later:
        attempt(
            store,
            run,
            "edit_file",
            {
                "path": "src/value.py",
                "operation": "update",
                "expected_hash": content_hash(FILES["src/value.py"].decode()),
                "content": "# later change\n",
            },
        )
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for path, data in (FILES if final is None else final).items():
            member = tarfile.TarInfo(path)
            member.size, member.mode = len(data), 0o644
            archive.addfile(member, io.BytesIO(data))
    raw.seek(0)
    exported = export_archive(raw, root / "snapshot", root / "changes")
    store.event(
        run.run_id,
        "workspace.exported",
        {
            "complete": exported.complete,
            "changeset_hash": exported.changeset_hash,
        },
    )
    store.transition(run.run_id, status)
    return ProjectMemories(store, state, project), run, selected, root


def test_evidence_is_bounded_scoped_idempotent_and_survives_restart(tmp_path):
    service, run, selected, _ = source(tmp_path)
    try:
        old_run, old_messages = (
            service.store.read_run(run.run_id),
            service.store.messages(run.run_id),
        )
        memory = service.record(run.run_id, selected.attempt_id)
        assert memory.validity == "UNCHECKED" and memory.trust_level == "observed_exit_zero"
        assert len(memory.source_event_ids) == 4 and memory.image_id == IMAGE
        assert memory.source_file_hashes == {
            p: content_hash(data.decode()) for p, data in FILES.items()
        }
        assert "DO_NOT_RETAIN_OUTPUT_CANARY" not in memory.model_dump_json()
        assert service.record(run.run_id, selected.attempt_id) == memory
        assert service.check()[0].validity == "MATCHING"
        service.disable(memory.memory_id)
        assert service.record(run.run_id, selected.attempt_id).disabled
        assert service.check()[0].disabled
        assert service.store.read_run(run.run_id) == old_run
        assert service.store.messages(run.run_id) == old_messages
        assert service.store.usages(run.run_id) == []
        assert service.store.model_requests(run.run_id) == []
    finally:
        service.store.close()
    reopened = SQLiteStore(service.state_dir / "state.sqlite3")
    try:
        assert reopened.read_memory(service.project_id, memory.memory_id).disabled
    finally:
        reopened.close()


@pytest.mark.parametrize("change", ["edit", "add", "delete", "mode"])
def test_whole_file_inventory_changes_invalidate_memory(tmp_path, change):
    service, run, selected, _ = source(tmp_path)
    try:
        service.record(run.run_id, selected.attempt_id)
        assert service.check()[0].validity == "MATCHING"
        path = service.project / "src/value.py"
        if change == "edit":
            path.write_bytes(b"# changed\n")
        elif change == "add":
            (service.project / "new.py").write_bytes(b"# new\n")
        elif change == "delete":
            path.unlink()
        else:
            path.chmod(0o755)
        assert service.check()[0].validity == "POSSIBLY_STALE"
    finally:
        service.store.close()


def test_final_frozen_inventory_binds_updates_additions_and_deletions(tmp_path):
    final = {"src/value.py": b"# fixed\n", "tests/new_test.py": b"# new\n"}
    service, run, selected, _ = source(tmp_path, final=final)
    try:
        memory = service.record(run.run_id, selected.attempt_id)
        assert memory.source_file_hashes == {p: content_hash(v.decode()) for p, v in final.items()}
        assert service.check()[0].validity == "POSSIBLY_STALE"  # Original project was not applied.
        (service.project / "tests/test_value.py").unlink()
        for path, data in final.items():
            (service.project / path).write_bytes(data)
        assert service.check()[0].validity == "MATCHING"
    finally:
        service.store.close()


def test_failed_or_incomplete_scan_revokes_previous_match_without_following_links(tmp_path):
    service, run, selected, _ = source(tmp_path)
    outside = tmp_path / "outside-canary"
    outside.write_bytes(b"DO_NOT_READ_SECRET")
    try:
        service.record(run.run_id, selected.attempt_id)
        assert service.check()[0].validity == "MATCHING"
        (service.project / "unexpected-link").symlink_to(outside)
        memory = service.check()[0]
        assert memory.validity == "UNKNOWN" and memory.checked_manifest_hash is None
        assert memory.check_reason == "PROJECT_CHECK_UNAVAILABLE"
        assert outside.read_bytes() == b"DO_NOT_READ_SECRET"
    finally:
        service.store.close()


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"mode": "simulated"}, "MEMORY_SOURCE_NOT_COMPLETED_AGENT"),
        ({"purpose": "grader"}, "MEMORY_SOURCE_NOT_COMPLETED_AGENT"),
        ({"status": RunStatus.FAILED}, "MEMORY_SOURCE_NOT_COMPLETED_AGENT"),
        ({"status": RunStatus.RECOVERY_REQUIRED}, "MEMORY_SOURCE_NOT_COMPLETED_AGENT"),
        ({"exit_code": 1}, "MEMORY_COMMAND_NOT_OBSERVED"),
        ({"later": True}, "MEMORY_LATER_MUTATION"),
        ({"argv": ["python", "-c", "print('secret')"]}, "MEMORY_COMMAND_NOT_SUPPORTED"),
        ({"argv": ["pytest", "--api-key=secret"]}, "MEMORY_COMMAND_NOT_SUPPORTED"),
        ({"argv": ["pytest", "grader/test_hidden.py"]}, "MEMORY_EVALUATION_DATA_FORBIDDEN"),
        ({"argv": ["pytest", "-p", "some_plugin"]}, "MEMORY_COMMAND_NOT_SUPPORTED"),
        ({"argv": ["python", "-m", "build", "--wheel"]}, "MEMORY_COMMAND_NOT_SUPPORTED"),
        ({"argv": ["python", "-m", "build", "--no-isolation"]}, "MEMORY_COMMAND_NOT_SUPPORTED"),
        (
            {"argv": ["python", "-m", "build", "--no-isolation", "--wheel", "--outdir=private"]},
            "MEMORY_COMMAND_NOT_SUPPORTED",
        ),
        (
            {"argv": ["python", "-m", "build", "--no-isolation", "--wheel", "../outside"]},
            "MEMORY_COMMAND_NOT_SUPPORTED",
        ),
        (
            {"argv": ["python", "-m", "build", "--no-isolation", "--sdist", "--sdist"]},
            "MEMORY_COMMAND_NOT_SUPPORTED",
        ),
        (
            {"argv": ["python", "-m", "build", "--no-isolation", "--sdist"], "exit_code": 1},
            "MEMORY_COMMAND_NOT_OBSERVED",
        ),
    ],
)
def test_non_evidence_sources_and_unsafe_command_content_are_rejected(tmp_path, changes, reason):
    service, run, selected, _ = source(tmp_path, **changes)
    try:
        with pytest.raises(MemoryRejected, match=reason):
            service.record(run.run_id, selected.attempt_id)
        assert service.memories() == []
    finally:
        service.store.close()


@pytest.mark.parametrize("format_flag", ["--wheel", "--sdist"])
def test_record_command_classifies_successful_build_and_preserves_evidence(tmp_path, format_flag):
    argv = ["python", "-m", "build", "--no-isolation", format_flag]
    service, run, selected, _ = source(tmp_path, argv=argv)
    try:
        attempts = service.store.attempts(run.run_id)
        invocation = runner.invoke(
            app,
            [
                "--state-dir",
                str(service.state_dir),
                "memory",
                "record-command",
                run.run_id,
                selected.attempt_id,
                "--project",
                str(service.project),
                "--json",
            ],
        )
        assert invocation.exit_code == 0, invocation.output
        payload = json.loads(invocation.stdout)
        saved = service.memories()[0]
        assert payload["commands_executed"] == 0
        assert payload["memory"]["kind"] == saved.kind == "observed_build_command"
        assert saved.content.argv == argv and saved.content.exit_code == 0
        assert "DO_NOT_RETAIN_OUTPUT_CANARY" not in saved.model_dump_json()
        assert service.record(run.run_id, selected.attempt_id) == saved
        assert service.check()[0].validity == "MATCHING"
        assert service.store.attempts(run.run_id) == attempts
    finally:
        service.store.close()


def test_registered_evaluation_cannot_provide_build_memory(tmp_path):
    service, run, selected, _ = source(
        tmp_path, argv=["python", "-m", "build", "--no-isolation", "--wheel"]
    )
    try:
        service.store.event(run.run_id, "run.registered_trial", {"trial_id": "synthetic"})
        with pytest.raises(MemoryRejected, match="MEMORY_EVALUATION_DATA_FORBIDDEN"):
            service.record(run.run_id, selected.attempt_id)
        assert service.memories() == []
    finally:
        service.store.close()


def test_project_scope_applies_to_admission_list_disable_and_delete(tmp_path):
    service, run, selected, _ = source(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    try:
        memory = service.record(run.run_id, selected.attempt_id)
        wrong = ProjectMemories(service.store, service.state_dir, other)
        assert wrong.memories() == []
        with pytest.raises(MemoryRejected, match="MEMORY_PROJECT_MISMATCH"):
            wrong.record(run.run_id, selected.attempt_id)
        with pytest.raises(KeyError):
            wrong.disable(memory.memory_id)
        with pytest.raises(KeyError):
            wrong.delete(memory.memory_id)
        assert not service.memories()[0].disabled
    finally:
        service.store.close()


@pytest.mark.parametrize("kind", ["blob", "audit", "incomplete", "duplicate_json", "symlink"])
def test_tampered_source_artifacts_cannot_create_memory(tmp_path, kind):
    service, run, selected, root = source(tmp_path)
    try:
        if kind == "blob":
            digest = content_hash(FILES["src/value.py"].decode())
            (root / "snapshot/blobs" / digest).write_bytes(b"corrupt")
        elif kind == "audit":
            service.store.event(run.run_id, "workspace.exported", {"complete": True})
        elif kind == "incomplete":
            path = root / "changes/changes.json"
            raw = json.loads(path.read_text())
            raw["complete"] = False
            path.write_text(json.dumps(raw))
        elif kind == "duplicate_json":
            path = root / "snapshot/manifest.json"
            path.write_text('{"schema_version": 1, "schema_version": 1}')
        else:
            (root / "snapshot/manifest.json").rename(root / "snapshot/original.json")
            (root / "snapshot/manifest.json").symlink_to(root / "snapshot/original.json")
        with pytest.raises(MemoryRejected):
            service.record(run.run_id, selected.attempt_id)
        assert service.memories() == []
    finally:
        service.store.close()


@pytest.mark.parametrize("operation", ["record", "disable", "delete", "check"])
def test_memory_mutation_and_event_roll_back_together(tmp_path, monkeypatch, operation):
    service, run, selected, _ = source(tmp_path)
    try:
        memory = None if operation == "record" else service.record(run.run_id, selected.attempt_id)
        before = service.memories(), service.store.events(run.run_id)

        def fail(*args):
            raise sqlite3.OperationalError("injected memory audit failure")

        monkeypatch.setattr(service.store, "_event", fail)
        with pytest.raises(sqlite3.OperationalError):
            if operation == "record":
                service.record(run.run_id, selected.attempt_id)
            elif operation == "disable":
                service.disable(memory.memory_id)
            elif operation == "delete":
                service.delete(memory.memory_id)
            else:
                service.check()
        assert (service.memories(), service.store.events(run.run_id)) == before
    finally:
        service.store.close()


def test_cli_manages_memory_without_models_commands_or_state_for_empty_listing(tmp_path):
    project = tmp_path / "empty"
    project.mkdir()
    state = tmp_path / "no-state"
    result = runner.invoke(
        app, ["--state-dir", str(state), "memory", "list", "--project", str(project), "--json"]
    )
    assert result.exit_code == 0 and json.loads(result.stdout)["memories"] == []
    assert not state.exists()
    service, run, selected, _ = source(tmp_path)
    prefix = ["--state-dir", str(service.state_dir), "memory"]
    suffix = ["--project", str(service.project), "--json"]
    try:
        result = runner.invoke(
            app, [*prefix, "record-command", run.run_id, selected.attempt_id, *suffix]
        )
        assert result.exit_code == 0, result.output
        memory_id = json.loads(result.stdout)["memory"]["memory_id"]
        for operation in ["list", "check", "disable", "delete"]:
            args = [memory_id] if operation in {"disable", "delete"} else []
            result = runner.invoke(app, [*prefix, operation, *args, *suffix])
            assert result.exit_code == 0, result.output
            assert json.loads(result.stdout)["commands_executed"] == 0
        assert service.memories() == []
        assert service.store.events(run.run_id)[-1].kind == "memory.deleted"
    finally:
        service.store.close()


def test_check_failure_has_nonzero_cli_exit_and_keeps_disabled_state(tmp_path):
    service, run, selected, _ = source(tmp_path)
    try:
        memory = service.record(run.run_id, selected.attempt_id)
        service.disable(memory.memory_id)
        (service.project / "link").symlink_to(tmp_path / "not-present")
        result = runner.invoke(
            app,
            [
                "--state-dir",
                str(service.state_dir),
                "memory",
                "check",
                "--project",
                str(service.project),
                "--json",
            ],
        )
        assert result.exit_code == 6
        response = json.loads(result.stdout)
        assert response["status"] == "CHECK_UNAVAILABLE"
        assert response["memories"][0]["validity"] == "UNKNOWN"
        assert response["memories"][0]["disabled"] is True
    finally:
        service.store.close()


def test_control_project_overlap_is_rejected_before_opening_sqlite(tmp_path, monkeypatch):
    def forbidden(*args):
        raise AssertionError("must not open a project control database")

    monkeypatch.setattr("coding_harness.cli.main.SQLiteStore", forbidden)
    result = runner.invoke(
        app,
        [
            "--state-dir",
            str(tmp_path / "state"),
            "memory",
            "list",
            "--project",
            str(tmp_path),
            "--json",
        ],
    )
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error_code"] == "MEMORY_CONTROL_DIRECTORY_OVERLAP"


@pytest.mark.parametrize("tamper", ["old_hash", "duplicate", "collision", "rebound_export"])
def test_rehashed_candidate_cannot_bypass_file_validation_or_sql_source_binding(tmp_path, tamper):
    service, run, selected, root = source(tmp_path, final={**FILES, "new.py": b"# new\n"})
    try:
        path = root / "changes/changes.json"
        raw = json.loads(path.read_text())
        change = raw["changes"][0]
        if tamper == "old_hash":
            change.update(operation="update", old_hash="0" * 64)
        elif tamper == "duplicate":
            raw["changes"].append(change.copy())
        elif tamper == "collision":
            change["path"] = "src"
        else:
            replacement = b"# substituted\n"
            digest = content_hash(replacement.decode())
            (root / "changes/blobs" / digest).write_bytes(replacement)
            change.update(new_hash=digest, size=len(replacement))
        raw["changeset_hash"] = manifest_hash(raw["changes"])
        path.write_text(json.dumps(raw))
        with pytest.raises(MemoryRejected):
            service.record(run.run_id, selected.attempt_id)
        assert service.memories() == []
    finally:
        service.store.close()


def test_source_ids_are_validated_before_constructing_paths(tmp_path):
    service, run, selected, _ = source(tmp_path)
    try:
        with pytest.raises(MemoryRejected, match="MEMORY_SOURCE_ID_INVALID"):
            service.record("../../outside", selected.attempt_id)
        with pytest.raises(MemoryRejected, match="MEMORY_SOURCE_ID_INVALID"):
            service.record(run.run_id, "../../outside")
    finally:
        service.store.close()
