"""Deterministic admission from frozen workspace bytes and durable execution evidence."""

import hashlib
import json
import re
from pathlib import Path, PurePosixPath

from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.memory import ObservedCommand, ProjectMemory
from coding_harness.contracts.types import RunStatus, action_hash, content_hash
from coding_harness.contracts.workspace import (
    ChangeSet,
    FileEntry,
    WorkspaceLimits,
    WorkspaceSnapshot,
)
from coding_harness.evaluation.candidates import CandidateRejected, manifest_hash
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.workspaces import PathInventory, WorkspaceError, excluded
from coding_harness.tools.schema import normalize, relative_path


class MemoryRejected(ValueError):
    """Fixed reason codes only; never report command output or artifact contents."""


def _path(value: str) -> None:
    if relative_path(value) != value or excluded(value):
        raise MemoryRejected("MEMORY_SOURCE_PATH_INVALID")
    if any(
        part.casefold()
        in {"grader", "trusted_tests", "hidden_tests", "reference", "reference.patch"}
        for part in PurePosixPath(value).parts
    ):
        raise MemoryRejected("MEMORY_EVALUATION_DATA_FORBIDDEN")


def _blob(blobs: EvaluationDirectory, entry: FileEntry, limits: WorkspaceLimits) -> None:
    if entry.size > limits.max_file_bytes:
        raise MemoryRejected("MEMORY_SOURCE_SIZE_LIMIT")
    data = blobs.read(entry.content_hash, entry.size)
    if len(data) != entry.size or hashlib.sha256(data).hexdigest() != entry.content_hash:
        raise MemoryRejected("MEMORY_SOURCE_BLOB_MISMATCH")


def frozen_files(root: Path) -> tuple[WorkspaceSnapshot, ChangeSet, list[FileEntry]]:
    """Verify the complete final file inventory, including replaced/deleted original blobs."""
    limits = WorkspaceLimits()
    with (
        EvaluationDirectory(root / "snapshot") as original,
        EvaluationDirectory(root / "changes") as exported,
        EvaluationDirectory(root / "snapshot/blobs") as old_blobs,
        EvaluationDirectory(root / "changes/blobs") as new_blobs,
    ):
        snapshot = WorkspaceSnapshot.model_validate(original.read_json("manifest.json", 8 << 20))
        changes = ChangeSet.model_validate(exported.read_json("changes.json", 8 << 20))
        if (
            snapshot.schema_version != 1
            or changes.schema_version != 1
            or snapshot.snapshot_id != changes.snapshot_id
            or not changes.complete
            or changes.reasons
            or changes.diff_truncated
            or any(
                item.reason != "DEFAULT_EXCLUSION" or not excluded(item.path)
                for item in snapshot.exclusions
            )
        ):
            raise MemoryRejected("MEMORY_SOURCE_INCOMPLETE")
        if snapshot.manifest_hash != manifest_hash(
            [f.model_dump() for f in snapshot.files]
        ) or changes.changeset_hash != manifest_hash([f.model_dump() for f in changes.changes]):
            raise MemoryRejected("MEMORY_SOURCE_HASH_MISMATCH")
        if len(snapshot.files) > limits.max_entries or len(changes.changes) > limits.max_entries:
            raise MemoryRejected("MEMORY_SOURCE_SIZE_LIMIT")
        files: dict[str, FileEntry] = {}
        inventory = PathInventory()
        total = sum(entry.size for entry in snapshot.files)
        if total > limits.max_total_bytes:
            raise MemoryRejected("MEMORY_SOURCE_SIZE_LIMIT")
        for entry in snapshot.files:
            _path(entry.path)
            if entry.path in files:
                raise MemoryRejected("MEMORY_SOURCE_DUPLICATE_PATH")
            inventory.register(entry.path, False)
            _blob(old_blobs, entry, limits)
            files[entry.path] = entry
        changed: set[str] = set()
        for change in changes.changes:
            _path(change.path)
            old = files.get(change.path)
            if change.path in changed:
                raise MemoryRejected("MEMORY_SOURCE_DUPLICATE_PATH")
            changed.add(change.path)
            if (
                change.operation == "create"
                and (old is not None or change.old_hash is not None)
                or change.operation != "create"
                and (old is None or change.old_hash != old.content_hash)
            ):
                raise MemoryRejected("MEMORY_SOURCE_OLD_HASH_MISMATCH")
            if change.operation == "delete":
                if change.new_hash is not None or change.size != 0 or change.executable:
                    raise MemoryRejected("MEMORY_SOURCE_DELETE_INVALID")
                total -= files.pop(change.path).size
            else:
                if change.new_hash is None:
                    raise MemoryRejected("MEMORY_SOURCE_NEW_HASH_INVALID")
                entry = FileEntry(
                    path=change.path,
                    content_hash=change.new_hash,
                    size=change.size,
                    executable=change.executable,
                )
                total += entry.size - (old.size if old else 0)
                if total > limits.max_total_bytes:
                    raise MemoryRejected("MEMORY_SOURCE_SIZE_LIMIT")
                _blob(new_blobs, entry, limits)
                files[entry.path] = entry
            if len(files) > limits.max_entries:
                raise MemoryRejected("MEMORY_SOURCE_SIZE_LIMIT")
        inventory = PathInventory()
        for path in files:
            inventory.register(path, False)
        return snapshot, changes, [files[path] for path in sorted(files)]


def _command(argv: list[str], cwd: str) -> ObservedCommand:
    """Allow a small pytest grammar without inline code, env or arbitrary option values."""
    if argv[:3] == ["python", "-m", "pytest"]:
        rest = argv[3:]
    elif argv[:1] == ["pytest"]:
        rest = argv[1:]
    else:
        raise MemoryRejected("MEMORY_COMMAND_NOT_SUPPORTED")
    flags = {
        "-q",
        "-qq",
        "-v",
        "-vv",
        "-x",
        "--disable-warnings",
        "--strict-markers",
        "--strict-config",
    }
    for value in rest:
        if value in flags:
            continue
        if value.startswith("-") or not re.fullmatch(r"[a-zA-Z0-9_./]+(?:::[a-zA-Z0-9_]+)*", value):
            raise MemoryRejected("MEMORY_COMMAND_NOT_SUPPORTED")
        _path(value.split("::")[0])
    if cwd != ".":
        _path(cwd)
    return ObservedCommand(argv=argv, cwd=cwd)


def admit_command(
    store: StateStore, state_dir: Path, project_id: str, run_id: str, attempt_id: str
) -> ProjectMemory:
    if not re.fullmatch(r"run_[a-f0-9]{32}", run_id) or not re.fullmatch(
        r"attempt_[a-f0-9]{32}", attempt_id
    ):
        raise MemoryRejected("MEMORY_SOURCE_ID_INVALID")
    try:
        return _admit(store, state_dir, project_id, run_id, attempt_id)
    except MemoryRejected:
        raise
    except (CandidateRejected, WorkspaceError, OSError, ValueError, KeyError, RecursionError):
        raise MemoryRejected("MEMORY_SOURCE_INVALID") from None


def _admit(
    store: StateStore, state_dir: Path, project_id: str, run_id: str, attempt_id: str
) -> ProjectMemory:
    run = store.read_run(run_id)
    session = store.read_session(run.session_id)
    if (
        run.run_id != run_id
        or session.session_id != run.session_id
        or session.project_id != project_id
    ):
        raise MemoryRejected("MEMORY_PROJECT_MISMATCH")
    if (
        run.purpose != "agent"
        or run.execution_mode != "docker"
        or run.status != RunStatus.COMPLETED
    ):
        raise MemoryRejected("MEMORY_SOURCE_NOT_COMPLETED_AGENT")
    attempts = store.attempts(run_id)
    if any(item.status in {"PREPARED", "STARTED", "UNKNOWN", "CANCELLED"} for item in attempts):
        raise MemoryRejected("MEMORY_SOURCE_ATTEMPT_UNRESOLVED")
    selected = [attempt for attempt in attempts if attempt.attempt_id == attempt_id]
    if len(selected) != 1:
        raise MemoryRejected("MEMORY_ATTEMPT_NOT_FOUND")
    attempt = selected[0]
    identity, result = attempt.execution_identity, attempt.result
    if (
        attempt.run_id != run_id
        or attempt.status != "SUCCEEDED"
        or result is None
        or result.status != "succeeded"
        or result.exit_code != 0
        or result.error is not None
        or result.tool_call_id != attempt.tool_call_id
        or identity is None
        or identity.backend != "docker"
        or identity.run_id != run_id
        or identity.attempt_id != attempt_id
        or attempt.action.tool_name != "run_command"
        or attempt.decision.effect != "ALLOW"
        or attempt.decision.policy_revision != run.policy_revision
        or attempt.decision.action_hash != attempt.action.arguments_hash
        or action_hash("run_command", attempt.action.arguments) != attempt.action.arguments_hash
    ):
        raise MemoryRejected("MEMORY_COMMAND_NOT_OBSERVED")
    if normalize("run_command", attempt.action.arguments) != attempt.action:
        raise MemoryRejected("MEMORY_ACTION_NOT_CANONICAL")
    # Tool order is authoritative; a later mutation would detach the command from final files.
    for later in attempts[attempts.index(attempt) + 1 :]:
        if later.status not in {"DENIED", "NOT_EXECUTED"} and later.action.tool_name not in {
            "read_file",
            "list_files",
            "search",
        }:
            raise MemoryRejected("MEMORY_LATER_MUTATION")
    args = attempt.action.arguments
    argv, cwd = args.get("argv"), args.get("cwd")
    if (
        not isinstance(argv, list)
        or not all(isinstance(arg, str) for arg in argv)
        or not isinstance(cwd, str)
    ):
        raise MemoryRejected("MEMORY_COMMAND_NOT_SUPPORTED")
    command = _command([str(arg) for arg in argv], cwd)
    snapshot, changes, files = frozen_files(state_dir / "runs" / run_id)
    if content_hash(snapshot.source_root_ref) != project_id:
        raise MemoryRejected("MEMORY_PROJECT_MISMATCH")
    events = store.events(run_id)
    prepared = [event for event in events if event.kind == "workspace.prepared"]
    exported = [event for event in events if event.kind == "workspace.exported"]
    started = [
        event
        for event in events
        if event.kind == "tool.started" and event.payload.get("attempt_id") == attempt_id
    ]
    completed = [
        event
        for event in events
        if event.kind == "tool.completed" and event.payload.get("attempt_id") == attempt_id
    ]
    if any(len(group) != 1 for group in (prepared, started, completed, exported)):
        raise MemoryRejected("MEMORY_AUDIT_INCOMPLETE")
    p, s, c, e = prepared[0], started[0], completed[0], exported[0]
    if (
        not p.seq < s.seq < c.seq < e.seq
        or p.payload.get("snapshot_id") != snapshot.snapshot_id
        or p.payload.get("manifest_hash") != snapshot.manifest_hash
        or s.payload.get("execution_identity") != identity.model_dump(mode="json")
        or c.payload.get("exit_code") != 0
        or c.payload.get("status") != "succeeded"
        or c.payload.get("tool_call_id") != attempt.tool_call_id
        or e.payload.get("complete") is not True
        or e.payload.get("changeset_hash") != changes.changeset_hash
    ):
        raise MemoryRejected("MEMORY_AUDIT_MISMATCH")
    final_hash = manifest_hash([entry.model_dump() for entry in files])
    image_id = p.payload.get("image_id")
    if not isinstance(image_id, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise MemoryRejected("MEMORY_IMAGE_ID_INVALID")
    evidence = {
        "run_id": run_id,
        "project_id": project_id,
        "policy": run.policy_revision,
        "attempt": attempt.model_dump(mode="json", exclude={"result"}),
        "events": [event.model_dump(mode="json") for event in (p, s, c, e)],
        "final_manifest_hash": final_hash,
    }
    return ProjectMemory(
        project_id=project_id,
        content=command,
        source_run_id=run_id,
        source_attempt_id=attempt_id,
        source_event_ids=[event.event_id for event in (p, s, c, e)],
        source_file_hashes={entry.path: entry.content_hash for entry in files},
        source_files=files,
        source_manifest_hash=final_hash,
        source_evidence_hash=content_hash(json.dumps(evidence, sort_keys=True)),
        image_id=image_id,
        policy_revision=run.policy_revision,
    )
