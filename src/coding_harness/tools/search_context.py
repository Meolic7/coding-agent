"""Keep every hit and assign each shared context line to the nearest hit."""

from coding_harness.contracts.types import ToolResult


def merge_search_context(result: ToolResult) -> ToolResult:
    matches = result.data.get("matches")
    if not isinstance(matches, list) or len(matches) < 2:
        return result
    merged = [dict(hit) if isinstance(hit, dict) else hit for hit in matches]
    for left, right in zip(merged, merged[1:], strict=False):
        if not isinstance(left, dict) or not isinstance(right, dict):
            continue
        a, b = left.get("line"), right.get("line")
        after, before = left.get("after"), right.get("before")
        if (
            left.get("path") != right.get("path")
            or not isinstance(a, int)
            or not isinstance(b, int)
            or b <= a
            or not isinstance(after, list)
            or not isinstance(before, list)
            or a + len(after) < b - len(before)
        ):
            continue
        # The midpoint lies between the hits. Clamp it to the available coverage.
        boundary = max(b - len(before) - 1, min((a + b) // 2, a + len(after)))
        left["after"] = after[: boundary - a]
        right["before"] = before[max(0, len(before) - (b - boundary - 1)) :]
    return result.model_copy(update={"data": {**result.data, "matches": merged}})
