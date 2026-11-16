from coding_harness.contracts.types import ErrorInfo


class HarnessError(Exception):
    def __init__(self, error: ErrorInfo) -> None:
        super().__init__(error.code)
        self.error = error


class ExecutionUncertain(Exception):
    """An execution may have happened; do not retry automatically."""


class RecoveryNotAllowed(ValueError):
    """The selected run state does not permit reconciliation."""


class ApprovalRejected(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
