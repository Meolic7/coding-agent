"""Run the controller's static navigator inside existing protocol-v1 tool images."""

from functools import cache
from importlib.resources import files

from coding_harness.contracts.types import ExecutionRequest

_ENTRY = """
import json, os, stat, sys
from pathlib import Path
from coding_harness.contracts.types import ErrorInfo, ExecutionRequest, ToolResult, action_hash
from coding_harness.runtime.sandbox_worker import WorkspaceTools, bounded_preview

req = ExecutionRequest.model_validate_json(sys.stdin.buffer.read(131073))
action = req.action
args = action.arguments
root = Path('/workspace')
info = root.lstat()
if (os.environ.get('HARNESS_EXECUTION_PROTOCOL') != '1' or os.getuid() != 10001
    or not stat.S_ISDIR(info.st_mode) or info.st_uid != 10001 or action.tool_name != 'search'
    or args.get('mode') not in ('definition', 'references')
    or action_hash(action.tool_name, args) != action.arguments_hash):
    sys.exit(2)
tools = WorkspaceTools(root)
try:
    data, partial = symbol_search(tools.inventory(), lambda p: tools.read_bytes(p)[0],
        args['query'], args['mode'], args['path'], args['limit'], args.get('context_lines', 0))
    result = bounded_preview(ToolResult(tool_call_id=req.tool_call_id, status='succeeded',
        data={'simulated': False, **data}, truncated=partial))
except (ValueError, OSError, RecursionError):
    result = ToolResult(tool_call_id=req.tool_call_id, status='failed',
        error=ErrorInfo(code='SYMBOL_SEARCH_FAILED', layer='tool',
            message='Static analysis could not finish. Try a literal search.'))
print(result.model_dump_json())
"""


@cache
def _script() -> str:
    return files("coding_harness.tools").joinpath("python_symbols.py").read_text("utf8") + _ENTRY


def uses_symbol_search(request: ExecutionRequest) -> bool:
    return request.action.tool_name == "search" and request.action.arguments.get("mode") in (
        "definition",
        "references",
    )


def symbol_command() -> list[str]:
    return ["python", "-I", "-c", _script()]
