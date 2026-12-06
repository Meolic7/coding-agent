from coding_harness.contracts.types import Decision, PolicyContext, ProposedAction

_READ = {"list_files", "read_file", "search"}
_WRITE = {"edit_file", "run_command"}


class WorkspacePolicy:
    def __init__(self, *, ask_writes: bool = False, plan_only: bool = False) -> None:
        self.plan_only = plan_only
        self.ask_writes = ask_writes

    def evaluate(self, action: ProposedAction, context: PolicyContext) -> Decision:
        if (self.plan_only or context.revision == "plan-only-v1") and action.tool_name in _WRITE:
            return Decision(
                effect="DENY",
                reason_code="PLAN_MODE_READONLY",
                action_hash=action.arguments_hash,
                policy_revision=context.revision,
            )
        allowed = action.tool_name in _READ or (
            context.profile == "workspace"
            and (action.tool_name in _WRITE or action.tool_name in {"investigate", "update_plan"})
        )
        return Decision(
            effect="DENY"
            if not allowed
            else "ASK"
            if self.ask_writes and action.tool_name in _WRITE
            else "ALLOW",
            reason_code="CAPABILITY_NOT_ALLOWED"
            if not allowed
            else "WORKSPACE_WRITE_REVIEW"
            if self.ask_writes and action.tool_name in _WRITE
            else "WORKSPACE_AUTHORIZED",
            policy_revision=context.revision,
            action_hash=action.arguments_hash,
        )
