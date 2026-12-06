"""Keep every hit and assign each shared context line to the nearest hit."""

import fnmatch
import re
from pathlib import PurePosixPath

from coding_harness.contracts.types import ToolResult


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    parts: list[str] = ["^"]
    index = 0
    while index < len(pattern):
        if pattern[index : index + 3] == "**/":
            parts.append("(?:.*/)?")
            index += 3
        elif pattern[index : index + 2] == "**":
            parts.append(".*")
            index += 2
        elif pattern[index] == "*":
            parts.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(pattern[index]))
            index += 1
    parts.append("$")
    return re.compile("".join(parts))


def matches_search_glob(path: str, glob: str | None) -> bool:
    """Match a project-relative POSIX path against an rg-style glob (supports ! negation)."""
    if glob is None:
        return True
    negated = glob.startswith("!")
    pattern = glob[1:] if negated else glob
    if "/" not in pattern:
        matched = fnmatch.fnmatchcase(PurePosixPath(path).name, pattern)
    else:
        matched = _glob_to_regex(pattern).match(path) is not None
    return not matched if negated else matched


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
