"""Verify frozen source evidence and observe current affected files; never authorizes or writes."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from coding_harness.applying.project import ApplyReviewRejected, ProjectReader, identity
from coding_harness.applying.windows_project import WindowsProjectReader
from coding_harness.contracts.apply_review import ApplyReview, ApplyReviewEntry
from coding_harness.contracts.evaluation import CandidateReview
from coding_harness.contracts.types import RunStatus, content_hash, utc_now
from coding_harness.evaluation.candidates import CandidateRejected, manifest_hash
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.evaluation.sources import source_evidence
from coding_harness.runtime.docker_client import BoundedProcess
from coding_harness.runtime.frozen_export import FrozenExportRejected, read_frozen_export
from coding_harness.runtime.windows_files import WindowsFiles, WindowsReadUnsupported
from coding_harness.runtime.workspaces import PathInventory, WorkspaceError, _newline
from coding_harness.state.sqlite import SQLiteStore

OUTPUT_LIMIT = 1024 * 1024
TIMEOUT_SECONDS = 30


def text_blob(directory: EvaluationDirectory, digest: str, size: int) -> bytes:
    raw = directory.read(digest, size)
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
        raise ApplyReviewRejected("APPLY_REVIEW_BLOB_CHANGED")
    if _newline(raw) == "BINARY":
        raise ApplyReviewRejected("APPLY_REVIEW_TEXT_ONLY")
    return raw


@contextmanager
def open_review_paths(
    state_dir: Path, project: Path
) -> Iterator[tuple[Path, Path, WindowsProjectReader | None]]:
    state_dir, project = state_dir.absolute(), project.absolute()
    if ".." in state_dir.parts or ".." in project.parts:
        raise ApplyReviewRejected("APPLY_REVIEW_DIRECTORY_INVALID")
    if state_dir.is_relative_to(project) or project.is_relative_to(state_dir):
        raise ApplyReviewRejected("APPLY_REVIEW_CONTROL_OVERLAP")
    if os.name != "nt":
        if os.open not in os.supports_dir_fd or os.scandir not in os.supports_fd:
            raise ApplyReviewRejected("APPLY_REVIEW_SECURE_READ_UNSUPPORTED")
        yield state_dir, project, None
        return
    with ExitStack() as pins:
        try:
            native = WindowsFiles()
            state_dir, _ = pins.enter_context(native.project(state_dir))
            project, handle = pins.enter_context(native.project(project))
            reader = WindowsProjectReader(native, handle)
        except WindowsReadUnsupported:
            raise ApplyReviewRejected("APPLY_REVIEW_SECURE_READ_UNSUPPORTED") from None
        except (OSError, ValueError):
            raise ApplyReviewRejected("APPLY_REVIEW_DIRECTORY_INVALID") from None
        if state_dir.is_relative_to(project) or project.is_relative_to(state_dir):
            raise ApplyReviewRejected("APPLY_REVIEW_CONTROL_OVERLAP")
        yield state_dir, project, reader


def windows_review_binding(state_dir: Path, project: Path) -> tuple[str, str]:
    with open_review_paths(state_dir, project) as (_, canonical, native):
        assert native is not None
        return content_hash(str(canonical)), native.identity_hash()


def inspect_apply(state_dir: Path, run_id: str, project: Path) -> ApplyReview:
    """Synchronous trusted reader; production CLI always runs this in a killable worker."""
    if re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None:
        raise ApplyReviewRejected("APPLY_REVIEW_RUN_ID_INVALID")
    with (
        open_review_paths(state_dir, project) as (control, project, native),
        closing(SQLiteStore.read_only(control / "state.sqlite3")) as store,
    ):
        run = store.read_run(run_id)
        if (
            run.execution_mode != "docker"
            or run.purpose != "agent"
            or run.status not in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.BUDGET_EXCEEDED}
            or run.cancel_requested
            or run.cleanup_status == "INCOMPLETE"
            or any(a.result is None or a.status == "UNKNOWN" for a in store.attempts(run_id))
        ):
            raise ApplyReviewRejected("APPLY_REVIEW_SOURCE_REQUIRES_ATTENTION")
        project_id = content_hash(str(project))
        if store.read_session(run.session_id).project_id != project_id:
            raise ApplyReviewRejected("APPLY_REVIEW_PROJECT_MISMATCH")
        root = control / "runs" / run_id
        snapshot, changes, final = read_frozen_export(root)
        if snapshot.source_root_ref != str(project):
            raise ApplyReviewRejected("APPLY_REVIEW_PROJECT_MISMATCH")
        inventory = PathInventory()
        try:
            for change in changes.changes:
                inventory.register(change.path, False)
        except WorkspaceError:
            raise ApplyReviewRejected("APPLY_REVIEW_CHANGE_PATH_COLLISION") from None
        source = source_evidence(
            store,
            run_id,
            CandidateReview(
                fixture_id="APPLY_REVIEW",
                fixture_version="read-only-v1",
                snapshot_id=snapshot.snapshot_id,
                policy_hash=content_hash("apply-review-v1"),
                baseline_manifest_hash=snapshot.manifest_hash,
                changeset_hash=changes.changeset_hash,
                final_manifest_hash=manifest_hash([entry.model_dump() for entry in final]),
                changed_paths=[change.path for change in changes.changes],
                files=final,
                total_bytes=sum(entry.size for entry in final),
            ),
        )
        entries = []
        originals = {entry.path: entry for entry in snapshot.files}
        with (
            EvaluationDirectory(root / "snapshot/blobs") as old_blobs,
            EvaluationDirectory(root / "changes/blobs") as new_blobs,
            ExitStack() as opened_project,
        ):
            reader: ProjectReader | WindowsProjectReader = (
                native
                if native is not None
                else ProjectReader(opened_project.enter_context(EvaluationDirectory(project)))
            )
            for change in sorted(changes.changes, key=lambda item: item.path):
                old = originals.get(change.path)
                if old:
                    text_blob(old_blobs, old.content_hash, old.size)
                after = (
                    text_blob(new_blobs, change.new_hash, change.size) if change.new_hash else b""
                )
                if change.newline != _newline(after):
                    raise ApplyReviewRejected("APPLY_REVIEW_NEWLINE_MISMATCH")
                if (
                    old is not None
                    and change.operation == "update"
                    and old.executable != change.executable
                    or native is not None
                    and (change.executable or old is not None and old.executable)
                ):
                    raise ApplyReviewRejected("APPLY_REVIEW_MODE_CHANGE_UNSUPPORTED")
                try:
                    current_hash, size, executable = reader.read(change.path)
                except OSError:
                    raise ApplyReviewRejected("APPLY_REVIEW_TARGET_PATH_UNAVAILABLE") from None
                baseline_mode = old.executable if old else None
                result_mode = change.executable if change.new_hash is not None else None
                conflict = None
                if (current_hash, executable) == (change.new_hash, result_mode):
                    status = "ALREADY_RESULT_AT_REVIEW"
                elif (current_hash, executable) == (change.old_hash, baseline_mode):
                    status = "BASELINE_MATCH_AT_REVIEW"
                else:
                    status = "CONFLICT"
                    conflict = (
                        "MODE_CHANGED"
                        if current_hash in {change.old_hash, change.new_hash}
                        else "CONTENT_CHANGED"
                    )
                entries.append(
                    ApplyReviewEntry.model_validate(
                        dict(
                            path=change.path,
                            operation=change.operation,
                            old_hash=change.old_hash,
                            new_hash=change.new_hash,
                            current_hash=current_hash,
                            current_size=size,
                            current_executable=executable,
                            current_mode=reader.modes.get(change.path)
                            if isinstance(reader, ProjectReader)
                            else None,
                            result_executable=result_mode,
                            status=status,
                            conflict_code=conflict,
                        )
                    )
                )
            if native is not None:
                project_identity = native.identity_hash()
            else:
                # A replaced project root cannot silently redirect the final observation.
                with EvaluationDirectory(project) as current:
                    assert current.descriptor is not None
                    if identity(os.fstat(reader.root)) != identity(os.fstat(current.descriptor)):
                        raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")
                project_identity = content_hash(json.dumps(identity(os.fstat(reader.root))))
        return ApplyReview(
            run_id=run_id,
            project_id=project_id,
            project_identity_hash=project_identity,
            observed_at=utc_now(),
            status="CONFLICT"
            if any(e.status == "CONFLICT" for e in entries)
            else "REVIEWED_NOT_AUTHORIZED"
            if entries
            else "NO_CHANGES",
            source_evidence_hash=source.evidence_hash,
            snapshot_id=snapshot.snapshot_id,
            baseline_manifest_hash=snapshot.manifest_hash,
            changeset_hash=changes.changeset_hash,
            entries=entries,
        )


async def review_in_worker(state_dir: Path, run_id: str, project: Path) -> ApplyReview:
    try:
        state_dir, project = await asyncio.to_thread(
            lambda: (state_dir.absolute(), project.absolute())
        )
        result = await BoundedProcess(sys.executable).call(
            [
                "-I",
                "-m",
                "coding_harness.applying.review",
                str(state_dir),
                run_id,
                str(project),
            ],
            timeout_seconds=TIMEOUT_SECONDS,
            limit=OUTPUT_LIMIT,
        )
        if result.truncated or result.stderr:
            raise ApplyReviewRejected("APPLY_REVIEW_WORKER_UNAVAILABLE")
        payload = json.loads(result.stdout)
        if result.returncode:
            code = payload.get("error_code")
            if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code):
                raise ApplyReviewRejected(code)
            raise ApplyReviewRejected("APPLY_REVIEW_WORKER_UNAVAILABLE")
        review = ApplyReview.model_validate_json(json.dumps(payload["review"]))
        if review.run_id != run_id or payload["review_hash"] != review.review_hash:
            raise ApplyReviewRejected("APPLY_REVIEW_WORKER_BINDING_MISMATCH")
        expected_project = content_hash(str(project))
        if os.name == "nt":
            expected_project, project_identity = await asyncio.to_thread(
                windows_review_binding, state_dir, project
            )
            if review.project_identity_hash != project_identity:
                raise ApplyReviewRejected("APPLY_REVIEW_WORKER_BINDING_MISMATCH")
        if review.project_id != expected_project:
            raise ApplyReviewRejected("APPLY_REVIEW_WORKER_BINDING_MISMATCH")
        return review
    except ApplyReviewRejected:
        raise
    except Exception:
        raise ApplyReviewRejected("APPLY_REVIEW_WORKER_UNAVAILABLE") from None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("state_dir", type=Path)
    parser.add_argument("run_id")
    parser.add_argument("project", type=Path)
    args = parser.parse_args()
    try:
        review = inspect_apply(args.state_dir, args.run_id, args.project)
        payload = json.dumps(
            {"review": review.model_dump(mode="json"), "review_hash": review.review_hash},
            ensure_ascii=True,
        )
        if len(payload.encode()) > OUTPUT_LIMIT:
            raise ApplyReviewRejected("APPLY_REVIEW_OUTPUT_LIMIT")
        print(payload)
        return 0
    except (ApplyReviewRejected, CandidateRejected, FrozenExportRejected) as exc:
        code = str(exc)
    except KeyError:
        code = "SOURCE_RUN_NOT_FOUND"
    except Exception:
        code = "APPLY_REVIEW_INPUT_UNAVAILABLE"
    print(json.dumps({"status": "REVIEW_REJECTED", "error_code": code}))
    return 7


if __name__ == "__main__":
    raise SystemExit(main())
