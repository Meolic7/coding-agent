"""Validate complete history and expose its final tool suffix for explicit continuation."""

import json

from coding_harness.contracts.errors import ExecutionUncertain
from coding_harness.contracts.types import Message, ToolCall, content_hash


def history_hash(messages: list[Message]) -> str:
    return content_hash(
        json.dumps([message.model_dump(mode="json") for message in messages], sort_keys=True)
    )


def partition_history(
    messages: list[Message], run_id: str
) -> tuple[list[list[Message]], list[ToolCall]]:
    if not messages or messages[0].role != "user":
        raise ExecutionUncertain("CONTEXT_TASK_MISSING")
    groups: list[list[Message]] = []
    seen_messages: set[str] = set()
    seen_calls: set[str] = set()

    def validate(message: Message) -> None:
        if message.run_id != run_id or message.message_id in seen_messages:
            raise ExecutionUncertain("CONTEXT_HISTORY_INVALID")
        seen_messages.add(message.message_id)

    index = 0
    while index < len(messages):
        message = messages[index]
        validate(message)
        if (
            message.role == "tool"
            or message.tool_result is not None
            or message.role == "user"
            and message.tool_calls
        ):
            raise ExecutionUncertain("CONTEXT_HISTORY_INVALID")
        for call in message.tool_calls:
            if (
                call.tool_call_id in seen_calls
                or message.model_turn_id is not None
                and call.model_turn_id != message.model_turn_id
            ):
                raise ExecutionUncertain("CONTEXT_HISTORY_UNRESOLVED")
            seen_calls.add(call.tool_call_id)
        group = [message]
        groups.append(group)
        index += 1
        for offset, call in enumerate(message.tool_calls):
            if index >= len(messages):
                return groups, message.tool_calls[offset:]
            result = messages[index]
            validate(result)
            if (
                result.role != "tool"
                or result.tool_calls
                or result.tool_result is None
                or result.tool_result.tool_call_id != call.tool_call_id
            ):
                raise ExecutionUncertain("CONTEXT_HISTORY_UNRESOLVED")
            group.append(result)
            index += 1
    return groups, []


def message_groups(messages: list[Message], run_id: str) -> list[list[Message]]:
    groups, pending = partition_history(messages, run_id)
    if pending:
        raise ExecutionUncertain("CONTEXT_HISTORY_UNRESOLVED")
    return groups


def pending_tool_calls(messages: list[Message], run_id: str) -> tuple[str, list[ToolCall]]:
    groups, pending = partition_history(messages, run_id)
    if not pending:
        raise ExecutionUncertain("APPROVAL_PENDING_BATCH_MISSING")
    return groups[-1][0].message_id, pending
