import asyncio
import json
from collections.abc import AsyncIterator

from pydantic import TypeAdapter, ValidationError

from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.interfaces import ModelProvider, TextSink
from coding_harness.contracts.types import (
    ErrorInfo,
    Message,
    ModelError,
    ModelEvent,
    ModelRequest,
    StopReason,
    TextDelta,
    ToolCall,
    ToolCallDelta,
    TurnCompleted,
    Usage,
    UsageEvent,
    new_id,
)

_ARGUMENTS = TypeAdapter(dict[str, object])


def protocol_error(code: str, usage: Usage | None = None) -> HarnessError:
    return HarnessError(
        ErrorInfo(code=code, layer="protocol", message="Model turn violated the stream contract"),
        usage,
    )


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _invalid_constant(value: str) -> object:
    raise ValueError("Non-finite JSON number")


async def collect_turn(
    model: ModelProvider,
    request: ModelRequest,
    sink: TextSink,
) -> tuple[Message, Usage, StopReason]:
    text: list[str] = []
    fragments: dict[int, list[str]] = {}
    names: dict[int, str] = {}
    reason: StopReason | None = None
    usage: Usage | None = None
    byte_count = 0
    event_count = 0

    def fail(code: str) -> HarnessError:
        return protocol_error(code, usage)

    events: AsyncIterator[ModelEvent] | None = None
    try:
        events = model.stream(request)
        async for event in events:
            event_count += 1
            if event_count > 10000:
                raise fail("MODEL_EVENT_LIMIT")
            if isinstance(event, UsageEvent):
                if usage is not None:
                    raise fail("DUPLICATE_USAGE")
                usage = event.usage
                continue
            if reason is not None:
                raise fail("EVENT_AFTER_COMPLETION")
            if isinstance(event, ModelError):
                raise HarnessError(event.error, usage)
            if isinstance(event, TextDelta):
                byte_count += len(event.text.encode("utf-8"))
                if byte_count > 65536:
                    raise fail("MODEL_OUTPUT_LIMIT")
                text.append(event.text)
                sink(event.text)
            elif isinstance(event, ToolCallDelta):
                byte_count += len(event.arguments_json.encode("utf-8"))
                if byte_count > 65536 or (event.tool_name and len(event.tool_name) > 128):
                    raise fail("MODEL_OUTPUT_LIMIT")
                if event.tool_name is not None:
                    if event.index in names:
                        raise fail("DUPLICATE_TOOL_NAME")
                    names[event.index] = event.tool_name
                fragments.setdefault(event.index, []).append(event.arguments_json)
            elif isinstance(event, TurnCompleted):
                reason = event.stop_reason
            else:
                raise fail("INVALID_MODEL_EVENT")
    except asyncio.CancelledError as exc:
        exc.__dict__["model_usage"] = usage
        raise
    except HarnessError as exc:
        if exc.usage is None and usage is not None:
            raise HarnessError(exc.error, usage) from None
        raise
    except Exception:
        # Do not expose provider exceptions: they can contain headers, keys or request content.
        raise HarnessError(
            ErrorInfo(
                code="MODEL_STREAM_ERROR",
                layer="model",
                message="Model stream failed; usage may be unknown",
            ),
            usage,
        ) from None
    finally:
        try:
            close = getattr(events, "aclose", None)
            if close is not None:
                await close()
        except asyncio.CancelledError as exc:
            exc.__dict__["model_usage"] = usage
            raise
        except Exception:
            pass
    if reason is None:
        raise fail("STREAM_INTERRUPTED")
    calls: list[ToolCall] = []
    if set(fragments) != set(range(len(fragments))):
        raise fail("INVALID_TOOL_INDEX")
    for index, parts in sorted(fragments.items()):
        if not names.get(index):
            raise fail("INCOMPLETE_TOOL_CALL")
        try:
            raw = json.loads(
                "".join(parts), object_pairs_hook=_unique_object, parse_constant=_invalid_constant
            )
            _ARGUMENTS.validate_python(raw, strict=True)
            call = ToolCall.model_validate(
                {
                    "tool_call_id": new_id("call"),
                    "model_turn_id": request.model_turn_id,
                    "tool_name": names[index],
                    "arguments": raw,
                }
            )
        except (ValueError, ValidationError, RecursionError):
            raise fail("INVALID_TOOL_JSON") from None
        calls.append(call)
    if reason == StopReason.TOOLS and not calls or reason == StopReason.END and calls:
        raise fail("STOP_REASON_MISMATCH")
    if reason not in {StopReason.END, StopReason.TOOLS}:
        raise fail(f"MODEL_STOP_{reason.value.upper()}")
    if reason == StopReason.END and not "".join(text).strip():
        raise fail("EMPTY_FINAL_OUTPUT")
    return (
        Message(
            run_id=request.run_id,
            model_turn_id=request.model_turn_id,
            role="assistant",
            content="".join(text),
            tool_calls=calls,
        ),
        usage or Usage(),
        reason,
    )
