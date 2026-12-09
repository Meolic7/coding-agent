"""Build a bounded first observation or an exact continuation of a saved UTF-8 file."""

import hashlib
import json
from collections.abc import Callable

from pydantic import JsonValue

from coding_harness.contracts.types import ToolResult
from coding_harness.tools.schema import ReadFile

MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_PAGE_LINES = 200
DEFAULT_PAGE_BYTES = 16384


def file_page(
    params: ReadFile,
    raw: bytes,
    call_id: str,
    save_snapshot: Callable[[str, bytes], str] | None,
    *,
    simulated: bool,
) -> ToolResult:
    try:
        lines = raw.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError as exc:
        raise ValueError("UNSUPPORTED_ENCODING") from exc
    start = params.start_line - 1
    offset = params.start_column - 1
    window = lines[start : start + (params.max_lines or DEFAULT_PAGE_LINES)]
    if offset and (not window or offset >= len(window[0])):
        raise ValueError("READ_COLUMN_OUT_OF_RANGE")
    if window:
        window[0] = window[0][offset:]
    limit = (
        params.max_bytes
        if params.max_lines is not None
        else min(DEFAULT_PAGE_BYTES, params.max_bytes)
    )
    content = "".join(window).encode()[:limit].decode("utf-8", errors="ignore")
    # Include JSON escaping in the preview bound, so no later truncation can invalidate a cursor.
    while len(json.dumps(content, ensure_ascii=False).encode()) > 26000:
        content = content[: len(content) // 2]
    if window and not content:
        raise ValueError("READ_BYTE_LIMIT_TOO_SMALL")
    line, column = start, offset
    consumed = len(content)
    for segment in window:
        if consumed < len(segment):
            column += consumed
            break
        consumed -= len(segment)
        line, column = line + 1, 0

    data: dict[str, JsonValue] = {
        "simulated": simulated,
        "content": content,
        "content_hash": hashlib.sha256(raw).hexdigest(),
    }
    more = line < len(lines)
    if more or start or offset or params.read_ref:
        data.update(
            path=params.path,
            start_line=params.start_line,
            start_column=params.start_column,
            total_lines=len(lines),
        )
        if more:
            data.update(next_line=line + 1, next_column=column + 1)
        if params.read_ref:
            data["read_ref"] = params.read_ref
        elif save_snapshot is not None:
            data["read_ref"] = save_snapshot(params.path, raw)
    return ToolResult(tool_call_id=call_id, status="succeeded", data=data, truncated=more)
