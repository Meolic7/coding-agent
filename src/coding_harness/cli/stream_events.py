"""Attach transient JSON progress to the interactive agent's model stream."""

from collections.abc import AsyncIterator, Callable

from coding_harness.contracts.interfaces import ModelProvider
from coding_harness.contracts.types import (
    ModelEvent,
    ModelRequest,
    ReasoningDelta,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
)


class ProgressModel:
    def __init__(self, model: ModelProvider, emit: Callable[[dict[str, str]], None]):
        self.model = model
        self.emit = emit

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]:
        def progress(phase: str, value: str = "") -> None:
            self.emit(
                dict(
                    event="model.progress",
                    run_id=request.run_id,
                    turn=request.model_turn_id,
                    phase=phase,
                    value=value,
                )
            )

        progress("waiting")
        thinking = False
        events = self.model.stream(request)
        try:
            async for event in events:
                if isinstance(event, TextDelta) and event.text:
                    progress("text", event.text)
                elif isinstance(event, ReasoningDelta) and not thinking:
                    progress("thinking")
                    thinking = True
                elif isinstance(event, ToolCallDelta) and event.tool_name:
                    progress("tool", event.tool_name[:128])
                elif isinstance(event, TurnCompleted):
                    progress("received")
                yield event
        finally:
            close = getattr(events, "aclose", None)
            if close is not None:
                await close()
