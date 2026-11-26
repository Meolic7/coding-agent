"""Exclude desktop approval waits and trusted image preparation from model/tool time."""

import asyncio
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

_current: ContextVar["ActiveClock | None"] = ContextVar("active_clock", default=None)


class ActiveClock:
    def __init__(self, deadline: asyncio.Timeout) -> None:
        self.deadline = deadline
        self.excluded = 0.0

    @contextmanager
    def bind(self) -> Iterator[None]:
        token = _current.set(self)
        try:
            yield
        finally:
            _current.reset(token)


@asynccontextmanager
async def active_timeout(seconds: float) -> AsyncIterator[ActiveClock]:
    async with asyncio.timeout(seconds) as deadline:
        clock = ActiveClock(deadline)
        with clock.bind():
            yield clock


@contextmanager
def approval_time() -> Iterator[None]:
    clock = _current.get()
    if clock is None:
        yield
        return
    deadline = clock.deadline.when()
    start = time.monotonic()
    clock.deadline.reschedule(None)
    try:
        yield
    finally:
        duration = time.monotonic() - start
        clock.excluded += duration
        if deadline is not None:
            clock.deadline.reschedule(deadline + duration)
