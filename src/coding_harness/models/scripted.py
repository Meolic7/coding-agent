import asyncio
from collections.abc import AsyncIterator, Sequence

from coding_harness.contracts.types import ErrorInfo, ModelError, ModelEvent, ModelRequest


class ScriptedModel:
    """Replay explicit event turns. No network, credentials, subprocesses or retries."""

    def __init__(
        self, turns: Sequence[Sequence[ModelEvent]], *, retain_requests: bool = True
    ) -> None:
        self.turns = [list(turn) for turn in turns]
        self.requests: list[ModelRequest] = []
        self.index = 0
        self.retain_requests = retain_requests

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]:
        index = self.index
        self.index += 1
        if self.retain_requests:
            self.requests.append(request.model_copy(deep=True))
        if index >= len(self.turns):
            yield ModelError(
                error=ErrorInfo(
                    code="SCRIPT_EXHAUSTED", layer="model", message="No scripted turn remains"
                )
            )
            return
        for event in self.turns[index]:
            await asyncio.sleep(0)
            yield event.model_copy(deep=True)
