"""Immutable Docker execution plans; not an execution backend or an isolation test."""

import re

from coding_harness.config import SandboxConfig
from coding_harness.contracts.types import Contract
from coding_harness.runtime.doctor import DockerReport
from coding_harness.tools.schema import relative_path


class DockerPlan(Contract):
    container_name: str
    volume_name: str
    argv: list[str]


class SandboxUnavailable(ValueError):
    pass


def create_plan(
    config: SandboxConfig,
    report: DockerReport,
    run_id: str,
    attempt_id: str,
    command: list[str],
    *,
    cwd: str = ".",
    readonly: bool = False,
) -> DockerPlan:
    """Only trusted configuration controls Docker flags; the model supplies command argv."""
    if (
        report.status != "PREFLIGHT_READY_NOT_VERIFIED"
        or not report.daemon_reachable
        or report.server_os != "linux"
        or not all([report.memory_limit, report.pids_limit, report.cpu_limit, report.seccomp])
        or report.image_status != "AVAILABLE"
        or report.image_id is None
        or re.fullmatch(r"sha256:[a-f0-9]{64}", report.image_id) is None
    ):
        raise SandboxUnavailable("STRICT_DOCKER_PREFLIGHT_REQUIRED")
    if re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None:
        raise ValueError("Invalid run identity")
    if re.fullmatch(r"attempt_[a-f0-9]{32}", attempt_id) is None:
        raise ValueError("Invalid attempt identity")
    if not command or len(command) > 100 or any(not arg or "\x00" in arg for arg in command):
        raise ValueError("Invalid command argv")
    normalized = relative_path(cwd, directory=True)
    volume = f"harness-{run_id}"
    container = f"harness-{attempt_id}"
    mount = f"type=volume,src={volume},dst=/workspace" + (",readonly" if readonly else "")
    argv = [
        "docker",
        "create",
        "--interactive",
        "--entrypoint=",
        "--name",
        container,
        "--label",
        "com.coding-harness.managed=true",
        "--label",
        f"com.coding-harness.run={run_id}",
        "--label",
        f"com.coding-harness.attempt={attempt_id}",
        "--network",
        "none",
        "--user",
        "10001:10001",
        "--read-only",
        "--interactive",
        "--entrypoint=",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges=true",
        "--cpus",
        str(config.cpus),
        "--memory",
        f"{config.memory_mb}m",
        "--memory-swap",
        f"{config.memory_mb}m",
        "--pids-limit",
        str(config.pids_limit),
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",
        "--mount",
        mount,
        "--workdir",
        "/workspace" if normalized == "." else f"/workspace/{normalized}",
        "--init",
        "--stop-timeout",
        "2",
        "--log-driver",
        "local",
        "--log-opt",
        "max-size=1m",
        "--log-opt",
        "max-file=1",
    ]
    # Docker CLI may inject proxy defaults from its own configuration even without host env copying.
    # Override every supported proxy field, including lowercase variants, with an empty value.
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "FTP_PROXY"):
        argv.extend(["--env", f"{key}=", "--env", f"{key.lower()}="])
    for value in (
        "HOME=/tmp",
        "TMPDIR=/tmp",
        "LANG=C.UTF-8",
        "PYTHONDONTWRITEBYTECODE=1",
        "PYTHONUNBUFFERED=1",
        "HARNESS_EXECUTION_PROTOCOL=1",
        "HARNESS_EXECUTION_PROTOCOL=1",
        "PATH=/usr/local/bin:/usr/bin:/bin",
    ):
        argv.extend(["--env", value])
    argv.extend([report.image_id, *command])
    return DockerPlan(container_name=container, volume_name=volume, argv=argv)
