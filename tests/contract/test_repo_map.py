import asyncio
import json

import pytest

from coding_harness.contracts.types import StopReason, TextDelta, ToolCallDelta, TurnCompleted
from coding_harness.testing import InMemoryRunner

pytestmark = pytest.mark.contract


async def test_ranked_multilingual_outline_joins_parallel_reads(system):
    files = {
        "pkg/core.py": "class Engine:\n    def run(self, mode: str): pass\n",
        "client.ts": "export interface Client {}\n",
        "store.go": "type Store struct {}\n",
        "tests/ignored.py": "def ignored(): pass",
    }
    files.update(
        {f"u{i}.py": "from pkg.core import Engine\ndef service(): pass" for i in range(54)}
    )
    active = 0
    peak = 0

    class SlowReads(InMemoryRunner):
        async def execute(self, request):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            try:
                await asyncio.sleep(0.025)
                return await super().execute(request)
            finally:
                active -= 1

    actions = [
        ("repo_map", {"max_tokens": 1024, "glob": "!tests/**"}),
        ("read_file", {"path": "client.ts"}),
        ("search", {"query": "Engine"}),
    ]
    app, _, model, run = system(
        [
            [
                *[
                    ToolCallDelta(index=i, tool_name=name, arguments_json=json.dumps(args))
                    for i, (name, args) in enumerate(actions)
                ],
                TurnCompleted(stop_reason=StopReason.TOOLS),
            ],
            [TextDelta(text="Finished"), TurnCompleted(stop_reason=StopReason.END)],
        ],
        runner=SlowReads(files, {}),
    )
    app.loop.tools.code_intelligence = True
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED" and peak >= 2
    result = next(m.tool_result for m in model.requests[-1].messages if m.tool_result)
    assert result.status == "succeeded" and result.truncated
    outline = result.data["outline"]
    assert len(outline.encode()) <= 1024 and outline.startswith("pkg/core.py")
    assert "2 def run(self, mode: str)" in outline and "tests/" not in outline
    assert "Client" in outline and "Store struct" in outline
