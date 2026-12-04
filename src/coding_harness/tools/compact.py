"""Bound successful default observations while retaining a way to page the same bytes."""

from typing import TYPE_CHECKING

from pydantic import JsonValue

from coding_harness.contracts.types import ToolCall, ToolResult
from coding_harness.tools.file_pages import file_page
from coding_harness.tools.schema import ReadFile

if TYPE_CHECKING:
    from coding_harness.runtime.file_read import ReadSnapshots


class CompactResults:
    def __init__(self, snapshots: "ReadSnapshots") -> None:
        self.snapshots = snapshots

    def present(self, call: ToolCall, result: ToolResult) -> ToolResult:
        if result.status != "succeeded" or result.error:
            return result
        try:
            if call.tool_name == "read_file" and set(call.arguments) == {"path"}:
                return self._first_page(call, result)
            if call.tool_name == "list_files" and "limit" not in call.arguments:
                paths = result.data.get("paths")
                if (
                    isinstance(paths, list)
                    and len(paths) > 24
                    and all(isinstance(p, str) for p in paths)
                ):
                    raw = "".join(f"{p}\n" for p in paths).encode()
                    ref = self._reference("listing.txt", raw)
                    data = {
                        **result.data,
                        "paths": paths[:24],
                        "listed_paths": len(paths),
                        "read_remaining": {**ref, "start_line": 25},
                    }
                    return result.model_copy(update={"data": data, "truncated": True})
            if call.tool_name == "run_command":
                return self._command(result)
        except (OSError, ValueError):
            # Keep the original observation when the run cannot retain its continuation.
            return result
        return result

    def _first_page(self, call: ToolCall, result: ToolResult) -> ToolResult:
        content = result.data.get("content")
        if not isinstance(content, str) or (
            len(content.splitlines()) <= 32 and len(content.encode()) <= 2048
        ):
            return result
        params = ReadFile.model_validate(call.arguments)
        ref = result.data.get("read_ref")
        if result.truncated and not isinstance(ref, str):
            return result
        raw = (
            self.snapshots.load_read(params.path, ref) if isinstance(ref, str) else content.encode()
        )
        params = params.model_copy(update={"max_lines": 32, "max_bytes": 2048, "read_ref": ref})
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

    def _command(self, result: ToolResult) -> ToolResult:
        data = dict(result.data)
        updates: dict[str, object] = {}
        for field in ("stdout_preview", "stderr_preview"):
            value: str = getattr(result, field)
            raw = value.encode()
            if len(raw) <= 1536:
                continue
            data["read_" + field] = self._reference(field + ".txt", raw)
            head = raw[:768].decode(errors="ignore")
            tail = raw[-768:].decode(errors="ignore")
            updates[field] = head + "\n[…]\n" + tail
        if not updates:
            return result
        return result.model_copy(update={**updates, "data": data, "truncated": True})
