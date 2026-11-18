import json
import subprocess
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from coding_harness.config import Config, SandboxConfig, load_config
from coding_harness.contracts.types import PolicyContext
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.runtime import docker_client
from coding_harness.runtime.doctor import docker_report
from coding_harness.tools.schema import normalize, relative_path

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "path",
    [
        "../secret",
        "nested/../../secret",
        "/etc/passwd",
        "C:/Users/secret",
        r"C:\secret",
        r"\\server\share",
        "file:stream",
        "a\x00b",
        "CON",
        "aux.txt",
        "NUL.ext",
        "name.",
        "name ",
        ".git/config",
        "nested/.harness/state.db",
        "a\x1bb",
        ".",
    ],
)
def test_paths_reject_unsupported_or_escaping_forms(path):
    with pytest.raises(ValueError):
        relative_path(path)


def test_posix_paths_keep_unicode_and_spaces():
    assert relative_path("项目 空格/源码.py") == "项目 空格/源码.py"
    assert relative_path("./src/main.py") == "src/main.py"


def test_readonly_policy_denies_commands_and_edits():
    policy = WorkspacePolicy()
    context = PolicyContext(run_id="run", revision="rev", profile="readonly")
    assert policy.evaluate(normalize("read_file", {"path": "x"}), context).effect == "ALLOW"
    assert policy.evaluate(normalize("run_command", {"argv": ["pytest"]}), context).effect == "DENY"
    assert (
        policy.evaluate(
            normalize("edit_file", {"path": "x", "operation": "create"}), context
        ).effect
        == "DENY"
    )


def test_config_is_explicit_strict_and_does_not_search_project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.toml").write_text('[sandbox]\nnetwork="host"', encoding="utf-8")
    absent_default = tmp_path / "user" / "config.toml"
    assert load_config(None, absent_default) == Config()
    with pytest.raises(ValidationError):
        load_config(tmp_path / "config.toml", absent_default)
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "missing", absent_default)


@pytest.mark.parametrize(
    "data",
    [
        {"sandbox": {"privileged": True}},
        {"sandbox": {"network": "host"}},
        {"run": {"max_tool_calls": "2"}},
        {"run": {"max_model_turns": 0}},
        {"model": {"api_key": "not-allowed"}},
        {"sandbox": {"cpus": float("nan")}},
    ],
)
def test_config_rejects_unknown_security_fields_and_bad_limits(data):
    with pytest.raises(ValidationError):
        Config.model_validate(data)


def test_docker_missing_is_reported_without_host_fallback(monkeypatch):
    monkeypatch.setattr("coding_harness.runtime.doctor.docker_executable", lambda: None)
    report = docker_report(SandboxConfig())
    assert report.status == "BLOCKED_ENVIRONMENT"
    assert report.blockers == ["DOCKER_CLI_MISSING"]


async def test_windows_doctor_and_transport_consider_only_absolute_docker_executables(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    installation = tmp_path / "Docker installation"
    project.mkdir()
    installation.mkdir()
    (project / "docker.exe").write_bytes(b"project data")
    (installation / "docker.cmd").write_bytes(b"command data")
    monkeypatch.chdir(project)
    entries = ["", ".", "relative", f'"{installation}"']
    monkeypatch.setattr(
        docker_client, "os", SimpleNamespace(name="nt", get_exec_path=lambda: entries)
    )
    assert docker_report(SandboxConfig()).blockers == ["DOCKER_CLI_MISSING"]
    with pytest.raises(FileNotFoundError, match="DOCKER_CLI_MISSING"):
        await docker_client.DockerCLI().call(["info"])

    executable = installation / "docker.exe"
    executable.write_bytes(b"synthetic executable location")
    calls = []

    def capture(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr("coding_harness.runtime.doctor.subprocess.run", capture)
    assert docker_report(SandboxConfig()).blockers == ["DOCKER_DAEMON_UNREACHABLE"]
    assert len(calls) == 1 and calls[0][:2] == [str(executable), "info"]
    assert docker_client.DockerCLI().executable == str(executable)


def test_daemon_capability_report_is_not_an_isolation_claim(monkeypatch):
    monkeypatch.setattr("coding_harness.runtime.doctor.docker_executable", lambda: "/bin/docker")
    info = {
        "ServerVersion": "test",
        "OSType": "linux",
        "MemoryLimit": False,
        "PidsLimit": False,
        "CpuCfsQuota": False,
        "SecurityOptions": ["name=seccomp"],
        "HttpProxy": "http://SYNTHETIC_SECRET@proxy",
    }
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(info), "")

    monkeypatch.setattr("coding_harness.runtime.doctor.subprocess.run", fake_run)
    report = docker_report(SandboxConfig())
    assert "MEMORY_LIMIT_UNAVAILABLE" in report.blockers
    assert "PIDS_LIMIT_UNAVAILABLE" in report.blockers
    assert "CPU_LIMIT_UNAVAILABLE" in report.blockers
    assert "SYNTHETIC_SECRET" not in report.model_dump_json()
    assert len(calls) == 1


def test_malformed_daemon_result_fails_closed(monkeypatch):
    monkeypatch.setattr("coding_harness.runtime.doctor.docker_executable", lambda: "/bin/docker")
    monkeypatch.setattr(
        "coding_harness.runtime.doctor.subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, "not-json", ""),
    )
    assert docker_report(SandboxConfig()).blockers == ["DOCKER_PROBE_FAILED"]


@pytest.mark.parametrize(
    "protocol,user,status",
    [
        ("1", "10001:10001", "AVAILABLE"),
        (None, "root", "EXECUTION_IMAGE_PROTOCOL_REQUIRED"),
    ],
)
def test_image_preflight_requires_execution_worker_and_nonroot_image_user(
    monkeypatch,
    protocol,
    user,
    status,
):
    monkeypatch.setattr("coding_harness.runtime.doctor.docker_executable", lambda: "/bin/docker")
    image_id = "sha256:" + "f" * 64
    info = {
        "ServerVersion": "test",
        "OSType": "linux",
        "MemoryLimit": True,
        "PidsLimit": True,
        "CpuCfsQuota": True,
        "SecurityOptions": ["name=seccomp"],
    }

    def fake_run(argv, **kwargs):
        payload = (
            info if argv[1] == "info" else {"id": image_id, "protocol": protocol, "user": user}
        )
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    monkeypatch.setattr("coding_harness.runtime.doctor.subprocess.run", fake_run)
    assert docker_report(SandboxConfig(image=image_id)).image_status == status


@pytest.mark.parametrize(
    "feature,expected", [(None, None), ("1", "1"), ("2", None), ({"private": "canary"}, None)]
)
def test_fingerprint_capability_is_optional_for_existing_execution_images(
    monkeypatch, feature, expected
):
    image = "sha256:" + "f" * 64
    monkeypatch.setattr("coding_harness.runtime.doctor.docker_executable", lambda: "/bin/docker")

    def result(argv, **kwargs):
        value = (
            {
                "ServerVersion": "test",
                "OSType": "linux",
                "MemoryLimit": True,
                "PidsLimit": True,
                "CpuCfsQuota": True,
                "SecurityOptions": ["name=seccomp"],
            }
            if argv[1] == "info"
            else {"id": image, "protocol": "1", "user": "10001:10001", "fingerprint": feature}
        )
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr("coding_harness.runtime.doctor.subprocess.run", result)
    report = docker_report(SandboxConfig(image=image))
    assert report.status == "PREFLIGHT_READY_NOT_VERIFIED" and report.image_status == "AVAILABLE"
    assert report.workspace_fingerprint_version == expected
    assert "canary" not in report.model_dump_json()
