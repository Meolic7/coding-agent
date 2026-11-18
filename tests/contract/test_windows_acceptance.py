"""Exercise the acceptance driver independently of Docker Desktop and a Windows console."""

import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.contract
DRIVER = Path(__file__).resolve().parents[2] / "scripts" / "windows_acceptance.py"
spec = importlib.util.spec_from_file_location("windows_acceptance", DRIVER)
assert spec is not None and spec.loader is not None
acceptance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acceptance)

RUN = "run_" + "1" * 32
ATTEMPT = "attempt_" + "2" * 32
EXECUTION = "3" * 64
IMAGE = "sha256:" + "4" * 64


def invoke(directory, phase, *args):
    return subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(DRIVER), phase, *args],
        cwd=directory,
        env={**os.environ, "PATH": ""},
        capture_output=True,
        timeout=30,
        check=False,
    )


def test_offline_driver_uses_the_installed_cli_and_persists_evidence(tmp_path):
    response = invoke(
        tmp_path, "Offline", "--evidence-parent", str(tmp_path), "--powershell", "7.4"
    )
    assert response.returncode == 0, response.stderr.decode("utf-8")
    result = json.loads(response.stdout)
    root = Path(result["evidence"])
    assert root.parent == tmp_path and "验收" in root.name
    assert result["status"] == "PASS" and result["powershell"] == "7.4"
    assert result["windows_phase_status"] == ("PASS" if os.name == "nt" else "NOT_RUN_PLATFORM")
    assert [(row["step"], row["exit_code"]) for row in result["steps"]] == [
        ("help", 0),
        ("doctor", 0),
        ("demo", 0),
        ("status", 0),
        ("trace", 0),
    ]
    assert acceptance.read_json(Path(result["report"])) == result
    status = acceptance.read_json(root / "status.stdout")
    assert status["run"]["run_id"] == result["run_id"] and status["model_requests"] == []


@pytest.mark.parametrize("phase", ["Docker", "CancelStart", "CancelActive"])
def test_missing_docker_records_preflight_and_leaves_no_run(tmp_path, phase):
    response = invoke(tmp_path, phase, "--evidence-parent", str(tmp_path), "--image", IMAGE)
    assert response.returncode == 4, (response.stdout, response.stderr)
    result = json.loads(response.stdout)
    root = Path(result["evidence"])
    assert result["status"] == "BLOCKED_ENVIRONMENT"
    assert result["docker"]["blockers"] == ["DOCKER_CLI_MISSING"]
    assert result["steps"][0]["exit_code"] == 4 and len(result["steps"]) == 1
    assert sorted(path.name for path in root.iterdir()) == [
        f"{phase}.report.json",
        "config.toml",
        "doctor.stderr",
        "doctor.stdout",
    ]


def test_rejects_mutable_images_and_unrelated_recovery_directories(tmp_path):
    tagged = invoke(
        tmp_path, "Docker", "--evidence-parent", str(tmp_path), "--image", "harness:latest"
    )
    recovery = invoke(tmp_path, "CancelVerify", "--evidence", str(tmp_path))
    assert tagged.returncode == recovery.returncode == 2
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("windows", [False, True])
def test_scripted_fixture_retains_crlf_and_requires_approval(tmp_path, monkeypatch, windows):
    case = acceptance.Acceptance(tmp_path, "Docker", "7.4")
    source = tmp_path / "项目 空格" / acceptance.SOURCE
    commands = []
    monkeypatch.setattr(acceptance, "os", SimpleNamespace(name="nt" if windows else "posix"))
    monkeypatch.setattr(case, "preflight", lambda **_: None)
    monkeypatch.setattr(case, "trace", lambda *args: [])
    approval = "approval_" + "5" * 32
    operation = "apply_" + "6" * 32
    rollback = "rollback_" + "7" * 32
    rollback_approval = "approval_" + "8" * 32
    backup = source.parent / ".harness" / operation / "0000.original"
    retained_rollback = Path(".harness", rollback, "0000.original")

    def cli(step, *args, expected=0):
        commands.append((step, args[0], expected))
        if step == "run":
            script = acceptance.read_json(Path(args[args.index("--script") + 1]))
            tool = script["turns"][1][0]
            content = json.loads(tool["arguments_json"])
            assert content["content"].encode() == acceptance.CANDIDATE
            assert source.read_bytes() == acceptance.BASELINE
            return {
                "run": {"run_id": RUN, "status": "COMPLETED", "execution_mode": "docker"},
                "model_requests": [],
            }
        if step == "diff":
            return {
                "changeset": {
                    "complete": True,
                    "changes": [{"path": acceptance.SOURCE, "operation": "update"}],
                }
            }
        if step == "review-conflict":
            assert source.read_bytes() == acceptance.USER_EDIT
            return {"review": {"status": "CONFLICT"}}
        if step == "prepare":
            assert source.read_bytes() == acceptance.BASELINE
            return {"operation": {"operation_id": operation, "approval_id": approval}}
        if step == "before-approval":
            assert args[1] == operation and source.read_bytes() == acceptance.BASELINE
            return {"status": "WAITING_APPROVAL"}
        if step == "approve":
            assert args[1:] == (RUN, approval)
            return {"operation_executed": False}
        if step == "apply":
            assert args[1] == operation
            slot = Path(".harness", operation, "0000.original")
            retained = source.parent / slot
            retained.parent.mkdir(parents=True)
            source.rename(retained)
            source.write_bytes(acceptance.CANDIDATE)
            return {
                "status": "APPLIED",
                "files_written": 1,
                "file_journal": [
                    {"state": "APPLIED", "path": source.name, "slot_path": slot.as_posix()}
                ],
            }
        if step == "review-applied":
            assert args[1] == operation
            return {
                "review": {
                    "entries": [
                        {"assessment": "RECORDED_RESULT_OBSERVED", "retained_state": "BASELINE"}
                    ]
                }
            }
        if step == "prepare-rollback":
            assert args[1] == operation and source.read_bytes() == acceptance.CANDIDATE
            return {"operation": {"rollback_id": rollback, "approval_id": rollback_approval}}
        if step == "rollback-before-approval":
            assert args[1] == rollback and expected == 3
            return {"status": "WAITING_APPROVAL"}
        if step == "approve-rollback":
            assert args[1:] == (RUN, rollback_approval)
            return {"operation_executed": False}
        if step == "rollback":
            assert args[1] == rollback
            preserved = source.parent / retained_rollback
            preserved.parent.mkdir()
            source.rename(preserved)
            backup.rename(source)
            return {
                "status": "ROLLED_BACK",
                "files_written": 1,
                "file_journal": [
                    {
                        "state": "RESTORED",
                        "slot_path": retained_rollback.as_posix(),
                        "windows_moved": {
                            "content_hash": hashlib.sha256(acceptance.BASELINE).hexdigest()
                        },
                        "windows_displaced": {
                            "content_hash": hashlib.sha256(acceptance.CANDIDATE).hexdigest()
                        },
                    }
                ],
            }
        if step == "review-rolled-back":
            assert args[1] == rollback
            return {
                "review": {
                    "entries": [
                        {
                            "assessment": "RECORDED_RESTORE_OBSERVED",
                            "counter_state": "EXPECTED_CANDIDATE",
                        }
                    ]
                }
            }
        if step == "cleanup":
            return {"status": "CLEANED"}
        return {"run": {"status": "COMPLETED"}}

    monkeypatch.setattr(case, "json_step", cli)
    acceptance.docker_workflow(case, None)
    if windows:
        assert source.read_bytes() == acceptance.BASELINE and not backup.exists()
        assert (source.parent / retained_rollback).read_bytes() == acceptance.CANDIDATE
        assert case.report["rollback_id"] == rollback
        assert ("rollback", "rollback", 0) in commands
    else:
        assert source.read_bytes() == acceptance.CANDIDATE
        assert backup.read_bytes() == acceptance.BASELINE
    assert commands[2:6] == [
        ("review-conflict", "review-apply", 7),
        ("prepare", "prepare-apply", 3),
        ("before-approval", "apply", 3),
        ("approve", "approve", 0),
    ]


def cancellation_fixture(tmp_path):
    case = acceptance.Acceptance(tmp_path, "CancelVerify", "7.4")
    acceptance.write_json(
        tmp_path / "cancel-case.json", {"schema_version": 1, "task": acceptance.CANCEL_TASK}
    )
    acceptance.write_json(
        tmp_path / "running.json",
        {
            "run_id": RUN,
            "attempt_id": ATTEMPT,
            "execution_id": EXECUTION,
        },
    )
    project = tmp_path / "项目 取消"
    project.mkdir()
    (project / acceptance.SOURCE).write_bytes(acceptance.BASELINE)
    case.state.mkdir()
    with closing(sqlite3.connect(case.state / "state.sqlite3")) as db, db:
        db.execute("CREATE TABLE tool_attempts(run_id TEXT NOT NULL, data TEXT NOT NULL)")
        db.execute(
            "INSERT INTO tool_attempts VALUES (?, ?)",
            (
                RUN,
                json.dumps(
                    {
                        "run_id": RUN,
                        "attempt_id": ATTEMPT,
                        "action": {"tool_name": "run_command"},
                        "execution_identity": {"execution_id": EXECUTION},
                    }
                ),
            ),
        )
    return case


@pytest.mark.parametrize("confirmed", [False, True])
def test_reopened_cancellation_keeps_unknown_distinct_from_a_confirmed_stop(
    tmp_path, monkeypatch, confirmed
):
    case = cancellation_fixture(tmp_path)
    seen = []

    def cli(step, *args, expected=0):
        seen.append(args[0])
        if step == "status-interrupted":
            return {
                "run": {
                    "status": "RECOVERY_REQUIRED",
                    "task_text": acceptance.CANCEL_TASK,
                    "execution_mode": "docker",
                }
            }
        if step == "resume":
            assert expected == 6
            return {"recovery": {"run_id": RUN}}
        if step == "cancel":
            assert expected == (6, 130)
            return {
                "cancellation_confirmed": confirmed,
                "run": {"status": "CANCELLED" if confirmed else "RECOVERY_REQUIRED"},
            }
        return {"status": "CLEANED"}

    monkeypatch.setattr(case, "json_step", cli)
    monkeypatch.setattr(case, "trace", lambda *args: seen.append("trace"))
    if confirmed:
        acceptance.cancel_verify(case)
        assert seen == ["status", "resume", "cancel", "cleanup", "trace"]
    else:
        with pytest.raises(acceptance.AcceptanceError, match="remains unconfirmed") as blocked:
            acceptance.cancel_verify(case)
        assert blocked.value.exit_code == 6
        assert seen == ["status", "resume", "cancel", "trace"]
    repeated = acceptance.Acceptance(tmp_path, "CancelVerify", "7.4")
    assert repeated.logs != case.logs and repeated.logs.parent == case.logs.parent
