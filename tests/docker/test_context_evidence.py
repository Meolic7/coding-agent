"""Real Docker evidence transport acceptance; no summarizer or paid model is used."""

import asyncio
import json
import os

import pytest

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config, ContextConfig, SandboxConfig
from coding_harness.context.evidence import verify_compaction
from coding_harness.contracts.compaction import CompactionRecord
from coding_harness.contracts.types import RunStatus, StopReason, TextDelta, TurnCompleted
from coding_harness.models.scripted import ScriptedModel
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker


async def test_real_file_reads_compact_as_cited_evidence_without_overwriting_history(tmp_path):
    sandbox = SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE"))
    report = await asyncio.to_thread(docker_report, sandbox)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)
    project, state = tmp_path / "project", tmp_path / "control"
    await asyncio.to_thread(project.mkdir)
    await asyncio.to_thread((project / "large.txt").write_text, "x" * 5000)
    store = SQLiteStore(state / "state.sqlite3")
    workspace = None
    try:
        config = Config(
            sandbox=sandbox,
            context=ContextConfig(
                strategy="evidence_summary",
                max_input_tokens=18000,
                keep_recent_rounds=1,
                summary_max_input_tokens=4096,
            ),
        )
        script = ScriptDefinition(
            turns=[
                *[_tool("read_file", {"path": "large.txt"}) for _ in range(5)],
                [TextDelta(text="Scripted finish"), TurnCompleted(stop_reason=StopReason.END)],
            ]
        )
        application, run, workspace = build_docker_run(
            state,
            config,
            script,
            project,
            "Preserve this user constraint",
            lambda _: None,
            store,
            report,
        )
        model = ScriptedModel(script.turns)
        application.loop.model = model
        result = await application.execute(run.run_id)
        assert result.run.status == RunStatus.COMPLETED and result.run.model_turns == 6
        assert result.run.tool_calls == len(store.attempts(run.run_id)) == 5
        assert any(
            m.message_id.startswith("evidence_view_")
            for request in model.requests
            for m in request.messages
        )
        assert all(not m.message_id.startswith("evidence_view_") for m in result.messages)
        context = application.loop.context
        for event in store.events(run.run_id):
            if event.kind == "context.compacted":
                record = CompactionRecord.model_validate_json(json.dumps(event.payload["record"]))
                verify_compaction(
                    record,
                    result.messages[: record.source_messages],
                    context.envelope_hash,
                    config.context,
                )
        assert store.model_requests(run.run_id) == []
        usage = store.usages(run.run_id)
        assert len(usage) == 6
        assert all(item.source == "unknown" and item.cost is None for item in usage)
        assert (project / "large.txt").read_text() == "x" * 5000
    finally:
        try:
            if workspace is not None and workspace.ready:
                await workspace.cleanup()
        finally:
            store.close()
