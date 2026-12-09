"""Test/demo-only adapter. There is deliberately no host filesystem or process access."""

import fnmatch
import re
from collections.abc import Mapping

from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.types import (
    ErrorInfo,
    ExecutionIdentity,
    ExecutionRequest,
    ToolResult,
    content_hash,
    new_id,
)
from coding_harness.tools.file_pages import file_page
from coding_harness.tools.hooks import (
    SyntaxDiagnostic,
    compile_python_bytes,
    is_python_path,
    is_python_shebang,
)
from coding_harness.tools.python_symbols import symbol_search
from coding_harness.tools.replacements import ReplacementError, diff_preview, replace_text
from coding_harness.tools.repo_map import repo_outline
from coding_harness.tools.schema import (
    EditFile,
    ListFiles,
    ReadFile,
    RepoMap,
    SymbolSearch,
    WorkspaceDiff,
)
from coding_harness.tools.search_context import matches_search_glob, merge_search_context
from coding_harness.tools.workspace_diff import build_workspace_diff


class InMemoryRunner:
    workspace_guard_required = False

    def __init__(
        self,
        files: Mapping[str, str],
        command_results: Mapping[tuple[str, ...], tuple[int, str, str]],
    ) -> None:
        self.baseline = dict(files)
        self.files = dict(files)
        self.command_results = dict(command_results)
        self.jobs: dict[str, tuple[int, bytes]] = {}
        self.executions: list[ExecutionRequest] = []
        self.read_snapshots: dict[tuple[str, str, str], bytes] = {}

    @staticmethod
    def _error(code: str) -> HarnessError:
        return HarnessError(ErrorInfo(code=code, message="Simulated tool failed", layer="tool"))

    async def prepare_execution(self, request: ExecutionRequest) -> ExecutionIdentity:
        return ExecutionIdentity(
            backend="memory",
            execution_id=request.attempt_id,
            run_id=request.run_id,
            attempt_id=request.attempt_id,
        )

    async def result_committed(self, identity: ExecutionIdentity) -> None:
        pass

    async def check_python_syntax(self, path: str, expected_hash: str) -> SyntaxDiagnostic | None:
        content = self.files.get(path)
        if content is None or content_hash(content) != expected_hash:
            return None
        raw = content.encode("utf-8")
        if not is_python_path(path) and not is_python_shebang(raw):
            return None
        return compile_python_bytes(path, raw)

    async def execute(self, request: ExecutionRequest) -> ToolResult:
        self.executions.append(request.model_copy(deep=True))
        name, args = request.action.tool_name, request.action.arguments
        data: dict[str, object] = {"simulated": True}
        truncated = False
        if name == "repo_map":
            params = RepoMap.model_validate(args)
            outline, truncated = repo_outline(
                ((p, len(v.encode())) for p, v in self.files.items()),
                lambda p: self.files[p].encode(),
                params.path,
                params.max_tokens,
                lambda p: matches_search_glob(p, params.glob),
            )
            data["outline"] = outline
        elif name == "diagnostics":
            data.update(status="unavailable", detected=[], checked=[], issues=[])
        elif name == "workspace_diff":
            diff_params = WorkspaceDiff.model_validate(args)
            diff_data, truncated = build_workspace_diff(
                {p: content_hash(v) for p, v in self.baseline.items()},
                {p: content_hash(v) for p, v in self.files.items()},
                lambda p: self.baseline[p].encode("utf-8") if p in self.baseline else None,
                lambda p: self.files[p].encode("utf-8") if p in self.files else None,
                paths=diff_params.paths,
                max_bytes=diff_params.max_bytes,
            )
            data.update(diff_data)
        elif name == "read_file":
            read = ReadFile.model_validate(args)
            if read.read_ref:
                raw = self.read_snapshots.get((request.run_id, read.path, read.read_ref))
                if raw is None:
                    raise self._error("READ_REFERENCE_UNAVAILABLE")
            elif read.path in self.files:
                raw = self.files[read.path].encode()
            else:
                raise self._error("FILE_NOT_FOUND")

            def save(path: str, data: bytes) -> str:
                ref = new_id("artifact")
                self.read_snapshots[request.run_id, path, ref] = data
                return ref

            try:
                return file_page(read, raw, request.tool_call_id, save, simulated=True)
            except ValueError as exc:
                raise self._error(str(exc)) from exc
        elif name == "edit_file":
            edit = EditFile.model_validate(args)
            old = self.files.get(edit.path)
            if edit.operation == "create":
                if old is not None or any(p.casefold() == edit.path.casefold() for p in self.files):
                    raise self._error("FILE_CONFLICT")
            elif old is None or content_hash(old) != edit.expected_hash:
                raise self._error("FILE_CONFLICT")
            modes: list[str] = []
            content = edit.content
            if edit.edits is not None and old is not None:
                try:
                    content = replace_text(old.encode(), edit.edits, modes).decode()
                except ReplacementError as exc:
                    raise HarnessError(
                        ErrorInfo(code=exc.code, message=str(exc), layer="tool")
                    ) from exc
            if edit.operation == "delete":
                del self.files[edit.path]
            else:
                self.files[edit.path] = content
                data.update(diff_preview((old or "").encode(), content.encode()))
                if modes:
                    data["match_mode"] = modes[0] if len(set(modes)) == 1 else modes
            data["content_hash"] = None if edit.operation == "delete" else content_hash(content)
        elif name == "list_files":
            listing = ListFiles.model_validate(args)
            prefix = "" if listing.path == "." else listing.path + "/"
            paths = sorted(
                p
                for p in self.files
                if p.startswith(prefix) and fnmatch.fnmatchcase(p.rsplit("/", 1)[-1], listing.glob)
            )
            data["paths"] = paths[: listing.limit]
            truncated = len(paths) > listing.limit
        elif name == "search":
            search = SymbolSearch.model_validate(args)
            if search.mode != "text":
                found, truncated = symbol_search(
                    (
                        (p, len(v.encode()))
                        for p, v in self.files.items()
                        if matches_search_glob(p, search.glob)
                    ),
                    lambda p: self.files[p].encode(),
                    search.query,
                    search.mode,
                    search.path,
                    search.limit,
                    search.context_lines,
                )
                return merge_search_context(
                    ToolResult.model_validate(
                        dict(
                            tool_call_id=request.tool_call_id,
                            status="succeeded",
                            data={**found, "simulated": True},
                            truncated=truncated,
                        )
                    )
                )
            pattern: re.Pattern[str] | None = None
            if search.regex:
                try:
                    pattern = re.compile(search.query, re.IGNORECASE if search.ignore_case else 0)
                except re.error as exc:
                    raise HarnessError(
                        ErrorInfo(
                            code="INVALID_REGEX",
                            message=f"Invalid regular expression: {exc}",
                            layer="tool",
                            retryable=True,
                        )
                    ) from exc
            needle = search.query.lower() if search.ignore_case else search.query
            matches: list[dict[str, object]] = []
            prefix = "" if search.path == "." else search.path + "/"
            for path, content in sorted(self.files.items()):
                if path != search.path and not path.startswith(prefix):
                    continue
                if not matches_search_glob(path, search.glob):
                    continue
                lines = content.splitlines()
                for line, value in enumerate(lines, 1):
                    matched = (
                        pattern.search(value) is not None
                        if pattern is not None
                        else (needle in (value.lower() if search.ignore_case else value))
                    )
                    if matched:
                        matches.append({"path": path, "line": line, "text": value[:200]})
                        if search.context_lines:
                            matches[-1]["before"] = [
                                v[:200]
                                for v in lines[max(0, line - 1 - search.context_lines) : line - 1]
                            ]
                            matches[-1]["after"] = [
                                v[:200] for v in lines[line : line + search.context_lines]
                            ]
                        if len(matches) > search.limit:
                            break
                if len(matches) > search.limit:
                    break
            data["matches"] = matches[: search.limit]
            truncated = len(matches) > search.limit
        elif name == "background_process":
            if args["action"] == "start":
                argv = args["argv"]
                if (
                    not isinstance(argv, list)
                    or (key := tuple(str(a) for a in argv)) not in self.command_results
                ):
                    raise self._error("UNSCRIPTED_COMMAND")
                code, stdout, stderr = self.command_results[key]
                job_id = new_id("job")
                self.jobs[job_id] = (code, (stdout + stderr).encode())
                data["job_id"] = job_id
            else:
                job_id = str(args["job_id"])
                if job_id not in self.jobs:
                    raise self._error("UNKNOWN_JOB")
                code, pending = self.jobs[job_id]
                size = args.get("max_bytes", 8192)
                assert isinstance(size, int)
                data.update(
                    running=False, exit_code=code, output=pending[:size].decode(errors="replace")
                )
                self.jobs[job_id] = (code, pending[size:])
        elif name == "run_command":
            argv = args["argv"]
            if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
                raise self._error("INVALID_ARGV")
            # Exact lookup only: never execute an argv or interpret a shell string.
            key = tuple(str(arg) for arg in argv)
            if key not in self.command_results:
                raise self._error("UNSCRIPTED_COMMAND")
            code, stdout, stderr = self.command_results[key]
            raw_out = stdout.encode("utf-8")
            raw_err = stderr.encode("utf-8")
            preview_out = raw_out[:16384].decode("utf-8", errors="ignore")
            preview_err = raw_err[:16384].decode("utf-8", errors="ignore")
            return ToolResult(
                tool_call_id=request.tool_call_id,
                status="succeeded" if code == 0 else "failed",
                exit_code=code,
                stdout_preview=preview_out,
                stderr_preview=preview_err,
                data={"simulated": True},
                truncated=len(raw_out) > 16384 or len(raw_err) > 16384,
            )
        else:
            raise self._error("UNKNOWN_TOOL")
        result = ToolResult.model_validate(
            {
                "tool_call_id": request.tool_call_id,
                "status": "succeeded",
                "data": data,
                "truncated": truncated,
            }
        )
        return merge_search_context(result) if name == "search" else result
