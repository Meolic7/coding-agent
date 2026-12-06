"""Run the controller's static navigator inside existing protocol-v1 tool images."""

from functools import cache
from importlib.resources import files

from coding_harness.contracts.types import ExecutionRequest

_ENTRY = """
import fnmatch, json, os, re, stat, sys
from pathlib import Path, PurePosixPath
from coding_harness.contracts.types import ErrorInfo, ExecutionRequest, ToolResult, action_hash
from coding_harness.runtime.sandbox_worker import WorkspaceTools, bounded_preview

def _glob_match(path, glob):
    if glob is None:
        return True
    neg = glob.startswith('!')
    pat = glob[1:] if neg else glob
    if '/' not in pat:
        ok = fnmatch.fnmatchcase(PurePosixPath(path).name, pat)
    else:
        parts, i = ['^'], 0
        while i < len(pat):
            if pat[i:i+3] == '**/':
                parts.append('(?:.*/)?'); i += 3
            elif pat[i:i+2] == '**':
                parts.append('.*'); i += 2
            elif pat[i] == '*':
                parts.append('[^/]*'); i += 1
            elif pat[i] == '?':
                parts.append('[^/]'); i += 1
            else:
                parts.append(re.escape(pat[i])); i += 1
        parts.append('$')
        ok = re.match(''.join(parts), path) is not None
    return (not ok) if neg else ok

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
    entries = [e for e in tools.inventory() if _glob_match(e[0], args.get('glob'))]
    data, partial = symbol_search(entries, lambda p: tools.read_bytes(p)[0],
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
