"""Bounded UTF-8 SSE framing, including arbitrary byte boundaries and CR/LF line endings."""

import asyncio
from collections.abc import AsyncIterator

from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.types import ErrorInfo


def wire_error(code: str) -> HarnessError:
    return HarnessError(
        ErrorInfo(
            code=code,
            layer="protocol",
            message="Provider stream violated the supported wire protocol",
        )
    )


async def sse_data(
    chunks: AsyncIterator[bytes],
    *,
    max_mib: int = 2,
    max_frames: int = 10000,
    allowed_event_types: frozenset[str] = frozenset({"", "message"}),
) -> AsyncIterator[str]:
    pending = bytearray()
    data: list[str] = []
    event_type = ""
    first_line, skip_lf = True, False
    total = frame_bytes = frames = 0
    async for chunk in chunks:
        await asyncio.sleep(0)  # Even a busy/empty source must allow cancellation/deadline checks.
        total += len(chunk)
        if total > max_mib * 1024 * 1024:
            raise wire_error("PROVIDER_WIRE_LIMIT")
        pending.extend(chunk)
        position = 0
        while position < len(pending):
            if skip_lf:
                skip_lf = False
                if pending[position] == 10:
                    position += 1
                    continue
            endings = [
                value
                for value in (pending.find(b"\n", position), pending.find(b"\r", position))
                if value >= 0
            ]
            if not endings:
                break
            end = min(endings)
            if end - position > 65536:
                raise wire_error("PROVIDER_LINE_LIMIT")
            raw = bytes(pending[position:end])
            skip_lf = pending[end] == 13
            position = end + 1
            try:
                line = raw.decode("utf-8")
            except UnicodeError:
                raise wire_error("PROVIDER_UTF8_INVALID") from None
            if first_line:
                line = line.removeprefix("\ufeff")
                first_line = False
            if line == "":
                if data:
                    if event_type not in allowed_event_types:
                        raise wire_error("PROVIDER_EVENT_UNSUPPORTED")
                    frames += 1
                    if frames > max_frames:
                        raise wire_error("PROVIDER_EVENT_LIMIT")
                    yield "\n".join(data)
                data, event_type, frame_bytes = [], "", 0
            elif not line.startswith(":"):
                name, _, value = line.partition(":")
                value = value.removeprefix(" ")
                if name == "data":
                    frame_bytes += len(raw)
                    if frame_bytes > 65536:
                        raise wire_error("PROVIDER_FRAME_LIMIT")
                    data.append(value)
                elif name == "event":
                    event_type = value
        del pending[:position]
        if len(pending) > 65536:
            raise wire_error("PROVIDER_LINE_LIMIT")
    if pending or data:
        raise wire_error("PROVIDER_STREAM_INTERRUPTED")
