"""Image-side file tools. The controller never uses this as a host execution fallback."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from coding_harness.contracts.types import ExecutionRequest, ToolResult, new_id
from coding_harness.runtime.fingerprint import fingerprint_workspace
from coding_harness.tools.file_pages import file_page
from coding_harness.tools.python_symbols import symbol_search
from coding_harness.tools.replacements import ReplacementError, diff_preview, replace_text
from coding_harness.tools.schema import (
    EditFile,
    ListFiles,
    ReadFile,
    SymbolSearch,
    normalize,
    relative_path,
)
from coding_harness.tools.search_context import matches_search_glob, merge_search_context

_MAX_FILE = 2 * 1024 * 1024
_MAX_ENTRIES = 10000
_MAX_WORKSPACE = 200 * 1024 * 1024


class WorkerError(ValueError):
    pass


def bounded_preview(result: ToolResult) -> ToolResult:
    """Leave room for controller artifact references within the 32 KiB model preview."""
    result = merge_search_context(result)
    data = dict(result.data)
    while len(result.model_copy(update={"data": data}).model_dump_json().encode("utf-8")) > 30000:
        content = data.get("content")
        paths = data.get("paths")
        matches = data.get("matches")
        if isinstance(content, str) and content:
            data["content"] = content[: len(content) // 2]
        elif isinstance(paths, list) and paths:
            data["paths"] = paths[: len(paths) // 2]
        elif isinstance(matches, list) and matches:
            data["matches"] = matches[: len(matches) // 2]
        else:
            raise WorkerError("TOOL_PREVIEW_LIMIT")
        result = result.model_copy(update={"truncated": True})
    return result.model_copy(update={"data": data})


class WorkspaceTools:
    def __init__(self, root: Path) -> None:
        self.root = root

    @contextmanager
    def parent(self, path: str, *, create: bool = False) -> Iterator[tuple[int, str]]:
        if sys.platform == "win32":
            raise WorkerError("LINUX_WORKER_REQUIRED")
        path = relative_path(path)
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            parts = path.split("/")
            for part in parts[:-1]:
                if create:
                    try:
                        os.mkdir(part, mode=0o755, dir_fd=descriptor)
                    except FileExistsError:
                        pass
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
                )
                os.close(descriptor)
                descriptor = child
            yield descriptor, parts[-1]
        finally:
            os.close(descriptor)

    def read_bytes(self, path: str) -> tuple[bytes, int]:
        if sys.platform == "win32":
            raise WorkerError("LINUX_WORKER_REQUIRED")
        with self.parent(path) as (parent, name):
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(descriptor, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise WorkerError("UNSUPPORTED_FILE_TYPE")
                data = stream.read(_MAX_FILE + 1)
                if len(data) > _MAX_FILE:
                    raise WorkerError("FILE_SIZE_LIMIT")
                return data, info.st_mode

    def inventory(self) -> list[tuple[str, int]]:
        if sys.platform == "win32":
            raise WorkerError("LINUX_WORKER_REQUIRED")
        found: list[tuple[str, int]] = []
        count = total = 0

        def walk(descriptor: int, prefix: str) -> None:
            nonlocal count, total
            with os.scandir(descriptor) as entries:
                for entry in entries:
                    count += 1
                    if count > _MAX_ENTRIES:
                        raise WorkerError("WORKSPACE_ENTRY_LIMIT")
                    path = f"{prefix}/{entry.name}" if prefix else entry.name
                    relative_path(path)
                    info = os.stat(entry.name, dir_fd=descriptor, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        child = os.open(
                            entry.name,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=descriptor,
                        )
                        try:
                            walk(child, path)
                        finally:
                            os.close(child)
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        total += info.st_size
                        if total > _MAX_WORKSPACE:
                            raise WorkerError("WORKSPACE_SIZE_LIMIT")
                        found.append((path, info.st_size))
                    else:
                        raise WorkerError("UNSUPPORTED_FILE_TYPE")

        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            walk(descriptor, "")
        finally:
            os.close(descriptor)
        return sorted(found)

    def execute(self, request: ExecutionRequest) -> ToolResult:
        action = normalize(
            request.action.tool_name, request.action.arguments, code_intelligence=True
        )
        if action.arguments_hash != request.action.arguments_hash:
            raise WorkerError("ACTION_HASH_MISMATCH")
        inventory = self.inventory()
        name, args = action.tool_name, action.arguments
        data: dict[str, object] = {"simulated": False}
        truncated = False
        if name == "repo_map":
            from coding_harness.tools.repo_map import repo_outline
            from coding_harness.tools.schema import RepoMap

            params_map = RepoMap.model_validate(args)
            data["outline"], truncated = repo_outline(
                inventory,
                lambda p: self.read_bytes(p)[0],
                params_map.path,
                params_map.max_tokens,
                lambda p: matches_search_glob(p, params_map.glob),
            )
        elif name == "diagnostics":
            from coding_harness.runtime.static_diagnostics import diagnose
            from coding_harness.tools.schema import Diagnostics

            targets = Diagnostics.model_validate(args).paths
            if not set(targets) <= {p for p, _ in inventory}:
                raise WorkerError("FILE_NOT_FOUND")
            data.update(diagnose(self, targets))
        elif name == "read_file":
            params = ReadFile.model_validate(args)
            if params.read_ref:
                raise WorkerError("READ_REFERENCE_UNAVAILABLE")
            raw, _ = self.read_bytes(params.path)
            try:
                return file_page(params, raw, request.tool_call_id, None, simulated=False)
            except ValueError as exc:
                raise WorkerError(str(exc)) from exc
        elif name == "list_files":
            listing = ListFiles.model_validate(args)
            prefix = "" if listing.path == "." else listing.path + "/"
            paths = [
                path
                for path, _ in inventory
                if path.startswith(prefix)
                and fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], listing.glob)
            ]
            data["paths"] = paths[: listing.limit]
            truncated = len(paths) > listing.limit
        elif name == "edit_file":
            edit = EditFile.model_validate(args)
            old, mode = b"", 0o644
            if edit.operation != "create":
                old, mode = self.read_bytes(edit.path)
                if hashlib.sha256(old).hexdigest() != edit.expected_hash:
                    raise WorkerError("FILE_CONFLICT")
            modes: list[str] = []
            content = edit.content.encode("utf-8")
            if edit.edits is not None:
                content = replace_text(old, edit.edits, modes)
                if len(content) > _MAX_FILE:
                    raise WorkerError("FILE_SIZE_LIMIT")
            if edit.operation != "delete":
                data.update(diff_preview(old, content))
                if modes:
                    data["match_mode"] = modes[0] if len(set(modes)) == 1 else modes
            with self.parent(edit.path, create=edit.operation == "create") as (parent, target):
                if edit.operation == "delete":
                    os.unlink(target, dir_fd=parent)
                else:
                    temporary = new_id("edit")
                    try:
                        descriptor = os.open(
                            temporary,
                            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                            mode=0o755 if mode & stat.S_IXUSR else 0o644,
                            dir_fd=parent,
                        )
                        with os.fdopen(descriptor, "wb") as output:
                            output.write(content)
                            output.flush()
                            os.fsync(output.fileno())
                        if edit.operation == "create":
                            os.link(
                                temporary,
                                target,
                                src_dir_fd=parent,
                                dst_dir_fd=parent,
                                follow_symlinks=False,
                            )
                        else:
                            os.replace(temporary, target, src_dir_fd=parent, dst_dir_fd=parent)
                    finally:
                        try:
                            os.unlink(temporary, dir_fd=parent)
                        except FileNotFoundError:
                            pass
            data["content_hash"] = (
                None if edit.operation == "delete" else hashlib.sha256(content).hexdigest()
            )
        elif name == "search" and args.get("mode") in ("definition", "references"):
            params_search = SymbolSearch.model_validate(args)
            filtered_inventory = [
                entry for entry in inventory if matches_search_glob(entry[0], params_search.glob)
            ]
            found, truncated = symbol_search(
                filtered_inventory,
                lambda p: self.read_bytes(p)[0],
                params_search.query,
                params_search.mode,
                params_search.path,
                params_search.limit,
                params_search.context_lines,
            )
            data.update(found)
        elif name == "search":
            search = SymbolSearch.model_validate(args)
            # This child is inside the same restricted tool container, never in the controller.
            argv = [
                "rg",
                "--no-config",
                "--no-ignore",
                *([] if search.regex else ["--fixed-strings"]),
                *(["--ignore-case"] if search.ignore_case else []),
                *(["--glob", search.glob] if search.glob is not None else []),
                "--line-number",
                "--with-filename",
                "--no-heading",
                "--null",
                "--no-context-separator",
                "--context",
                str(search.context_lines),
                "--color",
                "never",
                "--sort",
                "path",
                "--max-columns",
                "200",
                "--max-columns-preview",
                "-e",
                search.query,
                "--",
                search.path,
            ]
            matches: list[dict[str, object]] = []
            nearby: dict[tuple[str, int], str] = {}
            last_match: tuple[str, int] | None = None
            with subprocess.Popen(
                argv, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            ) as process:
                assert process.stdout is not None
                try:
                    while line := process.stdout.readline(4097):
                        if len(line) > 4096:
                            raise WorkerError("SEARCH_OUTPUT_LIMIT")
                        path, sep, record = line.decode("utf-8", errors="replace").partition("\0")
                        fields = re.fullmatch(r"([0-9]+)([:-])(.*)", record.rstrip("\n"))
                        if not sep or fields is None:
                            raise WorkerError("SEARCH_PROTOCOL_ERROR")
                        path = relative_path(path)
                        number, marker, text = fields.groups()
                        index = int(number)
                        if marker == ":":
                            if len(matches) < search.limit:
                                matches.append({"path": path, "line": index, "text": text})
                                last_match = (path, index)
                            else:
                                truncated = True
                        if (
                            truncated
                            and last_match
                            and (
                                path != last_match[0]
                                or index > last_match[1] + search.context_lines
                            )
                        ):
                            break
                        if search.context_lines:
                            nearby[path, index] = text
                    if not truncated:
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            raise WorkerError("SEARCH_TIMEOUT") from None
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                if process.returncode not in (0, 1) and not truncated:
                    code = (
                        "INVALID_REGEX"
                        if search.regex and process.returncode == 2
                        else "SEARCH_FAILED"
                    )
                    raise WorkerError(code)
            if search.context_lines:
                for match in matches:
                    path = str(match["path"])
                    index = int(str(match["line"]))
                    for key, numbers in (
                        ("before", range(index - search.context_lines, index)),
                        ("after", range(index + 1, index + search.context_lines + 1)),
                    ):
                        match[key] = [nearby[path, n] for n in numbers if (path, n) in nearby]
            data["matches"] = matches
        else:
            raise WorkerError("UNSUPPORTED_WORKER_TOOL")
        self.inventory()
        return bounded_preview(
            ToolResult.model_validate(
                {
                    "tool_call_id": request.tool_call_id,
                    "status": "succeeded",
                    "data": data,
                    "truncated": truncated,
                }
            )
        )


def main() -> int:
    if (
        os.environ.get("HARNESS_EXECUTION_PROTOCOL") != "1"
        or getattr(os, "getuid", lambda: -1)() != 10001
    ):
        sys.stderr.write("Sandbox worker requires the configured execution image.\n")
        return 4
    tools = WorkspaceTools(Path("/workspace"))
    root_info = tools.root.lstat()
    if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != 10001:
        sys.stderr.write("Task volume is not owned by the execution user.\n")
        return 4
    if len(sys.argv) == 2 and sys.argv[1] == "fingerprint":
        try:
            print(fingerprint_workspace(tools.root).model_dump_json())
            return 0
        except (OSError, ValueError):
            return 7
    if len(sys.argv) == 2 and sys.argv[1] == "measure":
        try:
            entries = tools.inventory()
            print(json.dumps({"bytes": sum(size for _, size in entries), "entries": len(entries)}))
            return 0
        except (OSError, ValueError):
            return 7
    raw = sys.stdin.buffer.read(131073)
    if len(raw) > 131072:
        return 2
    try:
        request = ExecutionRequest.model_validate_json(raw)
        try:
            result = tools.execute(request)
        except (OSError, ValueError) as exc:
            result = ToolResult.model_validate(
                {
                    "tool_call_id": request.tool_call_id,
                    "status": "failed",
                    "error": {
                        "code": exc.code
                        if isinstance(exc, ReplacementError)
                        else str(exc)
                        if isinstance(exc, WorkerError)
                        else "FILE_OPERATION_FAILED",
                        "message": str(exc)
                        if isinstance(exc, ReplacementError)
                        else "Sandbox file tool failed",
                        "layer": "tool",
                    },
                }
            )
        print(result.model_dump_json())
        return 0
    except ValueError:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
