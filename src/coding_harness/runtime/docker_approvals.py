"""Trusted tool approval scope from an already prepared, quiescent Docker workspace."""

from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.types import ApprovalBinding, ProposedAction, RunStatus
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.tools.schema import normalize


class DockerApprovalBinder:
    def __init__(self, workspace: DockerWorkspace) -> None:
        self.workspace = workspace

    async def bind(self, run_id: str, operation_id: str, action: ProposedAction) -> ApprovalBinding:
        if run_id != self.workspace.runner.run_id:
            raise ApprovalRejected("APPROVAL_RUN_MISMATCH")
        run = self.workspace.store.read_run(run_id)
        if (
            run.status != RunStatus.RUNNING
            or normalize(action.tool_name, action.arguments) != action
        ):
            raise ApprovalRejected("APPROVAL_ACTION_NOT_ACTIVE")
        fingerprint, scope_hash = await self.workspace.capture_fingerprint(operation_id)
        return ApprovalBinding(
            run_id=run_id,
            operation_id=operation_id,
            operation=f"tool.{action.tool_name}",
            arguments_hash=action.arguments_hash,
            baseline_hash=fingerprint.manifest_hash,
            artifact_hash=scope_hash,
            policy_revision=run.policy_revision,
        )
