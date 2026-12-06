"""Run regex/glob/case-insensitive text search inside existing protocol-v1 tool images."""

from coding_harness.contracts.types import ExecutionRequest

_TEXT_SEARCH_SCRIPT = r"""
import os, re, stat, subprocess, sys
from pathlib import Path
from coding_harness.contracts.types import ErrorInfo, ExecutionRequest, ToolResult, action_hash
from coding_harness.runtime.sandbox_worker import WorkerError, WorkspaceTools, bounded_preview
from coding_harness.tools.schema import relative_path

req = ExecutionRequest.model_validate_json(sys.stdin.buffer.read(131073))
action = req.action
args = action.arguments
root = Path("/workspace")
info = root.lstat()
if (
    os.environ.get("HARNESS_EXECUTION_PROTOCOL") != "1"
    or os.getuid() != 10001
    or not stat.S_ISDIR(info.st_mode)
    or info.st_uid != 10001
    or action.tool_name != "search"
    or args.get("mode", "text") != "text"
    or action_hash(action.tool_name, args) != action.arguments_hash
):
    sys.exit(2)

query = args["query"]
path = args.get("path", ".")
limit = int(args.get("limit", 100))
context_lines = int(args.get("context_lines", 0))
use_regex = bool(args.get("regex", False))
glob = args.get("glob")
ignore_case = bool(args.get("ignore_case", False))

tools = WorkspaceTools(root)
try:
    tools.inventory()
    argv = [
        "rg",
        "--no-config",
        "--no-ignore",
        *([] if use_regex else ["--fixed-strings"]),
        *(["--ignore-case"] if ignore_case else []),
        *(["--glob", glob] if isinstance(glob, str) else []),
        "--line-number",
        "--with-filename",
        "--no-heading",
        "--null",
        "--no-context-separator",
        "--context",
        str(context_lines),
        "--color",
        "never",
        "--sort",
        "path",
        "--max-columns",
        "200",
        "--max-columns-preview",
        "-e",
        query,
        "--",
        path,
    ]
    matches = []
    nearby = {}
    last_match = None
    truncated = False
    with subprocess.Popen(
        argv, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as process:
        assert process.stdout is not None
        try:
            while line := process.stdout.readline(4097):
                if len(line) > 4096:
                    raise WorkerError("SEARCH_OUTPUT_LIMIT")
                hit_path, sep, record = line.decode("utf-8", errors="replace").partition("\0")
                fields = re.fullmatch(r"([0-9]+)([:-])(.*)", record.rstrip("\n"))
                if not sep or fields is None:
                    raise WorkerError("SEARCH_PROTOCOL_ERROR")
                hit_path = relative_path(hit_path)
                number, marker, text = fields.groups()
                index = int(number)
                if marker == ":":
                    if len(matches) < limit:
                        matches.append({"path": hit_path, "line": index, "text": text})
                        last_match = (hit_path, index)
                    else:
                        truncated = True
                if (
                    truncated
                    and last_match
                    and (hit_path != last_match[0] or index > last_match[1] + context_lines)
                ):
                    break
                if context_lines:
                    nearby[hit_path, index] = text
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
            code = "INVALID_REGEX" if use_regex and process.returncode == 2 else "SEARCH_FAILED"
            raise WorkerError(code)
    if context_lines:
        for match in matches:
            hit_path = str(match["path"])
            index = int(str(match["line"]))
            for key, numbers in (
                ("before", range(index - context_lines, index)),
                ("after", range(index + 1, index + context_lines + 1)),
            ):
                match[key] = [nearby[hit_path, n] for n in numbers if (hit_path, n) in nearby]
    tools.inventory()
    result = bounded_preview(
        ToolResult(
            tool_call_id=req.tool_call_id,
            status="succeeded",
            data={"simulated": False, "matches": matches},
            truncated=truncated,
        )
    )
except WorkerError as exc:
    code = str(exc)
    result = ToolResult(
        tool_call_id=req.tool_call_id,
        status="failed",
        error=ErrorInfo(
            code=code,
            layer="tool",
            retryable=code == "INVALID_REGEX",
            message="Invalid regular expression in search query."
            if code == "INVALID_REGEX"
            else "Sandbox search failed.",
        ),
    )
except (ValueError, OSError):
    result = ToolResult(
        tool_call_id=req.tool_call_id,
        status="failed",
        error=ErrorInfo(code="SEARCH_FAILED", layer="tool", message="Sandbox search failed."),
    )
print(result.model_dump_json())
"""


def uses_extended_text_search(request: ExecutionRequest) -> bool:
    if request.action.tool_name != "search":
        return False
    args = request.action.arguments
    if args.get("mode", "text") != "text":
        return False
    return bool(args.get("regex") or args.get("ignore_case") or args.get("glob") is not None)


def text_search_command() -> list[str]:
    return ["python", "-I", "-c", _TEXT_SEARCH_SCRIPT]
