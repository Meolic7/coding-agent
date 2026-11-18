"""Windows control-read policy and native read-only command paths."""

import asyncio
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_cli_diff import fixture_export, invoke
from test_windows_snapshot import FixtureHandles

from coding_harness.config import Config
from coding_harness.contracts.recovery import CapturedResult
from coding_harness.contracts.types import (
    ExecutionIdentity,
    StopReason,
    TextDelta,
    ToolResult,
    TurnCompleted,
    content_hash,
)
from coding_harness.core.application import Application
from coding_harness.evaluation import files
from coding_harness.evaluation.candidates import CandidateRejected
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime import diff, export_recovery, result_capture, run_setup
from coding_harness.runtime.run_setup import (
    SetupRejected,
    load_saved_script,
    load_setup,
    save_setup,
)
from coding_harness.runtime.windows_files import WindowsReadUnsupported, WindowsReparsePoint
from coding_harness.runtime.workspaces import WorkspaceError

pytestmark = pytest.mark.contract


class SimulatedWindowsDirectory(files.EvaluationDirectory):
    def __enter__(self):
        self._windows = files._WindowsArtifactDirectory(self.path).__enter__()
        return self


def test_control_reader_copies_bytes_in_bounded_chunks_and_closes(tmp_path, monkeypatch):
    fixture = FixtureHandles()
    fixture.add(1, "nested 中文", 2, directory=True)
    raw = b"a" * 65536 + b"\r\n\x00\xff"
    fixture.add(2, "artifact.raw", 3, raw=raw)
    monkeypatch.setattr(files, "WindowsFiles", lambda: fixture)
    directory = SimulatedWindowsDirectory(tmp_path)
    with directory:
        assert directory.descriptor is None
        assert directory.read_relative("nested 中文/artifact.raw", len(raw)) == raw
    assert fixture.opened == ["nested 中文", "artifact.raw"] and fixture.reads == [3, 3, 3]
    with pytest.raises(ValueError, match="not open"):
        directory.read_relative("nested 中文/artifact.raw", len(raw))


@pytest.mark.parametrize(
    ("stage", "reason"),
    [
        ("oversized", "EVALUATION_ARTIFACT_SIZE_LIMIT"),
        ("linked", "EVALUATION_ARTIFACT_TYPE_INVALID"),
        ("indirect", "EVALUATION_ARTIFACT_TYPE_INVALID"),
        ("volume", "EVALUATION_ARTIFACT_TYPE_INVALID"),
        ("altered", "EVALUATION_ARTIFACT_CHANGED"),
        ("short", "EVALUATION_ARTIFACT_CHANGED"),
    ],
)
def test_xplat_windows_control_boundaries(tmp_path, monkeypatch, stage, reason):
    fixture = FixtureHandles()
    fixture.add(1, "context", 2, directory=True, attributes=0x410 if stage == "indirect" else None)
    fixture.add(2, "manifest.json", 3, raw=b"{}", links=2 if stage == "linked" else 1)
    if stage == "volume":
        fixture.nodes[3] = replace(fixture.nodes[3], volume=987)
    elif stage == "altered":
        fixture.late_change = 3
    elif stage == "short":
        fixture.content[3] = b"x"
    monkeypatch.setattr(files, "WindowsFiles", lambda: fixture)
    with SimulatedWindowsDirectory(tmp_path) as control:
        with pytest.raises(CandidateRejected, match=reason):
            control.read_relative("context/manifest.json", 1 if stage == "oversized" else 2)
    if stage not in {"altered", "short"}:
        assert fixture.reads == []
    if stage == "indirect":
        assert fixture.opened == ["context"]


@pytest.mark.parametrize("name", ["CONIN$.log", "directory/COM².log", "path?bad.json"])
def test_control_path_validation_precedes_all_child_opens(tmp_path, monkeypatch, name):
    fixture = FixtureHandles()
    monkeypatch.setattr(files, "WindowsFiles", lambda: fixture)
    with SimulatedWindowsDirectory(tmp_path) as control:
        with pytest.raises(CandidateRejected, match="EVALUATION_ARTIFACT_NAME_INVALID"):
            control.read_relative(name, 128)
    assert not fixture.opened


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (
            WindowsReadUnsupported("WINDOWS_LOCAL_DRIVE_REQUIRED"),
            "EVALUATION_SECURE_READ_UNSUPPORTED",
        ),
        (WindowsReparsePoint("PROJECT_ROOT_REPARSE"), "EVALUATION_DIRECTORY_INVALID"),
    ],
)
def test_rejected_root_does_not_open_control_artifact(tmp_path, monkeypatch, failure, reason):
    fixture = FixtureHandles()

    def blocked(_):
        raise failure

    fixture.project = blocked
    monkeypatch.setattr(files, "WindowsFiles", lambda: fixture)
    with pytest.raises(CandidateRejected, match=reason), SimulatedWindowsDirectory(tmp_path):
        pytest.fail("Invalid Windows root was accepted")


def test_posix_writers_never_use_cwd_when_only_reader_is_available(tmp_path, monkeypatch):
    identity = ExecutionIdentity(
        backend="docker",
        run_id="run_" + "1" * 32,
        attempt_id="attempt_" + "2" * 32,
        execution_id="3" * 64,
        container_name="harness-test",
    )
    receipt = CapturedResult(
        identity=identity,
        arguments_hash="4" * 64,
        result=ToolResult(status="succeeded", tool_call_id="call_fixture"),
    )
    monkeypatch.chdir(tmp_path)
    canary = tmp_path / f"result-{identity.attempt_id}.json"
    canary.write_bytes(b"unrelated cwd data")

    class ReadOnlyDirectory(files.EvaluationDirectory):
        def __enter__(self):
            return self

    monkeypatch.setattr(result_capture, "EvaluationDirectory", ReadOnlyDirectory)
    monkeypatch.setattr(export_recovery, "EvaluationDirectory", ReadOnlyDirectory)
    monkeypatch.setattr(export_recovery, "os", SimpleNamespace(name="posix"))
    capture = result_capture.DockerResultCapture(tmp_path / "control")
    assert capture.save(receipt) is False
    capture.discard(identity)
    assert canary.read_bytes() == b"unrelated cwd data"
    calls = (
        (export_recovery.prepare_export, identity.attempt_id),
        (export_recovery.preserve_export, identity.attempt_id),
        (
            export_recovery.publish_export,
            tmp_path / "control" / "recovery-exports" / identity.attempt_id,
        ),
    )
    for operation, value in calls:
        with pytest.raises(WorkspaceError, match="EXPORT_RECOVERY_SECURE_WRITE_UNSUPPORTED"):
            operation(tmp_path / "control", value)
    assert [item.name for item in tmp_path.iterdir()] == [canary.name]


async def test_diff_revalidates_windows_reader_against_independent_frozen_worker(
    tmp_path, store, monkeypatch
):
    state, key, target, changes = fixture_export(tmp_path, store)
    patch = (target / "changes.patch").read_bytes()

    def create_handles():
        result = FixtureHandles()
        result.add(1, "changes.json", 2, raw=(target / "changes.json").read_bytes())
        result.add(1, "changes.patch", 3, raw=patch)
        return result

    monkeypatch.setattr(files, "WindowsFiles", create_handles)
    monkeypatch.setattr(diff, "EvaluationDirectory", SimulatedWindowsDirectory)
    result = await diff.read_run_diff(state, key)
    assert result.changeset == changes and result.patch.encode() == patch
    patch = patch + b"tampered"
    with pytest.raises(diff.DiffRejected, match="DIFF_AUDIT_MISMATCH"):
        await diff.read_run_diff(state, key)


@pytest.mark.parametrize(
    "native",
    [
        False,
        pytest.param(
            True,
            marks=[
                pytest.mark.windows,
                pytest.mark.skipif(os.name != "nt", reason="Native Windows secure artifact reads"),
            ],
        ),
    ],
)
def test_windows_saved_setup_and_script_binding(tmp_path, store, monkeypatch, native):
    state = tmp_path / "control"
    config = Config()
    script = ScriptDefinition(
        turns=[[TextDelta(text="synthetic"), TurnCompleted(stop_reason=StopReason.END)]]
    )
    model = content_hash(f"scripted:{script.digest}:{config.revision}")
    run = Application.initialize_run(
        store, "fixture", config.run, model, "fixture-project", "docker"
    )
    directory = state / run.run_id
    directory.mkdir()
    image_id = "sha256:" + "1" * 64
    setup = save_setup(store, state, run, config, image_id, "scripted", script_hash=script.digest)
    raw = setup.model_dump_json().encode()
    setup_path = directory / "run-setup.json"
    script_path = directory / "run-script.json"
    files.write_new_control_file(script_path, script.model_dump_json().encode(), durable=False)
    with pytest.raises(FileExistsError):
        save_setup(store, state, run, config, image_id, "scripted", script_hash=script.digest)
    assert (
        len([event for event in store.events(run.run_id) if event.kind == "run.setup_saved"]) == 1
    )
    assert setup_path.read_bytes() == raw
    if not native:

        def create_handles():
            fixture = FixtureHandles()
            fixture.add(1, setup_path.name, 2, raw=setup_path.read_bytes())
            fixture.add(1, script_path.name, 3, raw=script_path.read_bytes())
            return fixture

        monkeypatch.setattr(files, "WindowsFiles", create_handles)
        monkeypatch.setattr(run_setup, "EvaluationDirectory", SimulatedWindowsDirectory)
    store.event(
        run.run_id,
        "model.configured",
        {
            "script_hash": script.digest,
            "config_revision": config.revision,
            "provider": "scripted",
        },
    )
    assert load_setup(store, state, run.run_id) == setup
    assert load_saved_script(state, setup, 0) == script
    setup_path.write_bytes(raw + b"\n")
    with pytest.raises(SetupRejected, match="RUN_SETUP_BINDING_MISMATCH"):
        load_setup(store, state, run.run_id)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows frozen export verification")
def test_native_windows_diff_with_independent_worker(tmp_path, store):
    state, key, target, changes = fixture_export(tmp_path, store)
    result = asyncio.run(diff.read_run_diff(state, key))
    assert (
        result.changeset == changes
        and result.patch.encode() == (target / "changes.patch").read_bytes()
    )
    assert invoke(state, key).exit_code == 0
