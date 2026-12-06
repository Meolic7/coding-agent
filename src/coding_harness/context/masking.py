"""Derive retrievable short observations only at a compaction boundary."""

import json
from collections.abc import Callable

from pydantic import JsonValue

from coding_harness.contracts.types import Message, ToolResult, content_hash


def mask_observations(
    run_id: str,
    selected: list[Message],
    groups: list[list[Message]],
    recent: int,
    save: Callable[[str, str, bytes], str],
) -> tuple[list[Message], dict[str, str]]:
    rounds = [g for g in groups if g[0].role == "assistant"]
    old = {m.message_id for group in rounds[:-recent] for m in group if m.role == "tool"}
    masked = []
    bindings: dict[str, str] = {}
    for m in selected:
        result = m.tool_result
        if m.message_id in old and result is not None:
            raw = (m.content or result.model_dump_json()).encode()
            if len(raw) > 4096:
                path = "tool-output/observation-" + content_hash(raw.decode()) + ".txt"
                ref = save(run_id, path, raw)
                data: dict[str, JsonValue] = {
                    "path": path,
                    "read_ref": ref,
                    "original_bytes": len(raw),
                }
                view = ToolResult(
                    tool_call_id=result.tool_call_id,
                    status=result.status,
                    data=data,
                    truncated=True,
                )
                derived = "masked_" + content_hash(m.message_id + ref)
                bindings[m.message_id] = derived
                m = m.model_copy(
                    update={"message_id": derived, "content": json.dumps(data), "tool_result": view}
                )
        masked.append(m)
    return masked, bindings
