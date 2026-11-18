"""Bounded no-follow inspection of recorded host apply outcomes and retained inode slots."""

import argparse
import asyncio
import json
import os
import re
import stat
import sys
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

from coding_harness.applying.filesystem import Observation, Parent, observe, open_parent
from coding_harness.applying.project import ApplyReviewRejected, identity
from coding_harness.applying.review import open_review_paths, windows_review_binding
from coding_harness.applying.windows_project import (
    WindowsObservation,
    WindowsProjectReader,
    windows_identity,
)
from coding_harness.contracts.apply_operation import (
    POSIX_APPLY_WRITER,
    WINDOWS_APPLY_WRITER,
    ApplyFileProgress,
    ApplyOperation,
)
from coding_harness.contracts.apply_recovery import (
    ApplyObservedFile,
    ApplyRecoveryEntry,
    ApplyRecoveryReview,
    RecoveryFileObservation,
    WindowsObservedFile,
)
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.types import content_hash, utc_now
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.docker_client import BoundedProcess
from coding_harness.runtime.windows_files import WindowsVersion
from coding_harness.state.apply import ApplyOperationRejected, ApplyOperations
from coding_harness.state.sqlite import SQLiteStore

OUTPUT_LIMIT = 1024 * 1024
TIMEOUT_SECONDS = 30


class ApplyRecoveryRejected(ValueError):
    """Fixed diagnostics; project bytes and operating-system exceptions are never returned."""


def read_control(
    state: Path, operation_id: str
) -> tuple[ApplyOperation, list[ApplyFileProgress], str]:
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        return ApplyOperations(store).evidence(operation_id)
    finally:
        store.close()


def retained_observation(parent: Parent, operation_id: str, index: int) -> Observation:
    descriptors = []
    links = []
    descriptor = parent.descriptor
    try:
        for name in (".harness", operation_id):
            try:
                child = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
                )
            except FileNotFoundError:
                return Observation(None, None, None)
            descriptors.append(child)
            links.append((descriptor, name, child))
            info = os.fstat(child)
            if (
                info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700
                or info.st_dev != os.fstat(parent.descriptor).st_dev
            ):
                raise ApplyRecoveryRejected("APPLY_RECOVERY_PRIVATE_DIRECTORY_UNSAFE")
            descriptor = child
        result = observe(descriptor, f"{index:04d}.original")
        for ancestor, name, child in links:
            if identity(os.stat(name, dir_fd=ancestor, follow_symlinks=False)) != identity(
                os.fstat(child)
            ):
                raise ApplyRecoveryRejected("APPLY_RECOVERY_PRIVATE_DIRECTORY_CHANGED")
        return result
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def observed_file(observation: Observation) -> ApplyObservedFile:
    return ApplyObservedFile(
        content_hash=observation.digest,
        mode=observation.mode,
        version_hash=content_hash(json.dumps(observation.version))
        if observation.version is not None
        else None,
    )


def describe_entry(
    operation: ApplyOperation,
    record: ApplyFileProgress | None,
    index: int,
    parent_hash: str,
    current: RecoveryFileObservation,
    retained: RecoveryFileObservation | None,
) -> ApplyRecoveryEntry:
    entry = operation.plan.entries[index]
    baseline = (entry.current_hash, entry.current_mode)
    desired = (entry.new_hash, operation.plan.target_modes[entry.path])
    actual = (current.content_hash, current.mode)
    current_state = (
        "BASELINE_AND_RESULT"
        if actual == baseline == desired
        else "RESULT"
        if actual == desired
        else "BASELINE"
        if actual == baseline
        else "OTHER"
    )
    slot_path = operation.slot_path(index) if record else None
    slot_state = (
        "NOT_REFERENCED"
        if retained is None
        else "MISSING"
        if retained.content_hash is None
        else "BASELINE"
        if (retained.content_hash, retained.mode) == baseline
        else "CANDIDATE"
        if (retained.content_hash, retained.mode) == desired
        else "OTHER"
    )
    journal_state = record.state if record else "NOT_DISPATCHED"
    if journal_state == "INTENT":
        assessment = "UNRESOLVED_INTENT"
    elif journal_state == "NOT_DISPATCHED":
        assessment = "NOT_DISPATCHED" if actual == baseline else "DIVERGED"
    elif journal_state == "SKIPPED":
        assessment = "NO_WRITE_RECORDED" if actual == baseline == desired else "DIVERGED"
    else:
        expected_slot = "BASELINE" if entry.current_hash is not None else "MISSING"
        assessment = (
            "RECORDED_RESULT_OBSERVED"
            if actual == desired
            and slot_state == expected_slot
            and record is not None
            and record.parent_identity_hash is not None
            else "DIVERGED"
        )
    return ApplyRecoveryEntry.model_validate(
        {
            "index": index,
            "path": entry.path,
            "journal_state": journal_state,
            "parent_identity_hash": parent_hash,
            "parent_matches_journal": parent_hash == record.parent_identity_hash
            if record and record.parent_identity_hash is not None
            else None,
            "current": current,
            "current_state": current_state,
            "retained_path": slot_path,
            "retained": retained,
            "retained_state": slot_state,
            "assessment": assessment,
        }
    )


def inspect_entry(
    operation: ApplyOperation, record: ApplyFileProgress | None, index: int, parent: Parent
) -> ApplyRecoveryEntry:
    parent_hash = content_hash(json.dumps(identity(os.fstat(parent.descriptor))))
    if record and record.parent_identity_hash not in {None, parent_hash}:
        raise ApplyRecoveryRejected("APPLY_RECOVERY_PARENT_IDENTITY_CHANGED")
    current = observe(parent.descriptor, parent.leaf)
    slot = operation.slot_path(index) if record else None
    retained = retained_observation(parent, operation.operation_id, index) if slot else None
    if observe(parent.descriptor, parent.leaf) != current:
        raise ApplyRecoveryRejected("APPLY_RECOVERY_FILE_CHANGED_DURING_REVIEW")
    parent.verify()
    return describe_entry(
        operation,
        record,
        index,
        parent_hash,
        observed_file(current),
        observed_file(retained) if retained is not None else None,
    )


def windows_version_observation(
    digest: str | None, version: WindowsVersion | None
) -> WindowsObservedFile:
    return WindowsObservedFile(
        platform="windows",
        content_hash=digest,
        version_hash=content_hash(json.dumps(asdict(version), default=bytes.hex))
        if version is not None
        else None,
    )


def windows_observed_file(observation: WindowsObservation) -> WindowsObservedFile:
    return windows_version_observation(observation.digest, observation.version)


def inspect_windows_entry(
    operation: ApplyOperation,
    record: ApplyFileProgress | None,
    index: int,
    reader: WindowsProjectReader,
) -> ApplyRecoveryEntry:
    try:
        with ExitStack() as observations:
            current = observations.enter_context(
                reader.observe(operation.plan.entries[index].path, verify_on_exit=True)
            )
            if current.parent_version is None:
                raise ApplyRecoveryRejected("APPLY_RECOVERY_PARENT_IDENTITY_CHANGED")
            parent_hash = windows_identity(current.parent_version)
            if record and record.parent_identity_hash not in {None, parent_hash}:
                raise ApplyRecoveryRejected("APPLY_RECOVERY_PARENT_IDENTITY_CHANGED")
            slot = operation.slot_path(index) if record else None
            retained = None
            if slot is not None:
                retained = observations.enter_context(reader.observe(slot, verify_on_exit=True))
            return describe_entry(
                operation,
                record,
                index,
                parent_hash,
                windows_observed_file(current),
                windows_observed_file(retained) if retained is not None else None,
            )
    except ApplyReviewRejected as exc:
        code = str(exc)
        if code == "APPLY_REVIEW_TARGET_CHANGED":
            code = "APPLY_RECOVERY_FILE_CHANGED_DURING_REVIEW"
        raise ApplyRecoveryRejected(code) from None
    except OSError:
        raise ApplyRecoveryRejected("APPLY_RECOVERY_TARGET_UNAVAILABLE") from None


def inspect_recovery(state: Path, operation_id: str, project: Path) -> ApplyRecoveryReview:
    state, project = state.absolute(), project.absolute()
    if ".." in state.parts or ".." in project.parts:
        raise ApplyRecoveryRejected("APPLY_RECOVERY_DIRECTORY_INVALID")
    if state.is_relative_to(project) or project.is_relative_to(state):
        raise ApplyRecoveryRejected("APPLY_RECOVERY_CONTROL_OVERLAP")
    if sys.platform == "win32":
        try:
            with open_review_paths(state, project) as (control, canonical, native):
                assert native is not None
                return _inspect_recovery(control, operation_id, canonical, native)
        except ApplyReviewRejected as exc:
            raise ApplyRecoveryRejected(str(exc)) from None
    if sys.platform != "linux":
        raise ApplyRecoveryRejected("APPLY_RECOVERY_SECURE_READ_UNSUPPORTED")
    return _inspect_recovery(state, operation_id, project, None)


def _inspect_recovery(
    state: Path, operation_id: str, project: Path, native: WindowsProjectReader | None
) -> ApplyRecoveryReview:
    operation, journal, control_hash = read_control(state, operation_id)
    plan = operation.plan
    expected_writer = WINDOWS_APPLY_WRITER if native is not None else POSIX_APPLY_WRITER
    if plan.writer_contract != expected_writer:
        raise ApplyRecoveryRejected("APPLY_RECOVERY_SECURE_READ_UNSUPPORTED")
    if plan.project_root_ref != str(project) or plan.project_id != content_hash(str(project)):
        raise ApplyRecoveryRejected("APPLY_RECOVERY_PROJECT_MISMATCH")
    if operation.status not in {"APPLIED", "CONFLICT", "APPLY_INCOMPLETE", "CANCELLED"}:
        raise ApplyRecoveryRejected("APPLY_RECOVERY_OPERATION_NOT_SETTLED")
    if len(plan.entries) > 100:
        raise ApplyRecoveryRejected("APPLY_RECOVERY_ENTRY_LIMIT")
    if native is not None:
        root_hash = native.identity_hash()
        if root_hash != plan.project_identity_hash:
            raise ApplyRecoveryRejected("APPLY_RECOVERY_PROJECT_IDENTITY_CHANGED")
        entries = [
            inspect_windows_entry(
                operation, journal[index] if index < len(journal) else None, index, native
            )
            for index in range(len(plan.entries))
        ]
        if native.identity_hash() != root_hash:
            raise ApplyRecoveryRejected("APPLY_RECOVERY_PROJECT_IDENTITY_CHANGED")
    else:
        with EvaluationDirectory(project) as directory:
            assert directory.descriptor is not None
            root = directory.descriptor
            root_hash = content_hash(json.dumps(identity(os.fstat(root))))
            if root_hash != plan.project_identity_hash:
                raise ApplyRecoveryRejected("APPLY_RECOVERY_PROJECT_IDENTITY_CHANGED")
            entries = []
            for index, entry in enumerate(plan.entries):
                with open_parent(root, project, root_hash, entry.path) as parent:
                    entries.append(
                        inspect_entry(
                            operation,
                            journal[index] if index < len(journal) else None,
                            index,
                            parent,
                        )
                    )
            with EvaluationDirectory(project) as reopened:
                assert reopened.descriptor is not None
                if identity(os.fstat(root)) != identity(os.fstat(reopened.descriptor)):
                    raise ApplyRecoveryRejected("APPLY_RECOVERY_PROJECT_IDENTITY_CHANGED")
    if read_control(state, operation_id)[2] != control_hash:
        raise ApplyRecoveryRejected("APPLY_RECOVERY_CONTROL_CHANGED_DURING_REVIEW")
    return ApplyRecoveryReview.model_validate(
        {
            "operation_id": operation_id,
            "operation_identity_hash": operation.identity_hash,
            "plan_hash": plan.plan_hash,
            "project_id": plan.project_id,
            "project_identity_hash": root_hash,
            "control_evidence_hash": control_hash,
            "operation_status": operation.status,
            "recorded_files_written": operation.files_written,
            "observed_at": utc_now(),
            "status": "REQUIRES_ATTENTION"
            if operation.status == "APPLY_INCOMPLETE"
            or any(e.assessment in {"DIVERGED", "UNRESOLVED_INTENT"} for e in entries)
            else "REVIEWED_NOT_AUTHORIZED",
            "entries": entries,
        }
    )


async def recovery_review_in_worker(
    state: Path, operation_id: str, project: Path
) -> ApplyRecoveryReview:
    try:
        state, project = await asyncio.to_thread(lambda: (state.absolute(), project.absolute()))
        result = await BoundedProcess(sys.executable).call(
            [
                "-I",
                "-m",
                "coding_harness.applying.recovery",
                str(state),
                operation_id,
                str(project),
            ],
            timeout_seconds=TIMEOUT_SECONDS,
            limit=OUTPUT_LIMIT,
        )
        if result.truncated or result.stderr:
            raise ApplyRecoveryRejected("APPLY_RECOVERY_WORKER_UNAVAILABLE")
        payload = json.loads(result.stdout)
        if result.returncode:
            code = payload.get("error_code")
            if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code):
                raise ApplyRecoveryRejected(code)
            raise ApplyRecoveryRejected("APPLY_RECOVERY_WORKER_UNAVAILABLE")
        review = ApplyRecoveryReview.model_validate_json(json.dumps(payload["review"]))
        if (
            review.operation_id != operation_id
            or payload["observation_hash"] != review.observation_hash
        ):
            raise ApplyRecoveryRejected("APPLY_RECOVERY_WORKER_BINDING_MISMATCH")
        expected_project = content_hash(str(project))
        if sys.platform == "win32":
            expected_project, root_identity = await asyncio.to_thread(
                windows_review_binding, state, project
            )
            if review.project_identity_hash != root_identity:
                raise ApplyRecoveryRejected("APPLY_RECOVERY_WORKER_BINDING_MISMATCH")
        if review.project_id != expected_project:
            raise ApplyRecoveryRejected("APPLY_RECOVERY_WORKER_BINDING_MISMATCH")
        return review
    except ApplyRecoveryRejected:
        raise
    except Exception:
        raise ApplyRecoveryRejected("APPLY_RECOVERY_WORKER_UNAVAILABLE") from None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    parser.add_argument("operation_id")
    parser.add_argument("project", type=Path)
    args = parser.parse_args()
    try:
        review = inspect_recovery(args.state, args.operation_id, args.project)
        payload = json.dumps(
            {
                "review": review.model_dump(mode="json"),
                "observation_hash": review.observation_hash,
            },
            ensure_ascii=True,
        )
        if len(payload.encode()) > OUTPUT_LIMIT:
            raise ApplyRecoveryRejected("APPLY_RECOVERY_OUTPUT_LIMIT")
        print(payload)
        return 0
    except (ApplyRecoveryRejected, ApplyOperationRejected, ApprovalRejected) as exc:
        code = str(exc)
    except KeyError:
        code = "APPLY_OPERATION_NOT_FOUND"
    except Exception:
        code = "APPLY_RECOVERY_INPUT_UNAVAILABLE"
    print(json.dumps({"status": "APPLY_RECOVERY_REVIEW_REJECTED", "error_code": code}))
    return 7


if __name__ == "__main__":
    raise SystemExit(main())
