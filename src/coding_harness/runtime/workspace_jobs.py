"""Fixed control-plane jobs in a killable process; never imports target project modules."""

import argparse
import json
import sys
from pathlib import Path

from coding_harness.runtime.docker_client import BoundedProcess
from coding_harness.runtime.workspaces import (
    WorkspaceError,
    blocked_changeset,
    create_snapshot,
    export_archive,
    write_snapshot_archive,
)


async def run_job(operation: str, *paths: Path, timeout_seconds: float = 30) -> dict[str, object]:
    if operation not in {"snapshot", "archive", "export", "blocked"}:
        raise ValueError("Unsupported workspace job")
    process = BoundedProcess(sys.executable)
    result = await process.call(
        [
            "-I",
            "-m",
            "coding_harness.runtime.workspace_jobs",
            operation,
            *(str(path.absolute()) for path in paths),
        ],
        timeout_seconds=timeout_seconds,
        limit=8192,
    )
    if result.returncode or result.truncated:
        raise WorkspaceError("WORKSPACE_JOB_FAILED")
    response = json.loads(result.stdout)
    if not isinstance(response, dict) or response.get("status") != "ok":
        raise WorkspaceError("WORKSPACE_JOB_PROTOCOL_ERROR")
    return response


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["snapshot", "archive", "export", "blocked"])
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        if args.operation == "snapshot" and len(args.paths) == 2:
            snapshot = create_snapshot(*args.paths)
            response: dict[str, object] = {
                "snapshot_id": snapshot.snapshot_id,
                "manifest_hash": snapshot.manifest_hash,
            }
        elif args.operation == "archive" and len(args.paths) == 2:
            with args.paths[1].open("xb") as stream:
                write_snapshot_archive(args.paths[0], stream)
            args.paths[1].chmod(0o600)
            response = {"archived": True}
        elif args.operation == "export" and len(args.paths) == 3:
            with args.paths[0].open("rb") as stream:
                changes = export_archive(stream, args.paths[1], args.paths[2])
            response = {
                "complete": changes.complete,
                "changeset_hash": changes.changeset_hash,
                "reasons": changes.reasons,
            }
        elif args.operation == "blocked" and len(args.paths) == 3:
            if args.paths[2].stat().st_size > 4096:
                raise ValueError("Invalid blocked export reason")
            reason = json.loads(args.paths[2].read_text(encoding="utf-8"))
            if not isinstance(reason, str):
                raise ValueError("Invalid blocked export reason")
            changes = blocked_changeset(args.paths[0], args.paths[1], reason)
            response = {
                "complete": False,
                "changeset_hash": changes.changeset_hash,
                "reasons": changes.reasons,
            }
        else:
            raise ValueError("Invalid job parameters")
        print(json.dumps({"status": "ok", **response}))
        return 0
    except (OSError, ValueError):
        print(json.dumps({"status": "failed", "code": "WORKSPACE_JOB_FAILED"}))
        return 7


if __name__ == "__main__":
    raise SystemExit(main())
