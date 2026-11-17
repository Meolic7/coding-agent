from coding_harness.context.groups import message_groups
from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import Message


class HistoryContext:
    def __init__(self, store: StateStore) -> None:
        self.store = store

    async def build(self, run_id: str) -> list[Message]:
        messages = self.store.messages(run_id)
        message_groups(messages, run_id)
        return messages
