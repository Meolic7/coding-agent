"""Dependency inputs must match the selected project, snapshot or pending edits."""

from __future__ import annotations

import io
import tarfile
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from coding_harness.runtime import environment_source as source
from coding_harness.runtime.environment_plan import MANIFESTS
from coding_harness.runtime.environment_source import (
    EnvironmentOptions,
    archive_inputs,
    preferences,
    project_inputs,
    read_inputs,
    save_preferences,
)
from coding_harness.runtime.workspaces import create_snapshot, export_archive

pytestmark = pytest.mark.unit
PROJECT = "a" * 64
OTHER = "b" * 64
IMAGE = "sha256:" + "1" * 64
AUTO = EnvironmentOptions()
RECIPE = b"FROM {{BASE_IMAGE}}\nRUN apt-get install -y jq\n"


@pytest.fixture
def state() -> Iterator[Path]:
    # Allow room for hash-based paths under Windows' legacy path length limit.
    with TemporaryDirectory() as root:
        yield Path(root)


def _tar(files: dict[str, bytes]) -> io.BytesIO:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name, raw in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(raw)
            archive.addfile(member, io.BytesIO(raw))
    data.seek(0)
    return data


def test_independent_project_preferences_and_reset(state: Path) -> None:
    assert preferences(state, PROJECT) == AUTO
    custom = EnvironmentOptions("image", IMAGE)
    recipe = EnvironmentOptions("dockerfile", dockerfile="infra/Dockerfile")
    save_preferences(state, PROJECT, custom)
    assert preferences(state, OTHER) == AUTO
    save_preferences(state, OTHER, recipe)
    assert preferences(state, PROJECT).plan({}, "base", PROJECT).custom_image == IMAGE
    save_preferences(state, PROJECT, AUTO)
    assert preferences(state, PROJECT) == AUTO
    assert preferences(state, OTHER) == recipe
    assert not list((state / "project-environments").glob("tmp*"))


@pytest.mark.parametrize("project", ["../settings", "C:/other", "0" * 63, "f" * 65, "z" * 64])
def test_reject_bad_project_identifiers(state: Path, project: str) -> None:
    with pytest.raises(ValueError):
        save_preferences(state, project, AUTO)
    with pytest.raises(ValueError):
        preferences(state, project)
    assert not list(state.iterdir())


@pytest.mark.parametrize(
    "raw",
    [
        b"{",
        b"[]",
        b'{"extra": "private-value"}',
        b'{"mode": 1}',
        b'{"mode": "image","custom_image":"private-value"}',
        b'{"mode": "dockerfile","dockerfile":"../private-value"}',
        b"{}" + b" " * 8191,
        b"\xff",
    ],
)
def test_corrupt_preferences_fail_closed_and_can_be_reset(state: Path, raw: bytes) -> None:
    save_preferences(state, PROJECT, AUTO)
    (state / "project-environments" / f"{PROJECT}.json").write_bytes(raw)
    with pytest.raises(ValueError, match="损坏") as err:
        preferences(state, PROJECT)
    assert "private-value" not in str(err.value)
    save_preferences(state, PROJECT, EnvironmentOptions("base"))
    assert preferences(state, PROJECT).mode == "base"


@pytest.mark.parametrize(
    ("mode", "image", "dockerfile"),
    [
        ("remote", "", "Dockerfile"),
        ("image", "image:latest", "Dockerfile"),
        ("dockerfile", "", "../Dockerfile"),
        ("dockerfile", "", "build/Dockerfile"),
        ("base", "", "a" * 513),
    ],
)
def test_invalid_options(mode: str, image: str, dockerfile: str) -> None:
    with pytest.raises(ValueError):
        EnvironmentOptions(mode, image, dockerfile)


def test_only_selected_files_are_read() -> None:
    reads: list[str] = []

    def read(name: str) -> bytes | None:
        reads.append(name)
        return None

    assert read_inputs(read, EnvironmentOptions("image", IMAGE)) == {}
    assert read_inputs(read, EnvironmentOptions("base")) == {}
    assert not reads
    assert read_inputs(read, AUTO) == {}
    assert tuple(reads) == MANIFESTS


def test_archive_is_bounded_to_project_manifests(state: Path) -> None:
    tar = state / "workspace.tar"
    tar.write_bytes(
        _tar(
            {
                "requirements.txt": b"bad",
                "project/requirements.txt": b"requests",
                "project/.python-version": b"3.11",
                "project/.env": b"secret",
                "project/app/requirements.txt": b"other",
                "project/Dockerfile": RECIPE,
            }
        ).getvalue()
    )
    inputs = archive_inputs(tar, AUTO)
    assert inputs == {"requirements.txt": b"requests", ".python-version": b"3.11"}
    assert AUTO.plan(inputs, IMAGE, PROJECT).runtime == "3.11"
    assert archive_inputs(tar, EnvironmentOptions("dockerfile")) == {"Dockerfile": RECIPE}


@pytest.mark.parametrize(
    "kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.DIRTYPE, tarfile.FIFOTYPE]
)
def test_archive_rejects_non_regular_files(state: Path, kind: bytes) -> None:
    tar = state / "workspace.tar"
    with tarfile.open(tar, "w") as archive:
        member = tarfile.TarInfo("project/requirements.txt")
        member.type = kind
        member.linkname = "private"
        archive.addfile(member)
    with pytest.raises(ValueError, match="类型"):
        archive_inputs(tar, AUTO)


def test_input_limits_apply_to_each_file_and_total(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(source, "LIMIT", 4)
    monkeypatch.setattr(source, "TOTAL", 6)
    files = {"package.json": b"1234", "package-lock.json": b"56"}
    assert read_inputs(files.get, AUTO) == files
    files["package-lock.json"] = b"567"
    with pytest.raises(ValueError, match="上限"):
        read_inputs(files.get, AUTO)
    with pytest.raises(ValueError, match="上限"):
        read_inputs({"package.json": b"12345"}.get, AUTO)
    tar = state / "workspace.tar"
    tar.write_bytes(_tar({"project/package.json": b"12345"}).getvalue())
    with pytest.raises(ValueError, match="大小"):
        archive_inputs(tar, AUTO)


def test_devcontainer_second_pass_stays_within_project(state: Path) -> None:
    options = EnvironmentOptions("devcontainer")
    dev = ".devcontainer/devcontainer.json"
    spec = b'{// local recipe\n"build":{"dockerfile":"../infra/Dockerfile","context":".."}}'
    files = {dev: spec, "infra/Dockerfile": RECIPE}
    tar = state / "workspace.tar"
    tar.write_bytes(_tar({"project/" + k: v for k, v in files.items()}).getvalue())
    assert archive_inputs(tar, options) == files
    assert options.plan(files, IMAGE, PROJECT).kind == "dockerfile"
    reads: list[str] = []

    def invalid(name: str) -> bytes | None:
        reads.append(name)
        return b'{"build":{"dockerfile":"../../outside"}}' if name == dev else None

    with pytest.raises(ValueError):
        read_inputs(invalid, options)
    assert set(reads) == {dev, ".devcontainer.json"}


def test_pending_patch_three_way_merge_and_conflict(state: Path) -> None:
    original = state / "work"
    parent = state / "parent"
    original.mkdir()
    parent.mkdir()
    req, version = original / "requirements.txt", original / ".python-version"
    req.write_bytes(b"old")
    version.write_bytes(b"3.11")
    create_snapshot(original, parent / "snapshot")
    edited = {"requirements.txt": b"new", "pyproject.toml": b"[tool.ruff]"}
    assert export_archive(_tar(edited), parent / "snapshot", parent / "changes").complete

    assert project_inputs(original, AUTO) == {
        "requirements.txt": b"old",
        ".python-version": b"3.11",
    }
    assert project_inputs(original, AUTO, parent) == edited
    assert req.read_bytes() == b"old" and version.exists()
    req.write_bytes(b"new")
    assert project_inputs(original, AUTO, parent) == edited
    req.write_bytes(b"external")
    with pytest.raises(ValueError, match="冲突"):
        project_inputs(original, AUTO, parent)
    with pytest.raises(ValueError, match="不匹配"):
        project_inputs(state, AUTO, parent)
    (parent / "changes/blobs" / sha256(b"new").hexdigest()).write_bytes(b"bad")
    with pytest.raises(ValueError, match="BLOB_MISMATCH"):
        project_inputs(original, AUTO, parent)
