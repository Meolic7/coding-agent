"""Whole message groups: validate the full history before selecting any context view."""

from coding_harness.contracts.errors import ExecutionUncertain
from coding_harness.contracts.types import Message


def message_groups(messages: list[Message], run_id: str) -> list[list[Message]]:
    if not messages or messages[0].role != "user":
        raise ExecutionUncertain("CONTEXT_TASK_MISSING")
    groups: list[list[Message]] = []
    seen_messages: set[str] = set()
    seen_calls: set[str] = set()

    def validate_message(message: Message) -> None:
        if message.run_id != run_id or message.message_id in seen_messages:
            raise ExecutionUncertain("CONTEXT_HISTORY_INVALID")
        seen_messages.add(message.message_id)

    index = 0
    while index < len(messages):
        message = messages[index]
        validate_message(message)
        if message.role == "tool" or message.tool_result is not None:
            raise ExecutionUncertain("CONTEXT_HISTORY_INVALID")
        if message.role == "user" and message.tool_calls:
            raise ExecutionUncertain("CONTEXT_HISTORY_INVALID")
        group = [message]
        index += 1
        for call in message.tool_calls:
            if (
                call.tool_call_id in seen_calls
                or message.model_turn_id is not None
                and call.model_turn_id != message.model_turn_id
                or index >= len(messages)
            ):
                raise ExecutionUncertain("CONTEXT_HISTORY_UNRESOLVED")
            seen_calls.add(call.tool_call_id)
            result = messages[index]
            validate_message(result)
            if (
                result.role != "tool"
                or result.tool_calls
                or result.tool_result is None
                or result.tool_result.tool_call_id != call.tool_call_id
            ):
                raise ExecutionUncertain("CONTEXT_HISTORY_UNRESOLVED")
            group.append(result)
            index += 1
        groups.append(group)
    return groups
