from coding_harness.contracts.types import Approval, ErrorInfo, Usage


class HarnessError(Exception):
    def __init__(self, error: ErrorInfo, usage: Usage | None = None) -> None:
        super().__init__(error.code)
        self.error = error
        self.usage = usage


def model_failure_usage(error: BaseException) -> Usage | None:
    # Preserve the original CancelledError type: asyncio.timeout recognizes it by identity.
    current: BaseException | None = error
    for _ in range(8):
        if current is None:
            break
        usage = getattr(current, "model_usage", None)
        if isinstance(usage, Usage):
            return usage
        current = current.__cause__
    return None


class CancellationRequested(HarnessError):
    def __init__(self) -> None:
        super().__init__(
            ErrorInfo(
                code="CANCEL_REQUESTED",
                layer="state",
                message="Stop scheduling and coordinate execution",
            )
        )


class ExecutionUncertain(Exception):
    """An execution may have happened; do not retry automatically."""


class ToolApprovalRequired(Exception):
    """The gateway prepared an unstarted ASK intent; the controller must checkpoint it."""

    def __init__(self, attempt_id: str, approval: Approval) -> None:
        super().__init__("WAITING_APPROVAL")
        self.attempt_id, self.approval = attempt_id, approval


class RecoveryNotAllowed(ValueError):
    """The selected run state does not permit reconciliation."""


class ApprovalRejected(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
