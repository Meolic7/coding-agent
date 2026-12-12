"""Read bounded project metadata from the imported workspace or a reviewed desktop session."""

from __future__ import annotations

import json
import os
import re
import tarfile
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path

from filelock import FileLock

from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.environment_plan import EnvironmentPlan, candidate_names, make_plan
from coding_harness.runtime.frozen_export import read_frozen_export
from coding_harness.runtime.workspaces import _control_io_path, excluded
from coding_harness.tools.schema import relative_path

LIMIT = WorkspaceLimits().max_file_bytes
TOTAL = 4 * LIMIT


@dataclass(frozen=True)
class EnvironmentOptions:
    mode: str = "auto"
    custom_image: str = ""
    dockerfile: str = "Dockerfile"

    def __post_init__(self) -> None:
        if not all(isinstance(v, str) and len(v) <= 512 for v in asdict(self).values()):
            raise ValueError("无效的项目环境配置。")
        candidate_names(self.mode, self.dockerfile)
        if self.mode == "image" and not re.fullmatch(r"sha256:[a-f0-9]{64}", self.custom_image):
            raise ValueError("请填写本地镜像的完整 sha256 ID。")

    def plan(self, files: dict[str, bytes], base: str, project: str) -> EnvironmentPlan:
        return make_plan(files, base, project, **asdict(self))


def _settings(state: Path, project: str) -> Path:
    if not re.fullmatch("[0-9a-f]{64}", project):
        raise ValueError("项目标识无效。")
    return _control_io_path(state / "project-environments" / (project + ".json"))


def preferences(state: Path, project: str) -> EnvironmentOptions:
    path = _settings(state, project)
    try:
        with path.open("rb") as src:
            data = src.read(8193)
        if len(data) <= 8192:
            return EnvironmentOptions(**json.loads(data))
    except FileNotFoundError:
        return EnvironmentOptions()
    except (ValueError, RecursionError, TypeError):
        pass
    raise ValueError("项目环境配置损坏，请在「项目环境」重新保存。")


def save_preferences(state: Path, project: str, options: EnvironmentOptions) -> None:
    path = _settings(state, project)
    path.parent.mkdir(exist_ok=True, parents=True)
    with FileLock(path.with_suffix(".lock"), timeout=5):
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(json.dumps(asdict(options), ensure_ascii=False).encode("utf-8"))
        try:
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def read_inputs(
    read: Callable[[str], bytes | None], options: EnvironmentOptions
) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    visited = set()
    for iteration in range(2 if options.mode == "devcontainer" else 1):
        names = candidate_names(options.mode, options.dockerfile, files if iteration else None)
        for name in names:
            if name in visited:
                continue
            visited.add(name)
            if relative_path(name) != name or excluded(name):
                raise ValueError("项目环境文件路径不可用。")
            raw = read(name)
            if raw is not None:
                files[name] = raw
                if len(raw) > LIMIT or sum(map(len, files.values())) > TOTAL:
                    raise ValueError("项目环境清单超过大小上限。")
    return files


def archive_inputs(archive: Path, options: EnvironmentOptions) -> dict[str, bytes]:
    with tarfile.open(archive, "r:") as src:

        def read(name: str) -> bytes | None:
            try:
                member = src.getmember("project/" + name)
            except KeyError:
                return None
            if not member.isfile() or member.size > LIMIT:
                raise ValueError("项目环境文件类型或大小异常。")
            stream = src.extractfile(member)
            if stream is None:
                raise ValueError("无法读取项目环境清单。")
            with stream:
                return stream.read(LIMIT + 1)

        return read_inputs(read, options)


def project_inputs(
    project: Path, options: EnvironmentOptions, parent: Path | None = None
) -> dict[str, bytes]:
    """Preview only the same metadata that survives the conversation three-way merge."""
    changes = {}
    final = {}
    if parent is not None:
        baseline, patch, result = read_frozen_export(parent, require_default_exclusions=False)
        if Path(baseline.source_root_ref) != project:
            raise ValueError("会话与原项目不匹配。")
        changes = {change.path: change for change in patch.changes}
        final = {entry.path: entry for entry in result}

    with EvaluationDirectory(project) as source:

        def read(name: str) -> bytes | None:
            try:
                raw = source.read_relative(name, LIMIT)
            except FileNotFoundError:
                raw = None
            if parent is None or name not in changes:
                return raw
            change = changes[name]
            digest = sha256(raw).hexdigest() if raw is not None else None
            if digest == change.new_hash:
                return raw
            if digest != change.old_hash:
                raise ValueError("原项目与未应用补丁的环境文件冲突，请先处理冲突。")
            if name not in final:
                return None
            item = final[name]
            with EvaluationDirectory(parent / "changes/blobs") as blobs:
                updated = blobs.read(item.content_hash, item.size)
            if len(updated) != item.size or sha256(updated).hexdigest() != item.content_hash:
                raise ValueError("未应用补丁的环境文件校验失败。")
            return updated

        return read_inputs(read, options)
