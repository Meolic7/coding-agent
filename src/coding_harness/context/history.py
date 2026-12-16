from coding_harness.contracts.history import message_groups, partition_history
from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import Message, Run


def conversation_turns(store: StateStore, run: Run) -> list[Run]:
    turns = []
    seen = set()
    session_id = run.session_id
    while True:
        if run.run_id in seen or run.session_id != session_id:
            raise ValueError("SESSION_HISTORY_INVALID")
        seen.add(run.run_id)
        turns.append(run)
        if not run.parent_run_id:
            return list(reversed(turns))
        run = store.read_run(run.parent_run_id)


def session_prefix(store: StateStore, run: Run) -> list[Message]:
    """Project ancestor records into the request without copying them into the execution ledger."""
    if not run.inherit_session_history:
        return []
    prefix: list[Message] = []
    for ancestor in conversation_turns(store, run)[:-1]:
        messages = store.messages(ancestor.run_id)
        groups, pending = partition_history(messages, ancestor.run_id)
        for index, group in enumerate(groups):
            head, *results = group
            if index == 0:
                # Older desktop versions prepended a text transcript to this first message.
                head = head.model_copy(update={"content": ancestor.task_text})
            if pending and index == len(groups) - 1:
                # Preserve recorded results; an interrupted call has no result to replay.
                head = head.model_copy(update={"tool_calls": head.tool_calls[: len(results)]})
                if not head.content and not head.tool_calls:
                    continue
            prefix.extend(m.model_copy(update={"run_id": run.run_id}) for m in (head, *results))
        prefix.extend(
            m.model_copy(update={"run_id": run.run_id})
            for m in store.pending_instructions(ancestor.run_id)
        )
        if ancestor.status != "COMPLETED":
            reason = ancestor.error.message if ancestor.error else ancestor.status
            prefix.append(
                Message(
                    message_id=f"outcome_{ancestor.run_id}",
                    run_id=run.run_id,
                    role="assistant",
                    content=f"上次运行状态：{ancestor.status}。{reason}",
                    created_at=messages[-1].created_at,
                )
            )
    return prefix


class HistoryContext:
    def __init__(self, store: StateStore) -> None:
        self.store = store

    async def build(self, run_id: str) -> list[Message]:
        messages = session_prefix(self.store, self.store.read_run(run_id)) + self.store.messages(
            run_id
        )
        message_groups(messages, run_id)
        return messages
