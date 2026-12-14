"""Anthropic Messages over the common bounded HTTP/SSE transport."""

import json
from collections.abc import Iterator
from typing import Any

from coding_harness.contracts.types import (
    ModelEvent,
    ModelRequest,
    ReasoningDelta,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
    Usage,
    UsageEvent,
)
from coding_harness.models.configuration import ResolvedModel
from coding_harness.models.openai_compatible import (
    CompletionStream,
    OpenAICompatibleModel,
    openai_body,
    tokens,
)
from coding_harness.models.sse import wire_error

EVENTS = frozenset(
    {
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
        "ping",
        "error",
    }
)


def messages_body(request: ModelRequest, settings: ResolvedModel) -> bytes:
    # Share prompt selection and strict paired-call validation with the existing adapter.
    common = json.loads(openai_body(request, settings))
    system: list[dict[str, Any]] = [{"type": "text", "text": common["messages"][0]["content"]}]
    tools: list[dict[str, Any]] = [
        {"name": t.name, "description": t.description, "input_schema": t.parameters}
        for t in request.tools
    ]
    messages: list[dict[str, Any]] = []
    ids: dict[str, str] = {}
    for original, item in zip(request.messages, common["messages"][1:], strict=True):
        role: str = item["role"]
        blocks: list[dict[str, Any]] = []
        if role == "tool":
            role = "user"
            blocks.append(
                {
                    "type": "tool_result",
                    "tool_use_id": ids.pop(item["tool_call_id"]),
                    "content": item["content"],
                    "is_error": bool(
                        original.tool_result and original.tool_result.status != "succeeded"
                    ),
                }
            )
        elif request.images:
            blocks.append({"type": "text", "text": original.content})
            for image in request.images:
                blocks.append(
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": image.mime, "data": image.data},
                    }
                )
        elif original.anthropic_blocks:
            blocks = [dict(b) for b in original.anthropic_blocks]
            uses = [b for b in blocks if b["type"] == "tool_use"]
            for call, block in zip(original.tool_calls, uses, strict=True):
                if call.tool_name != block["name"] or call.arguments != block["input"]:
                    raise wire_error("MODEL_HISTORY_UNPAIRED")
                ids[call.tool_call_id] = block["id"]
        else:
            if item["content"]:
                blocks.append({"type": "text", "text": item["content"]})
            for call in original.tool_calls:
                ids[call.tool_call_id] = call.tool_call_id
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.tool_call_id,
                        "name": call.tool_name,
                        "input": call.arguments,
                    }
                )
        if blocks:
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"].extend(blocks)
            else:
                messages.append({"role": role, "content": blocks})
    if settings.config.prompt_caching:
        mark = {"type": "ephemeral"}
        system[-1]["cache_control"] = mark
        if tools:
            tools[-1]["cache_control"] = mark
        if len(messages) >= 2:
            for block in reversed(messages[-2]["content"]):
                if block["type"] in {"text", "tool_use", "tool_result"}:
                    block["cache_control"] = mark
                    break
    body: dict[str, Any] = {
        "model": settings.model,
        "max_tokens": common["max_tokens"],
        "system": system,
        "messages": messages,
        "stream": True,
    }
    if tools:
        body["tools"] = tools
    if settings.config.temperature is not None:
        body["temperature"] = settings.config.temperature
    encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(encoded) > (
        10 * 1024 * 1024
        if request.images
        else max(1024 * 1024, 24 * (settings.config.max_input_tokens or 0))
    ):
        raise wire_error("PROVIDER_REQUEST_TOO_LARGE")
    return encoded


class MessagesStream(CompletionStream):
    def __init__(self) -> None:
        super().__init__()
        self.started = False
        self.blocks: list[dict[str, Any]] = []
        self.active_index: int | None = None
        self.parts: list[str] = []
        self.tool_index = 0
        self.reason: StopReason | None = None
        self.receipt = Usage()
        self.ids: set[str] = set()

    def complete(self) -> list[ModelEvent]:
        raise wire_error("PROVIDER_STREAM_INTERRUPTED")

    def chunk(self, data: dict[str, Any]) -> Iterator[ModelEvent]:
        kind = data.get("type")
        if kind == "ping":
            return
        if kind == "error":
            raise wire_error("PROVIDER_STREAM_ERROR")
        if kind == "message_start" and not self.started:
            msg = data["message"]
            if msg.get("role") != "assistant" or msg.get("content", []):
                raise wire_error("PROVIDER_MESSAGE_INVALID")
            self.started = True
            u = msg["usage"]
            fresh = tokens(u.get("input_tokens"))
            read = tokens(u.get("cache_read_input_tokens", 0))
            created = tokens(u.get("cache_creation_input_tokens", 0))
            if fresh is None or read is None or created is None:
                raise wire_error("PROVIDER_USAGE_INVALID")
            self.receipt = Usage(
                input_tokens=fresh + read + created,
                cached_input_tokens=read,
                cache_creation_input_tokens=created,
                source="provider",
            )
            yield UsageEvent(usage=self.receipt)
            return
        if not self.started:
            raise wire_error("PROVIDER_MESSAGE_INVALID")
        if kind == "message_delta" and self.active_index is None:
            val = data["delta"].get("stop_reason")
            if val is not None:
                self.reason = {
                    "end_turn": StopReason.END,
                    "stop_sequence": StopReason.END,
                    "tool_use": StopReason.TOOLS,
                    "max_tokens": StopReason.LENGTH,
                }.get(val, StopReason.ERROR)
            output = tokens(data.get("usage", {}).get("output_tokens"))
            if output is not None:
                self.receipt = self.receipt.model_copy(update={"output_tokens": output})
                yield UsageEvent(usage=self.receipt)
            return
        if kind == "message_stop" and self.reason is not None and self.active_index is None:
            yield TurnCompleted(stop_reason=self.reason, anthropic_blocks=self.blocks)
            return
        index = data.get("index")
        if type(index) is not int or self.reason is not None:
            raise wire_error("PROVIDER_BLOCK_INVALID")
        if (
            kind == "content_block_start"
            and self.active_index is None
            and index == len(self.blocks)
        ):
            block = dict(data["content_block"])
            typ = block.get("type")
            if typ not in {"text", "thinking", "tool_use", "redacted_thinking"} or index > 127:
                raise wire_error("PROVIDER_BLOCK_INVALID")
            if typ in {"redacted_thinking", "thinking"}:
                opaque = block.get("data" if typ == "redacted_thinking" else "signature", "")
                if not isinstance(opaque, str):
                    raise wire_error("PROVIDER_BLOCK_INVALID")
                self.reasoning_bytes += len(opaque.encode())
            self.active_index = index
            self.parts = []
            self.blocks.append(block)
            if typ == "tool_use":
                if (
                    self.tool_index >= 60
                    or not isinstance(block.get("id"), str)
                    or block["id"] in self.ids
                ):
                    raise wire_error("PROVIDER_TOOL_INDEX_INVALID")
                self.ids.add(block["id"])
                yield ToolCallDelta(index=self.tool_index, tool_name=block["name"])
            elif typ == "text" and block.get("text"):
                self.visible_bytes += len(block["text"].encode())
                yield TextDelta(text=block["text"])
            elif typ == "thinking" and block.get("thinking"):
                self.reasoning_bytes += len(block["thinking"].encode())
                yield ReasoningDelta(text=block["thinking"])
            return
        if self.active_index != index:
            raise wire_error("PROVIDER_BLOCK_INVALID")
        block = self.blocks[index]
        if kind == "content_block_stop":
            if block["type"] == "tool_use":
                raw = "".join(self.parts) if self.parts else json.dumps(block.get("input", {}))
                yield ToolCallDelta(index=self.tool_index, arguments_json=raw)
                self.tool_index += 1
                try:
                    block["input"] = json.loads(raw)
                except ValueError:
                    pass  # The core supplies corrective feedback for invalid tool JSON.
            self.active_index = None
            return
        if kind != "content_block_delta":
            raise wire_error("PROVIDER_BLOCK_INVALID")
        delta = data["delta"]
        key = {
            "text_delta": "text",
            "thinking_delta": "thinking",
            "signature_delta": "signature",
            "input_json_delta": "partial_json",
        }.get(delta.get("type"))
        if key is None or not isinstance(piece := delta.get(key), str):
            raise wire_error("PROVIDER_BLOCK_INVALID")
        expected = {
            "text": "text",
            "thinking": "thinking",
            "signature": "thinking",
            "partial_json": "tool_use",
        }
        if block["type"] != expected[key]:
            raise wire_error("PROVIDER_BLOCK_INVALID")
        if key == "partial_json":
            self.parts.append(piece)
            self.visible_bytes += len(piece.encode())
        else:
            block[key] = block.get(key, "") + piece
            if key == "text":
                self.visible_bytes += len(piece.encode())
                yield TextDelta(text=piece)
            elif key == "signature":
                self.reasoning_bytes += len(piece.encode())
            elif key == "thinking":
                self.reasoning_bytes += len(piece.encode())
                yield ReasoningDelta(text=piece)


class AnthropicMessagesModel(OpenAICompatibleModel):
    event_types = EVENTS

    def headers(self) -> dict[str, str]:
        key = self.settings.api_key
        if key is None:
            raise wire_error("MODEL_AUTH_ERROR")
        return {"x-api-key": key.get_secret_value(), "anthropic-version": "2023-06-01"}

    def assembler(self) -> CompletionStream:
        return MessagesStream()
