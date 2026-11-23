import pytest
from test_context_views import initialize, persist, round_messages

from coding_harness.config import ContextConfig
from coding_harness.context.evidence import compact_evidence, verify_compaction
from coding_harness.context.views import BoundedHistoryContext
from coding_harness.contracts.types import content_hash

pytestmark = pytest.mark.contract


def test_failed_command_digest_keeps_diagnostic_from_the_middle_of_output(store):
    run = initialize(store)
    reply, message = round_messages(run.run_id)
    call = reply.tool_calls[0].model_copy(
        update={"tool_name": "run_command", "arguments": {"argv": ["make"]}}
    )
    reply = reply.model_copy(update={"tool_calls": [call]})
    diagnostic = "src/main.c:18: error: incompatible argument type"
    result = message.tool_result.model_copy(
        update={
            "status": "failed",
            "exit_code": 1,
            "stdout_preview": "starting build\n" * 20 + diagnostic + "\n" + "cleanup\n" * 50,
            "stderr_preview": "building\n" * 40 + "linker terminated unexpectedly",
        }
    )
    latest = round_messages(run.run_id)
    persist(store, [reply, message.model_copy(update={"tool_result": result}), *latest])
    original = store.messages(run.run_id)
    config = ContextConfig(strategy="evidence_summary", max_input_tokens=16000)
    context = BoundedHistoryContext(store, config, [], "trusted")
    record, _ = compact_evidence(
        original, [original[0], *latest], config, context.envelope_hash, context.estimate, 16000
    )
    fact = record.groups[0].tools[0]
    assert diagnostic in fact.stdout_excerpt
    assert fact.stderr_excerpt.endswith("linker terminated unexpectedly")
    assert fact.excerpts_are_incomplete
    verify_compaction(record, original, context.envelope_hash, config)
    assert store.messages(run.run_id) == original


def test_digest_identifies_the_version_and_range_of_a_long_file_read(store):
    run = initialize(store)
    reply, message = round_messages(run.run_id)
    args = {"path": "parser.c", "start_line": 75, "max_lines": 30}
    call = reply.tool_calls[0].model_copy(update={"arguments": args})
    reply = reply.model_copy(update={"tool_calls": [call]})
    digest = content_hash("whole file")
    result = message.tool_result.model_copy(
        update={"data": {"content": "long source line\n" * 30, "content_hash": digest}}
    )
    latest = round_messages(run.run_id)
    persist(store, [reply, message.model_copy(update={"tool_result": result}), *latest])
    original = store.messages(run.run_id)
    config = ContextConfig(strategy="evidence_summary", max_input_tokens=16000)
    context = BoundedHistoryContext(store, config, [], "trusted")
    record, _ = compact_evidence(
        original, [original[0], *latest], config, context.envelope_hash, context.estimate, 16000
    )
    fact = record.groups[0].tools[0]
    assert digest in fact.result_data_excerpt
    assert fact.argument_metadata == args
    assert len(fact.result_data_excerpt) <= 256
    verify_compaction(record, original, context.envelope_hash, config)
