from coding_harness.contracts.types import Decision, PolicyContext, ProposedAction

_READ = {"list_files", "read_file", "search"}
_WRITE = {"edit_file", "run_command"}


class WorkspacePolicy:
    def evaluate(self, action: ProposedAction, context: PolicyContext) -> Decision:
        allowed = action.tool_name in _READ or (
            context.profile == "workspace" and action.tool_name in _WRITE
        )
        return Decision(
            effect="ALLOW" if allowed else "DENY",
            reason_code="WORKSPACE_AUTHORIZED" if allowed else "CAPABILITY_NOT_ALLOWED",
            policy_revision=context.revision,
            action_hash=action.arguments_hash,
        )
