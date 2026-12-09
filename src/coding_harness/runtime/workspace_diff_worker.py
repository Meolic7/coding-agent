"""Protocol-v1 container worker and control-plane frame builder for workspace_diff."""

from __future__ import annotations

import base64
import json
from functools import cache
from pathlib import Path

from coding_harness.contracts.types import ErrorInfo, ExecutionRequest, ToolResult
from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.runtime.workspaces import _read_blob, load_snapshot
from coding_harness.tools.schema import WorkspaceDiff
from coding_harness.tools.workspace_diff import build_workspace_diff

_DIFF_PREFIX = b"DIFF/1 "

_WORKER_SCRIPT = r"""
import base64, hashlib, json, os, stat, sys
from pathlib import Path, PurePosixPath
from coding_harness.contracts.types import ExecutionRequest, action_hash
from coding_harness.tools.schema import relative_path

_EXCLUDED_DIRS = {
    ".git", ".harness", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build",
    ".ssh", ".aws", ".azure", ".kube",
}
_EXCLUDED_NAMES = {"credentials", "id_rsa", "id_ed25519", ".netrc", ".npmrc", ".pypirc"}
_MAX_FILE = 2 * 1024 * 1024
_MAX_TRANSFER = 3 * 1024 * 1024
_MAX_ENTRIES = 20000

def _excluded(path):
    return any(
        part.casefold() in _EXCLUDED_DIRS
        or part.casefold() in _EXCLUDED_NAMES
        or part.casefold().startswith(".env")
        or part.casefold().endswith((".pem", ".key", ".pyc"))
        for part in PurePosixPath(path).parts
    )

def _matches(path, filters):
    if filters is None:
        return True
    for item in filters:
        if item == "." or path == item or path.startswith(item + "/"):
            return True
    return False

raw_stdin = sys.stdin.buffer.read(8 * 1024 * 1024 + 1)
if len(raw_stdin) > 8 * 1024 * 1024:
    sys.exit(2)
payload = json.loads(raw_stdin)
req = ExecutionRequest.model_validate(payload["request"])
baseline = payload["baseline"]
action = req.action
args = action.arguments
root = Path("/workspace")
info = root.lstat()
if (
    os.environ.get("HARNESS_EXECUTION_PROTOCOL") != "1"
    or os.getuid() != 10001
    or not stat.S_ISDIR(info.st_mode)
    or info.st_uid != 10001
    or action.tool_name != "workspace_diff"
    or action_hash(action.tool_name, args) != action.arguments_hash
):
    sys.exit(2)

filters = args.get("paths")
seen = set()
modified = {}
added = {}
contents_b64 = {}
transferred = 0
entries_visited = 0

def _hash_stream(stream, size):
    h = hashlib.sha256()
    if size <= _MAX_FILE:
        data = stream.read(_MAX_FILE + 1)
        if len(data) <= _MAX_FILE:
            h.update(data)
            return h.hexdigest(), data
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        h.update(chunk)
    return h.hexdigest(), None

def _walk(dir_fd, prefix):
    global transferred, entries_visited
    with os.scandir(dir_fd) as it:
        for entry in it:
            entries_visited += 1
            if entries_visited > _MAX_ENTRIES:
                return
            path = f"{prefix}/{entry.name}" if prefix else entry.name
            if _excluded(path):
                continue
            try:
                norm = relative_path(path)
            except ValueError:
                continue
            try:
                st = os.stat(entry.name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                if filters is not None:
                    # Skip subtrees that cannot possibly match any requested path filter.
                    prefix_match = any(
                        f in (".", norm)
                        or norm.startswith(f + "/")
                        or f.startswith(norm + "/")
                        for f in filters
                    )
                    if not prefix_match:
                        continue
                try:
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    child = os.open(entry.name, flags, dir_fd=dir_fd)
                except OSError:
                    continue
                try:
                    _walk(child, norm)
                finally:
                    os.close(child)
            elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                if not _matches(norm, filters):
                    continue
                seen.add(norm)
                try:
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    fd = os.open(entry.name, flags, dir_fd=dir_fd)
                except OSError:
                    continue
                with os.fdopen(fd, "rb") as stream:
                    digest, raw = _hash_stream(stream, st.st_size)
                base_entry = baseline.get(norm)
                if base_entry is None:
                    added[norm] = digest
                elif base_entry[0] != st.st_size or base_entry[1] != digest:
                    modified[norm] = digest
                else:
                    continue
                if raw is not None and transferred + len(raw) <= _MAX_TRANSFER:
                    contents_b64[norm] = base64.b64encode(raw).decode("ascii")
                    transferred += len(raw)

root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    _walk(root_fd, "")
finally:
    os.close(root_fd)

deleted = sorted(p for p in baseline if _matches(p, filters) and p not in seen)
out = {
    "modified": modified,
    "added": added,
    "deleted": deleted,
    "contents_b64": contents_b64,
}
sys.stdout.buffer.write(b"DIFF/1 " + json.dumps(out, separators=(",", ":")).encode("utf-8"))
"""


@cache
def workspace_diff_command() -> list[str]:
    return ["python", "-I", "-c", _WORKER_SCRIPT]


def diff_input_payload(request: ExecutionRequest, snapshot_dir: Path) -> bytes:
    snapshot = load_snapshot(snapshot_dir)
    baseline = {entry.path: [entry.size, entry.content_hash] for entry in snapshot.files}
    return json.dumps(
        {"request": request.model_dump(mode="json"), "baseline": baseline},
        separators=(",", ":"),
    ).encode("utf-8")


def diff_frame(request: ExecutionRequest, stdout: bytes, snapshot_dir: Path) -> ToolResult:
    if not stdout.startswith(_DIFF_PREFIX):
        raise ValueError("Missing DIFF/1 frame header")
    raw_payload = json.loads(stdout[len(_DIFF_PREFIX) :])
    if not isinstance(raw_payload, dict):
        raise ValueError("Invalid DIFF/1 payload")
    modified = raw_payload.get("modified")
    added = raw_payload.get("added")
    deleted = raw_payload.get("deleted")
    contents_b64 = raw_payload.get("contents_b64")
    if (
        not isinstance(modified, dict)
        or not isinstance(added, dict)
        or not isinstance(deleted, list)
        or not isinstance(contents_b64, dict)
    ):
        raise ValueError("Malformed DIFF/1 fields")

    params = WorkspaceDiff.model_validate(request.action.arguments)
    snapshot = load_snapshot(snapshot_dir)
    limits = WorkspaceLimits()
    baseline_entries = {entry.path: entry for entry in snapshot.files}

    # Build baseline & current hash maps for all changed/deleted files.
    baseline_hashes: dict[str, str] = {}
    current_hashes: dict[str, str] = {}
    for path, digest in modified.items():
        if isinstance(path, str) and isinstance(digest, str) and path in baseline_entries:
            baseline_hashes[path] = baseline_entries[path].content_hash
            current_hashes[path] = digest
    for path, digest in added.items():
        if isinstance(path, str) and isinstance(digest, str):
            current_hashes[path] = digest
    for path in deleted:
        if isinstance(path, str) and path in baseline_entries:
            baseline_hashes[path] = baseline_entries[path].content_hash

    def read_baseline(path: str) -> bytes | None:
        entry = baseline_entries.get(path)
        if entry is None:
            return None
        try:
            return _read_blob(snapshot_dir, entry, limits)
        except Exception:
            return None

    def read_current(path: str) -> bytes | None:
        encoded = contents_b64.get(path)
        if not isinstance(encoded, str):
            return None
        try:
            return base64.b64decode(encoded.encode("ascii"), validate=True)
        except ValueError:
            return None

    data, truncated = build_workspace_diff(
        baseline_hashes,
        current_hashes,
        read_baseline,
        read_current,
        paths=params.paths,
        max_bytes=params.max_bytes,
    )
    data["simulated"] = False
    return ToolResult(
        tool_call_id=request.tool_call_id,
        status="succeeded",
        data=data,
        truncated=truncated,
    )


def unavailable_diff_result(tool_call_id: str) -> ToolResult:
    return ToolResult(
        tool_call_id=tool_call_id,
        status="failed",
        error=ErrorInfo(
            code="WORKSPACE_DIFF_UNAVAILABLE",
            layer="tool",
            message="Baseline snapshot is unavailable for workspace_diff.",
        ),
    )
