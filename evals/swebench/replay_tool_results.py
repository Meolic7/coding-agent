"""Replay saved B observations without contacting a model or executing tools."""

import argparse
import json
from collections import Counter
from pathlib import Path

from coding_harness.contracts.types import Message
from coding_harness.tools.result_text import compact_tool_text


def replay(runs: Path) -> dict[str, object]:
    counts: Counter[str] = Counter()
    old_bytes = new_bytes = failures = continuations = 0
    for path in sorted(runs.glob("*/B/result.jsonl")):
        with path.open(encoding="utf-8") as stream:
            final = next(row for line in stream if "run" in (row := json.loads(line)))
        actions = {a["tool_call_id"]: a["action"] for a in final["attempts"]}
        for item in final["messages"]:
            message = Message.model_validate_json(json.dumps(item))
            result = message.tool_result
            if result is None:
                continue
            action = actions[result.tool_call_id]
            before = message.content or result.model_dump_json()
            after = compact_tool_text(action["tool_name"], action["arguments"], result)
            rendered = json.loads(after)
            assert rendered["status"] == result.status
            assert rendered.get("exit_code") == result.exit_code
            assert rendered.get("stdout_preview", "") == result.stdout_preview
            assert rendered.get("stderr_preview", "") == result.stderr_preview
            assert rendered.get("error") == (result.error.model_dump() if result.error else None)
            assert rendered.get("truncated", False) == result.truncated
            data = rendered.get("data", {})
            for key, value in result.data.items():
                if key == "simulated" and value is False:
                    continue
                if key == "matches" and action["tool_name"] == "search":
                    assert len(data[key]) == len(value)
                    for hit, formatted in zip(value, data[key], strict=True):
                        if isinstance(formatted, str):
                            assert f"{hit['path']}:{hit['line']}: {hit['text']}" in formatted
                            for context in [*hit.get("before", []), *hit.get("after", [])]:
                                assert context in formatted
                        else:
                            assert formatted == hit
                else:
                    assert data[key] == value
            failures += result.status != "succeeded"
            continuations += any(k == "read_ref" or k.startswith("read_") for k in data)
            counts[action["tool_name"]] += 1
            old_bytes += len(before.encode())
            new_bytes += len(after.encode())
    if not counts:
        raise ValueError("No tool results under */B/result.jsonl")
    return dict(
        results=sum(counts.values()),
        by_tool=dict(counts),
        non_success=failures,
        with_read_references=continuations,
        old_bytes=old_bytes,
        new_bytes=new_bytes,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path)
    print(json.dumps(replay(parser.parse_args().runs), indent=2))
