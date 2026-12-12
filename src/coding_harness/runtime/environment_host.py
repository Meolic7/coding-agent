"""Explicit host installs into a new private directory. Never run project build hooks."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tomllib
import uuid
from pathlib import Path

from coding_harness.runtime.environment_plan import EnvironmentPlan, make_plan

_UV = ["--no-config", "--no-python-downloads"]
_SYNC = ["sync", "--locked", "--no-install-project", "--no-build", "--no-sources", *_UV]
_VENV = ["venv", "--no-project", *_UV]
_INSTALL = ["pip", "install", "--only-binary", ":all:", "--no-sources", *_UV]
_NPM = [
    "ci",
    "--ignore-scripts",
    "--no-audit",
    "--no-fund",
    "--no-bin-links",
    "--engine-strict",
    "--registry=https://registry.npmjs.org/",
]


def host_command(plan: EnvironmentPlan) -> str:
    """Human-readable preview only. Commands are always invoked with argument vectors."""
    if plan.kind == "npm" and plan.locked:
        return "使用本机 Node.js（版本可能与容器不同）\nnpm " + " ".join(_NPM)
    if plan.kind == "uv" and plan.locked:
        return "uv " + " ".join(_SYNC) + " --python " + plan.runtime
    if plan.kind == "pip":
        return (
            "uv " + " ".join(_VENV) + " --python " + plan.runtime + " .venv\n"
            "uv " + " ".join(_INSTALL) + " --python .venv -r requirements.txt"
        )
    return ""


def host_path(state: Path, plan: EnvironmentPlan) -> Path:
    if not re.fullmatch("[0-9a-f]{64}", plan.key):
        raise ValueError("无效的环境标识。")
    return state / "host-environments" / plan.key


def _validate(plan: EnvironmentPlan) -> dict[str, bytes]:
    # Freeze the exact approved bytes before validating them again at the host boundary.
    files = plan.files.copy()
    checked = make_plan(files, "host", "host")
    if (
        not host_command(plan)
        or checked.kind != plan.kind
        or checked.files != files
        or checked.locked != plan.locked
    ):
        raise ValueError("仅支持 requirements.txt、已锁定的 uv 或 npm 依赖。")
    if plan.kind == "npm":
        lock = json.loads(files["package-lock.json"])
        packages = lock.get("packages", {})
        if lock.get("lockfileVersion") not in (2, 3) or "" not in packages:
            raise ValueError("本机安装需要 npm v2 或 v3 格式的完整锁文件。")
        for path, record in packages.items():
            if not isinstance(record, dict) or (
                path
                and (
                    not record.get("resolved")
                    or not re.fullmatch(
                        r"sha(?:256|384|512)-[a-zA-Z0-9+/]+={0,2}", str(record.get("integrity"))
                    )
                )
            ):
                raise ValueError("锁文件缺少公共 npm 仓库地址或完整性校验。")
            for field in (
                "dependencies",
                "optionalDependencies",
                "peerDependencies",
                "devDependencies",
            ):
                deps = record.get(field, {})
                if not isinstance(deps, dict) or any(
                    not isinstance(v, str) or not re.fullmatch(r"[a-zA-Z0-9 *.=^~<>|+-]*", v)
                    for v in deps.values()
                ):
                    raise ValueError("本机仅支持 npm 仓库中的普通版本依赖。")
    if plan.kind == "uv":
        lock = tomllib.loads(files["uv.lock"].decode("utf-8-sig"))
        if lock.get("version") != 1 or not isinstance(lock.get("package", []), list):
            raise ValueError("本机同步需要有效的 uv.lock。")
        for package in lock.get("package", []):
            if not isinstance(package, dict) or package.get("source") not in (
                {"registry": "https://pypi.org/simple"},
                {"registry": "https://pypi.org/simple/"},
                {"editable": "."},
                {"virtual": "."},
            ):
                raise ValueError("本机同步仅支持 PyPI 锁定依赖。")
    return files


def _tools(kind: str) -> list[str]:
    """Use known install locations only. Never search the inherited PATH or current directory."""
    if kind == "npm":
        for node, cli in (
            (
                Path("C:/Program Files/nodejs/node.exe"),
                Path("C:/Program Files/nodejs/node_modules/npm/bin/npm-cli.js"),
            ),
            (Path("/usr/bin/node"), Path("/usr/share/nodejs/npm/bin/npm-cli.js")),
            (Path("/usr/local/bin/node"), Path("/usr/local/lib/node_modules/npm/bin/npm-cli.js")),
            (
                Path("/opt/homebrew/bin/node"),
                Path("/opt/homebrew/lib/node_modules/npm/bin/npm-cli.js"),
            ),
        ):
            if node.is_absolute() and node.is_file() and cli.is_file():
                return [str(node), str(cli)]
        raise ValueError("请在系统标准位置安装 Node.js 和 npm 后重试。")
    for folder in (
        Path.home() / ".local/bin",
        Path("/usr/local/bin"),
        Path("/usr/bin"),
        Path("/opt/homebrew/bin"),
    ):
        uv = folder / ("uv.exe" if os.name == "nt" else "uv")
        if uv.is_absolute() and uv.is_file():
            return [str(uv)]
    raise ValueError("请安装 uv 到用户目录 .local/bin 或系统标准位置后重试。")


def _commands(plan: EnvironmentPlan, dest: Path) -> list[list[str]]:
    tool = _tools(plan.kind)
    if plan.kind == "npm":
        return [
            [
                *tool,
                *_NPM,
                f"--userconfig={dest / 'user.npmrc'}",
                f"--globalconfig={dest / 'global.npmrc'}",
                f"--cache={dest / 'cache'}",
            ]
        ]
    if plan.runtime not in {
        f"3.{sys.version_info.minor}",
        ".".join(map(str, sys.version_info[:3])),
    }:
        raise ValueError("本机 Python 与指定版本不同，请使用容器或匹配版本。")
    python = str(Path(getattr(sys, "_base_executable", sys.executable)).resolve(strict=True))
    if plan.kind == "uv":
        return [[*tool, *_SYNC, "--python", python]]
    return [
        [*tool, *_VENV, "--python", python, ".venv"],
        [*tool, *_INSTALL, "--python", ".venv", "-r", "requirements.txt"],
    ]


def _clean_env(dest: Path) -> dict[str, str]:
    config, temp = dest / "profile", dest / "tmp"
    config.mkdir(mode=0o700)
    temp.mkdir(mode=0o700)
    env = dict.fromkeys(
        ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"),
        str(config),
    )
    env.update(dict.fromkeys(("TMP", "TEMP", "TMPDIR"), str(temp)))
    env.update(
        PATH="/usr/bin:/bin",
        UV_CACHE_DIR=str(dest / "cache"),
        UV_NO_PROGRESS="1",
        PYTHONNOUSERSITE="1",
        PIP_CONFIG_FILE=os.devnull,
    )
    if os.name == "nt":
        system = Path(os.environ.get("SystemRoot", "C:/Windows"))
        if not system.is_absolute():
            raise ValueError("无法确定 Windows 系统目录。")
        env.update(SystemRoot=str(system), PATH=str(system / "System32"))
    return env


def _private(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("本机环境目录不能是符号链接或重解析点。")


def sync_host(state: Path, plan: EnvironmentPlan) -> Path:
    """Caller must confirm the saved project's plan and ensure state is outside the project."""
    files = _validate(plan)
    dest = host_path(state.absolute(), plan)
    commands = _commands(plan, dest)
    state.parent.mkdir(parents=True, exist_ok=True)
    _private(state)
    _private(dest.parent)
    try:
        dest.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError("本机环境路径已存在，不会覆盖或执行已有环境。") from None
    try:
        env = _clean_env(dest)
        for name, raw in files.items():
            with (dest / name).open("xb") as stream:
                stream.write(raw)
        for args in commands:
            subprocess.run(
                args,
                cwd=dest,
                env=env,
                shell=False,
                check=True,
                timeout=300,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except (OSError, subprocess.SubprocessError):
        # Do not delete a potentially modified package tree. Keep failures separate from retries.
        dest.rename(dest.with_name(".failed-" + uuid.uuid4().hex))
        raise ValueError(
            "本机安装失败，未修改项目。请检查网络、运行时版本和二进制包可用性。"
        ) from None
    return dest
