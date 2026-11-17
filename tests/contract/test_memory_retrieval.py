"""Synthetic execution records and actual trusted byte-reading workers; no target code executes."""

import asyncio
import hashlib
import json
import os

import pytest
from pydantic import ValidationError
from test_memory import FILES, IMAGE, attempt, source

from coding_harness.config import Config, ContextConfig, MemoryConfig, SandboxConfig
from coding_harness.context.memory import ProjectMemoryContext
from coding_harness.context.views import BoundedHistoryContext
from coding_harness.contracts.memory import ObservedCommand
from coding_harness.contracts.types import (
    Budget,
    Message,
    RunStatus,
    ToolCall,
    content_hash,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.memory.retrieval import select_memories
from coding_harness.models.openai_compatible import SYSTEM_PROMPT
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.workspaces import create_snapshot
from coding_harness.tools.schema import definitions, normalize

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot adapter"),
]
MEMORY = MemoryConfig(mode="observed_test_commands", max_input_tokens=4096)


def prepared(tmp_path, *, argv=None):
    service, old, observed, old_root = source(tmp_path, argv=argv)
    memory = service.record(old.run_id, observed.attempt_id)
    store = service.store
    run = Application.initialize_run(
        store,
        "SYNTHETIC target; preserve this user constraint",
        Budget(),
        content_hash("target"),
        memory.project_id,
        "docker",
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    snapshot = create_snapshot(
        service.project, service.state_dir / "runs" / run.run_id / "snapshot"
    )
    store.event(
        run.run_id,
        "workspace.prepared",
        {
            "snapshot_id": snapshot.snapshot_id,
            "manifest_hash": snapshot.manifest_hash,
            "image_id": IMAGE,
        },
    )
    return service, memory, run, old_root


def context(service, *, limit=30000, memory=MEMORY):
    return BoundedHistoryContext(
        service.store,
        ContextConfig(strategy="none", max_input_tokens=limit),
        definitions(),
        SYSTEM_PROMPT,
        augmenter=ProjectMemoryContext(service.store, service.state_dir, memory),
    )


def observe(service, run, tool, args=None, exit_code=0):
    action = normalize(tool, args or {"argv": ["python", "-m", "pytest", "-q", "tests"]})
    call = ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=new_id("turn"),
        tool_name=tool,
        arguments=action.arguments,
    )
    service.store.append_message(
        Message(
            run_id=run.run_id, role="assistant", model_turn_id=call.model_turn_id, tool_calls=[call]
        )
    )
    return attempt(
        service.store, run, tool, args, exit_code=exit_code, tool_call_id=call.tool_call_id
    )


async def test_verified_references_are_derived_bounded_and_do_not_rewrite_history(tmp_path):
    service, memory, run, _ = prepared(tmp_path)
    store = service.store
    original = store.messages(run.run_id)
    try:
        selection = select_memories(service.state_dir, run.run_id, MEMORY)
        assert (
            selection.status == "SELECTED" and selection.references[0].memory_id == memory.memory_id
        )
        view = context(service)
        selected = await view.build(run.run_id)
        assert len(selected) == len(original) + 1 and selected[0] == original[0]
        assert selected[1].role == "assistant" and "UNTRUSTED HISTORICAL" in selected[1].content
        assert (
            memory.memory_id in selected[1].content
            and memory.source_attempt_id in selected[1].content
        )
        assert "DO_NOT_RETAIN_OUTPUT_CANARY" not in selected[1].content
        assert "raise RuntimeError" not in selected[1].content
        assert view.estimate(selected) - view.estimate(original) <= MEMORY.max_input_tokens
        assert view.estimate(selected) <= view.limit
        assert store.messages(run.run_id) == original
        assert await view.build(run.run_id) == selected
        event = store.events(run.run_id)[-1]
        assert event.payload["dropped_messages"] == 0
        assert event.payload["derived_message_ids"] == [selected[1].message_id]
        assert store.read_memory(memory.project_id, memory.memory_id).validity == "UNCHECKED"
        assert store.model_requests(run.run_id) == [] and store.attempts(run.run_id) == []
    finally:
        store.close()


async def test_opt_in_build_memory_reference_requires_same_frozen_bytes(tmp_path):
    argv = ["python", "-m", "build", "--no-isolation", "--wheel"]
    service, memory, run, old_root = prepared(tmp_path, argv=argv)
    build_mode = MemoryConfig(mode="observed_test_and_build_commands", max_input_tokens=4096)
    store = service.store
    try:
        original = store.messages(run.run_id)
        refused = select_memories(service.state_dir, run.run_id, MEMORY)
        assert refused.references == [] and refused.skipped == {"MEMORY_KIND_DISABLED": 1}
        assert await context(service).build(run.run_id) == original
        view = context(service, memory=build_mode)
        selected = await view.build(run.run_id)
        assert len(selected) == len(original) + 1
        references = json.loads(selected[1].content.split("\n", 1)[1])
        assert references[0]["command"]["argv"] == argv
        assert references[0]["source_evidence_hash"] == memory.source_evidence_hash
        assert store.messages(run.run_id) == original
        assert store.attempts(run.run_id) == [] and store.model_requests(run.run_id) == []
        next((old_root / "snapshot" / "blobs").iterdir()).write_bytes(b"tampered")
        assert await view.build(run.run_id) == original
    finally:
        store.close()


@pytest.mark.parametrize(
    "change",
    ["disabled", "stale", "image", "policy", "record", "source_blob", "baseline_blob", "read_only"],
)
async def test_invalid_reference_or_baseline_cannot_reach_context(tmp_path, change):
    service, memory, run, old_root = prepared(tmp_path)
    store = service.store
    try:
        if change == "disabled":
            service.disable(memory.memory_id)
        elif change == "stale":
            new = memory.model_copy(update={"source_manifest_hash": "0" * 64})
            store.db.execute("UPDATE memories SET data=?", (new.model_dump_json(),))
        elif change == "image":
            new = memory.model_copy(update={"image_id": "sha256:" + "0" * 64})
            store.db.execute("UPDATE memories SET data=?", (new.model_dump_json(),))
        elif change == "policy":
            new = memory.model_copy(update={"policy_revision": "different-policy"})
            store.db.execute("UPDATE memories SET data=?", (new.model_dump_json(),))
        elif change == "record":
            new = memory.model_copy(
                update={"content": ObservedCommand(argv=["pytest", "-q"], cwd=".")}
            )
            store.db.execute("UPDATE memories SET data=?", (new.model_dump_json(),))
        elif change == "source_blob":
            next((old_root / "snapshot/blobs").iterdir()).write_bytes(b"corrupt")
        elif change == "baseline_blob":
            next(
                (service.state_dir / "runs" / run.run_id / "snapshot/blobs").iterdir()
            ).write_bytes(b"corrupt")
        else:
            # Project movement/changes after import are not read; only the frozen baseline is used.
            service.project.rename(service.project.with_name("moved"))
        selected = await context(service).build(run.run_id)
        if change == "read_only":
            assert len(selected) == 2
        else:
            assert selected == store.messages(run.run_id)
            assert not any(
                e.payload.get("memory_ids")
                for e in store.events(run.run_id)
                if e.kind == "context.memory_selected"
            )
    finally:
        store.close()


@pytest.mark.parametrize("tool,code", [("edit_file", 0), ("run_command", 0), ("run_command", 1)])
async def test_memory_is_withheld_after_any_potential_workspace_mutation(tmp_path, tool, code):
    service, _, run, _ = prepared(tmp_path)
    try:
        args = (
            {
                "path": "src/value.py",
                "operation": "update",
                "expected_hash": content_hash(FILES["src/value.py"].decode()),
                "content": "# changed",
            }
            if tool == "edit_file"
            else None
        )
        observe(service, run, tool, args, exit_code=code)
        result = select_memories(service.state_dir, run.run_id, MEMORY)
        assert result.reason_code == "WORKSPACE_MUTATION_OBSERVED" and result.references == []
        assert await context(service).build(run.run_id) == service.store.messages(run.run_id)
    finally:
        service.store.close()


async def test_read_tools_preserve_memory_and_budget_cannot_displace_user_constraints(tmp_path):
    service, _, run, _ = prepared(tmp_path)
    try:
        observe(service, run, "read_file", {"path": "src/value.py"})
        view = context(service)
        assert len(await view.build(run.run_id)) == len(service.store.messages(run.run_id)) + 1
        view.limit = view.estimate(service.store.messages(run.run_id)) + 10
        selected = await view.build(run.run_id)
        assert selected == service.store.messages(run.run_id)
        assert service.store.events(run.run_id)[-2].payload["skipped"]["CONTEXT_BUDGET"] == 1
        tiny = context(
            service, memory=MemoryConfig(mode="observed_test_commands", max_input_tokens=128)
        )
        assert await tiny.build(run.run_id) == selected
    finally:
        service.store.close()


@pytest.mark.parametrize(
    "fault", ["timeout", "truncated", "invalid", "replaced_command", "disabled_race"]
)
async def test_worker_failure_or_changed_snapshot_never_injects_partial_references(
    tmp_path, monkeypatch, fault
):
    service, memory, run, _ = prepared(tmp_path)
    selection = select_memories(service.state_dir, run.run_id, MEMORY)
    if fault == "replaced_command":
        reference = selection.references[0].model_copy(
            update={"command": ObservedCommand(argv=["pytest", "-p", "untrusted"], cwd=".")}
        )
        selection = selection.model_copy(update={"references": [reference]})

    async def call(*args, **kwargs):
        if fault == "timeout":
            raise TimeoutError("CANARY_NEVER_REPORT_EXCEPTION")
        if fault == "disabled_race":
            service.disable(memory.memory_id)
        return DockerOutput(
            0,
            b"{}" if fault == "invalid" else selection.model_dump_json().encode(),
            b"",
            truncated=fault == "truncated",
        )

    monkeypatch.setattr("coding_harness.context.memory.BoundedProcess.call", call)
    try:
        selected = await context(service).build(run.run_id)
        assert selected == service.store.messages(run.run_id)
        assert "CANARY_NEVER_REPORT_EXCEPTION" not in str(service.store.events(run.run_id))
    finally:
        service.store.close()


async def test_worker_cancellation_propagates_without_model_dispatch(tmp_path, monkeypatch):
    service, _, run, _ = prepared(tmp_path)

    async def cancel(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr("coding_harness.context.memory.BoundedProcess.call", cancel)
    try:
        with pytest.raises(asyncio.CancelledError):
            await context(service).build(run.run_id)
        assert service.store.model_requests(run.run_id) == []
    finally:
        service.store.close()


async def test_registered_namespace_never_starts_retrieval_worker(tmp_path, monkeypatch):
    service, _, run, _ = prepared(tmp_path)
    service.store.event(run.run_id, "run.registered_trial", {})

    async def forbidden(*args, **kwargs):
        pytest.fail("Evaluations must not read memory")

    monkeypatch.setattr("coding_harness.context.memory.BoundedProcess.call", forbidden)
    try:
        assert await context(service).build(run.run_id) == service.store.messages(run.run_id)
        assert (
            select_memories(service.state_dir, run.run_id, MEMORY).reason_code
            == "EVALUATION_MEMORY_DISABLED"
        )
    finally:
        service.store.close()


def test_opt_in_requires_bounded_context_and_disabled_configuration_identity_is_compatible():
    default = Config()
    assert default.memory is None
    assert default.revision == content_hash(default.model_dump_json(exclude={"memory"}))
    with pytest.raises(ValidationError):
        Config(memory=MEMORY)
    enabled = Config(context=ContextConfig(strategy="none", max_input_tokens=30000), memory=MEMORY)
    assert enabled.revision == content_hash(
        enabled.model_dump_json(exclude={"context": {"summary_max_input_tokens"}})
    )


def test_legacy_saved_configuration_without_memory_keeps_approval_continuation_binding(
    tmp_path, monkeypatch
):
    from test_cli_continue import paused

    from coding_harness.runtime.run_setup import load_setup
    from coding_harness.state.sqlite import SQLiteStore

    state, _, _, run_id, _, config = paused(tmp_path, monkeypatch)
    path = state / run_id / "run-setup.json"
    data = json.loads(path.read_text())
    data["config"].pop("memory")
    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        anchor = next(e for e in store.events(run_id) if e.kind == "run.setup_saved")
        updated = anchor.model_copy(
            update={"payload": {**anchor.payload, "setup_hash": hashlib.sha256(raw).hexdigest()}}
        )
        store.db.execute(
            "UPDATE events SET data=? WHERE run_id=? AND seq=?",
            (updated.model_dump_json(), run_id, anchor.seq),
        )
        assert load_setup(store, state, run_id).config == config
    finally:
        store.close()


async def test_real_bootstrap_with_fake_transport_includes_memory_then_revokes_after_command(
    tmp_path, monkeypatch
):
    from test_docker_runner import report
    from test_docker_workspace import VolumeDocker

    from coding_harness.bootstrap import _tool, build_docker_run
    from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted
    from coding_harness.models.scripted import ScriptedModel
    from coding_harness.models.scripts import ScriptDefinition

    service, old, observed, _ = source(tmp_path)
    service.record(old.run_id, observed.attempt_id)
    monkeypatch.setattr("test_docker_runner.IMAGE", IMAGE)
    config = Config(
        sandbox=SandboxConfig(image=IMAGE),
        context=ContextConfig(strategy="none", max_input_tokens=30000),
        memory=MEMORY,
    )
    script = ScriptDefinition(
        turns=[
            _tool("read_file", {"path": "src/value.py"}),
            _tool("run_command", {"argv": ["pytest", "-q", "tests"]}),
            [TextDelta(text="Synthetic finish"), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )
    try:
        application, run, _ = build_docker_run(
            service.state_dir,
            config,
            script,
            service.project,
            "SYNTHETIC read and command",
            lambda _: None,
            service.store,
            report().model_copy(update={"image_reference": IMAGE}),
            client=VolumeDocker("unbound"),
        )
        model = ScriptedModel(script.turns)
        application.loop.model = model
        result = await application.execute(run.run_id)
        assert result.run.status == RunStatus.COMPLETED
        assert len(model.requests) == 3
        assert any("UNTRUSTED HISTORICAL" in m.content for m in model.requests[0].messages)
        assert any("UNTRUSTED HISTORICAL" in m.content for m in model.requests[1].messages)
        assert not any("UNTRUSTED HISTORICAL" in m.content for m in model.requests[2].messages)
        assert all(
            "UNTRUSTED HISTORICAL" not in m.content for m in service.store.messages(run.run_id)
        )
        assert len(service.store.attempts(run.run_id)) == 2 and result.run.tool_calls == 2
    finally:
        service.store.close()


def test_registered_bootstrap_rejects_memory_before_allocating_any_role(tmp_path, monkeypatch):
    from test_docker_runner import report
    from test_docker_workspace import VolumeDocker
    from test_trial_registry import setup

    from coding_harness.bootstrap import build_docker_run
    from coding_harness.contracts.registry import TrialReference
    from coding_harness.state.trials import RegistryRejected

    store, registry, record, state, bundle, config, script, task, project = setup(
        tmp_path, monkeypatch
    )
    config = config.model_copy(
        update={"context": ContextConfig(strategy="none", max_input_tokens=30000), "memory": MEMORY}
    )
    client = VolumeDocker("unbound")
    try:
        with pytest.raises(RegistryRejected, match="EVALUATION_MEMORY_DISABLED"):
            build_docker_run(
                state,
                config,
                script,
                project,
                task,
                lambda _: None,
                store,
                report().model_copy(update={"image_reference": bundle.manifest.image_ref}),
                client=client,
                trial=TrialReference(plan_id=record.plan.plan_id, trial_id="F01-1"),
            )
        assert registry.bindings(record.plan.plan_id) == [] and client.calls == []
    finally:
        store.close()


def test_memory_enabled_sources_cannot_count_as_disabled_memory_evaluations_or_lose_usage(tmp_path):
    from test_reporting import FIXTURES, plan, recorded

    from coding_harness.evaluation.reporting import summarize_plan

    store, state, slot = recorded(tmp_path, live_ledger=True, unsettled=True)
    try:
        event = next(e for e in store.events(slot.agent_run_id) if e.kind == "model.configured")
        event = event.model_copy(
            update={"payload": {**event.payload, "memory_mode": "observed_test_commands"}}
        )
        store.db.execute(
            "UPDATE events SET data=? WHERE run_id=? AND seq=?",
            (event.model_dump_json(), event.run_id, event.seq),
        )
        report = summarize_plan(plan(slot), FIXTURES, state)
        assert report.trials[0].reason == "EVALUATION_MEMORY_NOT_DISABLED"
        assert report.summary.passed == 0 and report.usage.model_requests_started == 1
        assert report.usage.unsettled_model_requests == 1 and report.usage.cost_usd_total is None
    finally:
        store.close()
