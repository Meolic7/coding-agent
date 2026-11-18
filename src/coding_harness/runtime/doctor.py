import json
import platform
import re
import subprocess
import sys

from coding_harness.config import SandboxConfig
from coding_harness.contracts.types import Contract
from coding_harness.runtime.docker_client import docker_executable


class DockerReport(Contract):
    status: str
    daemon_reachable: bool = False
    server_version: str | None = None
    server_os: str | None = None
    memory_limit: bool = False
    pids_limit: bool = False
    cpu_limit: bool = False
    seccomp: bool = False
    image_status: str = "NOT_CONFIGURED"
    image_id: str | None = None
    image_reference: str | None = None
    worker_protocol: str | None = None
    workspace_fingerprint_version: str | None = None
    blockers: list[str]


def docker_report(sandbox: SandboxConfig) -> DockerReport:
    executable = docker_executable()
    if executable is None:
        return DockerReport(status="BLOCKED_ENVIRONMENT", blockers=["DOCKER_CLI_MISSING"])
    try:
        process = subprocess.run(
            [executable, "info", "--format", "{{json .}}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if process.returncode:
            return DockerReport(
                status="BLOCKED_ENVIRONMENT", blockers=["DOCKER_DAEMON_UNREACHABLE"]
            )
        info = json.loads(process.stdout)
        if not isinstance(info, dict):
            raise ValueError("Invalid daemon response")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return DockerReport(status="BLOCKED_ENVIRONMENT", blockers=["DOCKER_PROBE_FAILED"])
    security_options = info.get("SecurityOptions")
    flags = {
        "memory_limit": info.get("MemoryLimit") is True,
        "pids_limit": info.get("PidsLimit") is True,
        "cpu_limit": info.get("CpuCfsQuota") is True,
        "seccomp": isinstance(security_options, list)
        and any(str(option).startswith("name=seccomp") for option in security_options),
    }
    blockers = [f"{key.upper()}_UNAVAILABLE" for key, supported in flags.items() if not supported]
    if info.get("OSType") != "linux":
        blockers.append("LINUX_CONTAINERS_REQUIRED")
    image_status, image_id, worker_protocol = "NOT_CONFIGURED", None, None
    fingerprint_version = None
    if sandbox.image is not None:
        if not re.fullmatch(r"(?:sha256:|[^\s]+@sha256:)[a-f0-9]{64}", sandbox.image):
            image_status = "IMMUTABLE_IMAGE_REQUIRED"
        else:
            try:
                image = subprocess.run(
                    [
                        executable,
                        "image",
                        "inspect",
                        "--format",
                        '{"id":{{json .Id}},"user":{{json .Config.User}},'
                        '"protocol":{{json (index .Config.Labels '
                        '"com.coding-harness.worker-protocol")}},'
                        '"fingerprint":{{json (index .Config.Labels '
                        '"com.coding-harness.workspace-fingerprint")}}}',
                        sandbox.image,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if image.returncode:
                    image_status = "IMAGE_NOT_LOCAL"
                else:
                    metadata = json.loads(image.stdout)
                    if (
                        not isinstance(metadata, dict)
                        or not isinstance(metadata.get("id"), str)
                        or not re.fullmatch(r"sha256:[a-f0-9]{64}", metadata["id"])
                    ):
                        image_status = "IMAGE_PROBE_FAILED"
                    elif metadata.get("protocol") != "1" or metadata.get("user") != "10001:10001":
                        image_status = "EXECUTION_IMAGE_PROTOCOL_REQUIRED"
                    else:
                        image_status, image_id, worker_protocol = "AVAILABLE", metadata["id"], "1"
                        fingerprint_version = "1" if metadata.get("fingerprint") == "1" else None
            except (OSError, subprocess.TimeoutExpired, ValueError):
                image_status = "IMAGE_PROBE_FAILED"
    if image_status != "AVAILABLE":
        blockers.append(image_status)
    # Even AVAILABLE means preflight only: real constraint tests belong to M1.
    return DockerReport(
        status="BLOCKED_ENVIRONMENT" if blockers else "PREFLIGHT_READY_NOT_VERIFIED",
        daemon_reachable=True,
        server_version=str(info.get("ServerVersion", "unknown")),
        server_os=str(info.get("OSType", "unknown")),
        image_status=image_status,
        image_id=image_id,
        image_reference=sandbox.image,
        worker_protocol=worker_protocol,
        workspace_fingerprint_version=fingerprint_version,
        blockers=blockers,
        **flags,
    )


def doctor(sandbox: SandboxConfig) -> dict[str, object]:
    return {
        "schema_version": 1,
        "milestone": "M1_PARTIAL",
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "offline_demo": "AVAILABLE_SIMULATED",
        "production_runner": "DOCKER",
        "model": {
            "providers": ["ScriptedModel", "OpenAICompatibleModel"],
            "live_api": "EXPLICIT_CONFIG_AND_BUDGET_REQUIRED_NOT_LIVE_VERIFIED",
        },
        "docker": docker_report(sandbox).model_dump(),
        "windows_verification": "NOT_RUN_PLATFORM",
    }
