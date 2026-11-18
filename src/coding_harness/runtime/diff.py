"""Inspect a committed change set using only its local control artifacts."""

import hashlib
import re
from contextlib import closing
from pathlib import Path
from typing import Literal

from coding_harness.contracts.types import Contract, content_hash
from coding_harness.contracts.workspace import ChangeSet, WorkspaceLimits
from coding_harness.evaluation.candidates import CandidateRejected
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.workspace_jobs import run_job
from coding_harness.state.sqlite import SQLiteStore


class DiffRejected(ValueError):
    """Fixed diagnostics for rendered exports."""


class RunDiff(Contract):
    run_id: str
    status: Literal["FROZEN_DIFF", "INCOMPLETE_DIFF"]
    changeset: ChangeSet
    patch: str


async def read_run_diff(state_dir: Path, run_id: str) -> RunDiff:
    if re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None:
        raise DiffRejected("RUN_ID_INVALID")
    database = state_dir / "state.sqlite3"
    if not database.is_file():
        raise KeyError(run_id)
    with closing(SQLiteStore.read_only(database)) as store:
        run = store.read_run(run_id)
        if run.run_id != run_id:
            raise DiffRejected("DIFF_HISTORY_INVALID")
        if run.execution_mode != "docker":
            raise DiffRejected("DIFF_NOT_DOCKER")
        events = store.events(run_id)
    exported = [event for event in events if event.kind == "workspace.exported"]
    if not exported:
        raise DiffRejected("DIFF_NOT_EXPORTED")
    prepared = [event for event in events if event.kind == "workspace.prepared"]
    if len(exported) != 1 or len(prepared) != 1 or prepared[0].seq >= exported[0].seq:
        raise DiffRejected("DIFF_HISTORY_INVALID")
    root = state_dir / "runs" / run_id
    try:
        with EvaluationDirectory(root / "changes") as directory:
            changes = ChangeSet.model_validate(directory.read_json("changes.json", 8 << 20))
            patch = directory.read_relative("changes.patch", WorkspaceLimits().max_diff_bytes)
        receipt = (await run_job("verify-diff", root)).get("diff")
    except TimeoutError:
        raise DiffRejected("DIFF_VERIFY_TIMEOUT") from None
    except CandidateRejected as exc:
        code = (
            "DIFF_SECURE_READ_UNSUPPORTED"
            if str(exc) == "EVALUATION_SECURE_READ_UNSUPPORTED"
            else "DIFF_ARTIFACT_INVALID"
        )
        raise DiffRejected(code) from None
    except (OSError, ValueError):
        raise DiffRejected("DIFF_ARTIFACT_INVALID") from None

    prepared_data, exported_data = prepared[0].payload, exported[0].payload
    if (
        receipt
        != {
            "snapshot_id": prepared_data.get("snapshot_id"),
            "manifest_hash": prepared_data.get("manifest_hash"),
            "changes_manifest_hash": content_hash(changes.model_dump_json()),
            "patch_hash": hashlib.sha256(patch).hexdigest(),
        }
        or changes.changeset_hash != exported_data.get("changeset_hash")
        or changes.complete is not exported_data.get("complete")
        or changes.reasons != exported_data.get("reasons")
    ):
        raise DiffRejected("DIFF_AUDIT_MISMATCH")
    return RunDiff(
        run_id=run_id,
        status="FROZEN_DIFF" if changes.complete else "INCOMPLETE_DIFF",
        changeset=changes,
        patch=patch.decode("utf-8"),
    )
