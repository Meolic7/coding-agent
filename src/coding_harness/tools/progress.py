"""Compare recent observable tool evidence, without requiring a task to edit files."""

import json
from collections import deque

from coding_harness.contracts.types import ProposedAction, ToolResult, content_hash


def _evidence(action: ProposedAction, result: ToolResult) -> str | None:
    args, data = action.arguments, result.data
    scope: list[object]
    if action.tool_name == "read_file":
        scope = [
            args.get("path"),
            args.get("start_line", 1),
            data.get("content_hash"),
            data.get("content"),
        ]
    elif action.tool_name in {"list_files", "search"}:
        observations = data.get("paths" if action.tool_name == "list_files" else "matches")
        # Two empty searches for different terms answer different questions.
        scope = [args.get("path", "."), observations, None if observations else args]
    elif action.tool_name == "run_command" and not args.get("verification"):
        if result.truncated or not (result.stdout_preview.strip() or result.stderr_preview.strip()):
            return None
        scope = [
            args.get("cwd", "."),
            result.exit_code,
            result.stdout_preview,
            result.stderr_preview,
        ]
    else:
        return None
    return content_hash(json.dumps([action.tool_name, result.truncated, scope], sort_keys=True))


class ToolProgress:
    def __init__(self) -> None:
        self.run_id = ""
        self.seen: dict[str, str] = {}
        self.recent: deque[tuple[str, bool]] = deque(maxlen=10)
        self.warned = False

    def observe(
        self, run_id: str, turn: str, action: ProposedAction, result: ToolResult
    ) -> ToolResult:
        if (
            self.run_id != run_id
            or action.tool_name == "edit_file"
            and result.status == "succeeded"
        ):
            self.run_id = run_id
            self.seen.clear()
            self.recent.clear()
            self.warned = False
        if result.status != "succeeded" or (key := _evidence(action, result)) is None:
            self.recent.clear()
            self.warned = False
            return result
        previous = self.seen.pop(key, None)
        self.seen[key] = result.tool_call_id
        if len(self.seen) > 32:
            del self.seen[next(iter(self.seen))]
        self.recent.append((turn, previous is not None))
        if previous is None:
            if not any(duplicate for _, duplicate in self.recent):
                self.warned = False
            return result
        if self.warned:
            return result
        window = list(self.recent)
        tail = window[-3:]
        duplicates = sum(duplicate for _, duplicate in window)
        if len(tail) == 3 and all(duplicate for _, duplicate in tail):
            repeated = tail
        elif len(window) == 10 and duplicates >= 7:
            repeated = window
        else:
            return result
        if len({tid for tid, _ in repeated}) < 2:
            return result
        self.warned = True
        count = sum(duplicate for _, duplicate in repeated)
        detail = (
            f"最近 {len(repeated)} 次工具调用中有 {count} 次返回了见过的结果。"
            "请归纳已有证据。如果已经能回答，就直接作答。"
            "如果仍有缺口，请说明要检验的新假设，再选择下一步。"
        )
        return result.model_copy(
            update={
                "data": {
                    **result.data,
                    "progress_hint": detail,
                    "previous_observation": previous,
                }
            }
        )
