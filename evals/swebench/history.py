"""Read only pinned, raw development trajectories for hypothesis generation."""

import hashlib
import json
import re
import runpy
from contextlib import closing
from functools import cache
from pathlib import Path

from coding_harness.state.sqlite import SQLiteStore

HERE = Path(__file__).resolve().parent
_PREFIX = (
    "Please fix the following issue in the repository and make the changes needed for testing.\n\n"
)
_GRADES = {"resolved", "unresolved", "empty"}


@cache
def _analyzer():
    # Resolve the repository's analyzer even when launched from a different cwd.
    # Never import Python modules shipped with an experiment directory.
    return runpy.run_path(str(HERE.parents[1] / "scripts/analyze_trajectories.py"))["analyze_run"]


def metrics(db: Path, run_id: str, grade: str) -> dict:
    """Caller supplies an independently checked outcome, not the solver's own status."""
    if grade not in _GRADES or not re.fullmatch(r"run_[0-9a-f]{32}", run_id):
        raise ValueError("Expected a graded solver run")
    with closing(SQLiteStore.read_only(db)) as store:
        run = store.read_run(run_id)
        ledger = store.model_requests(run_id)
        if (
            run.run_id != run_id
            or run.purpose != "agent"
            or run.execution_mode != "docker"
            or run.parent_run_id
            or run.inherit_session_history
        ):
            raise ValueError("Not an independent Docker solver run")
        complete = (
            bool(ledger)
            and len(ledger) == run.model_turns
            and all(
                r.status != "RESERVED"
                and r.usage
                and r.usage.source == "provider"
                and r.usage.input_tokens is not None
                and r.usage.output_tokens is not None
                for r in ledger
            )
        )
    row = _analyzer()(db, run_id, grade=grade)
    # Omit arbitrary labels, tool/server names, diagnostic strings and error payloads.
    clean = {k: v for k, v in row.items() if isinstance(v, (int, float)) or v is None}
    stop = row["stop_reason"]
    clean.update(
        run_id=run_id,
        grade=grade,
        status=row["status"],
        attribution=row["attribution"],
        stop_reason=stop if re.fullmatch(r"[A-Z_]{1,64}", stop) else "UNKNOWN",
        complete_usage=complete,
    )
    return clean


def _read(path: Path):
    return json.loads(path.read_bytes())


def _lite_pins():
    return {
        case["instance_id"]: case["task_sha256"]
        for name in ("lite-pi-harness-10", "lite-new-ten-pair", "lite-fresh-eight-pi")
        for case in _read(HERE / f"{name}.json")["cases"]
    }


def _verify_export(arm, iid, raw, db, expected, held_out):
    rid, grade = raw["run_id"], raw["result"]
    if (
        raw["variant"] != "raw"
        or raw["instance_id"] != iid
        or not re.fullmatch(r"run_[0-9a-f]{32}", rid)
        or raw["resolved"] is not (grade == "resolved")
    ):
        raise ValueError("Inconsistent historical solver or grade")
    with closing(SQLiteStore.read_only(db)) as store:
        run = store.read_run(rid)
        task = run.task_text
        issue = task.removeprefix(_PREFIX).strip()
        if (
            hashlib.sha256(task.encode()).hexdigest() != expected
            or hashlib.sha256(issue.encode()).hexdigest() in held_out
        ):
            raise ValueError("Unexpected or reserved task in history")
        exports = [e.payload for e in store.events(rid) if e.kind == "workspace.exported"]
    changes = db.parent / "runs" / rid / "changes"
    manifest = _read(changes / "changes.json")
    patch = (changes / "changes.patch").read_bytes()
    if (
        len(exports) != 1
        or exports[0]["complete"] is not True
        or exports[0]["changeset_hash"] != manifest["changeset_hash"]
        or manifest["complete"] is not True
        or manifest["diff_truncated"] is not False
        or bool(manifest["changes"]) != bool(patch)
        or (grade == "empty") != (not patch)
        or hashlib.sha256(patch).hexdigest() != raw["patch_sha256"]
    ):
        raise ValueError("Historical patch differs from solver export")
    if not patch:
        return True
    reports = list((arm / "logs/run_evaluation").glob(f"*/*-raw/{iid}/report.json"))
    if not reports:
        return False
    if len(reports) != 1:
        raise ValueError("Ambiguous raw grading reports")
    report = _read(reports[0])[iid]
    if (
        report.get("infra_failure")
        or report.get("patch_successfully_applied") is not True
        or not isinstance(report.get("resolved"), bool)
    ):
        return False
    if (
        report["resolved"] is not raw["resolved"]
        or reports[0].with_name("patch.diff").read_bytes() != patch
    ):
        raise ValueError("Historical raw grade does not match the independent grader")
    return True


def load_history(arm: Path, *, suite: Path) -> list[dict]:
    """Read legacy runs/<id>/state with raw summary and matching SWE-bench grader logs.

    These observations are not paired evidence and cannot promote a strategy.
    """
    pins = _read(suite)
    allowed = _lite_pins() | {iid: c["issue_sha256"] for iid, c in pins["dev"].items()}
    held_out = {c["issue_sha256"] for c in pins["holdout"].values()}
    if (arm / "arm.json").is_file():
        raise ValueError("Use the paired evaluator for modern arms, not historical summaries")
    summary = _read(arm / "summary.json")
    if not isinstance(summary, dict) or any(
        iid in pins["holdout"] or iid not in allowed or not re.fullmatch(r"[a-z0-9_-]+", iid)
        for iid in summary
    ):
        raise ValueError("History must contain only pinned Lite or development tasks")
    rows = []
    seen = set()
    for iid, entry in sorted(summary.items()):
        if not isinstance(entry, dict):
            raise ValueError("Malformed history entry")
        raw = entry.get("raw")
        if not isinstance(raw, dict) or raw.get("result") not in _GRADES:
            continue
        db = arm / "runs" / iid / "state/state.sqlite3"
        if not _verify_export(arm, iid, raw, db, allowed[iid], held_out):
            continue
        if raw["run_id"] in seen:
            raise ValueError("Reused run ID in history")
        seen.add(raw["run_id"])
        row = metrics(db, raw["run_id"], raw["result"])
        if row["complete_usage"]:
            rows.append(row)
    return rows
