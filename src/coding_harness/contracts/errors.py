from coding_harness.contracts.types import Approval, ErrorInfo, Usage

MODEL_REPAIR_HINTS = {
    "MODEL_STOP_LENGTH": "输出已被截断。请缩短回复或将写入拆为可独立完成的小段。",
    "MODEL_CONNECTION_ERROR": "连接模型服务失败。请从已有工具结果继续。",
    "MODEL_RESPONSE_INTERRUPTED": "接收模型响应时连接中断。请从已有工具结果继续。",
    "PROVIDER_STREAM_INTERRUPTED": "模型响应未完整结束。请从已有工具结果继续。",
    "MODEL_REQUEST_TIMEOUT": "模型请求超时。请缩短本轮工作并继续。",
    "MODEL_RATE_LIMITED": "模型服务暂时限流。请从当前进度继续。",
    "MODEL_SERVICE_ERROR": "模型服务暂时出错。请从当前进度继续。",
}
REPAIRABLE_MODEL_CODES = frozenset({"INVALID_TOOL_JSON", *MODEL_REPAIR_HINTS})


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
