"""Synthetic scripts and fake Docker/XML; no target code or real model is executed."""

import json
import os

import pytest
from filelock import FileLock, Timeout
from test_cli_continue import FingerprintDocker
from test_docker_grader import GradingDocker
from test_docker_runner import report
from test_docker_workspace import VolumeDocker
from test_trial_registry import FIXTURES, allocate, setup
from typer.testing import CliRunner

from coding_harness.bootstrap import build_docker_run
from coding_harness.cli.main import app
from coding_harness.contracts.types import RunStatus, content_hash
from coding_harness.evaluation.batch import (
    BatchRejected,
    ScriptedBatch,
    ScriptedBatchRunner,
    ScriptedTrialInput,
    load_batch,
    prepare_batch,
)
from coding_harness.evaluation.registry import prepare_registration
from coding_harness.runtime.docker_client import DockerOutput

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX byte snapshots"),
]


def prepared(tmp_path, monkeypatch, *, failed=None, config_change=None):
    store, registry, record, state, bundle, config, script, task, project = setup(
        tmp_path, monkeypatch
    )
    if config_change is not None:
        config = config.model_copy(update=config_change)
        plan = record.plan.model_copy(
            update={
                "plan_id": "batch-variant",
                "trials": [
                    slot.model_copy(
                        update={
                            "expected_config_revision": config.revision,
                            "expected_model_config_hash": content_hash(
                                f"scripted:{script.digest}:{config.revision}"
                            ),
                            "expected_policy_revision": config.policy_revision,
                        }
                    )
                    for slot in record.plan.trials
                ],
            }
        )
        record = registry.register(prepare_registration(plan, FIXTURES))
    definition = ScriptedBatch(
        plan_id=record.plan.plan_id,
        registered_plan_hash=record.plan_hash,
        inputs=[
            ScriptedTrialInput(trial_id=slot.trial_id, task=task, config=config, script=script)
            for slot in record.plan.trials
        ],
    )
    batch = prepare_batch(definition, FIXTURES, state)
    clients, probes = {}, []

    def probe(sandbox):
        probes.append(sandbox)
        return report().model_copy(
            update={
                "image_reference": sandbox.image,
                "worker_protocol": "1",
                "workspace_fingerprint_version": "1",
            }
        )

    def factory(reference, role):
        key = (reference.trial_id, role)
        if key not in clients:
            clients[key] = (
                (
                    FingerprintDocker()
                    if config.policy.profile == "ask_writes"
                    else VolumeDocker("unbound")
                )
                if role == "agent"
                else GradingDocker(bundle, failed=reference.trial_id == failed)
            )
        return clients[key]

    return store, registry, batch, probe, factory, clients, probes


async def test_full_batch_independent_grading_failure_denominator_and_repeat_without_replay(
    tmp_path, monkeypatch
):
    store, registry, batch, probe, factory, clients, probes = prepared(
        tmp_path, monkeypatch, failed="F01-2"
    )
    try:
        runner = ScriptedBatchRunner(batch, probe=probe, client_factory=factory)
        result = await runner.run()
        assert result.status == "FINISHED" and result.live_model_requests == 0
        assert len(result.allocated_agent_run_ids) == len(result.allocated_grading_run_ids) == 3
        assert result.report.summary.planned == 3 and result.report.summary.passed == 2
        assert result.report.summary.outcomes == {"FAILED_TESTS": 1, "PASSED": 2}
        assert len({b.session_id for b in registry.bindings(batch.definition.plan_id)}) == 6
        assert len(probes) == 2  # One shared Agent profile and one shared grader profile.
        for run_id in result.allocated_agent_run_ids:
            assert [m.role for m in store.messages(run_id)][:1] == ["user"]
            assert sum(e.kind == "evaluation.batch_input" for e in store.events(run_id)) == 1
        mutations = sum(
            args[0] in {"create", "cp", "start"} for c in clients.values() for args in c.calls
        )
        repeated = await ScriptedBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert repeated.allocated_agent_run_ids == repeated.allocated_grading_run_ids == []
        assert all(item.disposition == "EXISTING" for item in repeated.items)
        assert (
            sum(args[0] in {"create", "cp", "start"} for c in clients.values() for args in c.calls)
            == mutations
        )
        assert repeated.report.summary == result.report.summary
        with pytest.raises(BatchRejected, match="ALREADY_USED"):
            await runner.run()
    finally:
        store.close()


async def test_existing_completed_agent_only_gets_a_new_grader_not_reexecuted(
    tmp_path, monkeypatch
):
    store, _, batch, probe, factory, clients, _ = prepared(tmp_path, monkeypatch)
    slot = batch.record.plan.trials[0]
    from coding_harness.contracts.registry import TrialReference

    reference = TrialReference(plan_id=batch.definition.plan_id, trial_id=slot.trial_id)
    item = batch.definition.inputs[0]
    try:
        application, old, _ = build_docker_run(
            batch.state_dir,
            item.config,
            item.script,
            FIXTURES / "F01/agent_visible",
            item.task,
            lambda _: None,
            store,
            probe(item.config.sandbox),
            client=factory(reference, "agent"),
            trial=reference,
        )
        await application.execute(old.run_id)
        before = store.read_run(old.run_id).model_turns
        result = await ScriptedBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "FINISHED" and result.report.summary.passed == 3
        assert (
            len(result.allocated_agent_run_ids) == 2 and len(result.allocated_grading_run_ids) == 3
        )
        assert old.run_id not in result.allocated_agent_run_ids
        assert store.read_run(old.run_id).model_turns == before
    finally:
        store.close()


@pytest.mark.parametrize("drift", ["task", "script", "config", "missing", "plan_hash"])
def test_all_inputs_validate_before_any_execution_or_state_write(tmp_path, monkeypatch, drift):
    store, _, batch, _, _, _, _ = prepared(tmp_path, monkeypatch)
    definition = batch.definition.model_dump(mode="json")
    if drift == "task":
        definition["inputs"][-1]["task"] = "changed"
    elif drift == "script":
        definition["inputs"][-1]["script"]["turns"][-1][0]["text"] = "changed"
    elif drift == "config":
        definition["inputs"][-1]["config"]["run"]["max_tool_calls"] = 10
    elif drift == "missing":
        definition["inputs"].pop()
    else:
        definition["registered_plan_hash"] = "0" * 64
    try:
        with pytest.raises(BatchRejected):
            prepare_batch(
                ScriptedBatch.model_validate_json(json.dumps(definition)), FIXTURES, batch.state_dir
            )
        assert store.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        store.close()


@pytest.mark.parametrize(
    "bad",
    [
        "duplicate",
        "live",
        "bool_version",
        "bool_script_version",
        "secret_field",
        "link",
        "hardlink",
        "huge",
        "bad_json",
    ],
)
def test_bounded_explicit_input_loader_rejects_invalid_or_linked_data(tmp_path, monkeypatch, bad):
    store, _, batch, *_ = prepared(tmp_path, monkeypatch)
    directory = tmp_path / "inputs"
    directory.mkdir()
    path = directory / "inputs.json"
    data = batch.definition.model_dump(mode="json")
    if bad == "duplicate":
        data["inputs"].append(data["inputs"][0])
    elif bad == "live":
        data["provider"] = "openai_compatible"
    elif bad == "bool_version":
        data["schema_version"] = True
    elif bad == "bool_script_version":
        data["inputs"][0]["script"]["schema_version"] = True
    elif bad == "secret_field":
        data["inputs"][0]["config"]["api_key"] = "CANARY_NEVER_PRINT"
    path.write_text(json.dumps(data))
    if bad in {"link", "hardlink"}:
        original = directory / "original.json"
        path.rename(original)
        path.symlink_to(original) if bad == "link" else os.link(original, path)
    elif bad == "huge":
        path.write_bytes(b"x" * ((8 << 20) + 1))
    elif bad == "bad_json":
        path.write_text('{"provider":"scripted","provider":"scripted"}')
    try:
        with pytest.raises(BatchRejected, match="BATCH_INPUT_INVALID"):
            load_batch(directory)
        assert store.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        store.close()


@pytest.mark.parametrize("blocked", ["agent", "grader", "resource"])
async def test_all_sandbox_preflights_finish_before_the_first_allocation(
    tmp_path, monkeypatch, blocked
):
    store, registry, batch, probe, factory, _, _ = prepared(tmp_path, monkeypatch)
    counter = 0

    def failing_probe(sandbox):
        nonlocal counter
        counter += 1
        result = probe(sandbox)
        if blocked == "resource" or counter == (1 if blocked == "agent" else 2):
            return result.model_copy(
                update={"memory_limit": False, "blockers": ["MEMORY_LIMIT_UNAVAILABLE"]}
            )
        return result

    try:
        result = await ScriptedBatchRunner(batch, probe=failing_probe, client_factory=factory).run()
        assert result.status == "BLOCKED_ENVIRONMENT" and result.blockers
        assert result.allocated_agent_run_ids == result.allocated_grading_run_ids == []
        assert registry.bindings(batch.definition.plan_id) == []
        assert result.report.summary.outcomes == {"NOT_RUN": 3}
        assert counter == 2
    finally:
        store.close()


@pytest.mark.parametrize("status", ["CREATED", "RUNNING", "RECOVERY_REQUIRED", "cancel_requested"])
async def test_existing_unfinished_or_cancel_requested_run_stops_before_probing(
    tmp_path, monkeypatch, status
):
    store, registry, batch, probe, factory, clients, probes = prepared(tmp_path, monkeypatch)
    try:
        run = allocate(registry, batch.record)
        if status == "cancel_requested":
            store.request_cancel(run.run_id)
        elif status != "CREATED":
            store.transition(run.run_id, RunStatus.RUNNING)
            if status == "RECOVERY_REQUIRED":
                store.transition(run.run_id, RunStatus.RECOVERY_REQUIRED)
        result = await ScriptedBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "ATTENTION" and result.items[0].agent_run_id == run.run_id
        assert not clients and not probes and len(registry.bindings(batch.definition.plan_id)) == 1
    finally:
        store.close()


async def test_ask_pauses_the_batch_and_requires_explicit_continue_even_after_decision(
    tmp_path, monkeypatch
):
    from coding_harness.config import PolicyConfig
    from coding_harness.contracts.types import utc_now

    store, registry, batch, probe, factory, _, probes = prepared(
        tmp_path, monkeypatch, config_change={"policy": PolicyConfig(profile="ask_writes")}
    )
    try:
        first = await ScriptedBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert first.status == "WAITING_APPROVAL" and len(first.allocated_agent_run_ids) == 1
        assert not first.allocated_grading_run_ids
        assert first.report.summary.outcomes == {"INCOMPLETE": 1, "NOT_RUN": 2}
        grant = store.approvals(first.allocated_agent_run_ids[0])[0]
        store.decide_approval(grant.run_id, grant.approval_id, True, utc_now())
        count = len(probes)
        second = await ScriptedBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert second.status == "WAITING_APPROVAL" and len(probes) == count
        assert store.approvals(grant.run_id)[0].consumed_at is None
        assert len(registry.bindings(batch.definition.plan_id)) == 1
    finally:
        store.close()


async def test_allocation_followed_by_artifact_failure_never_starts_next_trial(
    tmp_path, monkeypatch
):
    store, registry, batch, probe, factory, _, _ = prepared(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "coding_harness.bootstrap.LocalArtifacts",
        lambda *args: (_ for _ in ()).throw(OSError("synthetic storage failure")),
    )
    try:
        result = await ScriptedBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "ATTENTION" and len(result.allocated_agent_run_ids) == 1
        assert not result.allocated_grading_run_ids
        run = store.read_run(result.allocated_agent_run_ids[0])
        assert run.status == RunStatus.CREATED and run.model_turns == 0
        assert len(registry.bindings(batch.definition.plan_id)) == 1
    finally:
        store.close()


async def test_plan_lock_conflict_allocates_nothing(tmp_path, monkeypatch):
    store, registry, batch, probe, factory, _, _ = prepared(tmp_path, monkeypatch)
    lock_dir = batch.state_dir / "locks"
    lock_dir.mkdir()
    try:
        with FileLock(
            lock_dir / f"evaluation-{content_hash(batch.definition.plan_id)}.lock", timeout=0
        ):
            with pytest.raises(Timeout):
                await ScriptedBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert registry.bindings(batch.definition.plan_id) == []
    finally:
        store.close()


@pytest.mark.parametrize("role", ["agent", "grader"])
async def test_uncertain_container_creation_stops_remaining_schedule(tmp_path, monkeypatch, role):
    from coding_harness.contracts.registry import TrialReference

    store, registry, batch, probe, factory, _, _ = prepared(tmp_path, monkeypatch)
    reference = TrialReference(plan_id=batch.definition.plan_id, trial_id="F01-1")
    factory(reference, role).fail_create = True
    try:
        result = await ScriptedBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "ATTENTION" and len(result.allocated_agent_run_ids) == 1
        assert len(result.allocated_grading_run_ids) == (1 if role == "grader" else 0)
        assert all(
            b.reference.trial_id == "F01-1" for b in registry.bindings(batch.definition.plan_id)
        )
        assert result.report.summary.passed == 0
    finally:
        store.close()


@pytest.mark.parametrize("failed", [None, "F01-2"])
def test_cli_inspection_and_scripted_execution_never_resolve_model_credentials(
    tmp_path, monkeypatch, failed
):
    store, _, batch, probe, factory, _, _ = prepared(tmp_path, monkeypatch, failed=failed)
    store.close()
    inputs_dir = tmp_path / "inputs"
    inputs_dir.mkdir()
    (inputs_dir / "inputs.json").write_text(batch.definition.model_dump_json())
    monkeypatch.setattr(
        "coding_harness.cli.main.Options.config",
        lambda _: pytest.fail("Batch uses the pinned input config"),
    )
    monkeypatch.setattr(
        "coding_harness.bootstrap.resolve_model", lambda _: pytest.fail("No model environment")
    )
    monkeypatch.setattr(
        "coding_harness.cli.main.ScriptedBatchRunner",
        lambda p: ScriptedBatchRunner(p, probe=probe, client_factory=factory),
    )
    args = [
        "--registered-plan",
        batch.definition.plan_id,
        "--inputs-dir",
        str(inputs_dir),
        "--fixtures",
        str(FIXTURES),
        "--json",
    ]
    runner = CliRunner()
    before = (batch.state_dir / "state.sqlite3").read_bytes()
    inspection = runner.invoke(
        app, ["--state-dir", str(batch.state_dir), "eval", "inspect-batch", *args]
    )
    assert inspection.exit_code == 0, inspection.output
    assert json.loads(inspection.stdout)["runs_allocated"] == 0
    assert (batch.state_dir / "state.sqlite3").read_bytes() == before
    result = runner.invoke(
        app, ["--state-dir", str(batch.state_dir), "eval", "run-scripted", *args]
    )
    assert result.exit_code == (7 if failed else 0), (result.output, result.exception)
    assert json.loads(result.stdout)["live_model_requests"] == 0


async def test_unknown_execution_inventory_prevents_grading_and_remaining_trials(
    tmp_path, monkeypatch
):
    store, registry, batch, probe, factory, _, _ = prepared(tmp_path, monkeypatch)
    from coding_harness.contracts.registry import TrialReference

    reference = TrialReference(plan_id=batch.definition.plan_id, trial_id="F01-1")
    client = factory(reference, "agent")
    original = client.call

    async def calls(arguments, **kwargs):
        if arguments[0] == "ps":
            return DockerOutput(0, b"unknown-container", b"")
        return await original(arguments, **kwargs)

    client.call = calls
    try:
        result = await ScriptedBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert (
            result.status == "ATTENTION"
            and result.items[0].error_code == "BATCH_EXECUTION_INVENTORY_NOT_EMPTY"
        )
        assert len(result.allocated_agent_run_ids) == 1 and not result.allocated_grading_run_ids
        assert len(registry.bindings(batch.definition.plan_id)) == 1
    finally:
        store.close()


async def test_conflicting_actual_image_pins_are_found_before_any_agent_allocates(
    tmp_path, monkeypatch
):
    store, registry, batch, probe, factory, _, _ = prepared(tmp_path, monkeypatch)
    slots = list(batch.record.plan.trials)
    slots[-1] = slots[-1].model_copy(update={"expected_agent_image_id": "sha256:" + "f" * 64})
    plan = batch.record.plan.model_copy(update={"plan_id": "conflicting-image", "trials": slots})
    record = registry.register(prepare_registration(plan, FIXTURES))
    definition = batch.definition.model_copy(
        update={"plan_id": plan.plan_id, "registered_plan_hash": record.plan_hash}
    )
    batch = prepare_batch(definition, FIXTURES, batch.state_dir)
    try:
        result = await ScriptedBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "BLOCKED_ENVIRONMENT"
        assert any(b.error_code == "BATCH_IMAGE_BINDING_MISMATCH" for b in result.blockers)
        assert registry.bindings(plan.plan_id) == []
    finally:
        store.close()


async def test_script_selection_never_reads_model_settings_even_when_config_contains_them(
    tmp_path, monkeypatch
):
    from coding_harness.config import OpenAIModelConfig

    model = OpenAIModelConfig(
        provider="openai_compatible",
        context_window_tokens=2048,
        max_output_tokens=64,
        output_token_field="max_tokens",
        supports_tools=True,
    )
    store, _, batch, probe, factory, _, _ = prepared(
        tmp_path, monkeypatch, config_change={"model": model}
    )
    monkeypatch.setattr(
        "coding_harness.bootstrap.resolve_model",
        lambda _: pytest.fail("Scripted adapter must not resolve credentials"),
    )
    monkeypatch.setattr(
        "coding_harness.bootstrap.prepare_live_model", lambda _: pytest.fail("No live model setup")
    )
    try:
        result = await ScriptedBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "FINISHED" and result.report.summary.passed == 3
        assert result.live_model_requests == 0
        assert all(not store.model_requests(run_id) for run_id in result.allocated_agent_run_ids)
    finally:
        store.close()
