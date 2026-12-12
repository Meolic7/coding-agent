"""Pure, bounded project-environment planning. Never execute or import project code."""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

import yaml

from coding_harness.runtime.workspaces import excluded
from coding_harness.tools.schema import relative_path

MANIFESTS = (
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    "requirements.txt",
    ".python-version",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    ".node-version",
    ".nvmrc",
    "Cargo.toml",
    "Cargo.lock",
    "go.mod",
    "go.sum",
)
_DEV_FILES = (".devcontainer/devcontainer.json", ".devcontainer.json")
_DIGEST = r"sha256:[0-9a-f]{64}"
_NAME = r"(?:@[a-zA-Z0-9_.-]+/)?[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}"
_PY_DEP = re.compile(
    r"([a-zA-Z0-9][\w.-]*+)(?:\[[\w., -]+\])?[\w \t<>=!~,.*()+-]*(?:;[\w \t<>=!~.,'\"*()+-]+)?",
    re.ASCII,
)
_SOURCES = "仅支持公共包仓库依赖。本地路径、私有源或直接下载地址请使用自定义镜像。"


@dataclass(frozen=True)
class EnvironmentPlan:
    key: str
    kind: str
    files: dict[str, bytes] = field(repr=False)
    packages: tuple[str, ...]
    runtime: str
    locked: bool
    custom_image: str = ""
    warning: str = ""


class _Invalid(ValueError):
    """Only fixed messages may be shown in the UI."""


def _text(raw: bytes) -> str:
    if len(raw) > 8 * 1024 * 1024 or b"\x00" in raw:
        raise _Invalid("环境清单过大或包含二进制内容。")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _Invalid("环境清单必须使用 UTF-8 编码。") from None


def _obj(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _Invalid("环境配置应为键值表。")
    return value


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _Invalid("JSON 文件存在重复字段。")
    return result


def _json(raw: bytes, *, comments: bool = False) -> dict[str, Any]:
    text = _text(raw)
    if comments:
        # Match strings before stripping JSONC comments or trailing commas.
        string = r'"(?:[^"\\]|\\.)*"'
        for pattern in (r"//[^\r\n]*|/\*.*?\*/", r",(?=\s*[}\]])"):
            text = re.sub(
                string + "|" + pattern,
                lambda m: m[0] if m[0].startswith('"') else " ",
                text,
                flags=re.S,
            )
    try:
        return _obj(json.loads(text, object_pairs_hook=_pairs))
    except (ValueError, RecursionError):
        raise _Invalid("无法解析 JSON 环境配置，请检查语法和重复字段。") from None


def _safe_path(name: str, parent: str = ".", *, directory: bool = False) -> str:
    parts: list[str] = []
    if not isinstance(name, str) or not name or name.startswith("/") or "$" in name:
        raise _Invalid("请指定项目中的相对路径。")
    for part in (PurePosixPath(parent) / name).parts:
        if part == "..":
            if not parts:
                raise _Invalid("环境配置路径必须在项目内。")
            parts.pop()
        else:
            parts.append(part)
    try:
        path = relative_path("/".join(parts) or ".", directory=directory)
    except ValueError:
        raise _Invalid("环境配置路径必须在项目内。") from None
    if excluded(path):
        raise _Invalid("不能使用被排除的文件构建环境。")
    return path


def _dev(files: dict[str, bytes]) -> tuple[str, str, str]:
    matches = [key for key in _DEV_FILES if key in files]
    if len(matches) != 1:
        raise _Invalid("请提供唯一的 .devcontainer/devcontainer.json 或 .devcontainer.json。")
    file = matches[0]
    spec = _json(files[file], comments=True)
    if spec.keys() - {"name", "image", "build"} or ("image" in spec) == ("build" in spec):
        raise _Invalid(
            "Dev Container 仅支持名称、固定镜像或 Dockerfile，不支持挂载和生命周期命令。"
        )
    if "image" in spec:
        image = spec["image"]
        if not isinstance(image, str) or not re.fullmatch(
            r"(?:[a-z0-9][a-z0-9._/-]{0,220}@)?" + _DIGEST, image
        ):
            raise _Invalid("Dev Container 须使用本地已有的固定 sha256 镜像。")
        return file, image, ""
    build = _obj(spec["build"])
    if build.keys() - {"dockerfile", "context"} or "dockerfile" not in build:
        raise _Invalid("Dev Container 的 build 只支持 dockerfile 和项目内的 context。")
    parent = str(PurePosixPath(file).parent)
    _safe_path(build.get("context", "."), parent, directory=True)
    return file, "", _safe_path(build["dockerfile"], parent)


def candidate_names(
    mode: str,
    dockerfile: str = "Dockerfile",
    files: dict[str, bytes] | None = None,
) -> tuple[str, ...]:
    """Call again with the first-pass bytes to include a Dev Container's Dockerfile."""
    if mode == "auto":
        return MANIFESTS
    if mode == "dockerfile":
        return (_safe_path(dockerfile),)
    if mode == "devcontainer":
        if files is None or not any(name in files for name in _DEV_FILES):
            return _DEV_FILES
        file, _, recipe = _dev(files)
        return (file, recipe) if recipe else (file,)
    if mode in ("image", "base"):
        return ()
    raise _Invalid("不支持该环境模式。")


def normalize_dockerfile(raw: bytes) -> bytes:
    """Only a worker-derived, single-stage package recipe, with no build context."""
    lines = [
        s.strip() for s in _text(raw).splitlines() if s.strip() and not s.strip().startswith("#")
    ]
    if lines[:1] == ["ARG BASE_IMAGE"]:
        lines.pop(0)
    if not lines or lines.pop(0) not in {"FROM ${BASE_IMAGE}", "FROM {{BASE_IMAGE}}"}:
        raise _Invalid("Dockerfile 必须基于 {{BASE_IMAGE}}，不能替换沙箱基础镜像。")
    apt = (
        r"(?:apt-get update && )?apt-get install -y(?: --no-install-recommends)?"
        r"(?: [a-z0-9][a-z0-9+.-]*(?:=[\w.:+~\-]+)?)+"
    )
    pip = r"(?:python -m )?pip install(?: --no-cache-dir)?(?: [A-Za-z0-9][\w.-]*(?:==[\w.+-]+)?)+"
    for line in lines:
        if re.fullmatch(r"RUN (?:" + apt + "|" + pip + ")", line, re.ASCII):
            continue
        if re.fullmatch(r"ENV (?:LANG|LC_ALL|TZ)=[A-Za-z0-9_./+-]+", line):
            continue
        if re.fullmatch(r"ENV HARNESS_PROJECT_BIN=/opt/(?:[\w-]+/)*bin", line, re.ASCII):
            continue
        raise _Invalid("自定义 Dockerfile 仅允许受限的 apt-get 或 pip 安装和基础环境变量。")
    recipe = ("\n".join(["ARG BASE_IMAGE", "FROM ${BASE_IMAGE}", *lines]) + "\n").encode()
    if len(recipe) > 4096:
        raise _Invalid("待审批的 Dockerfile 指令超过 4 KiB，请简化或使用自定义镜像。")
    return recipe


def _runtime(files: dict[str, bytes], kind: str) -> str:
    if kind in {"pip", "uv", "poetry"}:
        version = _text(files.get(".python-version", b"3.12")).strip()
        pattern = r"3\.[0-9]{1,2}(?:\.[0-9]{1,3})?"
    elif kind in {"npm", "pnpm"}:
        version = (
            _text(files.get(".node-version", files.get(".nvmrc", b"22"))).strip().removeprefix("v")
        )
        pattern = r"[1-9][0-9]?(?:\.[0-9]{1,3}\.[0-9]{1,3})?"
    elif kind == "go":
        match = re.search(r"(?m)^\s*go\s+(\S+)", _text(files["go.mod"]))
        version = match[1] if match else "1.24"
        pattern = r"1\.[0-9]{1,2}(?:\.[0-9]{1,3})?"
    else:
        return "1.85.1" if kind == "cargo" else ""
    if not re.fullmatch(pattern, version):
        raise _Invalid("请提供明确的数字运行时版本，或选择自定义镜像。")
    return version


def _classify(files: dict[str, bytes]) -> tuple[str, tuple[str, ...]]:
    stacks: list[tuple[str, tuple[str, ...]]] = []
    for manifest, locks in (
        ("pyproject.toml", {"uv.lock": "uv", "poetry.lock": "poetry"}),
        ("package.json", {"package-lock.json": "npm", "pnpm-lock.yaml": "pnpm"}),
        ("Cargo.toml", {"Cargo.lock": "cargo"}),
        ("go.mod", {"go.sum": "go"}),
    ):
        found = locks.keys() & files.keys()
        if len(found) > 1:
            raise _Invalid("发现多份锁文件，请确定唯一包管理器或选择自定义镜像。")
        if found:
            if manifest not in files:
                raise _Invalid("锁文件缺少配套的项目清单。")
            lock = found.pop()
            stacks.append((locks[lock], (manifest, lock)))
        elif manifest in files:
            if manifest == "Cargo.toml":
                raise _Invalid("Rust 项目需要 Cargo.lock。")
            if manifest == "pyproject.toml":
                if "requirements.txt" in files:
                    continue
                document = tomllib.loads(_text(files[manifest]))
                if "poetry" in _obj(document.get("tool", {})):
                    raise _Invalid("Poetry 项目需要 poetry.lock。")
                if not ({"project", "dependency-groups"} & document.keys()):
                    continue
            stacks.append((next(iter(locks.values())), (manifest,)))
    if "requirements.txt" in files and not files.keys() & {"poetry.lock", "uv.lock"}:
        stacks.append(("pip", ("requirements.txt",)))
    if len(stacks) > 1:
        raise _Invalid("检测到多个运行环境，请选择子项目或使用自定义镜像。")
    return stacks[0] if stacks else ("base", ())


def _walk(value: object) -> list[dict[str, Any]]:
    """Visit decoded lock records exactly once, including YAML anchors."""
    todo = [value]
    seen: set[int] = set()
    result = []
    while todo:
        item = todo.pop()
        if not isinstance(item, (list, dict)) or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, dict):
            result.append(item)
            todo.extend(item.values())
        else:
            todo.extend(item)
    return result


def _python_req(value: object) -> str:
    if not isinstance(value, str) or not (match := _PY_DEP.fullmatch(value.strip())):
        raise _Invalid(_SOURCES)
    return match[1]


def _python(files: dict[str, bytes]) -> list[str]:
    names: list[str] = []
    if "requirements.txt" in files:
        req = re.sub(r"\\\r?\n", " ", _text(files["requirements.txt"]))
        for line in req.splitlines():
            line = re.sub(r"(?:^|\s+)#.*", "", line).strip()
            if not line:
                continue
            spec = re.sub(r"(?:\s+--hash=sha256:[a-f0-9]{64})+", "", line)
            if "--" in spec and re.search(r"(?:^|\s)--", spec):
                raise _Invalid(_SOURCES)
            names.append(_python_req(spec))
        return names

    data = tomllib.loads(_text(files["pyproject.toml"]))
    project, tool = _obj(data.get("project", {})), _obj(data.get("tool", {}))
    poetry = _obj(tool.get("poetry", {}))
    uv = _obj(tool.get("uv", {}))
    if (
        set(uv) - {"package", "dev-dependencies", "default-groups", "required-version"}
        or "source" in poetry
    ):
        raise _Invalid(_SOURCES)
    for group in [
        project.get("dependencies", []),
        uv.get("dev-dependencies", []),
        *_obj(project.get("optional-dependencies", {})).values(),
        *_obj(data.get("dependency-groups", {})).values(),
        _obj(data.get("build-system", {})).get("requires", []),
    ]:
        if not isinstance(group, list):
            raise _Invalid("Python 依赖字段格式错误。")
        for spec in group:
            if isinstance(spec, dict) and set(spec) == {"include-group"}:
                continue
            names.append(_python_req(spec))
    if poetry:
        for entry in _walk(poetry):
            if entry.keys() & {"source", "git", "url", "path"}:
                raise _Invalid(_SOURCES)
            for field in ("dependencies", "dev-dependencies"):
                names.extend(_obj(entry.get(field, {})).keys())
    for lock in ("uv.lock", "poetry.lock"):
        if lock not in files:
            continue
        doc = tomllib.loads(_text(files[lock]))
        for entry in _walk(doc):
            if entry.keys() & {"path", "directory", "git"}:
                raise _Invalid(_SOURCES)
            for locator in ("editable", "virtual"):
                if locator in entry and entry[locator] != ".":
                    raise _Invalid(_SOURCES)
            for key in ("registry", "index"):
                if key in entry and entry[key] not in (
                    "https://pypi.org/simple",
                    "https://pypi.org/simple/",
                ):
                    raise _Invalid(_SOURCES)
            if "url" in entry and not re.fullmatch(
                r"https://files\.pythonhosted\.org/packages/[a-zA-Z0-9_./%+-]+", str(entry["url"])
            ):
                raise _Invalid(_SOURCES)
    return names


def _javascript(files: dict[str, bytes]) -> list[str]:
    manifest = _json(files["package.json"])
    if manifest.keys() & {"workspaces", "overrides", "resolutions", "pnpm", "publishConfig"}:
        raise _Invalid("暂不自动构建工作区或自定义依赖解析，请使用自定义镜像。")
    manager = manifest.get("packageManager", "npm")
    if not isinstance(manager, str) or not re.fullmatch(
        r"(?:npm|pnpm)(?:@[0-9][\w.+-]*)?", manager
    ):
        raise _Invalid("不支持该 Node.js 包管理器。")
    if manager.startswith("pnpm") and "pnpm-lock.yaml" not in files:
        raise _Invalid("pnpm 项目需要 pnpm-lock.yaml。")
    names = []
    for group in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        for name, version in _obj(manifest.get(group, {})).items():
            if (
                not re.fullmatch(_NAME, name)
                or not isinstance(version, str)
                or version.strip() in (".", "..")
                or not re.fullmatch(r"[a-zA-Z0-9 *.=^~<>|+-]*", version)
            ):
                raise _Invalid(_SOURCES)
            names.append(name)
    if "package-lock.json" in files:
        lock = _json(files["package-lock.json"])
        for path in _obj(lock.get("packages", {})):
            if path and not re.fullmatch(rf"(?:node_modules/{_NAME}/)*node_modules/{_NAME}", path):
                raise _Invalid(_SOURCES)
    elif "pnpm-lock.yaml" in files:
        lock = _obj(yaml.safe_load(_text(files["pnpm-lock.yaml"])))
    else:
        return names
    for entry in _walk(lock):
        for dep_group in ("dependencies", "devDependencies", "optionalDependencies", "requires"):
            deps = entry.get(dep_group)
            if isinstance(deps, dict):
                for v in deps.values():
                    if isinstance(v, str) and (
                        re.search(r"[:\\]", v) or ("/" in v and not v.startswith("@"))
                    ):
                        raise _Invalid(_SOURCES)
        for key, value in entry.items():
            if key in {"resolved", "tarball"} and (
                not isinstance(value, str)
                or not re.fullmatch(r"https://registry\.npmjs\.org/[a-zA-Z0-9_.@/%+-]+", value)
            ):
                raise _Invalid(_SOURCES)
            if key in {"repo", "directory", "patches", "patchedDependencies", "commit"} or (
                key == "link" and value is True
            ):
                raise _Invalid(_SOURCES)
            if (
                key in {"version", "specifier", "resolution"}
                and isinstance(value, str)
                and ("/" in value or ":" in value or "\\" in value)
            ):
                raise _Invalid(_SOURCES)
    return names


def _packages(kind: str, files: dict[str, bytes]) -> tuple[str, ...]:
    names: list[str] = []
    if kind in {"uv", "poetry", "pip"}:
        names = _python(files)
    elif kind in {"npm", "pnpm"}:
        names = _javascript(files)
    elif kind == "cargo":
        config = tomllib.loads(_text(files["Cargo.toml"]))
        if config.keys() & {"workspace", "replace", "patch"}:
            raise _Invalid(_SOURCES)
        for entry in _walk(config):
            for field in ("dependencies", "dev-dependencies", "build-dependencies"):
                for name, spec in _obj(entry.get(field, {})).items():
                    if isinstance(spec, dict) and spec.keys() & {
                        "path",
                        "git",
                        "registry",
                        "workspace",
                    }:
                        raise _Invalid(_SOURCES)
                    names.append(name)
        for item in tomllib.loads(_text(files["Cargo.lock"])).get("package", []):
            if (
                "source" in item
                and item["source"] != "registry+https://github.com/rust-lang/crates.io-index"
            ):
                raise _Invalid(_SOURCES)
    elif kind == "go":
        module = _text(files["go.mod"])
        if re.search(r"(?m)^\s*(?:replace|toolchain)\b|://", module):
            raise _Invalid(_SOURCES)
        names = re.findall(r"(?m)^\s*(?:require\s+)?([\w./-]+)\s+v[0-9]", module, re.ASCII)
    if any(
        len(name) > 160 or not re.fullmatch(_NAME if kind != "go" else r"[\w./-]+", name)
        for name in names
    ):
        raise _Invalid("依赖名称不受支持。")
    return tuple(sorted(set(names), key=lambda s: (s.casefold(), s))[:100])


def make_plan(
    files: dict[str, bytes],
    base: str,
    project_id: str,
    *,
    mode: str = "auto",
    custom_image: str = "",
    dockerfile: str = "Dockerfile",
) -> EnvironmentPlan:
    """Choose a single root toolchain, never falling back to an unlocked install on error."""
    kind, image, warning = "base", "", ""
    selected: dict[str, bytes] = {}
    raw_names = candidate_names(mode, dockerfile, files)
    locked = True
    try:
        if mode == "auto":
            kind, inputs = _classify(files)
            selected = {name: files[name] for name in inputs}
            raw_names = inputs
            if kind in ("uv", "pip", "poetry"):
                raw_names += (".python-version",)
            if kind in ("npm", "pnpm"):
                raw_names += (".node-version", ".nvmrc")
            locked = kind == "base" or len(inputs) > 1
            if not locked:
                warning = "缺少锁文件，重新构建时依赖版本可能变化。"
        elif mode == "image":
            if not re.fullmatch(_DIGEST, custom_image):
                raise _Invalid("请选择本机已有的 sha256 镜像 ID。")
            kind, image = "image", custom_image
        elif mode in ("dockerfile", "devcontainer"):
            path = raw_names[0]
            if mode == "devcontainer":
                _, image, path = _dev(files)
            if image:
                kind = "image"
            else:
                kind, locked = "dockerfile", False
                if path not in files:
                    raise _Invalid("找不到指定的 Dockerfile。")
                selected = {"Dockerfile": normalize_dockerfile(files[path])}
                warning = "请核对 Dockerfile 的软件包来源和版本，构建时需要联网。"
        runtime = _runtime(files, kind)
        packages = _packages(kind, selected)
    except _Invalid:
        raise
    except (ValueError, RecursionError, OverflowError, TypeError, yaml.YAMLError):
        raise _Invalid("无法解析项目依赖，请检查清单和锁文件。") from None
    hashes = {name: hashlib.sha256(files[name]).hexdigest() for name in raw_names if name in files}
    fingerprint = json.dumps(
        ["project-environment-v1", project_id, base, "linux", mode, kind, runtime, image, hashes],
        sort_keys=True,
        separators=(",", ":"),
    )
    key = hashlib.sha256(fingerprint.encode("ascii")).hexdigest()
    return EnvironmentPlan(key, kind, selected, packages, runtime, locked, image, warning)
