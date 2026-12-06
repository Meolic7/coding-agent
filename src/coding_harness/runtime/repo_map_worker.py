"""Version-independent static tools executed in the sandbox worker image."""

from functools import cache
from importlib.resources import files

_ENTRY = r"""
import os, json, stat, sys
from pathlib import Path
from coding_harness.contracts.types import ErrorInfo, ExecutionRequest, ToolResult, action_hash
from coding_harness.runtime.sandbox_worker import WorkspaceTools, bounded_preview

req = ExecutionRequest.model_validate_json(sys.stdin.buffer.read(131073))
action = req.action
args = action.arguments
root = Path("/workspace")
info = root.lstat()
if (os.environ.get("HARNESS_EXECUTION_PROTOCOL") != "1" or os.getuid() != 10001
    or not stat.S_ISDIR(info.st_mode) or info.st_uid != 10001
    or action.tool_name not in ("repo_map","diagnostics")
    or action_hash(action.tool_name,args) != action.arguments_hash):
    sys.exit(2)
tools = WorkspaceTools(root)
try:
    entries = tools.inventory()
    partial = False
    if action.tool_name == "repo_map":
        outline,partial = repo_outline(entries,lambda p:tools.read_bytes(p)[0],
            args.get("path","."),args.get("max_tokens",2048),
            lambda p:matches_search_glob(p,args.get("glob")))
        data = {"outline":outline}
    else:
        paths = args["paths"]
        if not set(paths) <= {p for p,_ in entries}:
            raise ValueError("Unknown file")
        data = diagnose(tools,paths)
    result = bounded_preview(ToolResult(tool_call_id=req.tool_call_id,status="succeeded",
                                    data=data,truncated=partial))
except (ValueError,OSError,RuntimeError,RecursionError):
    result = ToolResult(tool_call_id=req.tool_call_id,status="failed",
        error=ErrorInfo(code="STATIC_CHECK_FAILED",layer="tool",message="Check the file scope."))
print(result.model_dump_json())
"""


@cache
def static_command() -> list[str]:
    package = files("coding_harness.tools")
    sources = [
        package.joinpath(name).read_text("utf8")
        for name in ("repo_map.py", "search_context.py", "diagnostics.py")
    ]
    checker = files("coding_harness.runtime").joinpath("static_diagnostics.py").read_text("utf8")
    checker = checker.replace("from coding_harness.tools.diagnostics import parse_issues", "")
    return ["python", "-I", "-c", "\n".join([*sources, checker, _ENTRY])]
