"""Cache operations, minimal Docker contexts and worker trust boundaries."""

import asyncio
import io
import json
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest

from coding_harness.runtime.docker_client import DockerCLI, DockerOutput, DockerRPCError
from coding_harness.runtime.environment_build import EnvironmentCache
from coding_harness.runtime.environment_plan import EnvironmentPlan, make_plan

pytestmark = pytest.mark.unit
BASE = "sha256:" + "1" * 64
IMAGE = "sha256:" + "2" * 64
LABEL = "com.coding-harness.environment"
PLAN = make_plan({"requirements.txt": b"idna==3.10"}, BASE, "project")
TAG = "coding-harness-project:" + PLAN.key


class Docker(DockerCLI):
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.labels = {
            "com.coding-harness.worker-protocol": "1",
            "com.coding-harness.workspace-fingerprint": "1",
        }
        self.meta: dict[str, object] = {
            "id": IMAGE,
            "size": 1234,
            "os": "linux",
            "user": "10001:10001",
            "volumes": None,
            "onbuild": None,
            "labels": self.labels,
        }
        self.exists = False
        self.contexts: list[bytes] = []
        self.failure: Exception | int | None = None

    async def call(
        self,
        arguments: list[str],
        *,
        input_bytes: bytes | None = None,
        timeout_seconds: float = 10,
        limit: int = 1024 * 1024,
    ) -> DockerOutput:
        self.calls.append(arguments)
        if arguments == ["context", "show"]:
            return DockerOutput(0, b"desktop-linux\n", b"")
        if arguments[:2] == ["image", "inspect"]:
            if not self.exists:
                return DockerOutput(1, b"", b"Error: No such image")
            return DockerOutput(0, json.dumps(self.meta).encode(), b"")
        if arguments[0] == "build":
            assert arguments[-1] == "-" and input_bytes and timeout_seconds == 900
            self.contexts.append(input_bytes)
            await asyncio.sleep(0)
            if isinstance(self.failure, Exception):
                raise self.failure
            if self.failure:
                return DockerOutput(self.failure, b"", b"private-token")
            self.exists = True
            for i, value in enumerate(arguments):
                if value == "--label":
                    key, val = arguments[i + 1].split("=", 1)
                    self.labels[key] = val
        elif arguments[:2] == ["image", "rm"]:
            self.exists = False
        else:
            assert arguments[:3] == ["image", "tag", BASE]
            assert timeout_seconds == 60
        return DockerOutput(0, b"", b"")


async def test_cache_race_rebuild_and_scoped_removal(tmp_path: Path) -> None:
    docker = Docker()
    cache = EnvironmentCache(tmp_path, BASE, docker)
    assert await cache.lookup(PLAN) is None
    assert not docker.contexts
    assert tuple(await asyncio.gather(cache.build(PLAN), cache.build(PLAN))) == (IMAGE, IMAGE)
    assert await cache.size(IMAGE) == 1234
    assert len(docker.contexts) == 1
    assert await cache.build(PLAN, rebuild=True) == IMAGE
    builds = [cmd for cmd in docker.calls if cmd[0] == "build"]
    assert len(builds) == 2
    assert all(cmd[cmd.index("--builder") + 1] == "desktop-linux" for cmd in builds)
    assert "--no-cache" not in builds[0] and "--no-cache" in builds[1]
    assert builds[0][builds[0].index("--tag") + 1] == TAG
    assert docker.contexts[0] == docker.contexts[1]
    assert await cache.clean(PLAN)
    assert docker.calls[-1] == ["image", "rm", "--no-prune", TAG]
    assert not await cache.clean(PLAN)


async def test_base_and_prebuilt_never_build_or_remove(tmp_path: Path) -> None:
    docker = Docker()
    cache = EnvironmentCache(tmp_path, BASE, docker)
    base = make_plan({}, BASE, "project")
    assert await cache.build(base, rebuild=True) == BASE
    assert not await cache.clean(base)
    assert not docker.calls
    prebuilt = make_plan({}, BASE, "project", mode="image", custom_image=IMAGE)
    with pytest.raises(ValueError):
        await cache.lookup(prebuilt)
    with pytest.raises(ValueError):
        await cache.lookup(replace(prebuilt, custom_image="foo:latest"))
    docker.exists = True
    for ref in (IMAGE, "example.org/worker@" + IMAGE):
        assert await cache.build(replace(prebuilt, custom_image=ref), rebuild=True) == IMAGE
    assert not await cache.clean(prebuilt)
    assert all(args[:2] == ["image", "inspect"] for args in docker.calls)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("user", "root"),
        ("os", "windows"),
        ("id", "untrusted"),
        ("volumes", {"/workspace": {}}),
        ("onbuild", ["RUN true"]),
        ("labels", {}),
        ("size", -1),
    ],
)
async def test_reject_incompatible_worker(tmp_path: Path, field: str, value: object) -> None:
    docker = Docker()
    docker.exists = True
    docker.meta[field] = value
    with pytest.raises(ValueError):
        await EnvironmentCache(tmp_path, BASE, docker).lookup(
            replace(PLAN, kind="image", custom_image=IMAGE)
        )


@pytest.mark.parametrize("wrong", [LABEL, LABEL + "-base", "com.coding-harness.worker-protocol"])
async def test_cache_mismatch_never_deleted(tmp_path: Path, wrong: str) -> None:
    docker = Docker()
    cache = EnvironmentCache(tmp_path, BASE, docker)
    await cache.build(PLAN)
    docker.labels[wrong] = "other"
    with pytest.raises(ValueError):
        await cache.clean(PLAN)
    assert docker.exists


@pytest.mark.parametrize(
    "error", [2, TimeoutError("private-token"), DockerRPCError("private-token")]
)
async def test_build_failure_does_not_disclose_output(
    tmp_path: Path, error: int | Exception
) -> None:
    docker = Docker()
    docker.failure = error
    cache = EnvironmentCache(tmp_path, BASE, docker)
    with pytest.raises(ValueError) as exc:
        await cache.build(PLAN)
    assert "private-token" not in str(exc.value)
    assert await cache.lookup(PLAN) is None


@pytest.mark.parametrize(
    "plan",
    [
        replace(PLAN, key="../outside"),
        replace(PLAN, runtime="3.12\nRUN true"),
        replace(PLAN, files={"requirements.txt": b"", ".env": b"key"}),
        replace(PLAN, kind="dockerfile", files={"Dockerfile": b"FROM ${BASE_IMAGE}\nCOPY . /"}),
    ],
)
async def test_untrusted_plan_rejected_before_any_build(
    tmp_path: Path, plan: EnvironmentPlan
) -> None:
    docker = Docker()
    with pytest.raises(ValueError):
        await EnvironmentCache(tmp_path, BASE, docker).build(plan)
    assert all(args[:2] == ["image", "inspect"] for args in docker.calls)


@pytest.mark.parametrize(
    ("kind", "version", "names", "recipe"),
    [
        ("pip", "3.12", ["requirements.txt"], "--only-binary=:all: -r requirements.txt"),
        ("pip", "3.11", ["requirements.txt"], "uv venv --seed --python 3.11"),
        ("uv", "3.12", ["pyproject.toml", "uv.lock"], "--no-build --no-install-project --locked"),
        ("uv", "3.12", ["pyproject.toml"], "--no-build --no-install-project\n"),
        ("poetry", "3.12", ["pyproject.toml", "poetry.lock"], "--no-plugins install --no-root"),
        ("npm", "22", ["package.json"], "npm install --ignore-scripts"),
        ("npm", "22", ["package.json", "package-lock.json"], "npm ci --ignore-scripts"),
        ("pnpm", "22", ["package.json", "pnpm-lock.yaml"], "--frozen-lockfile --ignore-scripts"),
        ("cargo", "1.85.1", ["Cargo.toml", "Cargo.lock"], "cargo fetch --locked"),
        ("go", "1.24", ["go.mod", "go.sum"], "GOTOOLCHAIN=local go mod download"),
        ("dockerfile", "", ["Dockerfile"], "USER root\nRUN apt-get install -y jq"),
    ],
)
async def test_minimal_build_context(
    tmp_path: Path, kind: str, version: str, names: list[str], recipe: str
) -> None:
    docker = Docker()
    manifests = dict.fromkeys(names, b"untrusted-manifest")
    if kind == "dockerfile":
        manifests["Dockerfile"] = b"FROM ${BASE_IMAGE}\nRUN apt-get install -y jq"
    plan = replace(PLAN, kind=kind, files=manifests, runtime=version)
    await EnvironmentCache(tmp_path, BASE, docker).build(plan)
    with tarfile.open(fileobj=io.BytesIO(docker.contexts[0])) as archive:
        expected = set() if kind == "dockerfile" else {"inputs/" + name for name in names}
        assert set(archive.getnames()) == expected | {"Dockerfile"}
        file = archive.extractfile("Dockerfile")
        assert file is not None
        text = file.read().decode()
    assert "untrusted-manifest" not in text
    assert recipe in text
    assert "FROM coding-harness-verified-base:" + BASE[7:] in text
    assert text.endswith("WORKDIR /workspace\nUSER 10001:10001\n")
    if kind != "dockerfile":
        assert "HARNESS_PROJECT_BIN=" in text
    if kind in ("npm", "pnpm"):
        assert "/node_modules" in text
    if kind == "go":
        assert "GOPROXY=https://proxy.golang.org GOVCS='*:off'" in text
