"""Freeze approved desktop skill files outside the project's import/export subtree."""

from __future__ import annotations

import io
import re
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from coding_harness.contracts.workspace import FileEntry, WorkspaceLimits, WorkspaceSnapshot
from coding_harness.runtime.project_rules import PromptRule
from coding_harness.runtime.project_skills import (
    GLOBAL_PREFIX,
    NAME,
    Skill,
    discover_workspace,
    mentioned_names,
    parse_header,
    parse_policy,
)
from coding_harness.runtime.workspaces import _read_blob, add_import_tree, create_snapshot

_LIMITS = WorkspaceLimits()


def _select(
    snapshot: WorkspaceSnapshot, directory: Path, task: str, local: list[Skill]
) -> tuple[list[Skill], list[FileEntry], dict[str, str]]:
    hidden = {item.name for item in local}
    requested = mentioned_names(task)
    files = {item.path: item for item in snapshot.files}
    invalid = {item.path.partition("/")[0] for item in snapshot.exclusions}
    accepted: dict[str, Skill] = {}
    skipped: dict[str, str] = {}
    for path, entry in files.items():
        name, _, leaf = path.partition("/")
        if leaf != "SKILL.md" or name in hidden or not re.fullmatch(NAME, name):
            continue
        if name in invalid:
            # In particular, never treat an excluded policy as permission for implicit use.
            skipped["global/" + name] = "全局技能目录含不可用文件。"
            continue
        try:
            raw = _read_blob(directory, entry, _LIMITS)
            _, description, line = parse_header(io.BytesIO(raw), name)
            policy = files.get(f"{name}/agents/openai.yaml")
            implicit = policy is None or parse_policy(
                io.BytesIO(_read_blob(directory, policy, _LIMITS))
            )
            if implicit or name in requested:
                accepted[name] = Skill(name, description, GLOBAL_PREFIX + path, line, implicit)
        except (ValueError, yaml.YAMLError, RecursionError):
            skipped["global/" + name] = "全局技能元数据或调用策略无效。"
    tree = [
        item.model_copy(update={"path": GLOBAL_PREFIX + item.path})
        for item in snapshot.files
        if item.path.partition("/")[0] in accepted
    ]
    return list(accepted.values()), tree, skipped


def prepare_catalog(
    archive: Path, library: Path | None, task: str
) -> tuple[list[Skill], dict[str, str], list[PromptRule], str]:
    """Only the actual imported project, including pending patches, determines shadowing."""
    local, skipped, rules, notice = discover_workspace(archive)
    if library is None or not library.is_dir():
        return local, skipped, rules, notice
    with TemporaryDirectory(dir=archive.parent) as temp:
        directory = Path(temp) / "frozen"
        try:
            if any(p.is_symlink() or p.is_junction() for p in (library, library.parent)):
                raise ValueError("Unsafe library root")
            snapshot = create_snapshot(library, directory, _LIMITS)
            extra, tree, invalid = _select(snapshot, directory, task, local)
            skipped.update(invalid)
        except (ValueError, OSError, RecursionError):
            skipped["global"] = "无法安全读取全局技能库，已跳过。"
            return local, skipped, rules, notice
        if not tree:
            return local, skipped, rules, notice
        # The trusted import container sees the whole task volume. Tools see project/
        # at /workspace and library/ at a separate read-only mount. Exports see project/ only.
        with tarfile.open(archive, "a", format=tarfile.PAX_FORMAT) as output:
            if any(
                m.name.casefold().rstrip("/").split("/")[:2]
                == ["project", GLOBAL_PREFIX.rstrip("/")]
                for m in output.getmembers()
            ):
                skipped["global"] = "项目已占用 .global-skills 路径，已跳过全局技能。"
                return local, skipped, rules, notice
            add_import_tree(
                output, "library", tree, _LIMITS, lambda row: _read_blob(directory, row, _LIMITS)
            )
    return [*local, *extra], skipped, rules, notice
