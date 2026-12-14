"""Per-request HTTP milestones. Never record URLs, headers, or stream content."""

import time
from collections.abc import AsyncIterator, Callable

import httpx

from coding_harness.contracts.types import ModelRequest, Usage

TransportObserver = Callable[[str, str, dict[str, object]], None]

PHASE_LABELS = {
    "connect": "连接模型服务",
    "tls": "TLS 握手",
    "pool": "等待可用连接",
    "write": "发送请求",
    "headers": "等待响应头",
    "first_byte": "等待首个流数据块",
    "stream": "读取后续流数据",
}


class RequestProgress:
    def __init__(self, request: ModelRequest, observer: TransportObserver | None) -> None:
        self.request = request
        self.observer = observer
        self.started = time.monotonic()
        self.last_progress = self.started
        self.phase = ""
        self.input_bytes = 0
        self.output_bytes = 0
        self.possibly_sent = False

    def mark(self, phase: str, *, timeout: str = "", limit: int | None = None) -> None:
        if self.phase == phase and not timeout:
            return
        now = time.monotonic()
        self.phase = phase
        if self.observer:
            self.observer(
                self.request.run_id,
                "model.transport",
                {
                    "model_turn_id": self.request.model_turn_id,
                    "phase": phase,
                    "elapsed_seconds": round(now - self.started, 3),
                    **(
                        {
                            "timeout": timeout,
                            "limit_seconds": limit,
                            "idle_seconds": round(now - self.last_progress, 3),
                        }
                        if timeout
                        else {}
                    ),
                },
            )
        self.last_progress = now

    async def http_trace(self, name: str, info: dict[str, object]) -> None:
        operation = name.split(".", 1)[-1]
        if operation == "start_tls.started":
            self.mark("tls")
        elif operation == "send_request_headers.started":
            self.mark("write")
        elif operation == "send_request_body.started":
            self.possibly_sent = True
            self.mark("write")
        elif operation == "receive_response_headers.started":
            self.mark("headers")

    async def chunks(self, response: httpx.Response) -> AsyncIterator[bytes]:
        self.mark("first_byte")
        async for chunk in response.aiter_raw():
            if chunk:
                self.mark("stream")
                self.last_progress = time.monotonic()
            yield chunk

    def usage(self, receipt: Usage) -> Usage:
        if receipt.input_tokens is not None and receipt.output_tokens is not None:
            return receipt
        # Estimate bytes at the same four bytes/token ratio as the context planner.
        # Only bytes from decoded model output contribute; SSE framing and heartbeats do not.
        inputs = (self.input_bytes + 3) // 4 if self.possibly_sent else 0
        # Encoded image bytes are transport overhead, not text tokens.
        if self.possibly_sent and self.request.images and self.request.vision_input_estimate:
            inputs = self.request.vision_input_estimate
        outputs = (self.output_bytes + 3) // 4
        total = (inputs if receipt.input_tokens is None else receipt.input_tokens) + (
            outputs if receipt.output_tokens is None else receipt.output_tokens
        )
        return receipt.model_copy(update={"unconfirmed_estimate": total})
