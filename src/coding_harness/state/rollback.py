"""Atomically store independent rollback plans, approvals and audit; never dispatch files."""

import json
import re
from collections.abc import Callable
from datetime import datetime

from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.rollback import (
    ROLLBACK_POLICY,
    RollbackOperation,
    RollbackOperationView,
    RollbackPlan,
)
from coding_harness.contracts.types import Approval, Decision, new_id, utc_now
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.sqlite import SQLiteStore


class RollbackRejected(ValueError):
    """Fixed rollback diagnostics only."""


class RollbackOperations:
    def __init__(self, store: SQLiteStore, clock: Callable[[], datetime] = utc_now) -> None:
        self.store, self.clock = store, clock

    def prepare(self, plan: RollbackPlan, *, ttl_seconds: int = 900) -> RollbackOperationView:
        plan = RollbackPlan.model_validate_json(plan.model_dump_json())
        if len(plan.model_dump_json().encode()) > 1024 * 1024:
            raise RollbackRejected("ROLLBACK_PLAN_SIZE_LIMIT")
        with self.store.transaction():
            source, journal, control_hash = ApplyOperations(self.store).evidence(
                plan.source.operation_id
            )
            if source != plan.source or control_hash != plan.review.control_evidence_hash:
                raise RollbackRejected("ROLLBACK_SOURCE_CHANGED_BEFORE_PREPARATION")
            for index, entry in enumerate(plan.review.entries):
                record = journal[index] if index < len(journal) else None
                if entry.journal_state != (record.state if record else "NOT_DISPATCHED") or (
                    record
                    and record.parent_identity_hash is not None
                    and entry.parent_identity_hash != record.parent_identity_hash
                ):
                    raise RollbackRejected("ROLLBACK_REVIEW_JOURNAL_MISMATCH")
            operation = RollbackOperation(
                rollback_id=new_id("rollback"),
                plan=plan,
                approval_id=new_id("approval"),
                created_at=self.clock(),
            )
            decision = Decision(
                effect="ASK",
                reason_code="HOST_ROLLBACK_REQUIRES_USER",
                policy_revision=ROLLBACK_POLICY,
                action_hash=operation.action.arguments_hash,
            )
            requested = ApprovalService(self.store, self.clock).new_request(
                operation.action, decision, operation.binding, ttl_seconds=ttl_seconds
            )
            approval = requested.model_copy(update={"approval_id": operation.approval_id})
            self.store.db.execute(
                "INSERT INTO rollback_operations VALUES(?, ?, ?, ?, ?, ?)",
                (
                    operation.rollback_id,
                    source.operation_id,
                    source.plan.source_run_id,
                    source.plan.project_id,
                    plan.plan_hash,
                    operation.model_dump_json(),
                ),
            )
            self.store._create_approval(approval)
            self.store.db.execute(
                "INSERT INTO rollback_events VALUES(?, 1, 'rollback.prepared', ?)",
                (
                    operation.rollback_id,
                    json.dumps({"identity_hash": operation.identity_hash}, sort_keys=True),
                ),
            )
            self.store._event(
                source.plan.source_run_id,
                "rollback.prepared",
                {
                    "rollback_id": operation.rollback_id,
                    "source_apply_id": source.operation_id,
                    "plan_hash": plan.plan_hash,
                    "approval_id": operation.approval_id,
                },
            )
            return self.view(operation.rollback_id)

    def record(self, rollback_id: str) -> RollbackOperation:
        with self.store.snapshot():
            if re.fullmatch(r"rollback_[a-f0-9]{32}", rollback_id) is None:
                raise RollbackRejected("ROLLBACK_OPERATION_ID_INVALID")
            if self.store._schema_versions()[-1] < 7:
                raise KeyError(rollback_id)
            row = self.store.db.execute(
                "SELECT source_apply_id, source_run_id, project_id, plan_hash, data "
                "FROM rollback_operations WHERE rollback_id=?",
                (rollback_id,),
            ).fetchone()
            if row is None:
                raise KeyError(rollback_id)
            operation = RollbackOperation.model_validate_json(row[4])
            source = operation.plan.source
            events = self.store.db.execute(
                "SELECT seq, kind, data FROM rollback_events WHERE rollback_id=? ORDER BY seq",
                (rollback_id,),
            ).fetchall()
            if (
                operation.rollback_id != rollback_id
                or row[:4]
                != (
                    source.operation_id,
                    source.plan.source_run_id,
                    source.plan.project_id,
                    operation.plan.plan_hash,
                )
                or events
                != [
                    (
                        1,
                        "rollback.prepared",
                        json.dumps({"identity_hash": operation.identity_hash}, sort_keys=True),
                    )
                ]
            ):
                raise RollbackRejected("ROLLBACK_OPERATION_AUDIT_MISMATCH")
            self._approval(operation)
            return operation

    def _approval(self, operation: RollbackOperation) -> Approval:
        row = self.store.db.execute(
            "SELECT data FROM approvals WHERE approval_id=?", (operation.approval_id,)
        ).fetchone()
        if row is None:
            raise RollbackRejected("ROLLBACK_APPROVAL_MISSING")
        approval = Approval.model_validate_json(row[0])
        if (
            approval.approval_id != operation.approval_id
            or approval.binding != operation.binding
            or approval.action != operation.action
        ):
            raise ApprovalRejected("APPROVAL_BINDING_MISMATCH")
        return approval

    def view(self, rollback_id: str) -> RollbackOperationView:
        with self.store.snapshot():
            operation = self.record(rollback_id)
            gate = ApprovalService._gate(self._approval(operation), self.clock())
            return RollbackOperationView.model_validate(
                {
                    "operation": operation,
                    "approval": gate,
                    "status": {
                        "WAITING_APPROVAL": "WAITING_APPROVAL",
                        "APPROVED": "APPROVED_NOT_ROLLED_BACK",
                        "DENIED": "DENIED_NOT_ROLLED_BACK",
                        "EXPIRED": "EXPIRED",
                        "CONSUMED": "CONSUMED_REQUIRES_ATTENTION",
                    }[gate.status],
                }
            )
