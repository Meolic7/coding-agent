"""Record an operator's selected observation of an interrupted host apply."""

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
from coding_harness.applying.recovery import (
    TIMEOUT_SECONDS,
    ApplyRecoveryRejected,
    _inspect_recovery,
)
from coding_harness.applying.review import open_review_paths
from coding_harness.contracts.apply_recovery import ApplyRecoveryChoice, ApplyRecoveryDecision
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.types import content_hash
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.docker_client import BoundedProcess
from coding_harness.state.apply import ApplyOperationRejected
from coding_harness.state.apply_recovery import (
    ApplyRecoveryDecisionRejected,
    ApplyRecoveryDecisions,
    matched_decision,
)
from coding_harness.state.sqlite import SQLiteStore

OUTPUT_LIMIT = 65536


def read_decision(state: Path, operation_id: str) -> ApplyRecoveryDecision | None:
    if not (state / "state.sqlite3").is_file():
        raise KeyError(operation_id)
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        return ApplyRecoveryDecisions(store).find(operation_id)


def record_recovery_decision(
    state: Path, operation_id: str, project: Path, evidence_hash: str, choice: ApplyRecoveryChoice
) -> ApplyRecoveryDecision:
    if re.fullmatch(r"[a-f0-9]{64}", evidence_hash) is None:
        raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_DECISION_HASH_INVALID")
    if sys.platform not in {"linux", "win32"}:
        raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_DECISION_PLATFORM_UNSUPPORTED")
    with (
        open_review_paths(state, project) as (control, canonical, native),
        ExitStack() as pins,
    ):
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
                raise ApplyRecoveryDecisionRejected("APPLY_PROJECT_CONTROLLER_ACTIVE") from None

        existing = read_decision(control, operation_id)
        if existing is not None:
            # A retry can retrieve the original decision; later project edits are separate facts.
            if (existing.project_id, existing.project_identity_hash) != (
                content_hash(str(canonical)),
                root_hash,
            ):
                raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_PROJECT_MISMATCH")
            return matched_decision(existing, evidence_hash, choice)
        review = _inspect_recovery(control, operation_id, canonical, native)
        if review.project_identity_hash != root_hash:
            raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_PROJECT_IDENTITY_CHANGED")
        with closing(SQLiteStore(control / "state.sqlite3")) as store:
            return ApplyRecoveryDecisions(store).record(review, evidence_hash, choice)


async def recovery_decision_in_worker(
    state: Path, operation_id: str, project: Path, evidence_hash: str, choice: ApplyRecoveryChoice
) -> ApplyRecoveryDecision:
    try:
        state, project = await asyncio.to_thread(lambda: (state.absolute(), project.absolute()))
        result = await BoundedProcess(sys.executable).call(
            [
                "-I",
                "-m",
                "coding_harness.applying.recovery_decision",
                str(state),
                operation_id,
                str(project),
                evidence_hash,
                choice.value,
            ],
            timeout_seconds=TIMEOUT_SECONDS,
            limit=OUTPUT_LIMIT,
        )
        if result.truncated or result.stderr:
            raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_DECISION_WORKER_UNAVAILABLE")
        if result.returncode:
            code = json.loads(result.stdout).get("error_code")
            if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code):
                raise ApplyRecoveryDecisionRejected(code)
            raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_DECISION_WORKER_UNAVAILABLE")
        decision = ApplyRecoveryDecision.model_validate_json(result.stdout)
        if (decision.operation_id, decision.decision_evidence_hash, decision.choice) != (
            operation_id,
            evidence_hash,
            choice,
        ) or decision != await asyncio.to_thread(read_decision, state, operation_id):
            raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_DECISION_WORKER_BINDING_MISMATCH")
        return decision
    except ApplyRecoveryDecisionRejected:
        raise
    except Exception:
        raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_DECISION_WORKER_UNAVAILABLE") from None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    parser.add_argument("operation_id")
    parser.add_argument("project", type=Path)
    parser.add_argument("evidence_hash")
    parser.add_argument("choice", type=ApplyRecoveryChoice)
    args = parser.parse_args()
    try:
        decision = record_recovery_decision(
            args.state, args.operation_id, args.project, args.evidence_hash, args.choice
        )
        print(json.dumps(decision.model_dump(mode="json")))
        return 0
    except (
        ApplyRecoveryDecisionRejected,
        ApplyRecoveryRejected,
        ApplyOperationRejected,
        ApplyReviewRejected,
        ApprovalRejected,
    ) as exc:
        code = str(exc)
    except KeyError:
        code = "APPLY_OPERATION_NOT_FOUND"
    except Exception:
        code = "APPLY_RECOVERY_DECISION_INPUT_UNAVAILABLE"
    print(json.dumps({"error_code": code}))
    return 6


if __name__ == "__main__":
    raise SystemExit(main())
