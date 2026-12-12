"""Offline tests for exact project cache inputs and configuration trust boundaries."""

import json
import re

import pytest

from coding_harness.runtime.environment_plan import (
    MANIFESTS,
    candidate_names,
    make_plan,
    normalize_dockerfile,
)

pytestmark = pytest.mark.unit
BASE = "sha256:" + "1" * 64
DOCKERFILE = b"FROM {{BASE_IMAGE}}\nRUN apt-get update && apt-get install -y jq\n"
PYPROJECT = b'[project]\nname="demo"\nversion="1"\ndependencies=["requests>=2"]\n'
UV_LOCK = b'[[package]]\nname="demo"\nsource={ editable = "." }\n'
PACKAGE = b'{"dependencies":{"vite":"^5"}}'


@pytest.mark.parametrize(
    ("files", "kind", "runtime", "package", "locked"),
    [
        ({"pyproject.toml": PYPROJECT, "uv.lock": UV_LOCK}, "uv", "3.12", "requests", True),
        (
            {"pyproject.toml": PYPROJECT, ".python-version": b"3.11.7\n"},
            "uv",
            "3.11.7",
            "requests",
            False,
        ),
        (
            {"requirements.txt": b'# hi\nrequests[security]==2.0; python_version >= "3.11" # test'},
            "pip",
            "3.12",
            "requests",
            False,
        ),
        (
            {
                "pyproject.toml": b'[tool.poetry.dependencies]\nrequests="^2"',
                "poetry.lock": b"version=1",
            },
            "poetry",
            "3.12",
            "requests",
            True,
        ),
        (
            {
                "package.json": PACKAGE,
                "package-lock.json": b'{"packages":{"node_modules/vite":{"resolved":"https://registry.npmjs.org/vite/-/vite-5.tgz"}}}',
            },
            "npm",
            "22",
            "vite",
            True,
        ),
        ({"package.json": PACKAGE, ".node-version": b"20.10.1"}, "npm", "20.10.1", "vite", False),
        (
            {
                "package.json": PACKAGE,
                ".nvmrc": b"v23",
                "pnpm-lock.yaml": b"lockfileVersion: '9.0'",
            },
            "pnpm",
            "23",
            "vite",
            True,
        ),
        (
            {"Cargo.toml": b'[dependencies]\nserde="1"', "Cargo.lock": b"version=3"},
            "cargo",
            "1.85.1",
            "serde",
            True,
        ),
        (
            {"go.mod": b"module demo\ngo 1.24.1\nrequire example.com/hello v1.2.3", "go.sum": b""},
            "go",
            "1.24.1",
            "example.com/hello",
            True,
        ),
    ],
)
def test_detect(
    files: dict[str, bytes], kind: str, runtime: str, package: str, locked: bool
) -> None:
    plan = make_plan(files, BASE, "proj")
    assert (plan.kind, plan.runtime, plan.packages, plan.locked) == (
        kind,
        runtime,
        (package,),
        locked,
    )
    assert bool(plan.warning) != locked
    assert all(not k.startswith(".") for k in plan.files)


def test_fingerprint_uses_only_exact_manifest_inputs() -> None:
    files = {"pyproject.toml": PYPROJECT, "uv.lock": UV_LOCK}
    plan = make_plan(files, BASE, "p")
    assert candidate_names("auto") == MANIFESTS
    assert re.fullmatch("[a-f0-9]{64}", plan.key)
    assert plan == make_plan(
        files | {".env": b"secret", "a.py": b"new", "Dockerfile": b""}, BASE, "p"
    )
    assert plan.files == files
    assert plan.key != make_plan(files, BASE, "other").key
    assert plan.key != make_plan(files, "other", "p").key
    assert plan.key != make_plan(files | {"uv.lock": UV_LOCK + b"\n"}, BASE, "p").key
    assert plan.key != make_plan(files | {".python-version": b"3.11"}, BASE, "p").key
    assert make_plan({"a.txt": b""}, BASE, "p").kind == "base"
    assert not make_plan(files, BASE, "p", mode="base").files


def test_recipe_must_fit_in_the_approval_preview() -> None:
    with pytest.raises(ValueError, match="4 KiB"):
        normalize_dockerfile(DOCKERFILE + b"RUN pip install sample\n" * 300)


def test_explicit_worker_images_and_jsonc_file_resolution() -> None:
    assert make_plan({}, BASE, "p", mode="image", custom_image=BASE).custom_image == BASE
    dev = ".devcontainer/devcontainer.json"
    extra = {dev: json.dumps({"image": "example/foo@" + BASE}).encode()}
    assert make_plan(extra, BASE, "p", mode="devcontainer").custom_image == "example/foo@" + BASE
    files = {
        dev: b'{"name":"example // project", /* ok */ "build": '
        b'{"dockerfile":"../Dockerfile","context":"..",}, // ok\n}'
    }
    assert dev in candidate_names("devcontainer")
    assert candidate_names("devcontainer", files=files) == (dev, "Dockerfile")
    files["Dockerfile"] = DOCKERFILE
    plan = make_plan(files, BASE, "p", mode="devcontainer")
    assert plan.files == {"Dockerfile": normalize_dockerfile(DOCKERFILE)}
    assert plan.files == make_plan(files, BASE, "p", mode="dockerfile").files
    assert normalize_dockerfile(plan.files["Dockerfile"]) == plan.files["Dockerfile"]


@pytest.mark.parametrize(
    "unsafe",
    [
        {"package.json": b'{"dependencies":{"x":"file:../x"}}'},
        {
            "package.json": PACKAGE,
            "package-lock.json": b'{"resolved":"https://user:secret@registry.npmjs.org/x"}',
        },
        {
            "package.json": PACKAGE,
            "package-lock.json": b'{"dependencies":{"x":"git+https://example.test"}}',
        },
        {"package.json": PACKAGE, "package-lock.json": b'{"packages":{"../../out":{}}}'},
        {"package.json": PACKAGE, "pnpm-lock.yaml": b'resolution: {tarball: "file:bad.tgz"}'},
        {"package.json": PACKAGE, ".nvmrc": b"22\nRUN echo hi"},
        {"package.json": PACKAGE, "go.mod": b""},
        {"requirements.txt": b"-r ./secret.txt"},
        {"requirements.txt": b"https://secret@pypi.org/example.whl"},
        {"uv.lock": UV_LOCK},
        {"pyproject.toml": PYPROJECT + b'[tool.uv]\nindex-url="https://secret/"'},
        {"pyproject.toml": PYPROJECT, "uv.lock": b'source={editable="../foo"}'},
        {"pyproject.toml": PYPROJECT, "uv.lock": b'source={registry="https://secret/"}'},
        {"pyproject.toml": b"[tool.poetry]"},
        {"pyproject.toml": b"[syntax"},
        {"go.mod": b"module demo\nreplace local => ../foo"},
        {"Cargo.toml": b'[dependencies]\nabc={path="../lib"}', "Cargo.lock": b""},
    ],
)
def test_untrusted_sources_are_not_used_or_echoed(unsafe: dict[str, bytes]) -> None:
    with pytest.raises(ValueError) as error:
        make_plan(unsafe, BASE, "p")
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    "spec",
    [
        {"image": "latest"},
        {"image": BASE, "initializeCommand": "echo bad"},
        {"image": BASE, "mounts": ["bad"]},
        {"build": {"dockerfile": "../../private"}},
        {"build": {"dockerfile": "/root"}},
        {"build": {"dockerfile": "../.env"}},
        {"build": {"dockerfile": "./Dockerfile", "args": {"key": "value"}}},
    ],
)
def test_reject_unsafe_devcontainer(spec: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        make_plan(
            {".devcontainer/devcontainer.json": json.dumps(spec).encode()},
            BASE,
            "p",
            mode="devcontainer",
        )


@pytest.mark.parametrize(
    "extra",
    [
        b"FROM ubuntu",
        b"COPY . .",
        b"RUN pip install a && whoami",
        b"RUN pip install $(echo bad)",
        b"ENV PATH=/tmp",
        b"RUN apt-get install -y x \\\n-y",
    ],
)
def test_reject_untrusted_dockerfile(extra: bytes) -> None:
    with pytest.raises(ValueError):
        normalize_dockerfile(DOCKERFILE + extra)
