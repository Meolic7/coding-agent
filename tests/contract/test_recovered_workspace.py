"""Validate recovery snapshots using real tar and snapshot bytes, with simulated Docker."""

import io
import json
import os
import tarfile

import pytest
from test_checkpoint_restart import prepared
from test_cli_docker import ready
from test_docker_runner import IMAGE
from test_recovery import RecoveryDocker
from typer.testing import CliRunner

from coding_harness.bootstrap import _tool
from coding_harness.cli.main import app
from coding_harness.contracts.recovery import observation_hash
from coding_harness.contracts.types import (
    StopReason,
    TextDelta,
    TurnCompleted,
    content_hash,
    new_id,
)
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.state.checkpoints import Checkpoints
from coding_harness.state.locks import run_lock

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot reader"),
]


class CaptureDocker(RecoveryDocker):
    def __init__(self, run_id, attempts):
        super().__init__(run_id, attempts)
        self.volume = {"code.py": b"return_value = 9\n", "marker.txt": b"M", "dist/temp": b"cache"}
        self.volume_timestamp = "2026-11-18T00:00:00Z"
        self.created_helpers = []
        self.after_copy = lambda: None
        self.link = False
        self.cut_archive = False
        self.lose_create_response = False

    async def call(self, arguments, **kwargs):
        command = arguments[0]
        if command == "volume" and "{{json .}}" in arguments:
            self.calls.append(arguments)
            if self.missing_volume:
                return DockerOutput(1, b"", b"")
            return DockerOutput(
                0,
                json.dumps(
                    {
                        "Name": f"harness-{self.run_id}",
                        "Driver": "local",
                        "Scope": "local",
                        "Options": None,
                        "CreatedAt": self.volume_timestamp,
                        "Labels": {
                            "com.coding-harness.managed": "true",
                            "com.coding-harness.run": self.run_id,
                        },
                    }
                ).encode(),
                b"",
            )
        if command == "ps" and f"volume=harness-{self.run_id}" in arguments:
            self.calls.append(arguments)
            return DockerOutput(
                0, "\n".join(item["id"] for item in self.containers.values()).encode(), b""
            )
        if command == "create":
            self.calls.append(arguments)
            assert "--read-only" in arguments and "--cpus" in arguments
            assert (
                f"type=volume,src=harness-{self.run_id},dst=/workspace,volume-nocopy,readonly"
                in arguments
            )
            name = arguments[arguments.index("--name") + 1]
            self.add(name.removeprefix("harness-"), status="created")
            identity = self.containers[name]["id"]
            self.created_helpers.append(identity)
            if self.lose_create_response:
                raise TimeoutError("synthetic create response lost")
            return DockerOutput(0, identity.encode(), b"")
        if command in {"inspect", "rm"}:
            found = next(
                (item for item in self.containers.values() if item["id"] == arguments[-1]), None
            )
            if found:
                if command == "inspect":
                    arguments = [*arguments[:-1], found["name"][1:]]
                else:
                    self.calls.append(arguments)
                    assert (
                        found["id"] in self.created_helpers
                        and found["state"]["Status"] == "created"
                    )
                    del self.containers[found["name"][1:]]
                    return DockerOutput(0, found["id"].encode(), b"")
        return await super().call(arguments, **kwargs)

    async def copy_out(self, arguments, destination, **kwargs):
        self.calls.append(arguments)
        identity = self.created_helpers[-1]
        assert arguments == ["cp", f"{identity}:/workspace/.", "-"]
        with tarfile.open(destination, "w") as archive:
            if self.link:
                link = tarfile.TarInfo("link")
                link.type, link.linkname = tarfile.SYMTYPE, "/outside"
                archive.addfile(link)
            for path, data in self.volume.items():
                item = tarfile.TarInfo(path)
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))
        if self.cut_archive:
            destination.write_bytes(destination.read_bytes()[:2048])
        self.after_copy()


def setup_capture(tmp_path, monkeypatch, store):
    state, run_id, project, script, original, snapshot_dir = prepared(
        store, tmp_path, image_id=IMAGE
    )
    source = CaptureDocker(run_id, store.attempts(run_id))
    ready(monkeypatch)
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: source)
    monkeypatch.setattr("coding_harness.runtime.recovered_workspace.DockerCLI", lambda: source)
    cli = CliRunner()
    result = cli.invoke(app, ["--state-dir", str(state), "resume", run_id, "--json"])
    assert result.exit_code == 6, result.output
    observed = json.loads(result.stdout)["observation_hash"]
    return state, run_id, observed, source, project, script, original, snapshot_dir


def capture(state, run_id, observed_hash):
    return CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "capture-recovery-workspace",
            run_id,
            "--observation-hash",
            observed_hash,
            "--json",
        ],
    )


def inspect(state, run_id):
    return CliRunner().invoke(
        app,
        ["--state-dir", str(state), "inspect-checkpoint", run_id, "--current-workspace", "--json"],
    )


def restart(state, run_id, script, checkpoint_hash, *, current=True):
    args = [
        "--state-dir",
        str(state),
        "restart-checkpoint",
        run_id,
        "--checkpoint-hash",
        checkpoint_hash,
        "--task",
        "Inspect and change the captured work",
        "--script",
        str(script),
        "--json",
    ]
    if current:
        args.append("--current-workspace")
    return CliRunner().invoke(app, args)


def test_capture_exports_only_settled_bytes_and_restarts_in_a_new_volume(
    tmp_path, monkeypatch, store
):
    state, run_id, observed, source, project, script, original, snapshot_dir = setup_capture(
        tmp_path, monkeypatch, store
    )
    source.calls.clear()
    before = (store.read_run(run_id), store.attempts(run_id), store.messages(run_id))
    baseline = (snapshot_dir / "manifest.json").read_bytes()
    result = capture(state, run_id, observed)
    assert result.exit_code == 0, (result.output, result.exception)
    output = json.loads(result.stdout)
    assert output["status"] == "RECOVERY_WORKSPACE_CAPTURED"
    checkpoint = output["checkpoint"]
    assert checkpoint["source"]["basis"] == "recovered_workspace"
    assert checkpoint["file_count"] == 2
    assert not any(args[0] in {"start", "stop", "kill", "exec"} for args in source.calls)
    assert [args[0] for args in source.calls if args[0] in {"create", "cp", "rm"}] == [
        "create",
        "cp",
        "rm",
    ]
    assert before == (store.read_run(run_id), store.attempts(run_id), store.messages(run_id))
    assert (snapshot_dir / "manifest.json").read_bytes() == baseline

    # The captured bytes are enough after the original project and volume are gone.
    source.missing_volume = True
    previous_calls = list(source.calls)
    moved = project.rename(tmp_path / "renamed")
    inspected = inspect(state, run_id)
    assert inspected.exit_code == 0 and json.loads(inspected.stdout)["checkpoint"] == checkpoint
    assert source.calls == previous_calls
    script.write_text(
        ScriptDefinition(
            turns=[
                _tool("read_file", {"path": "marker.txt"}),
                _tool(
                    "edit_file",
                    {
                        "path": "code.py",
                        "operation": "update",
                        "content": "return_value = 12\n",
                        "expected_hash": content_hash("return_value = 9\n"),
                    },
                ),
                [
                    TextDelta(text="Replanned from captured workspace."),
                    TurnCompleted(stop_reason=StopReason.END),
                ],
            ]
        ).model_dump_json()
    )
    child_transport = ready(monkeypatch)
    started = restart(state, run_id, script, output["checkpoint_hash"])
    assert started.exit_code == 0, (started.output, started.exception)
    summary = json.loads(started.stdout)
    child_id = summary["run"]["run_id"]
    assert child_id != run_id
    assert summary["attempts"][0]["result"]["data"]["content"] == "M"
    assert summary["attempts"][1]["status"] == "SUCCEEDED"
    assert child_transport.volume == {"code.py": b"return_value = 12\n", "marker.txt": b"M"}
    assert source.volume["code.py"] == b"return_value = 9\n"
    assert (moved / "code.py").read_text() == original
    assert all(run_id not in arg for call in child_transport.calls for arg in call)
    child_before = list(child_transport.calls)
    repeated = restart(state, run_id, script, output["checkpoint_hash"])
    assert repeated.exit_code == 0
    assert restart(state, run_id, script, output["checkpoint_hash"], current=False).exit_code == 2
    assert child_transport.calls == child_before
    assert before == (store.read_run(run_id), store.attempts(run_id), store.messages(run_id))
    assert store.attempts(run_id)[0].status == "UNKNOWN"


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("stale", "RECOVERY_OBSERVATION_STALE"),
        ("foreign_mount", "RECOVERY_WORKSPACE_NOT_QUIESCENT"),
        ("attached_writer", "RECOVERY_WORKSPACE_NOT_QUIESCENT"),
        ("created_old_tool", "RECOVERY_WORKSPACE_NOT_QUIESCENT"),
        ("volume_changed", "RECOVERY_WORKSPACE_NOT_QUIESCENT"),
        ("new_mount", "RECOVERY_WORKSPACE_NOT_QUIESCENT"),
        ("unsafe_archive", "RECOVERY_WORKSPACE_CAPTURE_FAILED"),
        ("truncated_archive", "RECOVERY_WORKSPACE_CAPTURE_FAILED"),
        ("cancel", "RECOVERY_WORKSPACE_SOURCE_CHANGED"),
    ],
)
def test_capture_refuses_incomplete_or_changed_evidence(
    tmp_path, monkeypatch, store, fault, expected
):
    state, run_id, observed, source, *_ = setup_capture(tmp_path, monkeypatch, store)
    source.calls.clear()
    if fault == "stale":
        observed = "0" * 64
    if fault == "foreign_mount":
        source.add(new_id("attempt"), owner="foreign")
    if fault in {"attached_writer", "created_old_tool"}:
        attempt = store.attempts(run_id)[0]
        source.add(
            attempt.attempt_id,
            attempt.execution_identity,
            status="running" if fault == "attached_writer" else "created",
        )
    if fault == "volume_changed":
        source.after_copy = lambda: setattr(source, "volume_timestamp", "2026-11-18T01:00:00Z")
    if fault == "new_mount":
        source.after_copy = lambda: source.add(new_id("attempt"), owner="foreign")
    if fault == "unsafe_archive":
        source.link = True
    if fault == "truncated_archive":
        source.cut_archive = True
    if fault == "cancel":
        source.after_copy = lambda: store.request_cancel(run_id)
    rejected = capture(state, run_id, observed)
    assert rejected.exit_code in {2, 6}, (rejected.output, rejected.exception)
    assert json.loads(rejected.stdout)["error_code"] == expected
    assert not any(e.kind == "recovery.workspace_captured" for e in store.events(run_id))
    assert Checkpoints(store).restart(run_id) is None
    assert not any(args[0] in {"start", "stop", "kill", "exec"} for args in source.calls)
    assert all(item["id"] not in source.created_helpers for item in source.containers.values())
    if fault in {"stale", "foreign_mount", "attached_writer", "created_old_tool"}:
        assert not source.created_helpers


def test_capture_preflight_and_controller_lock_precede_volume_access(tmp_path, monkeypatch, store):
    state, run_id, observed, source, *_ = setup_capture(tmp_path, monkeypatch, store)
    source.calls.clear()
    original = list(store.db.iterdump())
    with monkeypatch.context() as patch:
        patch.setattr(
            "coding_harness.cli.main.doctor",
            lambda _: {"docker": {"status": "BLOCKED_ENVIRONMENT"}},
        )
        assert capture(state, run_id, observed).exit_code == 4
    with run_lock(state / "locks", run_id):
        rejected = capture(state, run_id, observed)
        assert rejected.exit_code == 6
        assert json.loads(rejected.stdout)["error_code"] == "RUN_CONTROLLER_ACTIVE"
    assert not source.calls and list(store.db.iterdump()) == original


def test_captured_manifest_hash_prevents_adopting_changed_metadata(tmp_path, monkeypatch, store):
    state, run_id, observed, source, _, script, *_ = setup_capture(tmp_path, monkeypatch, store)
    result = capture(state, run_id, observed)
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    snapshot_id = output["checkpoint"]["source"]["snapshot_id"]
    manifest = (
        state / "runs" / run_id / "recovery-workspaces" / snapshot_id / "snapshot" / "manifest.json"
    )
    text = json.loads(manifest.read_text())
    text["exclusions"] = [{"path": "inert", "reason": "changed"}]
    manifest.write_text(json.dumps(text))
    prior = list(source.calls)
    result = inspect(state, run_id)
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error_code"] == "CHECKPOINT_SNAPSHOT_MISMATCH"
    result = restart(state, run_id, script, output["checkpoint_hash"])
    assert result.exit_code == 2
    assert source.calls == prior and Checkpoints(store).restart(run_id) is None


def test_later_observation_requires_reinspecting_checkpoint(tmp_path, monkeypatch, store):
    state, run_id, observed, _, _, script, *_ = setup_capture(tmp_path, monkeypatch, store)
    result = capture(state, run_id, observed)
    assert result.exit_code == 0, result.output
    original = json.loads(result.stdout)
    result = CliRunner().invoke(app, ["--state-dir", str(state), "resume", run_id, "--json"])
    assert result.exit_code == 6
    observed_event = next(
        e for e in reversed(store.events(run_id)) if e.kind == "recovery.observed"
    )
    assert observation_hash(observed_event) != observed
    result = inspect(state, run_id)
    assert result.exit_code == 0
    current = json.loads(result.stdout)
    assert current["checkpoint_hash"] != original["checkpoint_hash"]
    assert current["checkpoint"]["snapshot_hash"] == original["checkpoint"]["snapshot_hash"]
    stale = restart(state, run_id, script, original["checkpoint_hash"])
    assert stale.exit_code == 2 and json.loads(stale.stdout)["error_code"] == "CHECKPOINT_STALE"


def test_lost_capture_create_response_can_be_reconciled_before_retry(tmp_path, monkeypatch, store):
    state, run_id, observed, source, *_ = setup_capture(tmp_path, monkeypatch, store)
    source.lose_create_response = True
    failed = capture(state, run_id, observed)
    assert failed.exit_code == 6
    assert json.loads(failed.stdout)["error_code"] == "RECOVERY_WORKSPACE_CAPTURE_FAILED"
    assert len(source.created_helpers) == 1
    orphan = source.created_helpers[0]
    observed = CliRunner().invoke(app, ["--state-dir", str(state), "resume", run_id, "--json"])
    assert observed.exit_code == 6
    report = json.loads(observed.stdout)
    assert any(
        o["identity"]["execution_id"] == orphan and o["state"] == "STOPPED"
        for o in report["recovery"]["observations"]
    )
    source.lose_create_response = False
    result = capture(state, run_id, report["observation_hash"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert any(entry["id"] == orphan for entry in source.containers.values())
    assert not any(args[0] in {"start", "kill", "stop"} for args in source.calls)
