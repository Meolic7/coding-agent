"""Model-facing tool text. The execution ledger retains the complete ToolResult."""

import json

from pydantic import JsonValue

from coding_harness.contracts.types import ToolResult


def _search_hit(hit: JsonValue) -> JsonValue:
    if not isinstance(hit, dict) or hit.keys() - {"path", "line", "text", "before", "after"}:
        return hit
    path, line, text = hit.get("path"), hit.get("line"), hit.get("text")
    before, after = hit.get("before", []), hit.get("after", [])
    if not (
        isinstance(path, str)
        and type(line) is int
        and isinstance(text, str)
        and isinstance(before, list)
        and isinstance(after, list)
        and all(isinstance(s, str) for s in [*before, *after])
    ):
        return hit
    lines = [f"{path}:{line}: {text}"]
    if before or after:
        # Keep the hit distinct from its context, including blank source lines.
        lines.extend(f"{n}| {s}" for n, s in enumerate(before, line - len(before)))
        lines.extend(f"{n}| {s}" for n, s in enumerate(after, line + 1))
    return "\n".join(lines)


def compact_tool_text(name: str, arguments: dict[str, JsonValue], result: ToolResult) -> str:
    fields = result.model_dump(exclude_defaults=True, exclude={"tool_call_id", "artifact_refs"})
    data = dict(result.data)
    if data.get("simulated") is False:
        del data["simulated"]
    if result.error is not None:
        fields["error"] = result.error.model_dump()
    if name == "search" and isinstance(matches := data.get("matches"), list):
        data["matches"] = [_search_hit(hit) for hit in matches]
    if name == "read_ptc" and isinstance(snippets := data.get("snippets"), list):
        # Targeted replacements bind the version from the ledger, not the preview.
        data["snippets"] = [
            {k: v for k, v in snippet.items() if k != "content_hash"}
            if isinstance(snippet, dict)
            else snippet
            for snippet in snippets
        ]
    if name == "edit_file" and result.status == "succeeded":
        data["path"] = arguments.get("path")
        data["operation"] = arguments.get("operation")
        if isinstance(edits := arguments.get("edits"), list):
            data["replacements"] = len(edits)
    if data:
        fields["data"] = data
    else:
        fields.pop("data", None)
    return json.dumps(fields, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
