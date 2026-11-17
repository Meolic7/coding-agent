"""Generic operation approvals. No host apply, execution, prompting or automatic yes."""

from collections.abc import Callable
from datetime import datetime, timedelta

from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import (
    Approval,
    ApprovalBinding,
    ApprovalGate,
    Decision,
    ProposedAction,
    action_hash,
    utc_now,
)


class ApprovalService:
    def __init__(self, store: StateStore, clock: Callable[[], datetime] = utc_now) -> None:
        self.store, self.clock = store, clock

    @staticmethod
    def validate(action: ProposedAction, decision: Decision, binding: ApprovalBinding) -> None:
        if decision.effect != "ASK":
            raise ApprovalRejected(
                "POLICY_DENIED" if decision.effect == "DENY" else "APPROVAL_NOT_REQUIRED"
            )
        if (
            action_hash(action.tool_name, action.arguments) != action.arguments_hash
            or decision.action_hash != action.arguments_hash
            or binding.arguments_hash != action.arguments_hash
            or decision.policy_revision != binding.policy_revision
        ):
            raise ApprovalRejected("APPROVAL_BINDING_MISMATCH")

    def request(
        self,
        action: ProposedAction,
        decision: Decision,
        binding: ApprovalBinding,
        *,
        ttl_seconds: int = 900,
    ) -> ApprovalGate:
        approval = self.new_request(action, decision, binding, ttl_seconds=ttl_seconds)
        return self._gate(self.store.create_approval(approval), approval.created_at)

    def new_request(
        self,
        action: ProposedAction,
        decision: Decision,
        binding: ApprovalBinding,
        *,
        ttl_seconds: int = 900,
    ) -> Approval:
        """Construct a request for the controller to checkpoint atomically with its run."""
        self.validate(action, decision, binding)
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400:
            raise ValueError("Approval TTL must be between 1 second and 1 day")
        now = self.clock()
        return Approval(
            **binding.model_dump(),
            action=action,
            created_at=now,
            expires_at=now + timedelta(seconds=ttl_seconds),
        )

    @staticmethod
    def _gate(approval: Approval, now: datetime) -> ApprovalGate:
        status = (
            "CONSUMED"
            if approval.consumed_at is not None
            else "EXPIRED"
            if now >= approval.expires_at
            else "WAITING_APPROVAL"
            if approval.decision == "PENDING"
            else approval.decision
        )
        return ApprovalGate.model_validate({"status": status, "approval": approval})

    def list(self, run_id: str) -> list[ApprovalGate]:
        now = self.clock()
        return [self._gate(approval, now) for approval in self.store.approvals(run_id)]

    def decide(self, run_id: str, approval_id: str, approved: bool) -> Approval:
        return self.store.decide_approval(run_id, approval_id, approved, self.clock())

    def consume(
        self, action: ProposedAction, decision: Decision, binding: ApprovalBinding
    ) -> Approval:
        self.validate(action, decision, binding)
        # Select the durable record by the operation, never by a model-provided approval ID.
        return self.store.consume_approval(binding, self.clock())
