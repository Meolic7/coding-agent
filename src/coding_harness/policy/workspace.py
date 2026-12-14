from collections.abc import Callable

from coding_harness.contracts.types import Decision, PolicyContext, ProposedAction

_READ = {
    "list_files",
    "read_file",
    "read_ptc",
    "search",
    "repo_map",
    "diagnostics",
    "workspace_diff",
}
_WRITE = {
    "edit_file",
    "run_command",
    "background_process",
    "delegate_task",
    "apply_subagent_patch",
    "browser",
    "view_image",
}


class WorkspacePolicy:
    def __init__(
        self,
        *,
        ask_writes: bool = False,
        plan_only: bool = False,
        external_read_only: Callable[[str], bool] | None = None,
    ) -> None:
        self.external_read_only = external_read_only
        self.plan_only = plan_only
        self.ask_writes = ask_writes

    def evaluate(self, action: ProposedAction, context: PolicyContext) -> Decision:
        if action.tool_name == "delegate_task" and action.arguments.get("role") == "researcher":
            return Decision(
                effect="ALLOW",
                reason_code="WORKSPACE_AUTHORIZED",
                action_hash=action.arguments_hash,
                policy_revision=context.revision,
            )
        if self.external_read_only and (
            action.tool_name == "search_tools" or action.tool_name.startswith("mcp__")
        ):
            read = self.external_read_only(action.tool_name)
            blocked = not read and (
                context.profile == "readonly"
                or self.plan_only
                or context.revision == "plan-only-v1"
            )
            ask = not read and self.ask_writes and not blocked
            return Decision(
                effect="DENY" if blocked else "ASK" if ask else "ALLOW",
                reason_code="PLAN_MODE_READONLY"
                if blocked
                else "WORKSPACE_WRITE_REVIEW"
                if ask
                else "WORKSPACE_AUTHORIZED",
                policy_revision=context.revision,
                action_hash=action.arguments_hash,
            )
        # This request has its own interactive approval, never a host-write approval.
        dependency = action.tool_name == "request_dependency"
        if (self.plan_only or context.revision == "plan-only-v1") and (
            action.tool_name in _WRITE or dependency
        ):
            return Decision(
                effect="DENY",
                reason_code="PLAN_MODE_READONLY",
                action_hash=action.arguments_hash,
                policy_revision=context.revision,
            )
        allowed = action.tool_name in _READ or (
            context.profile == "workspace"
            and (
                dependency
                or action.tool_name in _WRITE
                or action.tool_name in {"investigate", "update_plan"}
            )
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
