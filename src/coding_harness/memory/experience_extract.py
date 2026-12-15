"""Derive bounded historical observations from committed Docker evidence, without a model."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from coding_harness.contracts.types import (
    Contract,
    Event,
    Run,
    RunStatus,
    ToolAttempt,
    ToolResult,
    content_hash,
)
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.memory.sources import MemoryRejected, _command_kind, _structure, frozen_files
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import DesktopCheckCommand, ListFiles, normalize


class CheckEvidence(Contract):
    """Only the normalized, allowlisted command. Never copy free-form tool arguments."""

    kind: Literal["test", "build"]
    argv: tuple[str, ...]
    cwd: str
    code: int
    marker: str

    def outcome(self) -> Literal["passed", "detected", "invalid"] | None:
        if self.code == 0:
            return "passed"
        if self.argv[:1] == ("pytest",) or self.argv[:3] == ("python", "-m", "pytest"):
            if self.code == 1:
                return "detected"
            if self.code in (4, 5):
                return "invalid"
        # Interrupts and ambiguous failures are not evidence against a workflow.
        return None


@dataclass(frozen=True)
class Observation:
    kind: str
    summary: str
    terms: tuple[str, ...]
    attempt_ids: tuple[str, ...]
    manifest_hash: str
    image_id: str
    policy_revision: str
    evidence_hash: str
    check: CheckEvidence | None = None


@dataclass(frozen=True)
class _Proof:
    attempt_id: str
    start: int
    end: int
    digest: str


@dataclass(frozen=True)
class _Check:
    proof: _Proof
    kind: str
    command: DesktopCheckCommand
    code: int
    marker: str


_IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
_SENSITIVE = re.compile(
    r"password|passwd|secret|token|credentials?|private[_-]?key|api[_-]?key|id_rsa|"
    r"sk[-_]|gh[pousr]_|[a-z0-9]{32}",
    re.I,
)
# Only fixed command forms are eligible. No user-supplied script names, shell
# fragments, selectors or command output become future prompt content.
_CHECKS = {
    ("python", "-m", "unittest"): "test",
    ("python", "-m", "unittest", "discover"): "test",
    ("node", "--test"): "test",
    ("go", "test", "./..."): "test",
    ("go", "build", "./..."): "build",
    ("cargo", "test"): "test",
    ("cargo", "test", "--locked"): "test",
    ("cargo", "build"): "build",
    ("cargo", "build", "--locked"): "build",
    **{
        (manager, *suffix): kind
        for manager in ("npm", "pnpm", "yarn")
        for suffix, kind in [
            (("test",), "test"),
            (("run", "test"), "test"),
            (("run", "build"), "build"),
        ]
    },
}


def _safe(path: str) -> bool:
    return (
        len(path) <= 96
        and not _SENSITIVE.search(path)
        and all(
            re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}", p) for p in PurePosixPath(path).parts
        )
    )


def _marker(result: ToolResult) -> str:
    # Output is untrusted. Report the presence of a marker, never a causal claim.
    body = result.stderr_preview[:16384] + "\n" + result.stdout_preview[:16384]
    for marker in (
        "ModuleNotFoundError",
        "ERR_MODULE_NOT_FOUND",
        "Cannot find module",
        "ImportError",
        "SyntaxError",
        "AssertionError",
        "TypeError",
        "ReferenceError",
        "FileNotFoundError",
        "PermissionError",
        "TimeoutError",
        "no tests ran",
    ):
        if marker in body:
            return marker
    return ""


def _check(
    proof: _Proof, attempt: ToolAttempt, result: ToolResult, known: set[str]
) -> _Check | None:
    command = DesktopCheckCommand.model_validate(attempt.action.arguments)
    argv, cwd = command.argv, command.cwd
    if len(" ".join(argv)) > 150 or (cwd != "." and (cwd not in known or not _safe(cwd))):
        return None
    kind = _CHECKS.get(tuple(argv))
    if not kind:
        try:
            kind = "test" if _command_kind(argv) == "observed_test_command" else "build"
        except MemoryRejected:
            return None
        if kind == "test":
            for arg in argv[1 if argv[0] == "pytest" else 3 :]:
                if arg.startswith("-"):
                    continue
                if not _safe(arg) or ":" in arg or str(PurePosixPath(cwd) / arg) not in known:
                    return None
    code = result.exit_code
    if code is None or (code == 0) != (result.status == "succeeded"):
        return None
    if code not in (0, 1) and not (
        code in (2, 3, 4, 5) and "pytest" in argv or code == 101 and argv[0] == "cargo"
    ):
        return None
    return _Check(proof, kind, command, code, _marker(result) if code else "")


def _proof(
    run: Run,
    attempt: ToolAttempt,
    result: ToolResult,
    events: list[Event],
    audit: list[Event],
    prepared: Event,
    exported: Event,
    image: str,
) -> _Proof | None:
    identity = attempt.execution_identity
    action = attempt.action
    if (
        attempt.run_id != run.run_id
        or not re.fullmatch("attempt_[a-f0-9]{32}", attempt.attempt_id)
        or result.tool_call_id != attempt.tool_call_id
        or result.error
        or result.status not in {"succeeded", "failed"}
        or result.status.upper() != attempt.status
        or result.data.get("simulated") is not False
        or not identity
        or not identity.execution_id
        or identity.backend != "docker"
        or identity.run_id != run.run_id
        or identity.attempt_id != attempt.attempt_id
        or attempt.decision.effect != "ALLOW"
        or attempt.decision.policy_revision != run.policy_revision
        or attempt.decision.action_hash != action.arguments_hash
        or normalize(action.tool_name, action.arguments) != action
        or len(audit) != 3
    ):
        return None
    proposed, started, done = audit
    # prepare_attempt writes its proposal and policy decision in one transaction.
    if not prepared.seq < proposed.seq < started.seq < done.seq < exported.seq:
        return None
    policy = events[proposed.seq]
    if (
        proposed.kind != "tool.proposed"
        or proposed.payload.get("tool_name") != action.tool_name
        or proposed.payload.get("tool_call_id") != attempt.tool_call_id
        or proposed.payload.get("arguments_hash") != action.arguments_hash
        or policy.kind != "policy.decided"
        or policy.payload != attempt.decision.model_dump()
        or started.kind != "tool.started"
        or started.payload.get("execution_identity") != identity.model_dump(mode="json")
        or done.kind != ("tool.completed" if result.status == "succeeded" else "tool.failed")
        or done.payload.get("tool_call_id") != attempt.tool_call_id
        or done.payload.get("status") != result.status
        or done.payload["exit_code"] != result.exit_code
        or done.payload.get("truncated") is not result.truncated
        or done.payload["error_code"] is not None
    ):
        return None
    evidence = [prepared, proposed, policy, started, done, exported]
    digest = content_hash(
        image
        + content_hash(attempt.model_dump_json())
        + "".join(content_hash(event.model_dump_json()) for event in evidence)
    )
    return _Proof(attempt.attempt_id, started.seq, done.seq, digest)


def _describe(
    check: _Check, previous: _Check | None, edits: dict[str, _Proof]
) -> tuple[str, str, tuple[str, ...], tuple[_Proof, ...]]:
    cmd = check.command
    directory = "项目根目录" if cmd.cwd == "." else cmd.cwd
    label = "测试" if check.kind == "test" else "构建"
    prefix = f"上次在{directory}运行{label}命令 {' '.join(cmd.argv)}"
    terms = tuple(a for a in [cmd.cwd, *cmd.argv] if a != "." and not a.startswith("-"))
    source = previous if previous and previous.code and not check.code else check
    note = f"（输出含 {source.marker}）" if source.marker else ""
    if source.marker:
        terms += (source.marker,)
    if source is check:
        return (
            "failure" if check.code else check.kind,
            f"{prefix}，退出码 {check.code}{note}。",
            terms,
            (check.proof,),
        )
    between = [
        path
        for path, proof in edits.items()
        if source.proof.end < proof.start < proof.end < check.proof.start
    ][:1]
    edited = f"编辑 {between[0]} 后" if between else "随后"
    return (
        "recovery",
        f"{prefix}，此前退出码 {source.code}{note}，{edited}再次执行退出码 0。",
        (*terms, *between),
        (source.proof, *(edits[path] for path in between), check.proof),
    )


def _extract(store: SQLiteStore, state: Path, project_id: str, run_id: str) -> list[Observation]:
    if not re.fullmatch(r"run_[0-9a-f]{32}", run_id) or not re.fullmatch(
        r"[0-9a-f]{64}", project_id
    ):
        return []
    run = store.read_run(run_id)
    session = store.read_session(run.session_id)
    if (
        run.run_id != run_id
        or session.session_id != run.session_id
        or session.project_id != project_id
        or run.purpose != "agent"
        or run.execution_mode != "docker"
        or run.cancel_requested
        or run.status not in {RunStatus.COMPLETED, RunStatus.FAILED}
    ):
        return []
    # Avoid materialising exceptionally large histories. Frozen files are separately
    # bounded by the normal workspace limits and verified once for all observations.
    for table, limit in (("events", 16000), ("tool_attempts", 1024)):
        count, size = store.db.execute(
            f"SELECT count(*), sum(length(data)) FROM {table} WHERE run_id=?", (run_id,)
        ).fetchone()
        if not count or count > limit or size > 32 * 1024 * 1024:
            return []
    events = store.events(run_id)
    attempts = store.attempts(run_id)
    if any(
        e.run_id != run_id
        or e.seq != index
        or e.kind in {"run.registered_trial", "run.cancel_requested", "run.recovery_required"}
        for index, e in enumerate(events, 1)
    ) or any(a.status in {"PREPARED", "STARTED", "UNKNOWN", "CANCELLED"} for a in attempts):
        return []
    (prepared,) = [e for e in events if e.kind == "workspace.prepared"]
    (exported,) = [e for e in events if e.kind == "workspace.exported"]
    snapshot, changes, files = frozen_files(state / "runs" / run_id)
    base = prepared.payload.get("image_id")
    if (
        not isinstance(base, str)
        or not _IMAGE.fullmatch(base)
        or prepared.payload.get("snapshot_id") != snapshot.snapshot_id
        or prepared.payload.get("manifest_hash") != snapshot.manifest_hash
        or content_hash(snapshot.source_root_ref) != project_id
        or exported.payload.get("complete") is not True
        or exported.payload.get("changeset_hash") != changes.changeset_hash
    ):
        return []
    final = manifest_hash([entry.model_dump() for entry in files])
    paths = {f.path for f in files}
    known = paths | {str(p) for path in paths for p in PurePosixPath(path).parents}
    changed = {c.path: c.new_hash for c in changes.changes}
    images: dict[str, str] = {}
    audit: dict[str, list[Event]] = {}
    image = base
    for event in events:
        if event.kind in {"environment.selected", "dependency.ready", "dependency.selected"}:
            value = event.payload.get("image")
            if not isinstance(value, str) or not _IMAGE.fullmatch(value):
                return []
            image = value
        attempt_id = event.payload.get("attempt_id")
        if isinstance(attempt_id, str) and event.kind in {
            "tool.proposed",
            "tool.started",
            "tool.completed",
            "tool.failed",
        }:
            audit.setdefault(attempt_id, []).append(event)
            if event.kind == "tool.started":
                images[attempt_id] = image

    observations = []

    def add(
        kind: str,
        summary: str,
        terms: tuple[str, ...],
        proofs: tuple[_Proof, ...],
        check: CheckEvidence | None = None,
    ) -> None:
        if len(summary) > 480:
            return
        digest = content_hash(final + run.status.value + "".join(p.digest for p in proofs))
        observations.append(
            Observation(
                kind,
                summary,
                terms,
                tuple(p.attempt_id for p in proofs),
                final,
                base,
                run.policy_revision,
                digest,
                check,
            )
        )

    edits: dict[str, _Proof] = {}
    checks = []
    latest_mutation = 0
    listing: tuple[str, tuple[str, ...], _Proof] | None = None
    for attempt in attempts:
        tool = attempt.action.tool_name
        if attempt.status in {"DENIED", "NOT_EXECUTED"}:
            continue
        trail = audit.get(attempt.attempt_id, [])
        if tool not in {
            "read_file",
            "search",
            "list_files",
            "diagnostics",
            "repo_map",
            "workspace_diff",
            "update_plan",
            "investigate",
        }:
            latest_mutation = max(latest_mutation, trail[-1].seq if trail else exported.seq)
        if tool not in {"run_command", "edit_file", "list_files"}:
            continue
        result = attempt.result
        if result is None:
            return []
        proof = _proof(
            run,
            attempt,
            result,
            events,
            trail,
            prepared,
            exported,
            images.get(attempt.attempt_id, base),
        )
        if not proof:
            continue
        if tool == "run_command":
            check = _check(proof, attempt, result, known)
            if check:
                checks.append(check)
        elif result.status == "succeeded" and result.exit_code is None:
            if tool == "edit_file":
                path = attempt.action.arguments.get("path")
                if (
                    isinstance(path, str)
                    and path in changed
                    and _safe(path)
                    and "content_hash" in result.data
                    and result.data["content_hash"] == changed[path]
                    and (attempt.action.arguments.get("operation") == "delete")
                    == (changed[path] is None)
                ):
                    edits[path] = proof
            elif not listing:
                params = ListFiles.model_validate(attempt.action.arguments)
                try:
                    sample, _ = _structure(params, result, files)
                except MemoryRejected:
                    continue
                shown = tuple(p for p in sample.paths if _safe(p))[:4]
                if shown:
                    listing = (sample.directory, shown, proof)

    # Never treat a historical success as proof after a later mutation. A failed
    # overall task can supply an observed exit, never a success or change suggestion.
    if checks and checks[-1].proof.end == latest_mutation:
        last = checks[-1]
        if last.code or run.status == RunStatus.COMPLETED:
            previous = next(
                (
                    c
                    for c in reversed(checks[:-1])
                    if c.command.argv == last.command.argv
                    and c.command.cwd == last.command.cwd
                    and c.proof.end < last.proof.start
                ),
                None,
            )
            evidence = CheckEvidence(
                kind="test" if last.kind == "test" else "build",
                argv=tuple(last.command.argv),
                cwd=last.command.cwd,
                code=last.code,
                marker=previous.marker
                if previous and previous.code and not last.code
                else last.marker,
            )
            add(*_describe(last, previous, edits), evidence)
    if run.status == RunStatus.COMPLETED:
        if edits:
            selected = tuple(sorted(edits))[:4]
            add(
                "change",
                f"上次导出的补丁涉及 {'、'.join(selected)}。",
                selected,
                tuple(edits[path] for path in selected),
            )
        if listing:
            directory, shown, proof = listing
            where = "项目根目录" if directory == "." else directory
            add("structure", f"已核对{where}中的文件，包括 {'、'.join(shown)}。", shown, (proof,))
    return observations


def extract(store: SQLiteStore, state: Path, project_id: str, run_id: str) -> list[Observation]:
    """Fail closed on missing or malformed evidence. No host project or model is accessed."""
    try:
        return _extract(store, state, project_id, run_id)
    except (OSError, sqlite3.Error, LookupError, ValueError, TypeError, RecursionError):
        return []
