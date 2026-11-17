"""Atomic immutable ApplyOperation/approval preparation, independently of source run state."""

import json
import re
from collections.abc import Callable
from datetime import datetime

from coding_harness.contracts.apply_operation import (
    APPLY_POLICY,
    ApplyOperation,
    ApplyOperationView,
    ApplyPlan,
)
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.types import Approval, Decision, RunStatus, new_id, utc_now
from coding_harness.evaluation.sources import source_evidence
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.sqlite import SQLiteStore


class ApplyOperationRejected(ValueError):
    """Fixed operation diagnostics only."""


class ApplyOperations:
    def __init__(self, store: SQLiteStore, clock: Callable[[], datetime] = utc_now) -> None:
        self.store, self.clock = store, clock

    def prepare(self, plan: ApplyPlan, *, ttl_seconds: int = 900) -> ApplyOperationView:
        plan = ApplyPlan.model_validate_json(plan.model_dump_json())
        if len(plan.model_dump_json().encode()) > 1024 * 1024:
            raise ApplyOperationRejected("APPLY_PLAN_SIZE_LIMIT")
        with self.store.transaction():
            run = self.store.read_run(plan.source_run_id)
            if (
                run.status not in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.BUDGET_EXCEEDED}
                or run.cancel_requested
                or run.cleanup_status == "INCOMPLETE"
                or self.store.read_session(run.session_id).project_id != plan.project_id
                or any(
                    a.result is None or a.status == "UNKNOWN"
                    for a in self.store.attempts(run.run_id)
                )
                or source_evidence(self.store, run.run_id, plan).evidence_hash
                != plan.source_evidence_hash
            ):
                raise ApplyOperationRejected("APPLY_SOURCE_CHANGED_BEFORE_PREPARATION")
            operation = ApplyOperation(
                operation_id=new_id("apply"),
                plan=plan,
                approval_id=new_id("approval"),
                created_at=self.clock(),
            )
            decision = Decision(
                effect="ASK",
                reason_code="HOST_WRITE_REQUIRES_USER",
                policy_revision=APPLY_POLICY,
                action_hash=operation.action.arguments_hash,
            )
            requested = ApprovalService(self.store, self.clock).new_request(
                operation.action, decision, operation.binding, ttl_seconds=ttl_seconds
            )
            approval = requested.model_copy(update={"approval_id": operation.approval_id})
            self.store.db.execute(
                "INSERT INTO apply_operations VALUES(?, ?, ?, ?, ?)",
                (
                    operation.operation_id,
                    plan.source_run_id,
                    plan.project_id,
                    plan.plan_hash,
                    operation.model_dump_json(),
                ),
            )
            self.store._create_approval(approval)
            self.store.db.execute(
                "INSERT INTO apply_events VALUES(?, 1, 'operation.prepared', ?)",
                (
                    operation.operation_id,
                    json.dumps({"identity_hash": operation.identity_hash}, sort_keys=True),
                ),
            )
            self.store._event(
                run.run_id,
                "apply.prepared",
                {
                    "operation_id": operation.operation_id,
                    "plan_hash": plan.plan_hash,
                    "approval_id": operation.approval_id,
                },
            )
            return self.view(operation.operation_id)

    def record(self, operation_id: str) -> ApplyOperation:
        if re.fullmatch(r"apply_[a-f0-9]{32}", operation_id) is None:
            raise ApplyOperationRejected("APPLY_OPERATION_ID_INVALID")
        if self.store._schema_versions()[-1] < 6:
            raise KeyError(operation_id)
        row = self.store.db.execute(
            "SELECT source_run_id, project_id, plan_hash, data FROM apply_operations "
            "WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        if row is None:
            raise KeyError(operation_id)
        operation = ApplyOperation.model_validate_json(row[3])
        event = self.store.db.execute(
            "SELECT kind, data FROM apply_events WHERE operation_id=? AND seq=1",
            (operation_id,),
        ).fetchone()
        if (
            operation.operation_id != operation_id
            or row[:3]
            != (operation.plan.source_run_id, operation.plan.project_id, operation.plan.plan_hash)
            or event
            != (
                "operation.prepared",
                json.dumps({"identity_hash": operation.identity_hash}, sort_keys=True),
            )
        ):
            raise ApplyOperationRejected("APPLY_OPERATION_AUDIT_MISMATCH")
        self.approval(operation)
        return operation

    def approval(self, operation: ApplyOperation) -> Approval:
        row = self.store.db.execute(
            "SELECT data FROM approvals WHERE approval_id=?",
            (operation.approval_id,),
        ).fetchone()
        if row is None:
            raise ApplyOperationRejected("APPLY_APPROVAL_MISSING")
        approval = Approval.model_validate_json(row[0])
        if approval.binding != operation.binding or approval.action != operation.action:
            raise ApprovalRejected("APPROVAL_BINDING_MISMATCH")
        return approval

    def view(self, operation_id: str) -> ApplyOperationView:
        operation = self.record(operation_id)
        gate = ApprovalService._gate(self.approval(operation), self.clock())
        return ApplyOperationView.model_validate(
            {
                "operation": operation,
                "approval": gate,
                "status": {
                    "WAITING_APPROVAL": "WAITING_APPROVAL",
                    "APPROVED": "APPROVED_NOT_APPLIED",
                    "DENIED": "DENIED_NOT_APPLIED",
                    "EXPIRED": "EXPIRED",
                    "CONSUMED": "CONSUMED_REQUIRES_ATTENTION",
                }[gate.status],
            }
        )
