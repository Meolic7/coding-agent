import json

import pytest
from pydantic import ValidationError

from coding_harness.config import Config
from coding_harness.contracts.types import (
    Budget,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.runtime.run_setup import matches_tool_schema, tool_schema_hash
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.compact import CompactResults
from coding_harness.tools.hooks import PreToolDecision
from coding_harness.tools.schema import definitions, normalize

pytestmark = pytest.mark.contract


def turn(name, arguments):
    return [
        ToolCallDelta(index=0, tool_name=name, arguments_json=json.dumps(arguments)),
        TurnCompleted(stop_reason=StopReason.TOOLS),
    ]


def program(system, steps, files, *extra, budget=None, runner=None):
    app, runner, model, run = system(
        [
            turn("read_ptc", {"steps": steps}),
            *extra,
            [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
        ],
        budget=budget,
        runner=runner or InMemoryRunner(files, {}),
    )
    app.loop.tools.read_only_ptc = True
    return app, runner, model, run


def test_program_is_opt_in_and_pinned_in_recovered_setup():
    assert definitions(read_only_ptc=True)[:-1] == definitions()
    assert definitions(read_only_ptc=True)[-1].name == "read_ptc"
    with pytest.raises(LookupError):
        normalize("read_ptc", {"steps": [{"query": "target"}]})
    flags = dict(desktop_checks=False, investigations=False)
    config = Config(read_only_ptc=True)
    assert not matches_tool_schema(tool_schema_hash(), config=config, **flags)
    assert matches_tool_schema(tool_schema_hash(config=config), config=config, **flags)


@pytest.mark.parametrize(
    "steps",
    [
        [],
        [{"query": "x"}] * 4,
        [{"query": "x", "tool": "edit_file"}],
        [{"query": "x", "argv": ["echo"]}],
        [{"query": "x", "path": "../p"}],
        [{"query": "x", "glob": "../p"}],
        [{"path": "/x", "line": 1}],
        [{"query": "x", "line": 1}],
        [{"line": 1}],
        [{"query": "x", "take": 5}],
    ],
)
def test_no_dynamic_tool_names_commands_or_unsafe_paths(steps):
    with pytest.raises(ValidationError):
        normalize("read_ptc", {"steps": steps}, read_only_ptc=True)


async def test_fold_search_and_read_with_one_observation_and_versioned_edit(
    system, store, tmp_path
):
    source = "first\nTARGET\nbody\nnext\nlast\nhidden\n"
    app, runner, model, run = program(
        system,
        [
            {"query": "TARGET", "glob": "*.py", "take": 1, "before": 0, "after": 1},
            {"path": "a.py", "line": 4, "before": 1, "after": 1},
            {"query": "absent"},
        ],
        {"a.py": source, "other.py": source},
        turn("edit_file", {"path": "a.py", "edits": [{"old_text": "body", "new_text": "ok"}]}),
    )
    app.loop.tools.compact_results = CompactResults(
        LocalArtifacts(tmp_path, run.run_id), mode="balanced"
    )
    result = await app.execute(run.run_id)
    assert result.run.status == "COMPLETED" and result.run.tool_calls == 5
    assert [r.action.tool_name for r in runner.executions] == [
        "search",
        "search",
        "read_file",
        "edit_file",
    ]
    assert runner.files["a.py"] == source.replace("body", "ok")
    assert store.latest_file_hash(run.run_id, "other.py") is None
    messages = [m for m in model.requests[1].messages if m.role == "tool"]
    assert len(messages) == 1 and "hidden" not in messages[0].content
    data = json.loads(messages[0].content)["data"]
    assert data["no_match_steps"] == [3]
    assert len(data["snippets"]) == 1
    assert "content_hash" not in data["snippets"][0]
    assert data["snippets"][0]["content"] == "TARGET\nbody\nnext\nlast\n"
    assert runner.executions[-1].action.arguments["expected_hash"] == content_hash(source)
    assert len(store.attempts(run.run_id)) == 2
    events = store.events(run.run_id)
    for kind in ("ptc.started", "ptc.finished"):
        assert sum(e.kind == kind for e in events) == 3


async def test_read_budget_includes_internal_calls_and_prevents_next_step(system, store):
    app, runner, _, run = program(
        system, [{"query": "x"}], {"a.py": "x\n"}, budget=Budget(max_tool_calls=2)
    )
    result = await app.execute(run.run_id)
    assert result.run.error.code == "TOOL_CALL_BUDGET"
    assert result.run.tool_calls == 2
    assert [r.action.tool_name for r in runner.executions] == ["search"]
    assert store.attempts(run.run_id)[0].result.error.code == "TOOL_CALL_BUDGET"
    assert store.latest_file_hash(run.run_id, "a.py") is None


async def test_expansion_limited_to_four_ranges_and_shared_utf8_bytes(system, store):
    files = {f"{i}.py": "x" + "界" * 2500 for i in range(6)}
    app, runner, model, run = program(
        system, [{"query": "x", "take": 4}, {"path": "4.py", "line": 1}], files
    )
    result = await app.execute(run.run_id)
    assert result.run.status == "COMPLETED"
    page = model.requests[1].messages[-1].tool_result
    snippets = page.data["snippets"]
    assert page.truncated and len(snippets) == 4
    assert sum(len(s["content"].encode()) for s in snippets) <= 6144
    assert all(s["read_ref"] and s["next_column"] == len(s["content"]) + 1 for s in snippets)
    assert store.latest_file_hash(run.run_id, "4.py") is None
    assert len(runner.executions) == 5


@pytest.mark.parametrize("block", ["policy", "pre_hook"])
async def test_each_derived_read_is_authorized_and_hooked(system, store, block):
    seen = []

    class Policy(WorkspacePolicy):
        def evaluate(self, action, context):
            decision = super().evaluate(action, context)
            if action.tool_name == "read_file" and block == "policy":
                return decision.model_copy(update={"effect": "ASK", "reason_code": "REVIEW_READ"})
            return decision

    class Hooks:
        name = "test"

        async def before_tool(self, action, context):
            seen.append(("pre", action.tool_name))
            if action.tool_name == "read_file":
                return PreToolDecision(effect="deny")
            return PreToolDecision(effect="allow")

        async def after_tool(self, action, result, context):
            seen.append(("post", action.tool_name))
            return result

    app, runner, model, run = program(system, [{"query": "needle"}], {"a": "needle secret"})
    app.loop.tools.policy = Policy()
    app.loop.tools.pre_tool_hooks = (Hooks(),)
    app.loop.tools.post_tool_hooks = (Hooks(),)
    await app.execute(run.run_id)
    assert ("post", "search") in seen
    assert (("pre", "read_file") in seen) == (block == "pre_hook")
    assert [r.action.tool_name for r in runner.executions] == ["search"]
    answer = model.requests[1].messages[-1].tool_result
    assert answer.error.layer == "policy" and "secret" not in answer.model_dump_json()
    assert store.latest_file_hash(run.run_id, "a") is None


async def test_interrupted_child_read_stops_program_and_cleans_identity(system, store):
    from coding_harness.contracts.errors import CancellationRequested

    committed = []

    class Runner(InMemoryRunner):
        async def execute(self, request):
            if request.action.tool_name == "read_file":
                raise CancellationRequested()
            return await super().execute(request)

        async def result_committed(self, identity):
            committed.append(identity.attempt_id)

    runner = Runner({"a": "x", "b": "x"}, {})
    app, _, _, run = program(system, [{"query": "x"}], {}, runner=runner)
    summary = await app.execute(run.run_id)
    assert summary.run.error.code == "CANCEL_REQUESTED"
    assert len(committed) == 2
    assert store.attempts(run.run_id)[0].result.status == "cancelled"
    assert store.latest_file_hash(run.run_id, "a") is None


async def test_read_ptc_does_not_hide_stale_edits(system, store):
    class Runner(InMemoryRunner):
        async def execute(self, request):
            if request.action.tool_name == "edit_file":
                self.files["a"] = "new version"
            return await super().execute(request)

    app, runner, _, run = program(
        system,
        [{"path": "a", "line": 1}],
        {},
        turn("edit_file", {"path": "a", "edits": [{"old_text": "old", "new_text": "replaced"}]}),
        runner=Runner({"a": "old"}, {}),
    )
    await app.execute(run.run_id)
    assert store.attempts(run.run_id)[1].result.error.code == "FILE_CONFLICT"
    assert runner.files["a"] == "new version"
