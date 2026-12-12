"""Merge project and global skills for the next desktop task."""

from __future__ import annotations

import io
import os
import re
import sys
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path

import yaml

from coding_harness.contracts.workspace import ChangeSet, FileChange, WorkspaceLimits
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.frozen_export import read_frozen_export
from coding_harness.runtime.project_skills import (
    GLOBAL_PREFIX,
    NAME,
    Skill,
    parse_header,
    parse_policy,
)
from coding_harness.runtime.windows_files import WindowsFiles
from coding_harness.runtime.workspaces import excluded

_ROOT = ".agents/skills/"
_LIMITS = WorkspaceLimits()


@dataclass(frozen=True)
class SkillList:
    items: list[Skill]
    skipped: dict[str, str]
    pending: frozenset[str]
    alias_conflict: bool = False

    def check_available(self, name: str) -> None:
        if name in self.pending:
            raise ValueError("本次会话的补丁已涉及同名技能，请先处理补丁或选择其他名称。")
        if name in self.skipped or any(item.name == name for item in self.items):
            raise ValueError("目标位置已存在同名技能，未覆盖。")


@dataclass(frozen=True)
class SkillCatalog:
    project: SkillList
    shared: SkillList

    @classmethod
    def read(cls, state: Path, project: Path | None, parent: Path | None) -> SkillCatalog:
        # A list operation must never create the application data directory.
        empty = SkillList([], {}, frozenset())
        try:
            shared = list_skills(state) if state.exists() else empty
        except (OSError, ValueError):
            # The runtime also skips an unsafe library without disabling project skills.
            shared = SkillList(
                [], {"全局技能库": "无法安全读取，请检查链接和访问权限。"}, frozenset()
            )
        return cls(list_skills(project, parent) if project else empty, shared)

    def check_import(self, scope: str, name: str) -> bool:
        """Reject duplicates in the target, report shadowing across the two scopes."""
        target, other = (
            (self.shared, self.project) if scope == "global" else (self.project, self.shared)
        )
        target.check_available(name)
        return any(item.name == name for item in other.items)

    def response(self) -> dict[str, object]:
        local = {item.name for item in self.project.items}
        shared = {item.name for item in self.shared.items}
        items = [
            dict(asdict(item), scope="project", shadows_global=item.name in shared)
            for item in self.project.items
        ]
        notices = []
        if self.project.pending:
            notices.append("已合并当前会话补丁中的技能变更。")
        if self.project.alias_conflict:
            notices.append(f"当前项目占用了 {GLOBAL_PREFIX} 路径，全局技能在此项目中已暂停。")
        else:
            items.extend(
                dict(asdict(item), scope="global", path=f"{GLOBAL_PREFIX}{item.name}/SKILL.md")
                for item in self.shared.items
                if item.name not in local
            )
        return {
            "items": items,
            "skipped": [
                {"name": name, "reason": reason, "scope": scope}
                for scope, skills in (("project", self.project), ("global", self.shared))
                for name, reason in skills.skipped.items()
            ],
            "notice": "\n".join(notices),
        }


def _directories(project: Path) -> set[str]:
    """List one level only. Never follow a link into another project's skills."""
    names: set[str] = set()
    try:
        if sys.platform == "win32":
            reader = WindowsFiles()
            with (
                reader.project(project) as (_, root),
                reader.directory(root, ".agents") as agents,
                reader.directory(agents, "skills") as skills,
            ):
                for entry in reader.entries(skills):
                    if entry.directory and not entry.unsafe:
                        names.add(entry.name)
                    if len(names) > _LIMITS.max_entries:
                        raise ValueError("技能目录数量超过工作区上限。")
        else:
            with ExitStack() as stack:
                fd = None
                for part in (str(project), ".agents", "skills"):
                    fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    stack.callback(os.close, fd)
                assert fd is not None
                with os.scandir(fd) as entries:
                    names = {e.name for e in entries if e.is_dir(follow_symlinks=False)}
    except FileNotFoundError:
        return set()
    except OSError as exc:
        raise ValueError("无法安全读取 .agents/skills 目录，请检查链接和访问权限。") from exc
    return names


def _overlay(parent: Path | None, project: Path) -> tuple[dict[str, FileChange], bool]:
    if not parent:
        return {}, False
    # Most tasks have no skill edits. Do not read the whole repository on every '$'.
    with EvaluationDirectory(parent / "changes") as directory:
        metadata = ChangeSet.model_validate(directory.read_json("changes.json", 8 << 20))
    added_alias = any(
        c.new_hash is not None and c.path.split("/", 1)[0].casefold() == GLOBAL_PREFIX.rstrip("/")
        for c in metadata.changes
    )
    if not any(c.path.casefold().startswith(_ROOT) for c in metadata.changes):
        return {}, added_alias
    baseline, patch, _ = read_frozen_export(parent, require_default_exclusions=False)
    if Path(baseline.source_root_ref) != project:
        raise ValueError("会话补丁与当前项目不匹配。")
    return {c.path: c for c in patch.changes if c.path.startswith(_ROOT)}, added_alias


def _read(
    source: EvaluationDirectory, path: str, change: FileChange | None, parent: Path | None
) -> bytes | None:
    try:
        raw = source.read_relative(path, _LIMITS.max_file_bytes)
    except FileNotFoundError:
        raw = None
    if change is None or parent is None:
        return raw
    digest = sha256(raw).hexdigest() if raw is not None else None
    if digest == change.new_hash:
        return raw
    if digest != change.old_hash:
        raise ValueError("原项目与会话补丁中的技能文件冲突。")
    if change.new_hash is None:
        return None
    with EvaluationDirectory(parent / "changes/blobs") as directory:
        body = directory.read(change.new_hash, change.size)
    if len(body) != change.size or sha256(body).hexdigest() != change.new_hash:
        raise ValueError("补丁中的技能文件校验失败。")
    return body


def list_skills(project: Path, parent: Path | None = None) -> SkillList:
    changes, added_alias = _overlay(parent, project)
    pending = frozenset(path.split("/")[2] for path in changes)
    names = _directories(project) | pending
    found = []
    skipped = {}
    with EvaluationDirectory(project) as source:
        for name in sorted(names):
            prefix = f"{_ROOT}{name}/"
            if len(name) > 64 or not re.fullmatch(NAME, name) or excluded(prefix):
                skipped[name] = "目录名不符合技能名称规范，或被工作区排除。"
                continue
            path = prefix + "SKILL.md"
            policy = prefix + "agents/openai.yaml"
            try:
                raw = _read(source, path, changes.get(path), parent)
                if raw is None:
                    if path not in changes:
                        skipped[name] = "目录中缺少 SKILL.md。"
                    continue
                _, description, line = parse_header(io.BytesIO(raw), name)
                config = _read(source, policy, changes.get(policy), parent)
                implicit = config is None or parse_policy(io.BytesIO(config))
                found.append(Skill(name, description, path, line, implicit))
            except (ValueError, OSError, yaml.YAMLError, RecursionError) as exc:
                skipped[name] = (
                    str(exc)
                    if type(exc) is ValueError
                    else "请检查文件类型、大小和 UTF-8 YAML 格式。"
                )
    return SkillList(
        found, skipped, pending, added_alias or os.path.lexists(project / GLOBAL_PREFIX)
    )
