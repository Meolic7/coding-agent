"""Audit an explicit choice about one unresolved rollback intent."""

import argparse
import asyncio
import json
import os
import re
import sys
from contextlib import ExitStack, closing
from pathlib import Path

from coding_harness.applying.native import lock_project
from coding_harness.applying.project import ApplyReviewRejected, identity
from coding_harness.applying.review import open_review_paths
from coding_harness.applying.rollback_recovery import (
    OUTPUT_LIMIT,
    TIMEOUT_SECONDS,
    RollbackRecoveryRejected,
    _inspect_rollback_recovery,
)
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.rollback_recovery import (
    RollbackRecoveryChoice,
    RollbackRecoveryDecision,
)
from coding_harness.contracts.types import content_hash
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.docker_client import BoundedProcess
from coding_harness.state.apply import ApplyOperationRejected
from coding_harness.state.rollback import RollbackRejected
from coding_harness.state.rollback_recovery_decision import (
    RollbackRecoveryDecisionRejected,
    RollbackRecoveryDecisions,
    matches_decision,
)
from coding_harness.state.sqlite import SQLiteStore


def read_rollback_decision(state: Path, rollback_id: str) -> RollbackRecoveryDecision | None:
    if not (state / "state.sqlite3").is_file():
        raise KeyError(rollback_id)
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        return RollbackRecoveryDecisions(store).find(rollback_id)


def record_rollback_decision(
    state: Path, rollback_id: str, project: Path, evidence_hash: str, choice: RollbackRecoveryChoice
) -> RollbackRecoveryDecision:
    if re.fullmatch(r"[a-f0-9]{64}", evidence_hash) is None:
        raise RollbackRecoveryDecisionRejected("ROLLBACK_RECOVERY_DECISION_HASH_INVALID")
    if sys.platform not in {"linux", "win32"}:
        raise RollbackRecoveryDecisionRejected("ROLLBACK_RECOVERY_DECISION_PLATFORM_UNSUPPORTED")
    with open_review_paths(state, project) as (control, canonical, native), ExitStack() as pins:
        if native is None:
            root = pins.enter_context(EvaluationDirectory(canonical))
            assert root.descriptor is not None
            lock_project(root.descriptor)
            root_hash = content_hash(json.dumps(identity(os.fstat(root.descriptor))))
        else:
            root_hash = native.identity_hash()
            try:
                pins.enter_context(native.files.project_lock(root_hash))
            except BlockingIOError:
                raise RollbackRecoveryDecisionRejected("ROLLBACK_PROJECT_LOCK_BUSY") from None
        existing = read_rollback_decision(control, rollback_id)
        if existing is not None:
            if (existing.project_id, existing.project_identity_hash) != (
                content_hash(str(canonical)),
                root_hash,
            ):
                raise RollbackRecoveryDecisionRejected("ROLLBACK_RECOVERY_PROJECT_MISMATCH")
            return matches_decision(existing, evidence_hash, choice)
        review = _inspect_rollback_recovery(control, rollback_id, canonical, native)
        if review.project_identity_hash != root_hash:
            raise RollbackRecoveryDecisionRejected("ROLLBACK_RECOVERY_PROJECT_IDENTITY_CHANGED")
        with closing(SQLiteStore(control / "state.sqlite3")) as store:
            return RollbackRecoveryDecisions(store).record(review, evidence_hash, choice)


async def rollback_decision_in_worker(
    state: Path, rollback_id: str, project: Path, evidence_hash: str, choice: RollbackRecoveryChoice
) -> RollbackRecoveryDecision:
    try:
        state, project = await asyncio.to_thread(lambda: (state.absolute(), project.absolute()))
        result = await BoundedProcess(sys.executable).call(
            [
                "-I",
                "-m",
                "coding_harness.applying.rollback_recovery_decision",
                str(state),
                rollback_id,
                str(project),
                evidence_hash,
                choice.value,
            ],
            timeout_seconds=TIMEOUT_SECONDS,
            limit=OUTPUT_LIMIT,
        )
        if result.truncated or result.stderr:
            raise RollbackRecoveryDecisionRejected("ROLLBACK_RECOVERY_DECISION_WORKER_UNAVAILABLE")
        if result.returncode:
            code = json.loads(result.stdout).get("error_code")
            if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code):
                raise RollbackRecoveryDecisionRejected(code)
            raise RollbackRecoveryDecisionRejected("ROLLBACK_RECOVERY_DECISION_WORKER_UNAVAILABLE")
        decision = RollbackRecoveryDecision.model_validate_json(result.stdout)
        if (decision.rollback_id, decision.decision_evidence_hash, decision.choice) != (
            rollback_id,
            evidence_hash,
            choice,
        ) or decision != await asyncio.to_thread(read_rollback_decision, state, rollback_id):
            raise RollbackRecoveryDecisionRejected(
                "ROLLBACK_RECOVERY_DECISION_WORKER_BINDING_MISMATCH"
            )
        return decision
    except RollbackRecoveryDecisionRejected:
        raise
    except Exception:
        raise RollbackRecoveryDecisionRejected(
            "ROLLBACK_RECOVERY_DECISION_WORKER_UNAVAILABLE"
        ) from None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    parser.add_argument("rollback_id")
    parser.add_argument("project", type=Path)
    parser.add_argument("evidence_hash")
    parser.add_argument("choice", type=RollbackRecoveryChoice)
    args = parser.parse_args()
    try:
        decision = record_rollback_decision(
            args.state, args.rollback_id, args.project, args.evidence_hash, args.choice
        )
        print(json.dumps(decision.model_dump(mode="json")))
        return 0
    except (
        RollbackRecoveryDecisionRejected,
        RollbackRecoveryRejected,
        RollbackRejected,
        ApplyReviewRejected,
        ApplyOperationRejected,
        ApprovalRejected,
    ) as exc:
        code = str(exc)
    except KeyError:
        code = "ROLLBACK_OPERATION_NOT_FOUND"
    except Exception:
        code = "ROLLBACK_RECOVERY_DECISION_INPUT_UNAVAILABLE"
    print(json.dumps({"error_code": code}))
    return 6


if __name__ == "__main__":
    raise SystemExit(main())
