"""Bound successful default observations while retaining a way to page the same bytes."""

from typing import TYPE_CHECKING, Literal

from pydantic import JsonValue

from coding_harness.contracts.types import ToolCall, ToolResult
from coding_harness.tools.file_pages import file_page
from coding_harness.tools.lean import lean_observation
from coding_harness.tools.schema import ReadFile

if TYPE_CHECKING:
    from coding_harness.runtime.file_read import ReadSnapshots

type CompactMode = Literal["compact", "balanced", "lean"]

_BALANCED_LIST_LIMIT = 40
_BALANCED_CMD_MAX_BYTES = 4096
_BALANCED_CMD_HEAD_BYTES = 1024
_BALANCED_CMD_TAIL_BYTES = 3072
_LEAN_READ_BYTES = 4096
_LEAN_BATCH_READ_BYTES = 6144


class CompactResults:
    def __init__(self, snapshots: "ReadSnapshots", *, mode: CompactMode = "compact") -> None:
        self.snapshots = snapshots
        self.mode = mode

    def present(self, call: ToolCall, result: ToolResult, *, batch_reads: int = 1) -> ToolResult:
        if self.mode in ("balanced", "lean"):
            return self._present_balanced(call, result, batch_reads)
        if result.status != "succeeded" or result.error:
            return result
        try:
            if call.tool_name == "read_file" and set(call.arguments) == {"path"}:
                return self._first_page(call, result, max_bytes=2048, max_lines=32)
            if call.tool_name == "list_files" and "limit" not in call.arguments:
                return self._listing(result, limit=24)
            if call.tool_name == "run_command":
                return self._command(result, max_bytes=1536, head_bytes=768, tail_bytes=768)
        except (OSError, ValueError):
            # Keep the original observation when the run cannot retain its continuation.
            return result
        return result

    def _present_balanced(self, call: ToolCall, result: ToolResult, batch_reads: int) -> ToolResult:
        try:
            if self.mode == "lean" and call.tool_name in {"search", "run_command", "edit_file"}:
                return lean_observation(call, result, self.snapshots)
            if (
                self.mode == "lean"
                and call.tool_name == "read_file"
                and result.status == "succeeded"
                and not result.error
                and not call.arguments.get("read_ref")
            ):
                limit = min(_LEAN_READ_BYTES, _LEAN_BATCH_READ_BYTES // max(1, batch_reads))
                return self._first_page(call, result, max_bytes=limit)
            if (
                result.status == "succeeded"
                and not result.error
                and call.tool_name == "list_files"
                and "limit" not in call.arguments
            ):
                return self._listing(result, limit=_BALANCED_LIST_LIMIT)
            if call.tool_name == "run_command":
                return self._command(
                    result,
                    max_bytes=_BALANCED_CMD_MAX_BYTES,
                    head_bytes=_BALANCED_CMD_HEAD_BYTES,
                    tail_bytes=_BALANCED_CMD_TAIL_BYTES,
                )
        except (OSError, ValueError):
            return result
        return result

    def _listing(self, result: ToolResult, *, limit: int) -> ToolResult:
        paths = result.data.get("paths")
        if (
            isinstance(paths, list)
            and len(paths) > limit
            and all(isinstance(p, str) for p in paths)
        ):
            raw = "".join(f"{p}\n" for p in paths).encode()
            ref = self._reference("listing.txt", raw)
            data = {
                **result.data,
                "paths": paths[:limit],
                "listed_paths": len(paths),
                "read_remaining": {**ref, "start_line": limit + 1},
            }
            return result.model_copy(update={"data": data, "truncated": True})
        return result

    def _first_page(
        self, call: ToolCall, result: ToolResult, *, max_bytes: int, max_lines: int | None = None
    ) -> ToolResult:
        content = result.data.get("content")
        if not isinstance(content, str):
            return result
        preview = content.encode()
        if len(preview) <= max_bytes and (
            max_lines is None or len(content.splitlines()) <= max_lines
        ):
            return result
        params = ReadFile.model_validate(call.arguments)
        ref = result.data.get("read_ref")
        # Never reconstruct a snapshot from a slice that omits earlier bytes.
        if not isinstance(ref, str) and (
            result.truncated or params.start_line != 1 or params.start_column != 1
        ):
            return result
        raw = self.snapshots.load_read(params.path, ref) if isinstance(ref, str) else preview
        if self.mode == "lean":
            # Prefer a complete line when possible. file_page also handles long UTF-8 lines.
            end = preview.rfind(b"\n", max_bytes * 3 // 4, max_bytes)
            if end >= 0:
                max_bytes = end + 1
        params = params.model_copy(
            update={
                "max_lines": max_lines or params.max_lines,
                "max_bytes": max_bytes,
                "read_ref": ref,
            }
        )
        page = file_page(
            params,
            raw,
            call.tool_call_id,
            self.snapshots.save_read,
            simulated=result.data.get("simulated") is True,
        )
        return result.model_copy(
            update={"data": {**result.data, **page.data}, "truncated": page.truncated}
        )

    def _reference(self, name: str, raw: bytes) -> dict[str, JsonValue]:
        path = f"tool-output/{name}"
        return {"path": path, "read_ref": self.snapshots.save_read(path, raw)}

    def _command(
        self, result: ToolResult, *, max_bytes: int, head_bytes: int, tail_bytes: int
    ) -> ToolResult:
        data = dict(result.data)
        updates: dict[str, object] = {}
        for field in ("stdout_preview", "stderr_preview"):
            value: str = getattr(result, field)
            raw = value.encode()
            if len(raw) <= max_bytes:
                continue
            data["read_" + field] = self._reference(field + ".txt", raw)
            head = raw[:head_bytes].decode(errors="ignore")
            tail = raw[-tail_bytes:].decode(errors="ignore")
            updates[field] = head + "\n[…]\n" + tail
        if not updates:
            return result
        return result.model_copy(update={**updates, "data": data, "truncated": True})
