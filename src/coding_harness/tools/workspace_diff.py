"""Pure workspace diff builder comparing current files against the baseline snapshot."""

from __future__ import annotations

import difflib
from collections.abc import Callable, Iterator, Mapping, Sequence

from pydantic import JsonValue

DEFAULT_DIFF_BYTES = 16384
MAX_DIFF_BYTES = 32768
MAX_DIFF_FILES = 100


def matches_diff_paths(path: str, paths: Sequence[str] | None) -> bool:
    if paths is None:
        return True
    for item in paths:
        if item == "." or path == item or path.startswith(item + "/"):
            return True
    return False


def _is_binary(data: bytes) -> bool:
    if b"\x00" in data:
        return True
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def _unified_diff_lines(path: str, old: bytes | None, new: bytes | None) -> Iterator[str]:
    before, after = old or b"", new or b""
    if _is_binary(before) or _is_binary(after):
        yield f"Binary files a/{path} and b/{path} differ\n"
        return
    for line in difflib.unified_diff(
        before.decode("utf-8").splitlines(keepends=True),
        after.decode("utf-8").splitlines(keepends=True),
        fromfile=f"a/{path}" if old is not None else "/dev/null",
        tofile=f"b/{path}" if new is not None else "/dev/null",
    ):
        yield line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"


def build_workspace_diff(
    baseline_hashes: Mapping[str, str],
    current_hashes: Mapping[str, str],
    read_baseline: Callable[[str], bytes | None],
    read_current: Callable[[str], bytes | None],
    *,
    paths: Sequence[str] | None = None,
    max_bytes: int = DEFAULT_DIFF_BYTES,
) -> tuple[dict[str, JsonValue], bool]:
    base = {p: h for p, h in baseline_hashes.items() if matches_diff_paths(p, paths)}
    curr = {p: h for p, h in current_hashes.items() if matches_diff_paths(p, paths)}

    modified = sorted(p for p in base if p in curr and base[p] != curr[p])
    added = sorted(p for p in curr if p not in base)
    deleted = sorted(p for p in base if p not in curr)

    files_capped = (
        len(modified) > MAX_DIFF_FILES
        or len(added) > MAX_DIFF_FILES
        or len(deleted) > MAX_DIFF_FILES
    )
    truncated = files_capped

    changed_order = sorted({*modified, *added, *deleted})
    diff_chunks: list[str] = []
    used_bytes = 0
    budget = max(256, min(max_bytes, MAX_DIFF_BYTES))

    for path in changed_order:
        old_bytes = read_baseline(path) if path in base else None
        new_bytes = read_current(path) if path in curr else None
        if (path in base and old_bytes is None) or (path in curr and new_bytes is None):
            lines: Iterator[str] = iter(
                (
                    f"--- {'a/' + path if path in base else '/dev/null'}\n",
                    f"+++ {'b/' + path if path in curr else '/dev/null'}\n",
                    "@@ omitted: file content exceeded diff transfer limit @@\n",
                )
            )
            truncated = True
        else:
            lines = _unified_diff_lines(path, old_bytes, new_bytes)

        for line in lines:
            encoded = line.encode("utf-8")
            if used_bytes + len(encoded) > budget:
                truncated = True
                break
            diff_chunks.append(line)
            used_bytes += len(encoded)
        if truncated and used_bytes >= budget:
            break

    data: dict[str, JsonValue] = {
        "modified_files": list(modified[:MAX_DIFF_FILES]),
        "added_files": list(added[:MAX_DIFF_FILES]),
        "deleted_files": list(deleted[:MAX_DIFF_FILES]),
        "diff": "".join(diff_chunks),
    }
    if files_capped:
        data["total_changed_files"] = len(changed_order)
    return data, truncated
