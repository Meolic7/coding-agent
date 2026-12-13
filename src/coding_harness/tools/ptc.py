"""Interpret a bounded read program. Only the selected file pages reach the model."""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pydantic import JsonValue

from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.types import ErrorInfo, ProposedAction, ToolResult
from coding_harness.tools.schema import ReadProgram, normalize, relative_path

_MAX_RANGES = 4
_SOURCE_BYTES = 6144
Read = Callable[[ProposedAction], Awaitable[ToolResult]]


@dataclass
class _Range:
    path: str
    start: int
    end: int


def _merge(ranges: list[_Range], item: _Range) -> None:
    """Keep first-hit order even if a subsequent window bridges two existing ones."""
    position = len(ranges)
    for other in ranges.copy():
        if other.path != item.path or other.end + 1 < item.start or item.end + 1 < other.start:
            continue
        item.start = min(item.start, other.start)
        item.end = max(item.end, other.end)
        position = min(position, ranges.index(other))
        ranges.remove(other)
    ranges.insert(position, item)


def _invalid() -> HarnessError:
    return HarnessError(
        ErrorInfo(code="PTC_INVALID_RESULT", message="Invalid workspace read result.", layer="tool")
    )


async def read_program(call_id: str, program: ReadProgram, read: Read) -> ToolResult:
    ranges: list[_Range] = []
    missed: list[int] = []
    truncated = False
    for index, step in enumerate(program.steps, 1):
        anchors: list[tuple[str, int]] = []
        if step.line is not None:
            anchors.append((step.path, step.line))
        else:
            search = normalize(
                "search",
                {
                    "query": step.query,
                    "path": step.path,
                    "glob": step.glob,
                    "regex": step.regex,
                    "limit": step.take,
                },
            )
            result = await read(search)
            hits = result.data.get("matches")
            if not isinstance(hits, list):
                raise _invalid()
            if not hits:
                missed.append(index)
            truncated |= result.truncated or len(hits) > step.take
            for hit in hits[: step.take]:
                if not isinstance(hit, dict):
                    raise _invalid()
                path, line = hit.get("path"), hit.get("line")
                if not isinstance(path, str) or type(line) is not int or line < 1:
                    raise _invalid()
                try:
                    anchors.append((relative_path(path), line))
                except ValueError as exc:
                    raise _invalid() from exc
        for path, line in anchors:
            _merge(ranges, _Range(path, max(1, line - step.before), line + step.after))

    snippets: list[JsonValue] = []
    remaining = _SOURCE_BYTES
    truncated |= len(ranges) > _MAX_RANGES
    selected = ranges[:_MAX_RANGES]
    for offset, window in enumerate(selected):
        limit = remaining // (len(selected) - offset)
        action = normalize(
            "read_file",
            {
                "path": window.path,
                "start_line": window.start,
                "max_lines": window.end - window.start + 1,
                "max_bytes": limit,
            },
        )
        page = (await read(action)).data
        text, digest = page.get("content"), page.get("content_hash")
        if (
            not isinstance(text, str)
            or len(text.encode()) > limit
            or not isinstance(digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or page.get("path", window.path) != window.path
            or page.get("start_line", window.start) != window.start
        ):
            raise _invalid()
        remaining -= len(text.encode())
        snippet: dict[str, JsonValue] = {
            "path": window.path,
            "start_line": window.start,
            "content": text,
            "content_hash": digest,
        }
        # read_file marks any page before EOF as truncated. Only signal a cut
        # here if the selected range itself didn't fit.
        cursor = page.get("next_line")
        if type(cursor) is int and cursor <= window.end:
            truncated = True
            for field in ("read_ref", "next_line", "next_column"):
                if field in page:
                    snippet[field] = page[field]
        snippets.append(snippet)
    data: dict[str, JsonValue] = {"snippets": snippets}
    if missed:
        data["no_match_steps"] = list(missed)
    return ToolResult(tool_call_id=call_id, status="succeeded", data=data, truncated=truncated)
