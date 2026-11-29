import asyncio
import json
import sqlite3

import pytest

from coding_harness.bootstrap import FIXED, ORIGINAL, demo_turns
from coding_harness.contracts.types import (
    Budget,
    ErrorInfo,
    ModelError,
    RunStatus,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.testing import InMemoryRunner

pytestmark = pytest.mark.contract


def tool_turn(name="read_file", args=None):
    return [
        ToolCallDelta(
            index=0, tool_name=name, arguments_json=json.dumps(args or {"path": "calculator.py"})
        ),
        TurnCompleted(stop_reason=StopReason.TOOLS),
    ]


def final_turn(text="done"):
    return [TextDelta(text=text), TurnCompleted(stop_reason=StopReason.END)]


async def test_steering_preserves_tool_batch_pairing_and_closes_at_finalization(system, store):
    first = tool_turn()
    second = first[0].model_copy(update={"index": 1})
    app, runner, model, run = system([[first[0], second, first[-1]], final_turn()])
    execute = runner.execute
    count = 0

    async def during_batch(request):
        nonlocal count
        count += 1
        if count == 1:
            store.queue_instruction(run.run_id, "keep both results", "1" * 32)
        return await execute(request)

    class Finalizer:
        async def finalize(self, rid, output):
            with pytest.raises(ValueError, match="收尾"):
                store.queue_instruction(rid, "too late", "2" * 32)

    runner.execute = during_batch
    app.loop.finalizer = Finalizer()
    assert (await app.execute(run.run_id)).run.status == RunStatus.COMPLETED
    assert [m.role for m in model.requests[1].messages] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "user",
    ]
    assert model.requests[1].messages[-1].content == "keep both results"
    assert not store.pending_instructions(run.run_id)


async def test_read_edit_preset_test_final_are_observable_and_paired(system, store):
    rendered = []
    app, runner, model, run = system(demo_turns("success"), sink=rendered.append)
    summary = await app.execute(run.run_id)
    assert summary.run.status == RunStatus.COMPLETED
    assert summary.run.execution_mode == "simulated"
    assert summary.verification == "SIMULATED_NOT_GRADED"
    assert runner.files["calculator.py"] == FIXED
    assert [r.action.tool_name for r in runner.executions] == [
        "read_file",
        "edit_file",
        "run_command",
    ]
    assert len(model.requests) == 4
    assert "".join(rendered) == summary.run.final_output
    assert len(model.requests[-1].messages) == 7
    calls = [call.tool_call_id for m in summary.messages for call in m.tool_calls]
    results = [m.tool_result.tool_call_id for m in summary.messages if m.tool_result]
    assert calls == results
    assert all(u.cost is None and u.input_tokens is None for u in summary.usage)
    events = store.events(run.run_id)
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    assert [e.payload["attempt_id"] for e in events if e.kind == "tool.started"] == [
        request.attempt_id for request in runner.executions
    ]
    assert events[-1].kind == "run.completed"
    assert events[-2].payload["phase"] == "finalizing"


@pytest.mark.parametrize(
    "name,args,code",
    [
        ("host_shell", {"argv": ["true"]}, "UNKNOWN_TOOL"),
        ("read_file", {"path": "../secret"}, "INVALID_TOOL_ARGUMENTS"),
        ("read_file", {"path": "calculator.py", "network": "host"}, "INVALID_TOOL_ARGUMENTS"),
        ("read_file", {"path": "calculator.py", "max_bytes": "3"}, "INVALID_TOOL_ARGUMENTS"),
        ("run_command", {"argv": "pytest -q"}, "INVALID_TOOL_ARGUMENTS"),
        (
            "edit_file",
            {"path": "calculator.py", "operation": "update", "content": "oops"},
            "INVALID_TOOL_ARGUMENTS",
        ),
    ],
)
async def test_invalid_calls_return_denial_without_runner_execution(system, name, args, code):
    app, runner, _, run = system([tool_turn(name, args), final_turn()])
    summary = await app.execute(run.run_id)
    assert summary.run.status == RunStatus.COMPLETED
    assert runner.executions == []
    assert runner.files["calculator.py"] == ORIGINAL
    assert summary.attempts[0].result.error.code == code
    assert summary.attempts[0].status == "DENIED"


@pytest.mark.parametrize(
    "events,code",
    [
        (
            [ToolCallDelta(index=0, tool_name="edit_file", arguments_json='{"path":')],
            "STREAM_INTERRUPTED",
        ),
        (
            [
                ToolCallDelta(index=0, tool_name="edit_file", arguments_json='{"path":'),
                TurnCompleted(stop_reason=StopReason.TOOLS),
            ],
            "INVALID_TOOL_JSON",
        ),
        (
            [
                ToolCallDelta(
                    index=0, tool_name="read_file", arguments_json='{"path":"x","path":"y"}'
                ),
                TurnCompleted(stop_reason=StopReason.TOOLS),
            ],
            "INVALID_TOOL_JSON",
        ),
        (
            [
                ToolCallDelta(index=0, tool_name="read_file", arguments_json='{"path":NaN}'),
                TurnCompleted(stop_reason=StopReason.TOOLS),
            ],
            "INVALID_TOOL_JSON",
        ),
        ([TurnCompleted(stop_reason=StopReason.END)], "EMPTY_FINAL_OUTPUT"),
        (
            [TextDelta(text="done"), TurnCompleted(stop_reason=StopReason.LENGTH)],
            "MODEL_STOP_LENGTH",
        ),
        (
            [
                ToolCallDelta(index=0, tool_name="edit_file", arguments_json='{"content":"<svg'),
                TurnCompleted(stop_reason=StopReason.LENGTH),
            ],
            "MODEL_STOP_LENGTH",
        ),
        (
            [TextDelta(text="done"), TurnCompleted(stop_reason=StopReason.UNKNOWN)],
            "MODEL_STOP_UNKNOWN",
        ),
        (
            [TextDelta(text="done"), TurnCompleted(stop_reason=StopReason.CANCELLED)],
            "MODEL_STOP_CANCELLED",
        ),
        ([TurnCompleted(stop_reason=StopReason.TOOLS)], "STOP_REASON_MISMATCH"),
        (
            [
                ModelError(
                    error=ErrorInfo(
                        code="PROVIDER_UNAVAILABLE", layer="model", message="unavailable"
                    )
                )
            ],
            "PROVIDER_UNAVAILABLE",
        ),
        ([TextDelta(text="x" * 65537)], "MODEL_OUTPUT_LIMIT"),
    ],
)
async def test_bad_model_turn_never_executes_partial_calls(system, events, code):
    # With no repair attempts left, preserve the terminal error for the rejected batch.
    app, runner, _, run = system([events], budget=Budget(max_repeated_failures=1))
    summary = await app.execute(run.run_id)
    assert summary.run.status == RunStatus.FAILED
    assert summary.run.error.code == code
    assert summary.run.model_turns == 1
    assert len(summary.usage) == 1 and summary.usage[0].source == "unknown"
    assert runner.executions == []


@pytest.mark.parametrize(
    "arguments,diagnostic",
    [
        ('{"path":\n}', "第 2 行，第 1 列"),
        ('{"path":1,"path":2}', "字段 path 重复"),
        ('{"n":NaN}', "NaN"),
        ("[]", "JSON 对象"),
    ],
)
async def test_repair_tool_json_discards_entire_batch_and_shows_the_retry(
    system, store, tmp_path, arguments, diagnostic
):
    from coding_harness.runtime.desktop_trace import read_trace

    malformed = [
        tool_turn()[0],
        ToolCallDelta(index=1, tool_name="read_file", arguments_json=arguments),
        TurnCompleted(stop_reason=StopReason.TOOLS),
    ]
    app, runner, model, run = system([malformed, tool_turn(), final_turn()])
    result = await app.execute(run.run_id)
    assert result.run.status == RunStatus.COMPLETED and result.run.model_turns == 3
    assert len(runner.executions) == 1 and result.run.tool_calls == 1
    feedback = model.requests[1].messages[-1]
    assert feedback.role == "user" and "2/2" in feedback.content and diagnostic in feedback.content
    assert not model.requests[0].messages[-1].model_turn_id
    assert feedback in store.messages(run.run_id)
    trace = read_trace(tmp_path / "control", run.run_id)
    assert any(s.title == "JSON 参数校验反馈" and s.detail == feedback.content for s in trace.steps)
    assert any("重试第 1 轮" in s.title and s.status == "SETTLED" for s in trace.steps)


async def test_json_repair_respects_model_turn_budget(system):
    bad = [
        ToolCallDelta(index=0, tool_name="read_file", arguments_json="{"),
        TurnCompleted(stop_reason=StopReason.TOOLS),
    ]
    app, runner, model, run = system([bad, tool_turn()], budget=Budget(max_model_turns=1))
    result = await app.execute(run.run_id)
    assert result.run.error.code == "MODEL_TURN_BUDGET"
    assert len(model.requests) == 1 and not runner.executions


async def test_truncated_edit_recovers_without_replaying_previous_tools(system):
    truncated = [
        ToolCallDelta(index=0, tool_name="edit_file", arguments_json='{"content":"'),
        TurnCompleted(stop_reason=StopReason.LENGTH),
    ]
    app, runner, model, run = system(
        [
            tool_turn(),
            truncated,
            tool_turn(
                "edit_file", {"operation": "create", "path": "result.txt", "content": "done"}
            ),
            final_turn(),
        ]
    )
    summary = await app.execute(run.run_id)
    assert summary.run.status == RunStatus.COMPLETED
    assert [x.action.tool_name for x in runner.executions] == ["read_file", "edit_file"]
    assert "MODEL_STOP_LENGTH" in model.requests[2].messages[-1].content


async def test_budget_stops_mid_batch_and_preserves_every_result_pair(system):
    batch = [
        ToolCallDelta(index=i, tool_name="read_file", arguments_json='{"path":"calculator.py"}')
        for i in range(3)
    ] + [TurnCompleted(stop_reason=StopReason.TOOLS)]
    app, runner, model, run = system([batch], budget=Budget(max_tool_calls=1))
    summary = await app.execute(run.run_id)
    assert summary.run.status == RunStatus.BUDGET_EXCEEDED
    assert summary.run.error.code == "TOOL_CALL_BUDGET"
    assert len(model.requests) == len(runner.executions) == 1
    assert [a.status for a in summary.attempts] == ["SUCCEEDED", "NOT_EXECUTED", "NOT_EXECUTED"]
    calls = [c.tool_call_id for m in summary.messages for c in m.tool_calls]
    results = [m.tool_result.tool_call_id for m in summary.messages if m.tool_result]
    assert calls == results
    assert summary.run.tool_calls == 1


async def test_model_turn_budget_is_checked_before_request(system):
    app, runner, model, run = system(demo_turns("success"), budget=Budget(max_model_turns=1))
    summary = await app.execute(run.run_id)
    assert summary.run.status == RunStatus.BUDGET_EXCEEDED
    assert len(model.requests) == 1 and len(runner.executions) == 1
    assert runner.files["calculator.py"] == ORIGINAL


async def test_failed_test_exit_is_returned_to_model_without_system_failure(system):
    runner = InMemoryRunner({}, {("pytest", "-q"): (1, "test failed", "separate stderr")})
    app, _, model, run = system(
        [
            tool_turn("run_command", {"argv": ["pytest", "-q"]}),
            final_turn("tests failed"),
        ],
        runner=runner,
    )
    summary = await app.execute(run.run_id)
    assert summary.run.status == RunStatus.COMPLETED
    result = model.requests[-1].messages[-1].tool_result
    assert result.exit_code == 1 and result.status == "failed"
    assert result.stdout_preview == "test failed" and result.stderr_preview == "separate stderr"


async def test_repeated_denials_have_a_bound(system):
    app, _, model, run = system(
        [tool_turn("unknown") for _ in range(4)], budget=Budget(max_repeated_failures=2)
    )
    summary = await app.execute(run.run_id)
    assert summary.run.status == RunStatus.FAILED
    assert summary.run.error.code == "REPEATED_TOOL_FAILURES"
    assert len(model.requests) == 2


async def test_stale_hash_keeps_file_unchanged(system):
    app, runner, _, run = system(
        [
            tool_turn(
                "edit_file",
                {
                    "path": "calculator.py",
                    "operation": "update",
                    "expected_hash": content_hash("stale"),
                    "content": FIXED,
                },
            ),
            final_turn(),
        ]
    )
    summary = await app.execute(run.run_id)
    assert runner.files["calculator.py"] == ORIGINAL
    assert summary.attempts[0].result.error.code == "FILE_CONFLICT"


async def test_result_commit_failure_leaves_intent_and_does_not_replay(system, store, monkeypatch):
    app, runner, _, run = system(
        [
            tool_turn(
                "edit_file",
                {
                    "path": "calculator.py",
                    "operation": "update",
                    "expected_hash": content_hash(ORIGINAL),
                    "content": ORIGINAL + "# marker\n",
                },
            )
        ]
    )

    def fail_commit(*_):
        raise sqlite3.OperationalError("injected write failure")

    monkeypatch.setattr(store, "finish_attempt", fail_commit)
    with pytest.raises(sqlite3.OperationalError):
        await app.execute(run.run_id)
    assert store.read_run(run.run_id).status == RunStatus.RUNNING
    assert store.attempts(run.run_id)[0].status == "STARTED"
    with pytest.raises(ValueError, match="transition"):
        await app.execute(run.run_id)
    assert runner.files["calculator.py"].count("# marker") == 1
    assert len(runner.executions) == 1


async def test_model_timeout_records_unknown_usage_and_budget_stop(system):
    class HangingModel:
        async def stream(self, request):
            await asyncio.Event().wait()
            yield TextDelta(text="unreachable")

    app, runner, _, run = system([], model=HangingModel(), budget=Budget(max_active_seconds=1))
    summary = await app.execute(run.run_id)
    assert summary.run.status == RunStatus.BUDGET_EXCEEDED
    assert summary.run.error.code == "ACTIVE_TIME_BUDGET"
    assert summary.usage[0].cost is None
    assert not runner.executions


@pytest.mark.parametrize("stop_confirmed", [True, False])
async def test_investigation_timeout_depends_on_confirmed_reader_cleanup(system, stop_confirmed):
    from coding_harness.contracts.errors import ExecutionUncertain

    class BlockedInvestigation:
        async def execute(self, call, context):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if not stop_confirmed:
                    raise ExecutionUncertain("Reader cleanup unconfirmed") from None
                raise

    app, _, _, run = system(
        [tool_turn("investigate", {"questions": ["Find the caller"]})],
        budget=Budget(max_active_seconds=1),
    )
    app.loop.tools.investigations = BlockedInvestigation()
    summary = await app.execute(run.run_id)
    assert summary.run.status == (
        RunStatus.BUDGET_EXCEEDED if stop_confirmed else RunStatus.RECOVERY_REQUIRED
    )
    assert summary.attempts[0].status == ("CANCELLED" if stop_confirmed else "STARTED")


async def test_tool_timeout_preserves_uncertainty_instead_of_claiming_stop(system):
    class HangingRunner(InMemoryRunner):
        async def execute(self, request):
            await super().execute(request)
            await asyncio.Event().wait()

    runner = HangingRunner({"calculator.py": ORIGINAL}, {})
    app, _, _, run = system([tool_turn()], runner=runner, budget=Budget(max_active_seconds=1))
    summary = await app.execute(run.run_id)
    assert summary.run.status == RunStatus.RECOVERY_REQUIRED
    assert summary.attempts[0].status == "STARTED"
    assert summary.run.error.code == "EXECUTION_UNCERTAIN"


async def test_provider_exception_is_classified_without_leaking_exception_text(system, store):
    class BrokenModel:
        async def stream(self, request):
            yield TextDelta(text="starting")
            raise RuntimeError("Authorization: SYNTHETIC_API_KEY")

    app, runner, _, run = system([], model=BrokenModel())
    summary = await app.execute(run.run_id)
    assert summary.run.error.code == "MODEL_STREAM_ERROR"
    assert "SYNTHETIC_API_KEY" not in summary.model_dump_json()
    assert "SYNTHETIC_API_KEY" not in str(store.events(run.run_id))
    assert not runner.executions


@pytest.mark.parametrize(
    "events,code",
    [
        ([TextDelta(text="")] * 10001, "MODEL_EVENT_LIMIT"),
        ([{"kind": "new_event"}], "INVALID_MODEL_EVENT"),
        (
            [
                ToolCallDelta(index=0, tool_name="read_file", arguments_json="[" * 1200),
                TurnCompleted(stop_reason=StopReason.TOOLS),
            ],
            "INVALID_TOOL_JSON",
        ),
    ],
)
async def test_stream_event_and_parser_limits_fail_closed(system, events, code):
    class RawModel:
        async def stream(self, request):
            for event in events:
                yield event

    app, runner, _, run = system([], model=RawModel())
    summary = await app.execute(run.run_id)
    assert summary.run.error.code == code
    assert not runner.executions
