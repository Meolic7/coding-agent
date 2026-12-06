"""Fixed control-plane jobs in a killable process; never imports target project modules."""

import argparse
import json
import sys
from pathlib import Path

from coding_harness.contracts.checkpoint import (
    CheckpointSnapshot,
    CheckpointSource,
    WorkspaceCheckpointSource,
)
from coding_harness.contracts.types import content_hash
from coding_harness.contracts.workspace import WorkspaceSnapshot
from coding_harness.runtime.docker_client import BoundedProcess
from coding_harness.runtime.frozen_export import diff_receipt, frozen_export_receipt
from coding_harness.runtime.workspaces import (
    WorkspaceError,
    blocked_changeset,
    create_snapshot,
    export_archive,
    snapshot_archive,
    write_snapshot_archive,
)

_OPERATIONS = {
    "snapshot",
    "archive",
    "volume-archive",
    "export",
    "blocked",
    "checkpoint",
    "capture",
    "verify-export",
    "verify-diff",
}
_HEAVY_OPERATIONS = frozenset({"snapshot", "archive", "volume-archive", "export", "capture"})
DEFAULT_JOB_TIMEOUT_SECONDS = 30.0
HEAVY_JOB_TIMEOUT_SECONDS = 180.0


def default_timeout(operation: str) -> float:
    return (
        HEAVY_JOB_TIMEOUT_SECONDS if operation in _HEAVY_OPERATIONS else DEFAULT_JOB_TIMEOUT_SECONDS
    )


async def run_job(
    operation: str, *arguments: Path | str, timeout_seconds: float | None = None
) -> dict[str, object]:
    if operation not in _OPERATIONS:
        raise ValueError("Unsupported workspace job")
    effective_timeout = default_timeout(operation) if timeout_seconds is None else timeout_seconds
    process = BoundedProcess(sys.executable)
    result = await process.call(
        [
            "-I",
            "-m",
            "coding_harness.runtime.workspace_jobs",
            operation,
            *(str(a.absolute()) if isinstance(a, Path) else a for a in arguments),
        ],
        timeout_seconds=effective_timeout,
        limit=8192,
    )
    if operation == "export" and result.returncode and not result.truncated:
        try:
            detail = json.loads(result.stdout)["detail"]
        except (ValueError, KeyError, TypeError):
            detail = None
        if isinstance(detail, str) and detail:
            raise WorkspaceError("WORKSPACE_JOB_FAILED: " + detail[:300])
    if result.returncode or result.truncated:
        raise WorkspaceError("WORKSPACE_JOB_FAILED")
    response = json.loads(result.stdout)
    if not isinstance(response, dict) or response.get("status") != "ok":
        raise WorkspaceError("WORKSPACE_JOB_PROTOCOL_ERROR")
    return response


async def checkpoint_snapshot(
    root: Path,
    source: CheckpointSource,
    *,
    copy_to: Path | None = None,
    expected_hash: str | None = None,
) -> CheckpointSnapshot:
    parameters: list[Path | str] = [
        root,
        source.project_id,
        source.snapshot_id,
        source.manifest_hash,
    ]
    if copy_to is not None:
        if expected_hash is None:
            raise WorkspaceError("WORKSPACE_CHECKPOINT_HASH_REQUIRED")
        parameters.extend((copy_to, expected_hash))
    response = await run_job("checkpoint", *parameters)
    try:
        return CheckpointSnapshot.model_validate(response.get("snapshot"))
    except ValueError:
        raise WorkspaceError("WORKSPACE_CHECKPOINT_PROTOCOL_ERROR") from None


def checkpoint_directory(runs: Path, source: CheckpointSource) -> Path:
    root = runs / source.run_id
    if isinstance(source, WorkspaceCheckpointSource):
        return root / "recovery-workspaces" / source.snapshot_id / "snapshot"
    return root / "snapshot"


def _receipt(snapshot: WorkspaceSnapshot) -> CheckpointSnapshot:
    return CheckpointSnapshot(
        snapshot_id=snapshot.snapshot_id,
        manifest_hash=snapshot.manifest_hash,
        snapshot_hash=content_hash(snapshot.model_dump_json()),
        file_count=len(snapshot.files),
        total_bytes=sum(f.size for f in snapshot.files),
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=sorted(_OPERATIONS))
    parser.add_argument("arguments", nargs="+")
    args = parser.parse_args()
    paths = [Path(value) for value in args.arguments]
    try:
        if args.operation == "snapshot" and len(paths) == 2:
            snapshot = create_snapshot(paths[0], paths[1])
            response: dict[str, object] = {
                "snapshot_id": snapshot.snapshot_id,
                "manifest_hash": snapshot.manifest_hash,
            }
        elif args.operation in {"archive", "volume-archive"} and len(paths) == 2:
            with paths[1].open("xb") as stream:
                write_snapshot_archive(
                    paths[0], stream, for_task_volume=args.operation == "volume-archive"
                )
            paths[1].chmod(0o600)
            response = {"archived": True}
        elif args.operation == "export" and len(paths) == 3:
            with paths[0].open("rb") as stream:
                changes = export_archive(stream, paths[1], paths[2])
            response = {
                "complete": changes.complete,
                "changeset_hash": changes.changeset_hash,
                "reasons": changes.reasons,
            }
        elif args.operation == "blocked" and len(paths) == 3:
            if paths[2].stat().st_size > 4096:
                raise ValueError("Invalid blocked export reason")
            reason = json.loads(paths[2].read_text(encoding="utf-8"))
            if not isinstance(reason, str):
                raise ValueError("Invalid blocked export reason")
            changes = blocked_changeset(paths[0], paths[1], reason)
            response = {
                "complete": False,
                "changeset_hash": changes.changeset_hash,
                "reasons": changes.reasons,
            }
        elif args.operation == "checkpoint" and len(paths) in {4, 6}:
            from coding_harness.runtime.run_setup import validate_snapshot

            project, snapshot_id, manifest = args.arguments[1:4]
            checked = validate_snapshot(
                paths[0],
                project,
                snapshot_id,
                manifest,
                destination=paths[4] if len(paths) == 6 else None,
                expected_snapshot_hash=args.arguments[5] if len(paths) == 6 else None,
            )
            response = {"snapshot": _receipt(checked).model_dump(mode="json")}
        elif args.operation == "capture" and len(paths) == 7:
            from coding_harness.runtime.run_setup import validate_snapshot

            project, baseline_id, manifest, snapshot_id = args.arguments[3:7]
            baseline = validate_snapshot(paths[1], project, baseline_id, manifest)
            with paths[0].open("rb") as stream:
                snapshot = snapshot_archive(stream, baseline, paths[2], snapshot_id)
            response = {"snapshot": _receipt(snapshot).model_dump(mode="json")}
        elif args.operation == "verify-export" and len(paths) == 1:
            response = {"export": frozen_export_receipt(paths[0])}
        elif args.operation == "verify-diff" and len(paths) == 1:
            response = {"diff": diff_receipt(paths[0])}
        else:
            raise ValueError("Invalid job parameters")
        print(json.dumps({"status": "ok", **response}))
        return 0
    except (OSError, ValueError) as exc:
        failure = {"status": "failed", "code": "WORKSPACE_JOB_FAILED"}
        if args.operation == "export":
            failure["detail"] = f"{type(exc).__name__}: {exc}"[:300]
        print(json.dumps(failure))
        return 7


if __name__ == "__main__":
    raise SystemExit(main())
