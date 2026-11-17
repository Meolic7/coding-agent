"""Deterministic admission from frozen workspace bytes and durable execution evidence."""

import json
import re
from pathlib import Path, PurePosixPath

from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.memory import MemoryKind, ObservedCommand, ProjectMemory
from coding_harness.contracts.types import RunStatus, action_hash, content_hash
from coding_harness.contracts.workspace import (
    ChangeSet,
    FileEntry,
    WorkspaceSnapshot,
)
from coding_harness.evaluation.candidates import CandidateRejected, manifest_hash
from coding_harness.runtime.frozen_export import FrozenExportRejected, read_frozen_export
from coding_harness.runtime.workspaces import WorkspaceError, excluded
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


def frozen_files(root: Path) -> tuple[WorkspaceSnapshot, ChangeSet, list[FileEntry]]:
    """Retain memory's restricted path grammar and existing diagnostic codes."""
    try:
        return read_frozen_export(root, _path)
    except FrozenExportRejected as exc:
        raise MemoryRejected(str(exc).replace("FROZEN_", "MEMORY_", 1)) from None


def _command_kind(argv: list[str]) -> MemoryKind:
    """Admit only fixed build flags or a small pytest grammar without free-form options."""
    if argv[:3] == ["python", "-m", "build"]:
        flags = set(argv[3:])
        formats = {"--wheel", "--sdist"}
        if (
            "--no-isolation" not in flags
            or not flags.intersection(formats)
            or flags - (formats | {"--no-isolation"})
            or len(flags) != len(argv) - 3
        ):
            raise MemoryRejected("MEMORY_COMMAND_NOT_SUPPORTED")
        return "observed_build_command"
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
    return "observed_test_command"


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
    events = store.events(run_id)
    if any(event.kind == "run.registered_trial" for event in events):
        raise MemoryRejected("MEMORY_EVALUATION_DATA_FORBIDDEN")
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
    command_argv = [str(arg) for arg in argv]
    kind = _command_kind(command_argv)
    if cwd != ".":
        _path(cwd)
    command = ObservedCommand(argv=command_argv, cwd=cwd)
    snapshot, changes, files = frozen_files(state_dir / "runs" / run_id)
    if content_hash(snapshot.source_root_ref) != project_id:
        raise MemoryRejected("MEMORY_PROJECT_MISMATCH")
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
        kind=kind,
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
