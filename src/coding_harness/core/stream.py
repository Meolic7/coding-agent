import asyncio
import json
import re
from collections.abc import AsyncIterator

from pydantic import JsonValue, ValidationError

from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.interfaces import ModelProvider, TextSink
from coding_harness.contracts.types import (
    ErrorInfo,
    Message,
    ModelError,
    ModelEvent,
    ModelRequest,
    ReasoningDelta,
    StopReason,
    TextDelta,
    ToolCall,
    ToolCallDelta,
    TurnCompleted,
    Usage,
    UsageEvent,
    new_id,
)


class InvalidToolJSON(HarnessError):
    """A completed tool-call batch rejected by the controller before dispatch."""

    def feedback(self, request: ModelRequest) -> Message:
        return Message(
            run_id=request.run_id,
            role="user",
            model_turn_id=request.model_turn_id,
            content=(
                f"工具参数校验反馈（INVALID_TOOL_JSON）：{self.error.message}\n"
                "本轮整批调用均未执行。请根据任务重新提交所需调用，"
                "使用完整 JSON 对象，正确转义引号、反斜杠和换行。长文件可分段写入。"
            ),
        )


def protocol_error(code: str, usage: Usage | None = None) -> HarnessError:
    return HarnessError(
        ErrorInfo(code=code, layer="protocol", message="Model turn violated the stream contract"),
        usage,
    )


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            field = key if re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,47}", key) else "（非标准字段名）"
            raise ValueError(f"JSON 对象的字段 {field} 重复，请只保留一次。")
        result[key] = value
    return result


def _invalid_constant(value: str) -> object:
    raise ValueError(f"{value} 不是有效的 JSON 数字。")


async def collect_turn(
    model: ModelProvider,
    request: ModelRequest,
    sink: TextSink,
    *,
    max_output_tokens: int = 0,
) -> tuple[Message, Usage, StopReason]:
    text: list[str] = []
    reasoning: list[str] = []
    reasoning_bytes = 0
    fragments: dict[int, list[str]] = {}
    names: dict[int, str] = {}
    provider_blocks: list[dict[str, JsonValue]] = []
    reason: StopReason | None = None
    usage: Usage | None = None
    byte_count = 0
    event_count = 0
    byte_limit = max(65536, 16 * max_output_tokens)
    event_limit = max(10000, 2 * max_output_tokens + 128)

    def fail(code: str) -> HarnessError:
        return protocol_error(code, usage)

    events: AsyncIterator[ModelEvent] | None = None
    try:
        events = model.stream(request)
        async for event in events:
            event_count += 1
            if event_count > event_limit:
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
            if isinstance(event, ReasoningDelta):
                reasoning_bytes += len(event.text.encode("utf-8"))
                if reasoning_bytes > max(1024 * 1024, byte_limit):
                    raise fail("MODEL_OUTPUT_LIMIT")
                reasoning.append(event.text)
            elif isinstance(event, TextDelta):
                byte_count += len(event.text.encode("utf-8"))
                if byte_count > byte_limit:
                    raise fail("MODEL_OUTPUT_LIMIT")
                text.append(event.text)
                sink(event.text)
            elif isinstance(event, ToolCallDelta):
                byte_count += len(event.arguments_json.encode("utf-8"))
                if byte_count > byte_limit or (event.tool_name and len(event.tool_name) > 128):
                    raise fail("MODEL_OUTPUT_LIMIT")
                if event.tool_name is not None:
                    if event.index in names:
                        raise fail("DUPLICATE_TOOL_NAME")
                    names[event.index] = event.tool_name
                fragments.setdefault(event.index, []).append(event.arguments_json)
            elif isinstance(event, TurnCompleted):
                reason = event.stop_reason
                provider_blocks = event.anthropic_blocks
            else:
                raise fail("INVALID_MODEL_EVENT")
    except asyncio.CancelledError as exc:
        if usage is not None:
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
            if usage is not None:
                exc.__dict__["model_usage"] = usage
            raise
        except Exception:
            pass
    if reason is None:
        raise fail("STREAM_INTERRUPTED")
    if reason == StopReason.LENGTH:
        raise HarnessError(
            ErrorInfo(
                code="MODEL_STOP_LENGTH",
                layer="protocol",
                message="Model output was truncated at the generation limit.",
                retryable=True,
            ),
            usage,
        )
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
            if not isinstance(raw, dict):
                raise ValueError(f"参数最外层必须是 JSON 对象，收到的是 {type(raw).__name__}。")
            call = ToolCall.model_validate(
                {
                    "tool_call_id": new_id("call"),
                    "model_turn_id": request.model_turn_id,
                    "tool_name": names[index],
                    "arguments": raw,
                }
            )
        except (ValueError, RecursionError) as exc:
            if reason != StopReason.TOOLS:
                raise fail("INVALID_TOOL_JSON") from None
            if isinstance(exc, json.JSONDecodeError):
                detail = f"第 {exc.lineno} 行，第 {exc.colno} 列（字符 {exc.pos + 1}）：{exc.msg}。"
            elif isinstance(exc, RecursionError):
                detail = "JSON 嵌套过深，请减少参数的嵌套层数。"
            elif isinstance(exc, ValidationError):
                detail = "工具参数必须是一个 JSON 对象，其中的值也必须是有效 JSON 值。"
            else:
                detail = str(exc)[:200]
            name = (
                names[index] if any(t.name == names[index] for t in request.tools) else "未知工具"
            )
            raise InvalidToolJSON(
                ErrorInfo(
                    code="INVALID_TOOL_JSON",
                    layer="protocol",
                    message=f"第 {index + 1}/{len(fragments)} 个调用 {name} 的参数有误。{detail}",
                    retryable=True,
                ),
                usage,
            ) from None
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
            anthropic_blocks=provider_blocks,
            reasoning_content="".join(reasoning) if reasoning else None,
            tool_calls=calls,
        ),
        usage or Usage(),
        reason,
    )
