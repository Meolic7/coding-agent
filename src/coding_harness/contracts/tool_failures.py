"""Count consecutive tool failures consistently during execution and recovery."""

from dataclasses import dataclass

from pydantic import JsonValue

from coding_harness.contracts.types import ProposedAction, ToolCall, ToolResult


@dataclass
class ToolFailureStreak:
    count: int = 0
    previous_command: tuple[JsonValue, JsonValue, int, str, str] | None = None
    previous_validation_turn: str | None = None

    def record(self, action: ToolCall | ProposedAction, result: ToolResult) -> int:
        # Give the model a reporting turn after a known verification boundary.
        if result.status == "failed" and "verification_stop" in result.data:
            self.count = 0
            self.previous_command = None
            self.previous_validation_turn = None
            return 0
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
            self.previous_validation_turn = None
        else:
            # One model decision can submit several invalid sibling calls before
            # it sees any feedback. Count opportunities to correct the parameters.
            turn = result.data.get("validation_turn_id") if result.status == "denied" else None
            if self.previous_command is not None:
                self.count = 0
            self.previous_command = None
            if result.status == "succeeded":
                self.count = 0
            elif not isinstance(turn, str) or turn != self.previous_validation_turn:
                self.count += 1
            self.previous_validation_turn = turn if isinstance(turn, str) else None
        return self.count
