"""Short, expandable observations for the lean model profile."""

import re
from typing import TYPE_CHECKING

from pydantic import JsonValue

from coding_harness.contracts.types import ToolCall, ToolResult
from coding_harness.tools.result_text import _search_hit

if TYPE_CHECKING:
    from coding_harness.runtime.file_read import ReadSnapshots


def _save(snapshots: "ReadSnapshots", name: str, raw: bytes) -> dict[str, JsonValue]:
    path = f"tool-output/{name}.txt"
    return {"path": path, "read_ref": snapshots.save_read(path, raw)}


def _excerpt(raw: bytes, head: int, tail: int) -> str:
    return raw[:head].decode(errors="ignore") + "\n[…]\n" + raw[-tail:].decode(errors="ignore")


def _search(result: ToolResult, snapshots: "ReadSnapshots") -> ToolResult:
    matches = result.data.get("matches")
    if not isinstance(matches, list):
        return result
    # Use the same spelling as compact_tool_text. Unknown structured hits stay lossless.
    rows = []
    for hit in matches:
        row = _search_hit(hit)
        if not isinstance(row, str):
            return result
        rows.append(row)
    raw = "\n".join(rows).encode()
    if len(raw) <= 3072:
        return result
    # Spend the budget on locations before neighboring lines. Avoid an unbounded first hit.
    kept: list[JsonValue] = []
    remaining = 3072
    for row in rows:
        line = row.partition("\n")[0].encode()
        if len(line) + 1 > remaining and kept:
            break
        kept.append(line[:remaining].decode(errors="ignore"))
        remaining -= len(line) + 1
    data = {
        **result.data,
        "matches": kept,
        "available_hits": len(rows),
        "read_matches": _save(snapshots, "matches", raw),
    }
    return result.model_copy(update={"data": data, "truncated": True})


def _edit(result: ToolResult, snapshots: "ReadSnapshots") -> ToolResult:
    diff = result.data.get("diff_preview")
    if not isinstance(diff, str) or not diff.startswith("--- before\n+++ after\n"):
        return result
    if len(diff.encode()) <= 768:
        return result
    changes = "\n".join(
        line for line in diff.splitlines()[2:] if line.startswith(("@@", "+", "-"))
    ).encode()
    if not changes:
        return result
    data = dict(result.data)
    data["diff_preview"] = _excerpt(changes, 256, 256) if len(changes) > 512 else changes.decode()
    data["read_diff_preview"] = _save(snapshots, "diff", diff.encode())
    return result.model_copy(update={"data": data, "truncated": True})


def _pytest_excerpt(text: str, succeeded: bool) -> str | None:
    lines = text.rstrip().splitlines()
    if not lines:
        return None
    if succeeded:
        summary = lines[-1]
        if len(summary.encode()) <= 512 and re.search(r"\b\d+ passed\b", summary):
            return summary
        return None
    for i, line in enumerate(lines):
        if line.startswith(("E   ", "FAILED ", "ERROR ", "ImportError", "ModuleNotFoundError")):
            before = "\n".join(lines[max(0, i - 4) : i]).encode()[-384:]
            error = "\n".join(lines[i : i + 5]).encode()[:640]
            excerpt = before + b"\n" + error
            tail = text.encode()[-1024:]
            return excerpt.decode(errors="ignore") + "\n[…]\n" + tail.decode(errors="ignore")
    return None


def _command(call: ToolCall, result: ToolResult, snapshots: "ReadSnapshots") -> ToolResult:
    argv = call.arguments.get("argv")
    pytest = isinstance(argv, list) and (
        argv[:1] == ["pytest"]
        or argv[:3] in (["python", "-m", "pytest"], ["python3", "-m", "pytest"])
    )
    data = dict(result.data)
    updates: dict[str, object] = {}
    for field in ("stdout_preview", "stderr_preview"):
        text: str = getattr(result, field)
        raw = text.encode()
        excerpt = None
        if pytest and field == "stdout_preview" and len(raw) > 768:
            excerpt = _pytest_excerpt(text, result.status == "succeeded" and result.exit_code == 0)
        if not excerpt and len(raw) > 3072:
            excerpt = _excerpt(raw, 768, 2304)
        if excerpt and len(excerpt.encode()) + 160 < len(raw):
            data["read_" + field] = _save(snapshots, field, raw)
            updates[field] = excerpt
    if not updates:
        return result
    return result.model_copy(update={**updates, "data": data, "truncated": True})


def lean_observation(call: ToolCall, result: ToolResult, snapshots: "ReadSnapshots") -> ToolResult:
    # CompactResults falls back to the original observation if archiving fails.
    if call.tool_name == "run_command":
        return _command(call, result, snapshots)
    if result.status == "succeeded" and result.error is None:
        if call.tool_name == "search":
            return _search(result, snapshots)
        if call.tool_name == "edit_file":
            return _edit(result, snapshots)
    return result
