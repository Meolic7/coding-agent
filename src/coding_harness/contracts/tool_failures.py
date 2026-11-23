"""Count consecutive tool failures consistently during execution and recovery."""

from dataclasses import dataclass

from pydantic import JsonValue

from coding_harness.contracts.types import ProposedAction, ToolCall, ToolResult


@dataclass
class ToolFailureStreak:
    count: int = 0
    previous_command: tuple[JsonValue, JsonValue, int, str, str] | None = None

    def record(self, action: ToolCall | ProposedAction, result: ToolResult) -> int:
        if (
            action.tool_name == "run_command"
            and result.status == "failed"
            and result.error is None
            and result.exit_code is not None
        ):
            # Distinct probes and changed output give the model new evidence.
            command = (
                action.arguments.get("cwd", "."),
                action.arguments.get("argv"),
                result.exit_code,
                result.stdout_preview,
                result.stderr_preview,
            )
            self.count = self.count + 1 if command == self.previous_command else 1
            self.previous_command = command
        else:
            self.previous_command = None
            self.count = 0 if result.status == "succeeded" else self.count + 1
        return self.count
