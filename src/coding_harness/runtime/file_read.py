"""Read exact source bytes in the sandbox and page them on the trusted side of the boundary."""

from typing import Protocol

from coding_harness.contracts.types import ErrorInfo, ExecutionRequest, ToolResult
from coding_harness.tools.file_pages import MAX_FILE_BYTES, file_page
from coding_harness.tools.schema import ReadFile

# Existing protocol-v1 images already provide the no-follow, size-bounded WorkspaceTools reader.
# The raw frame is controller-only. Only its paginated observation is stored as model history.
READ_WORKER = [
    "python",
    "-I",
    "-c",
    r"""
import os, stat, sys
from pathlib import Path
from coding_harness.contracts.types import ErrorInfo, ExecutionRequest, ToolResult, action_hash
from coding_harness.runtime.sandbox_worker import WorkspaceTools, WorkerError

request = ExecutionRequest.model_validate_json(sys.stdin.buffer.read(131073))
action = request.action
root = Path("/coding-agent" if sys.argv[1:] == ["library"] else "/workspace")
info = root.lstat()
if (os.environ.get("HARNESS_EXECUTION_PROTOCOL") != "1" or os.getuid() != 10001
    or not stat.S_ISDIR(info.st_mode) or info.st_uid != 10001 or action.tool_name != "read_file"
    or action_hash(action.tool_name, action.arguments) != action.arguments_hash):
    sys.exit(2)
try:
    data = b""
    if not action.arguments.get("read_ref"):
        tools = WorkspaceTools(root)
        tools.inventory()
        data, _ = tools.read_bytes(action.arguments["path"])
    sys.stdout.buffer.write(b"READ/1 " + request.tool_call_id.encode() + b"\n" + data)
except (ValueError, OSError) as exc:
    error = ErrorInfo(code=str(exc) if isinstance(exc, WorkerError) else "FILE_OPERATION_FAILED",
                      layer="tool", message="Sandbox file read failed")
    result = ToolResult(tool_call_id=request.tool_call_id, status="failed", error=error)
    print(result.model_dump_json())
""",
]


class ReadSnapshots(Protocol):
    def save_read(self, path: str, raw: bytes) -> str: ...
    def load_read(self, path: str, reference: str) -> bytes: ...


def page_frame(request: ExecutionRequest, frame: bytes, snapshots: ReadSnapshots) -> ToolResult:
    header, sep, raw = frame.partition(b"\n")
    if header != b"READ/1 " + request.tool_call_id.encode() or not sep or len(raw) > MAX_FILE_BYTES:
        raise ValueError("Invalid read frame")
    params = ReadFile.model_validate(request.action.arguments)
    try:
        if params.read_ref:
            raw = snapshots.load_read(params.path, params.read_ref)
        return file_page(params, raw, request.tool_call_id, snapshots.save_read, simulated=False)
    except (OSError, ValueError) as exc:
        code = str(exc)
        if code in {
            "READ_BYTE_LIMIT_TOO_SMALL",
            "READ_COLUMN_OUT_OF_RANGE",
            "UNSUPPORTED_ENCODING",
        }:
            note = "Check the UTF-8 encoding, start column, and byte limit."
        elif params.read_ref:
            code, note = "READ_REFERENCE_UNAVAILABLE", "Check the path and reference in this run."
        else:
            code, note = "READ_SNAPSHOT_UNAVAILABLE", "Could not retain this file version."
        return ToolResult(
            tool_call_id=request.tool_call_id,
            status="failed",
            error=ErrorInfo(code=code, layer="tool", message=note),
        )
