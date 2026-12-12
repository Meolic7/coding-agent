"""Preview and atomically install a local skill without running its contents."""

from __future__ import annotations

import hashlib
import io
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

import yaml

from coding_harness.applying.windows_project import windows_identity
from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.evaluation.candidates import CandidateRejected
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.project_skills import parse_header, parse_policy
from coding_harness.runtime.windows_files import WindowsFiles, validate_component
from coding_harness.runtime.workspaces import WorkspaceError, create_snapshot, excluded
from coding_harness.tools.schema import relative_path

_LIMITS = WorkspaceLimits(max_entries=256, max_total_bytes=16 * 1024 * 1024)
_POLICY = "agents/openai.yaml"
_EXISTS = "目标位置已有同名技能或目录，未覆盖。请先处理同名目录。"
_CHANGED = "技能文件或目标目录在预览后发生变化，请重新选择并确认。"


def _bundle(source: Path, kind: str) -> dict[str, bytes]:
    if kind == "file":
        if source.name != "SKILL.md":
            raise ValueError("请选取名为 SKILL.md 的文件。")
        with EvaluationDirectory(source.parent) as folder:
            data = {"SKILL.md": folder.read_relative("SKILL.md", _LIMITS.max_file_bytes)}
            # A single-file import must not accidentally enable implicit invocation.
            try:
                data[_POLICY] = folder.read_relative(_POLICY, 16384)
            except FileNotFoundError:
                pass
            return data
    if kind != "folder":
        raise ValueError("请选择 SKILL.md 或包含它的技能文件夹。")
    # Avoid snapshotting the wrong folder when the picker points at a parent
    # directory. The bytes checked and installed below still come from one snapshot.
    try:
        with EvaluationDirectory(source) as folder:
            folder.read_relative("SKILL.md", _LIMITS.max_file_bytes)
    except FileNotFoundError:
        raise ValueError("技能文件夹根目录需要有 SKILL.md。") from None
    # The normal snapshot reader refuses hard links, junctions, special files,
    # non-local drives, and conflicting Windows names. Never extract a user archive.
    with TemporaryDirectory() as temp:
        snapshot = Path(temp) / "source"
        tree = create_snapshot(source, snapshot, _LIMITS)
        for item in tree.exclusions:
            if item.reason == "DEFAULT_EXCLUSION" and PurePosixPath(item.path).name in {
                "__pycache__",
                ".pytest_cache",
                ".mypy_cache",
                ".ruff_cache",
                "node_modules",
            }:
                continue
            raise ValueError(
                f"无法导入 {item.path}。请移除链接、敏感文件、嵌套仓库及超过 2 MiB 的文件。"
            )
        paths = {item.path for item in tree.files}
        if "SKILL.md" not in paths:
            raise ValueError("技能文件夹根目录需要有 SKILL.md。")
        for path in paths:
            if path.casefold() == _POLICY and path != _POLICY:
                raise ValueError("请将技能调用策略文件命名为 agents/openai.yaml。")
            if len(path.split("/")) > 32 or any(
                part.casefold() in {"credentials.json", "secrets.json", "id_ecdsa", "id_dsa"}
                or part.casefold().endswith((".pfx", ".p12", ".kdbx"))
                for part in PurePosixPath(path).parts
            ):
                raise ValueError(f"请移除敏感文件或过深的路径后重试。文件为 {path}。")
        with EvaluationDirectory(snapshot / "blobs") as blobs:
            return {item.path: blobs.read(item.content_hash, item.size) for item in tree.files}


def _metadata(data: dict[str, bytes]) -> tuple[str, str, bool]:
    skill = io.BytesIO(data["SKILL.md"])
    try:
        name, description, _ = parse_header(skill)
        body = skill.read().decode("utf-8")
        if not body.strip() or "\x00" in body:
            raise ValueError("SKILL.md 需要有效的 UTF-8 技能正文。")
        implicit = parse_policy(io.BytesIO(data[_POLICY])) if _POLICY in data else True
    except (UnicodeError, yaml.YAMLError, RecursionError):
        raise ValueError("技能正文或 YAML 元数据无效，请检查 UTF-8 编码和格式。") from None
    if excluded(name):
        raise ValueError("该技能名称属于工作区保留目录，请修改 name。")
    try:
        validate_component(name)
        for path in data:
            relative_path(f".agents/skills/{name}/{path}")
    except ValueError:
        raise ValueError("技能名称或附件路径不符合工作区路径要求。") from None
    return name, description, implicit


@contextmanager
def _target(files: WindowsFiles, root: int, name: str) -> Iterator[tuple[int, tuple[str, ...]]]:
    """Pin existing parents. Publish all missing levels with one no-replace rename."""
    parts = (".agents", "skills", name)
    with ExitStack() as stack:
        parent = root
        for index, part in enumerate(parts[:-1]):
            if not files.entry_exists(parent, part, directory=True):
                yield parent, parts[index:]
                return
            if not any(entry.name == part for entry in files.entries(parent)):
                raise ValueError(f"项目目录的大小写不匹配，请使用 {part}。")
            parent = stack.enter_context(files.directory(parent, part))
        if files.entry_exists(parent, name, directory=True):
            raise ValueError(_EXISTS)
        yield parent, (name,)


def _publish(
    files: WindowsFiles,
    project: Path,
    parent: int,
    missing: tuple[str, ...],
    data: dict[str, bytes],
) -> None:
    with TemporaryDirectory(dir=project, prefix=".import-skill-") as temp:
        with files.project(Path(temp)) as (_, stage):
            with ExitStack() as folders:
                opened: dict[tuple[str, ...], int] = {(): stage}
                for path, raw in data.items():
                    parts = (*missing, *path.split("/"))
                    for i in range(1, len(parts)):
                        if parts[:i] not in opened:
                            opened[parts[:i]] = folders.enter_context(
                                files.directory(opened[parts[: i - 1]], parts[i - 1], create=True)
                            )
                    files.write_new(opened[parts[:-1]], parts[-1], raw)
            files.move_directory(stage, parent, missing[0])


@dataclass(frozen=True)
class SkillImport:
    name: str
    description: str
    implicit: bool
    count: int
    size: int
    source: Path
    destination: Path
    _kind: str = field(repr=False)
    _project_identity: str = field(repr=False)
    _manifest: tuple[tuple[str, str], ...] = field(repr=False)

    def install(self) -> None:
        _inspect(self.destination.parents[2], self.source, self._kind, expected=self)


def _inspect(
    project: Path, source: Path, kind: str, *, expected: SkillImport | None = None
) -> SkillImport:
    if sys.platform != "win32":
        raise ValueError("桌面技能导入需要 Windows 本地工作区。")
    try:
        files = WindowsFiles()
        with files.project(project) as (canonical, root):
            if kind == "folder" and canonical.is_relative_to(source):
                raise ValueError("请选择独立的技能文件夹，不能包含目标项目。")
            data = _bundle(source, kind)
            name, description, implicit = _metadata(data)
            identity = windows_identity(files.version(root))
            plan = SkillImport(
                name,
                description,
                implicit,
                len(data),
                sum(map(len, data.values())),
                source,
                canonical / ".agents" / "skills" / name,
                kind,
                identity,
                tuple(
                    sorted((path, hashlib.sha256(raw).hexdigest()) for path, raw in data.items())
                ),
            )
            if expected and plan != expected:
                raise ValueError(_CHANGED)
            with files.project_lock(identity), _target(files, root, name) as (parent, missing):
                if expected:
                    _publish(files, canonical, parent, missing, data)
            return plan
    except FileExistsError:
        raise ValueError(_EXISTS) from None
    except BlockingIOError:
        raise ValueError("目标位置正在写入，稍后请重试。") from None
    except WorkspaceError:
        raise ValueError(
            "无法读取技能文件夹，请检查目录和文件名。最多 256 个条目、总计 16 MiB。"
        ) from None
    except (CandidateRejected, OSError):
        raise ValueError(
            "无法安全读取或写入技能，请检查权限、链接、文件大小和目录是否存在。"
        ) from None


def prepare_import(project: Path, source: Path, kind: str) -> SkillImport:
    """Return a confirmation plan only. No staged data survives the preview."""
    return _inspect(project.absolute(), source.absolute(), kind)
