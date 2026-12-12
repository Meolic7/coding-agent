"""Batched dependency reads must preserve sandbox and transport boundaries."""

import asyncio
import json
import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from coding_harness.config import SandboxConfig
from coding_harness.contracts.errors import ExecutionUncertain
from coding_harness.contracts.types import ExecutionIdentity, new_id
from coding_harness.runtime.docker_client import DockerCLI, DockerOutput, DockerRPCError
from coding_harness.runtime.docker_runner import VOLUME_LAYOUT_LABEL, DockerRunner
from coding_harness.runtime.doctor import DockerReport
from coding_harness.runtime.environment_live import live_inputs
from coding_harness.runtime.environment_plan import MANIFESTS
from coding_harness.runtime.environment_source import LIMIT, TOTAL, EnvironmentOptions
from coding_harness.state.artifacts import LocalArtifacts

pytestmark = pytest.mark.unit
IMAGE = "sha256:" + "1" * 64
RUN = "run_" + "2" * 32
CONTAINER = "3" * 64
DOCKERFILE = EnvironmentOptions(mode="dockerfile")


def _frame(value: bytes | int) -> bytes:
    size = value if isinstance(value, int) else len(value)
    return size.to_bytes(4, "big", signed=True) + (value if isinstance(value, bytes) else b"")


class ReaderDocker(DockerCLI):
    def __init__(self, *responses: bytes | Exception, layout: str | None = "project"):
        self.responses = list(responses)
        self.layout = layout
        self.inspections = 0
        self.invocations: list[list[str]] = []
        self.targets: list[Path] = []

    async def call(
        self,
        arguments: list[str],
        *,
        input_bytes: bytes | None = None,
        timeout_seconds: float = 10,
        limit: int = 1024 * 1024,
    ) -> DockerOutput:
        assert arguments[:2] == ["volume", "inspect"] and arguments[-1] == "harness-" + RUN
        self.inspections += 1
        labels = {"com.coding-harness.managed": "true", "com.coding-harness.run": RUN}
        if self.layout is not None:
            labels[VOLUME_LAYOUT_LABEL] = self.layout
        data = json.dumps({"name": arguments[-1], "labels": labels})
        return DockerOutput(0, data.encode(), b"")

    async def copy_out(
        self,
        arguments: list[str],
        destination: Path,
        *,
        timeout_seconds: float = 30,
        limit: int = 150 * 1024 * 1024,
    ) -> None:
        self.invocations.append(arguments)
        self.targets.append(destination)
        names, per_file, total = json.loads(arguments[-1])
        assert (per_file, total, limit) == (LIMIT, TOTAL, TOTAL + 4 * len(names))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        await asyncio.to_thread(destination.write_bytes, response)


def _runner(tmp: Path, docker: ReaderDocker, *, active: bool = True) -> DockerRunner:
    report = DockerReport(
        status="PREFLIGHT_READY_NOT_VERIFIED",
        daemon_reachable=True,
        server_os="linux",
        memory_limit=True,
        pids_limit=True,
        cpu_limit=True,
        seccomp=True,
        image_status="AVAILABLE",
        image_id=IMAGE,
        image_reference=IMAGE,
        blockers=[],
    )
    runner = DockerRunner(SandboxConfig(image=IMAGE), report, RUN, docker, LocalArtifacts(tmp, RUN))
    runner.task_mode = True
    runner.task_image = "sha256:" + "4" * 64
    if active:
        runner.task_container = ExecutionIdentity(
            backend="docker", execution_id=CONTAINER, run_id=RUN, attempt_id=new_id("attempt")
        )
    return runner


async def test_batch_preserves_raw_changed_empty_and_unchanged_files(tmp_path: Path) -> None:
    old = {"requirements.txt": b"private content", "uv.lock": b"deleted", ".env": b"secret"}
    changed = b"\xef\xbb\xbf# \xe4\xb8\xad\r\n"
    updates: dict[str, bytes | int] = {
        "requirements.txt": -2,
        "package.json": changed,
        "go.sum": b"",
    }
    docker = ReaderDocker(b"".join(_frame(updates.get(name, -1)) for name in MANIFESTS))
    result = await live_inputs(_runner(tmp_path, docker), EnvironmentOptions(), old)
    assert result == {
        "requirements.txt": old["requirements.txt"],
        "package.json": changed,
        "go.sum": b"",
    }
    assert "uv.lock" in old and docker.inspections == 0
    (argv,) = docker.invocations
    assert argv[:7] == ["exec", CONTAINER, "python", "-I", "-S", "-B", "-c"]
    assert "private content" not in argv[-1] and ".env" not in argv[-1]
    hashes = dict(json.loads(argv[-1])[0])
    assert tuple(hashes) == MANIFESTS
    assert hashes["requirements.txt"] == sha256(old["requirements.txt"]).hexdigest()
    assert not docker.targets[0].exists()


@pytest.mark.parametrize(
    "bad",
    [
        b"",
        b"\x00\x00\x00",
        _frame(-3),
        _frame(-2),
        _frame(LIMIT + 1),
        _frame(3) + b"ab",
        _frame(-1) + b"extra",
        _frame(b"") + _frame(-1),
        DockerRPCError("private registry URL"),
        TimeoutError("private registry URL"),
    ],
)
async def test_malformed_and_incomplete_frames_fail_closed(
    tmp_path: Path, bad: bytes | Exception
) -> None:
    docker = ReaderDocker(bad)
    with pytest.raises(ValueError) as error:
        await live_inputs(_runner(tmp_path, docker), DOCKERFILE, {})
    assert "private registry URL" not in str(error.value)
    assert not docker.targets[0].exists()


async def test_total_includes_bytes_reused_from_previous_read(tmp_path: Path) -> None:
    old = dict.fromkeys(MANIFESTS[: TOTAL // LIMIT + 1], b"x" * LIMIT)
    docker = ReaderDocker(b"".join(_frame(-2 if n in old else -1) for n in MANIFESTS))
    with pytest.raises(ValueError):
        await live_inputs(_runner(tmp_path, docker), EnvironmentOptions(), old)


@pytest.mark.parametrize("layout", [None, "project"])
async def test_stopped_container_only_reads_verified_volume_in_isolation(
    tmp_path: Path, layout: str | None
) -> None:
    docker = ReaderDocker(_frame(-1), layout=layout)
    runner = _runner(tmp_path, docker, active=False)
    assert await live_inputs(runner, DOCKERFILE, {}) == {}
    assert docker.inspections == 1
    (argv,) = docker.invocations
    assert argv[:2] == ["run", "--rm"]
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--user") + 1] == "10001:10001"
    assert "--read-only" in argv and "no-new-privileges=true" in argv
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    assert argv[argv.index("--mount") + 1] == (
        f"type=volume,src=harness-{RUN},dst=/workspace,volume-nocopy,readonly"
        + (",volume-subpath=project" if layout else "")
    )
    assert argv[-8:-2] == [IMAGE, "python", "-I", "-S", "-B", "-c"]
    assert runner.task_image not in argv and "type=bind" not in " ".join(argv)


async def test_unknown_layout_never_starts_reader(tmp_path: Path) -> None:
    docker = ReaderDocker(layout="unknown")
    with pytest.raises(ExecutionUncertain):
        await live_inputs(_runner(tmp_path, docker, active=False), DOCKERFILE, {})
    assert not docker.invocations


async def test_base_and_image_do_not_read_workspace(tmp_path: Path) -> None:
    docker = ReaderDocker()
    runner = _runner(tmp_path, docker, active=False)
    for options in (EnvironmentOptions("base"), EnvironmentOptions("image", IMAGE)):
        assert await live_inputs(runner, options, {"Dockerfile": b"stale"}) == {}
    assert not docker.invocations and docker.inspections == 0


async def test_devcontainer_reads_only_referenced_dockerfile(tmp_path: Path) -> None:
    spec = b'{"build":{"dockerfile":"../tools/Worker"}}'
    recipe = b"FROM ${BASE_IMAGE}\n"
    docker = ReaderDocker(_frame(spec) + _frame(-1), _frame(recipe))
    files = await live_inputs(_runner(tmp_path, docker), EnvironmentOptions("devcontainer"), {})
    assert files == {".devcontainer/devcontainer.json": spec, "tools/Worker": recipe}
    assert json.loads(docker.invocations[1][-1])[0] == [["tools/Worker", ""]]


@pytest.mark.skipif(os.name != "posix", reason="Linux reader uses descriptor-relative open")
@pytest.mark.parametrize("link", ["regular", "symlink", "hardlink", "directory-link"])
async def test_real_reader_bytes_and_link_refusal(tmp_path: Path, link: str) -> None:
    # Execute the fixed worker in an isolated interpreter. Replace only its mount point.
    root = tmp_path / "workspace"
    root.mkdir()
    secret = tmp_path / "secret"
    secret.write_bytes(b"not for export")
    target = root / "Dockerfile"
    options = DOCKERFILE
    raw = b"\xef\xbb\xbf# content\r\n"
    if link == "regular":
        target.write_bytes(raw)
    elif link == "symlink":
        target.symlink_to(secret)
    elif link == "hardlink":
        target.hardlink_to(secret)
    else:
        target.symlink_to(tmp_path, target_is_directory=True)
        options = EnvironmentOptions(mode="dockerfile", dockerfile="Dockerfile/secret")

    class LocalReader(ReaderDocker):
        async def copy_out(
            self,
            arguments: list[str],
            destination: Path,
            *,
            timeout_seconds: float = 30,
            limit: int = 150 * 1024 * 1024,
        ) -> None:
            reader = arguments[-2].replace("'/workspace'", repr(str(root)))
            proc = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, *arguments[3:-2], reader, arguments[-1]],
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
            )
            assert b"not for export" not in proc.stdout
            if proc.returncode:
                raise DockerRPCError("reader refused file")
            self.responses.append(proc.stdout)
            await super().copy_out(arguments, destination, limit=limit)

    runner = _runner(tmp_path, LocalReader())
    if link == "regular":
        files = await live_inputs(runner, options, {})
        assert files == {"Dockerfile": raw}
        assert await live_inputs(runner, options, files) == files
    else:
        with pytest.raises(ValueError):
            await live_inputs(runner, options, {})
