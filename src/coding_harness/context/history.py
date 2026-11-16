from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import Message


class HistoryContext:
    def __init__(self, store: StateStore) -> None:
        self.store = store

    async def build(self, run_id: str) -> list[Message]:
        messages = self.store.messages(run_id)
        calls = {call.tool_call_id for message in messages for call in message.tool_calls}
        results = {
            message.tool_result.tool_call_id
            for message in messages
            if message.tool_result is not None
        }
        if calls != results:
            raise ValueError("Cannot request a model turn with unresolved tool calls")
        return messages
