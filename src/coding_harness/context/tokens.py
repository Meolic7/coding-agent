"""Estimate unmetered text and reuse provider counts only for the same message prefix."""

import json

from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import Message


def text_tokens(text: str) -> int:
    return (len(text.encode("utf-8")) + 3) // 4


def message_tokens(message: Message) -> int:
    text = message.content + (message.reasoning_content or "")
    for call in message.tool_calls:
        text += call.tool_name + json.dumps(call.arguments, ensure_ascii=False)
    if message.tool_result and not message.content:
        text += message.tool_result.model_dump_json()
    return 4 + text_tokens(text)


def metered_prefix(
    store: StateStore, run_id: str, messages: list[Message], envelope_hash: str
) -> tuple[int, int] | None:
    records = {r.model_turn_id: r for r in store.model_requests(run_id)}
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.role != "assistant" or message.model_turn_id not in records:
            continue
        record = records[message.model_turn_id]
        usage = record.usage
        if (
            record.status != "SETTLED"
            or not usage
            or usage.source != "provider"
            or usage.input_tokens is None
            or usage.output_tokens is None
        ):
            return None
        # A response to a compacted or augmented view cannot measure the full raw history.
        started = False
        for event in reversed(store.events(run_id)):
            if not started:
                started = (
                    event.kind == "model.started"
                    and event.payload.get("model_turn_id") == message.model_turn_id
                )
            elif event.kind == "context.view_built":
                if event.payload.get("envelope_hash") == envelope_hash and event.payload.get(
                    "retained_message_ids"
                ) == [m.message_id for m in messages[:index]]:
                    return index + 1, usage.input_tokens + usage.output_tokens
                return None
            elif event.kind == "model.started":
                return None
        break
    return None
