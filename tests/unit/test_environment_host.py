"""The host boundary never receives project code, a shell command or inherited credentials."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest

from coding_harness.runtime import environment_host as host
from coding_harness.runtime.environment_plan import EnvironmentPlan, make_plan

pytestmark = pytest.mark.unit
PIP = {"requirements.txt": b"requests==2.32.3\n"}
UV = {
    "pyproject.toml": b'[project]\nname="sample"\nversion="1"\n',
    "uv.lock": b'version=1\n[[package]]\nname="sample"\nsource={virtual="."}\n',
}
LOCK = (
    b'{"lockfileVersion":3,"packages":{"":{},'
    b'"node_modules/x":{"version":"1.0.0","integrity":"sha512-EXAMPLE=",'
    b'"resolved":"https://registry.npmjs.org/x/-/x-1.0.0.tgz"}}}'
)
NPM = {"package.json": b'{"dependencies":{"x":"1.0.0"}}', "package-lock.json": LOCK}


def _plan(files: dict[str, bytes]) -> EnvironmentPlan:
    return make_plan(files, "base", "p")


@pytest.fixture
def tmp_path() -> Iterator[Path]:
    # Leave room for a full SHA-256 cache key under Windows' legacy path limit.
    with TemporaryDirectory() as directory:
        yield Path(directory)


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    calls: list[list[str]] = []
    tools = tmp_path / "test tools"

    def invoke(args: list[str], **options: Any) -> None:
        assert options["shell"] is False and options["check"] and options["timeout"] <= 300
        assert options["stdin"] == options["stdout"] == options["stderr"] == subprocess.DEVNULL
        assert Path(args[0]).is_absolute()
        cwd, env = options["cwd"], options["env"]
        assert cwd.parent == tmp_path / "state" / "host-environments"
        assert env["HOME"] == str(cwd / "profile")
        assert env["UV_CACHE_DIR"] == str(cwd / "cache")
        assert "do-not-inherit" not in repr(env)
        calls.append(args)

    def executables(kind: str) -> list[str]:
        if kind == "npm":
            return [str(tools / "node.exe"), str(tools / "npm-cli.js")]
        return [str(tools / "uv")]

    monkeypatch.setattr(host, "_tools", executables)
    monkeypatch.setattr(subprocess, "run", invoke)
    for key in ("PATH", "NODE_OPTIONS", "UV_INDEX", "NPM_TOKEN", "VIRTUAL_ENV", "PYTHONPATH"):
        monkeypatch.setenv(key, "do-not-inherit")
    return calls


@pytest.mark.parametrize("files", [PIP, UV, NPM])
def test_install_in_fresh_private_directory(
    files: dict[str, bytes],
    tmp_path: Path,
    runs: list[list[str]],
) -> None:
    state = tmp_path / "state"
    plan = _plan({**files, ".env": b"secret", "test.py": b"raise SystemExit"})
    assert host.host_command(plan)
    path = host.sync_host(state, plan)
    assert path == host.host_path(state, plan)
    assert {p.name: p.read_bytes() for p in path.iterdir() if p.is_file()} == files
    if plan.kind == "pip":
        assert len(runs) == 2 and runs[0][1] == "venv"
        assert runs[1][1:5] == ["pip", "install", "--only-binary", ":all:"]
        assert "--no-project" in runs[0]
    elif plan.kind == "uv":
        assert len(runs) == 1 and runs[0][1] == "sync"
        assert {"--no-install-project", "--locked", "--no-build"} <= set(runs[0])
    if plan.kind in {"pip", "uv"}:
        assert {"--no-config", "--no-python-downloads", "--no-sources"} <= set(runs[-1])
    else:
        assert len(runs) == 1 and runs[0][1].endswith("npm-cli.js")
        assert {"ci", "--no-bin-links", "--ignore-scripts", "--no-audit", "--no-fund"} <= set(
            runs[0]
        )
        assert f"--userconfig={path / 'user.npmrc'}" in runs[0]
        assert f"--globalconfig={path / 'global.npmrc'}" in runs[0]


@pytest.mark.parametrize(
    "files", [{}, {"package.json": b"{}"}, {"pyproject.toml": UV["pyproject.toml"]}]
)
def test_unsupported_plans_offer_no_host_action(
    files: dict[str, bytes],
    tmp_path: Path,
    runs: list[list[str]],
) -> None:
    plan = _plan(files)
    assert host.host_command(plan) == ""
    with pytest.raises(ValueError):
        host.sync_host(tmp_path / "state", plan)
    assert not runs


@pytest.mark.parametrize(
    "bad",
    [
        replace(_plan(PIP), key="../project"),
        replace(_plan(PIP), files={**PIP, "../unsafe": b"x"}),
        replace(_plan(PIP), files={"requirements.txt": b"pkg @ file:///danger"}),
        replace(
            _plan(UV),
            files={**UV, "uv.lock": b'version=1\n[[package]]\nsource={url="file:///foo"}'},
        ),
        replace(_plan(NPM), files={**NPM, "package-lock.json": LOCK.replace(b"sha512-", b"md5-")}),
        replace(
            _plan(NPM),
            files={
                **NPM,
                "package-lock.json": LOCK.replace(b"registry.npmjs.org", b"private.example"),
            },
        ),
    ],
)
def test_revalidate_host_inputs(
    bad: EnvironmentPlan, tmp_path: Path, runs: list[list[str]]
) -> None:
    with pytest.raises(ValueError):
        host.sync_host(tmp_path / "state", bad)
    assert not runs and not (tmp_path / "state").exists()


def test_never_reuse_existing_directory(tmp_path: Path, runs: list[list[str]]) -> None:
    state, plan = tmp_path / "state", _plan(PIP)
    dest = host.host_path(state, plan)
    dest.mkdir(parents=True)
    (dest / ".venv").write_text("private")
    with pytest.raises(ValueError, match="已存在"):
        host.sync_host(state, plan)
    assert not runs and (dest / ".venv").read_text() == "private"


def test_failed_install_can_be_retried(
    tmp_path: Path,
    runs: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, plan = tmp_path / "state", _plan(PIP)

    def fail(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired("do-not-expose", 300)

    with monkeypatch.context() as changed:
        changed.setattr(subprocess, "run", fail)
        with pytest.raises(ValueError, match="本机安装失败") as exc:
            host.sync_host(state, plan)
        assert "do-not-expose" not in str(exc.value)
    assert not host.host_path(state, plan).exists()
    assert host.sync_host(state, plan).is_dir() and runs
