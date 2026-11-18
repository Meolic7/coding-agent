"""Bounded rollback observations; never confirms unknown effects or dispatches files."""

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath

from coding_harness.applying.filesystem import observe, open_parent
from coding_harness.applying.project import ApplyReviewRejected, ProjectReader, identity
from coding_harness.applying.recovery import observed_file
from coding_harness.applying.review import open_review_paths, windows_review_binding
from coding_harness.applying.rollback_files import open_retained
from coding_harness.applying.windows_project import WindowsProjectReader, windows_observed_file
from coding_harness.contracts.apply_recovery import WindowsObservedFile
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.rollback import (
    RollbackFileProgress,
    RollbackJournalEntry,
    RollbackOperation,
    RollbackScope,
    WindowsRollbackResult,
    uses_windows_rollback,
    windows_rollback_matches,
)
from coding_harness.contracts.rollback_recovery import (
    RollbackCounterAnchor,
    RollbackCounterObservation,
    RollbackRecoveryEntry,
    RollbackRecoveryReview,
)
from coding_harness.contracts.types import content_hash, utc_now
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.docker_client import BoundedProcess
from coding_harness.state.apply import ApplyOperationRejected
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.sqlite import SQLiteStore

OUTPUT_LIMIT = 1024 * 1024
TIMEOUT_SECONDS = 30


class RollbackRecoveryRejected(ValueError):
    """Fixed diagnostics; never include file bytes or raw operating-system exceptions."""


def read_control(
    state: Path, rollback_id: str
) -> tuple[RollbackOperation, list[RollbackJournalEntry], str, bool]:
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        return RollbackOperations(store).recovery_evidence(rollback_id)
    finally:
        store.close()


def inspect_entry(
    root: EvaluationDirectory,
    operation: RollbackOperation,
    entry: RollbackScope,
    rollback_index: int | None,
    record: RollbackFileProgress | None,
) -> RollbackRecoveryEntry:
    assert root.descriptor is not None
    source = operation.plan.source
    ProjectReader(root).read(entry.path)
    with open_parent(
        root.descriptor,
        Path(source.plan.project_root_ref),
        source.plan.project_identity_hash,
        entry.path,
    ) as parent:
        parent_hash = content_hash(json.dumps(identity(os.fstat(parent.descriptor))))
        if parent_hash != entry.parent_identity_hash:
            raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_PARENT_IDENTITY_CHANGED")
        current = observe(parent.descriptor, parent.leaf)
        original = None
        if entry.original_path is not None:
            if entry.original_path != source.slot_path(entry.source_index):
                raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_ORIGINAL_REFERENCE_INVALID")
            with open_retained(parent, source.operation_id, entry.source_index) as retained:
                original = observed_file(retained.read()[0])
        original_matches = original == entry.original if entry.original_path is not None else None
        ancestors = []
        for anchor in entry.ancestor_counters:
            path = str(
                PurePosixPath(entry.path).parent
                / ".harness"
                / anchor.rollback_id
                / f"{anchor.index:04d}.original"
            )
            if anchor.path != path:
                raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_ANCESTOR_REFERENCE_INVALID")
            with open_retained(parent, anchor.rollback_id, anchor.index) as retained:
                current_anchor = observed_file(retained.read()[0])
            ancestors.append(
                RollbackCounterObservation(
                    anchor=anchor,
                    current=current_anchor,
                    matches_plan=current_anchor == anchor.expected,
                )
            )
        counter = None
        counter_path = None
        counter_state = "NOT_REFERENCED"
        if rollback_index is None:
            current_state = "UNCHANGED" if observed_file(current) == entry.current else "OTHER"
            assessment = (
                "UNCHANGED_UNSELECTED"
                if current_state == "UNCHANGED" and original_matches is not False
                else "DIVERGED"
            )
            journal_state = "NOT_SELECTED"
        else:
            change = operation.plan.changes[rollback_index]
            counter_path = operation.slot_path(rollback_index)
            with open_retained(parent, operation.rollback_id, rollback_index) as retained:
                counter = observed_file(retained.read()[0])
            before = (change.expected.content_hash, change.expected.mode)
            desired = (change.restore_hash, change.restore_mode)
            actual = (current.digest, current.mode)
            current_state = (
                "RESTORED"
                if actual == desired
                else "BEFORE_ROLLBACK"
                if actual == before
                else "OTHER"
            )
            counter_actual = (counter.content_hash, counter.mode)
            counter_state = (
                "MISSING"
                if counter.content_hash is None
                else "EXPECTED_CANDIDATE"
                if counter_actual == before
                else "RESTORE_STAGING"
                if counter_actual == desired
                else "OTHER"
            )
            journal_state = record.state if record else "NOT_DISPATCHED"
            if journal_state == "INTENT":
                assessment = "UNRESOLVED_INTENT"
            elif record is None:
                assessment = (
                    "NOT_DISPATCHED"
                    if observed_file(current) == change.expected
                    and counter.content_hash is None
                    and original_matches is True
                    else "DIVERGED"
                )
            else:
                expected_counter = (
                    "MISSING" if change.expected.content_hash is None else "EXPECTED_CANDIDATE"
                )
                assessment = (
                    "RECORDED_RESTORE_OBSERVED"
                    if current_state == "RESTORED"
                    and counter_state == expected_counter
                    and original_matches is True
                    else "DIVERGED"
                )
        if any(not a.matches_plan for a in ancestors) and assessment != "UNRESOLVED_INTENT":
            assessment = "DIVERGED"
        if observe(parent.descriptor, parent.leaf) != current:
            raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_FILE_CHANGED_DURING_REVIEW")
        parent.verify()
        return RollbackRecoveryEntry.model_validate(
            {
                "source_index": entry.source_index,
                "path": entry.path,
                "rollback_index": rollback_index,
                "journal_state": journal_state,
                "parent_identity_hash": parent_hash,
                "current": observed_file(current),
                "current_state": current_state,
                "original_path": entry.original_path,
                "original": original,
                "original_matches_plan": original_matches,
                "counter_path": counter_path,
                "counter": counter,
                "counter_state": counter_state,
                "assessment": assessment,
                "ancestor_counters": ancestors,
            }
        )


def observe_windows_ancestors(
    reader: WindowsProjectReader, anchors: list[RollbackCounterAnchor]
) -> list[RollbackCounterObservation]:
    observations = []
    for anchor in anchors:
        with reader.observe(anchor.path, verify_on_exit=True) as checked:
            current = windows_observed_file(checked)
            observations.append(
                RollbackCounterObservation(
                    anchor=anchor, current=current, matches_plan=current == anchor.expected
                )
            )
    return observations


def inspect_windows_entry(
    reader: WindowsProjectReader,
    operation: RollbackOperation,
    entry: RollbackScope,
    rollback_index: int | None,
    record: RollbackJournalEntry | None,
) -> RollbackRecoveryEntry:
    counter_path = operation.slot_path(rollback_index) if rollback_index is not None else None
    try:
        parent, current, original, counter = reader.observe_versions(
            entry.path, entry.original_path, counter_path
        )
        ancestors = observe_windows_ancestors(reader, entry.ancestor_counters)
    except ApplyReviewRejected as exc:
        code = str(exc)
        if code == "APPLY_REVIEW_TARGET_CHANGED":
            code = "ROLLBACK_RECOVERY_FILE_CHANGED_DURING_REVIEW"
        raise RollbackRecoveryRejected(code) from None
    except OSError:
        raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_TARGET_UNAVAILABLE") from None
    if parent != entry.parent_identity_hash:
        raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_PARENT_IDENTITY_CHANGED")
    original_matches = original == entry.original if entry.original_path is not None else None
    if rollback_index is None:
        current_state = "UNCHANGED" if current == entry.current else "OTHER"
        assessment = (
            "UNCHANGED_UNSELECTED"
            if current_state == "UNCHANGED" and original_matches is not False
            else "DIVERGED"
        )
        journal_state, counter_state = "NOT_SELECTED", "NOT_REFERENCED"
    else:
        assert original is not None and counter is not None
        change = operation.plan.changes[rollback_index]
        before, desired = change.expected.content_hash, change.restore_hash
        current_state = (
            "RESTORED"
            if current.content_hash == desired
            else "BEFORE_ROLLBACK"
            if current.content_hash == before
            else "OTHER"
        )
        counter_state = (
            "MISSING"
            if counter.content_hash is None
            else "EXPECTED_CANDIDATE"
            if counter.content_hash == before
            else "OTHER"
        )
        journal_state = record.state if record is not None else "NOT_DISPATCHED"
        if journal_state == "INTENT":
            assessment = "UNRESOLVED_INTENT"
        elif record is None:
            assessment = (
                "NOT_DISPATCHED"
                if current == change.expected and original_matches and counter_state == "MISSING"
                else "DIVERGED"
            )
        elif (
            current_state != "RESTORED"
            or original.content_hash is not None
            or counter_state != ("EXPECTED_CANDIDATE" if before is not None else "MISSING")
        ):
            assessment = "DIVERGED"
        elif not isinstance(record, WindowsRollbackResult):
            assessment = "RECORDED_RESTORE_VERSION_UNKNOWN"
        else:
            assessment = (
                "RECORDED_RESTORE_OBSERVED"
                if windows_rollback_matches(record, current, counter)
                else "DIVERGED"
            )
    if (
        any(not ancestor.matches_plan for ancestor in ancestors)
        and assessment != "UNRESOLVED_INTENT"
    ):
        assessment = "DIVERGED"
    return RollbackRecoveryEntry.model_validate(
        {
            "source_index": entry.source_index,
            "path": entry.path,
            "rollback_index": rollback_index,
            "journal_state": journal_state,
            "parent_identity_hash": parent,
            "current": current,
            "current_state": current_state,
            "original_path": entry.original_path,
            "original": original,
            "original_matches_plan": original_matches,
            "counter_path": counter_path,
            "counter": counter,
            "counter_state": counter_state,
            "assessment": assessment,
            "ancestor_counters": ancestors,
        }
    )


def inspect_rollback_recovery(
    state: Path, rollback_id: str, project: Path
) -> RollbackRecoveryReview:
    state, project = state.absolute(), project.absolute()
    if ".." in state.parts or ".." in project.parts:
        raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_DIRECTORY_INVALID")
    if state.is_relative_to(project) or project.is_relative_to(state):
        raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_CONTROL_OVERLAP")
    if sys.platform == "win32":
        try:
            with open_review_paths(state, project) as (control, canonical, native):
                assert native is not None
                return _inspect_rollback_recovery(control, rollback_id, canonical, native)
        except ApplyReviewRejected as exc:
            raise RollbackRecoveryRejected(str(exc)) from None
    if sys.platform != "linux":
        raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_SECURE_READ_UNSUPPORTED")
    return _inspect_rollback_recovery(state, rollback_id, project, None)


def _inspect_rollback_recovery(
    state: Path, rollback_id: str, project: Path, native: WindowsProjectReader | None
) -> RollbackRecoveryReview:
    operation, journal, control_hash, source_matches = read_control(state, rollback_id)
    if uses_windows_rollback(operation.plan) != (native is not None):
        raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_SECURE_READ_UNSUPPORTED")
    plan = operation.plan.source.plan
    if str(project) != plan.project_root_ref or content_hash(str(project)) != plan.project_id:
        raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_PROJECT_MISMATCH")
    if operation.status not in {
        "ROLLED_BACK",
        "ROLLBACK_CONFLICT",
        "ROLLBACK_INCOMPLETE",
        "ROLLBACK_CANCELLED",
    }:
        raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_OPERATION_NOT_SETTLED")
    selected = {change.source_index: index for index, change in enumerate(operation.plan.changes)}
    entries = []
    if native is not None:
        root_hash = native.identity_hash()
        if root_hash != plan.project_identity_hash:
            raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_PROJECT_IDENTITY_CHANGED")
        for source_entry in operation.plan.scope:
            index = selected.get(source_entry.source_index)
            record = journal[index] if index is not None and index < len(journal) else None
            entries.append(inspect_windows_entry(native, operation, source_entry, index, record))
        if native.identity_hash() != root_hash:
            raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_PROJECT_IDENTITY_CHANGED")
    else:
        with EvaluationDirectory(project) as root:
            assert root.descriptor is not None
            root_hash = content_hash(json.dumps(identity(os.fstat(root.descriptor))))
            if root_hash != plan.project_identity_hash:
                raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_PROJECT_IDENTITY_CHANGED")
            for entry in operation.plan.scope:
                index = selected.get(entry.source_index)
                record = journal[index] if index is not None and index < len(journal) else None
                entries.append(inspect_entry(root, operation, entry, index, record))
            with EvaluationDirectory(project) as reopened:
                assert reopened.descriptor is not None
                if identity(os.fstat(root.descriptor)) != identity(os.fstat(reopened.descriptor)):
                    raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_PROJECT_IDENTITY_CHANGED")
    if read_control(state, rollback_id)[2] != control_hash:
        raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_CONTROL_CHANGED_DURING_REVIEW")
    return RollbackRecoveryReview.model_validate(
        {
            "rollback_id": rollback_id,
            "rollback_identity_hash": operation.identity_hash,
            "rollback_plan_hash": operation.plan.plan_hash,
            "project_id": plan.project_id,
            "project_identity_hash": root_hash,
            "control_evidence_hash": control_hash,
            "source_control_matches_plan": source_matches,
            "operation_status": operation.status,
            "recorded_files_written": operation.files_written,
            "confirmed_file_results": sum(record.state == "RESTORED" for record in journal),
            "observed_at": utc_now(),
            "status": "REQUIRES_ATTENTION"
            if not source_matches
            or operation.status == "ROLLBACK_INCOMPLETE"
            or any(
                e.assessment
                in {"DIVERGED", "UNRESOLVED_INTENT", "RECORDED_RESTORE_VERSION_UNKNOWN"}
                for e in entries
            )
            else "REVIEWED_NOT_AUTHORIZED",
            "entries": entries,
        }
    )


async def rollback_recovery_in_worker(
    state: Path, rollback_id: str, project: Path
) -> RollbackRecoveryReview:
    try:
        state, project = await asyncio.to_thread(lambda: (state.absolute(), project.absolute()))
        result = await BoundedProcess(sys.executable).call(
            [
                "-I",
                "-m",
                "coding_harness.applying.rollback_recovery",
                str(state),
                rollback_id,
                str(project),
            ],
            timeout_seconds=TIMEOUT_SECONDS,
            limit=OUTPUT_LIMIT,
        )
        if result.truncated or result.stderr:
            raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_WORKER_UNAVAILABLE")
        payload = json.loads(result.stdout)
        if result.returncode:
            code = payload.get("error_code")
            if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code):
                raise RollbackRecoveryRejected(code)
            raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_WORKER_UNAVAILABLE")
        review = RollbackRecoveryReview.model_validate_json(json.dumps(payload["review"]))
        if (
            review.rollback_id != rollback_id
            or payload["observation_hash"] != review.observation_hash
            or any(
                isinstance(entry.current, WindowsObservedFile) != (sys.platform == "win32")
                for entry in review.entries
            )
        ):
            raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_WORKER_BINDING_MISMATCH")
        expected_project = content_hash(str(project))
        if sys.platform == "win32":
            expected_project, root_identity = await asyncio.to_thread(
                windows_review_binding, state, project
            )
            if review.project_identity_hash != root_identity:
                raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_WORKER_BINDING_MISMATCH")
        if review.project_id != expected_project:
            raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_WORKER_BINDING_MISMATCH")
        return review
    except RollbackRecoveryRejected:
        raise
    except Exception:
        raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_WORKER_UNAVAILABLE") from None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    parser.add_argument("rollback_id")
    parser.add_argument("project", type=Path)
    args = parser.parse_args()
    try:
        review = inspect_rollback_recovery(args.state, args.rollback_id, args.project)
        payload = json.dumps(
            {"review": review.model_dump(mode="json"), "observation_hash": review.observation_hash},
            ensure_ascii=True,
        )
        if len(payload.encode()) > OUTPUT_LIMIT:
            raise RollbackRecoveryRejected("ROLLBACK_RECOVERY_OUTPUT_LIMIT")
        print(payload)
        return 0
    except (
        RollbackRecoveryRejected,
        RollbackRejected,
        ApplyOperationRejected,
        ApplyReviewRejected,
        ApprovalRejected,
    ) as exc:
        code = str(exc)
    except KeyError:
        code = "ROLLBACK_OPERATION_NOT_FOUND"
    except Exception:
        code = "ROLLBACK_RECOVERY_INPUT_UNAVAILABLE"
    print(json.dumps({"status": "ROLLBACK_RECOVERY_REVIEW_REJECTED", "error_code": code}))
    return 6


if __name__ == "__main__":
    raise SystemExit(main())
