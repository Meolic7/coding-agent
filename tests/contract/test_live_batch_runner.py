"""Mock HTTP protocol and fake Docker/XML only; no network, target code or paid models."""

import asyncio
import json
import os
from datetime import UTC, datetime

import httpx
import pytest
from filelock import FileLock, Timeout
from test_cli_continue import FingerprintDocker
from test_cli_live import SECRET, environment
from test_cli_live import config as live_config
from test_docker_grader import GradingDocker
from test_docker_runner import report
from test_docker_workspace import VolumeDocker
from test_trial_registry import FIXTURES, setup
from typer.testing import CliRunner

from coding_harness.bootstrap import build_live_run, prepare_live_model
from coding_harness.cli.main import app
from coding_harness.config import Config
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.registry import TrialReference
from coding_harness.contracts.types import RunStatus, content_hash, utc_now
from coding_harness.evaluation.batch import BatchRejected
from coding_harness.evaluation.live_batch import LiveBatch, LiveTrialInput, prepare_live_batch
from coding_harness.evaluation.live_runner import LiveBatchRunner
from coding_harness.evaluation.registry import prepare_registration
from coding_harness.models.budget import ModelBudgetPlanner
from coding_harness.models.configuration import resolve_model
from coding_harness.models.openai_compatible import OpenAICompatibleModel
from coding_harness.runtime.docker_client import DockerOutput

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot adapter"),
]


def response(turn, *, usage=True):
    events = []
    for event in turn:
        if event["kind"] == "tool_call_delta":
            call = {
                "index": event["index"],
                "function": {
                    "name": event.get("tool_name") or "",
                    "arguments": event.get("arguments_json", ""),
                },
            }
            if event.get("tool_name"):
                call.update({"id": f"vendor-call-{event['index']}", "type": "function"})
            delta = {"tool_calls": [call]}
        elif event["kind"] == "text_delta":
            delta = {"content": event["text"]}
        else:
            continue
        events.append({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
    events.append(
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {},
                    "finish_reason": "tool_calls"
                    if turn[-1]["stop_reason"] == "tool_calls"
                    else "stop",
                }
            ]
        }
    )
    if usage:
        events.append({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}})
    raw = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
    return httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, stream=httpx.ByteStream(raw.encode())
    )


def prepared(tmp_path, monkeypatch, *, failed=None, behavior=None, modify_config=None):
    store, registry, old, state, bundle, _, script, task, _ = setup(tmp_path, monkeypatch)
    environment(monkeypatch)
    inputs, slots = [], []
    for index, slot in enumerate(old.plan.trials):
        raw = live_config(
            sandbox={"image": bundle.manifest.image_ref},
            run={"max_total_tokens": 20000, "max_cost_usd": "1"},
        ).model_dump()
        if modify_config is not None:
            modify_config(index, raw)
        config = Config.model_validate(raw)
        model = config.model
        assert model is not None
        declared = {
            model.base_url_env: "https://fixture.invalid/v1",
            model.model_env: "cli-fixture",
        }
        if model.api_key_env is not None:
            declared[model.api_key_env] = SECRET
        profile = ModelBudgetPlanner(resolve_model(model, declared), config.pricing).profile
        inputs.append(
            LiveTrialInput(trial_id=slot.trial_id, task=task, config=config, profile=profile)
        )
        slots.append(
            slot.model_copy(
                update={
                    "expected_config_revision": config.revision,
                    "expected_model_config_hash": profile.identity_hash,
                    "expected_budget_hash": content_hash(config.run.model_dump_json()),
                    "expected_policy_revision": config.policy_revision,
                }
            )
        )
    record = registry.register(
        prepare_registration(
            old.plan.model_copy(update={"plan_id": "live-runner", "trials": slots}), FIXTURES
        )
    )
    definition = LiveBatch(
        plan_id=record.plan.plan_id, registered_plan_hash=record.plan_hash, inputs=inputs
    )
    batch = prepare_live_batch(definition, FIXTURES, state)
    clients, probes, models, requests = {}, [], [], []
    entered, release = asyncio.Event(), asyncio.Event()
    turns = script.model_dump(mode="json")["turns"]

    def model_factory(settings):
        number = len(models)
        received = []
        models.append(received)

        async def respond(request):
            assert request.url == "https://fixture.invalid/v1/chat/completions"
            assert request.headers["authorization"] == f"Bearer {SECRET}"
            body = json.loads(request.content)
            assert body["model"] == "cli-fixture" and SECRET not in str(body)
            received.append(body)
            requests.append((number, body))
            if behavior == "hold" and number == 0:
                entered.set()
                await release.wait()
            if behavior == "http_error" and number == 0:
                return httpx.Response(401, text="CANARY_PROVIDER_BODY_NEVER_PERSIST")
            if behavior == "environment_drift" and number == 0:
                monkeypatch.setenv("HARNESS_MODEL_API_KEY", "MUTATED_SECRET")
                monkeypatch.setenv("HARNESS_MODEL_BASE_URL", "https://changed.invalid/v1")
            return response(turns[len(received) - 1], usage=behavior != "unknown_usage")

        return OpenAICompatibleModel(
            settings, transport_factory=lambda: httpx.MockTransport(respond)
        )

    monkeypatch.setattr("coding_harness.bootstrap.OpenAICompatibleModel", model_factory)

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
            config = next(i.config for i in inputs if i.trial_id == reference.trial_id)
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

    return store, registry, batch, probe, factory, clients, probes, models, requests, entered


async def test_live_batch_isolated_trials_independent_grading_accounting_and_no_replay(
    tmp_path, monkeypatch
):
    store, registry, batch, probe, factory, _, probes, models, requests, _ = prepared(
        tmp_path, monkeypatch, failed="F01-2"
    )
    runner = LiveBatchRunner(batch, probe=probe, client_factory=factory)
    try:
        result = await runner.run()
        assert result.status == "FINISHED" and result.provider == "openai_compatible"
        assert len(result.allocated_agent_run_ids) == len(result.allocated_grading_run_ids) == 3
        assert (
            result.model_requests_started
            == result.new_agent_model_requests_started
            == len(requests)
        )
        assert result.request_count_source == "PERSISTED_DISPATCH_INTENTS"
        assert result.report.summary.planned == 3 and result.report.summary.passed == 2
        assert result.report.summary.outcomes == {"FAILED_TESTS": 1, "PASSED": 2}
        assert result.report.usage.cost_usd_total == "0.000168"
        assert result.report.by_provider["openai_compatible"].planned == 3
        assert len(models) == 3 and all(len(m) == 2 for m in models)
        assert len(probes) == 2
        for trial in models:
            assert [m["role"] for m in trial[0]["messages"]] == ["system", "user"]
            assert trial[0]["messages"][-1]["content"] == batch.definition.inputs[0].task
        for run_id in result.allocated_agent_run_ids:
            assert len(store.model_requests(run_id)) == 2
            assert all(r.status == "SETTLED" for r in store.model_requests(run_id))
            assert all(u.cost_usd == "0.000028" for u in store.usages(run_id))
            assert all(
                SECRET.encode() not in p.read_bytes()
                for p in (batch.state_dir / run_id).rglob("*")
                if p.is_file()
            )
        assert not runner._models
        for name in ("HARNESS_MODEL_API_KEY", "HARNESS_MODEL_ID", "HARNESS_MODEL_BASE_URL"):
            monkeypatch.delenv(name)
        repeated = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert repeated.allocated_agent_run_ids == repeated.allocated_grading_run_ids == []
        assert repeated.new_agent_model_requests_started == 0
        assert repeated.model_requests_started == len(requests) == 6
        assert repeated.report.summary == result.report.summary
        assert all(i.disposition == "EXISTING" for i in repeated.items)
        assert len(registry.bindings(batch.definition.plan_id)) == 6
        with pytest.raises(BatchRejected, match="ALREADY_USED"):
            await runner.run()
    finally:
        store.close()


@pytest.mark.parametrize("blocked", ["agent", "grader", "resource"])
async def test_every_sandbox_preflight_precedes_credentials_or_allocation(
    tmp_path, monkeypatch, blocked
):
    store, registry, batch, probe, factory, _, _, models, requests, _ = prepared(
        tmp_path, monkeypatch
    )
    count = 0

    def blocked_probe(sandbox):
        nonlocal count
        count += 1
        value = probe(sandbox)
        if blocked == "resource" or count == (1 if blocked == "agent" else 2):
            return value.model_copy(
                update={"memory_limit": False, "blockers": ["MEMORY_LIMIT_UNAVAILABLE"]}
            )
        return value

    monkeypatch.setattr(
        "coding_harness.evaluation.live_runner.prepare_live_model",
        lambda _: pytest.fail("Blocked Docker must not read credentials"),
    )
    try:
        result = await LiveBatchRunner(batch, probe=blocked_probe, client_factory=factory).run()
        assert result.status == "BLOCKED_ENVIRONMENT" and result.model_requests_started == 0
        assert not models and not requests and count == 2
        assert registry.bindings(batch.definition.plan_id) == []
    finally:
        store.close()


async def test_last_missing_credential_rejects_whole_batch_before_first_allocation(
    tmp_path, monkeypatch
):
    def change(index, config):
        if index == 2:
            config["model"]["api_key_env"] = "MISSING_LAST_API_KEY"

    store, registry, batch, probe, factory, _, _, models, requests, _ = prepared(
        tmp_path, monkeypatch, modify_config=change
    )
    monkeypatch.delenv("MISSING_LAST_API_KEY", raising=False)
    runner = LiveBatchRunner(batch, probe=probe, client_factory=factory)
    try:
        with pytest.raises(HarnessError, match="MODEL_API_KEY_MISSING"):
            await runner.run()
        assert registry.bindings(batch.definition.plan_id) == []
        assert not models and not requests and not runner._models
    finally:
        store.close()


@pytest.mark.parametrize("drift", ["endpoint", "model"])
async def test_actual_model_profile_must_match_declaration_before_allocation(
    tmp_path, monkeypatch, drift
):
    def change(index, config):
        config["pricing"] = None
        config["run"]["max_cost_usd"] = None

    store, registry, batch, probe, factory, _, _, models, requests, _ = prepared(
        tmp_path, monkeypatch, modify_config=change
    )
    monkeypatch.setenv(
        "HARNESS_MODEL_BASE_URL" if drift == "endpoint" else "HARNESS_MODEL_ID",
        "https://changed.invalid/v1" if drift == "endpoint" else "other-model",
    )
    try:
        with pytest.raises(BatchRejected, match="LIVE_BATCH_MODEL_PROFILE_CHANGED"):
            await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert registry.bindings(batch.definition.plan_id) == [] and not models and not requests
    finally:
        store.close()


async def test_later_trials_use_captured_settings_not_mutated_environment(tmp_path, monkeypatch):
    store, _, batch, probe, factory, _, _, models, requests, _ = prepared(
        tmp_path, monkeypatch, behavior="environment_drift"
    )
    try:
        result = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "FINISHED" and result.report.summary.passed == 3
        assert len(models) == 3 and len(requests) == 6
        assert os.environ["HARNESS_MODEL_API_KEY"] == "MUTATED_SECRET"
    finally:
        store.close()


async def test_failed_http_preserves_unknown_cost_and_never_dispatches_next_or_replays(
    tmp_path, monkeypatch
):
    store, registry, batch, probe, factory, _, probes, models, requests, _ = prepared(
        tmp_path, monkeypatch, behavior="http_error"
    )
    try:
        first = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert first.status == "ATTENTION" and first.model_requests_started == 1
        assert len(first.allocated_agent_run_ids) == 1 and not first.allocated_grading_run_ids
        run_id = first.allocated_agent_run_ids[0]
        assert store.read_run(run_id).status == RunStatus.FAILED
        assert store.model_requests(run_id)[0].status == "FAILED"
        assert first.report.usage.cost_usd_total is None
        assert first.report.usage.unknown_cost_records >= 1
        assert "CANARY_PROVIDER_BODY_NEVER_PERSIST" not in str(list(store.db.iterdump()))
        assert first.items[0].error_code == "LIVE_MODEL_LEDGER_REQUIRES_ATTENTION"
        count = len(probes)
        second = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert second.status == "ATTENTION" and not second.allocated_agent_run_ids
        assert second.new_agent_model_requests_started == 0 and second.model_requests_started == 1
        assert len(models) == len(requests) == 1 and len(probes) == count
        assert len(registry.bindings(batch.definition.plan_id)) == 1
    finally:
        store.close()


async def test_completed_response_without_usage_keeps_conservative_reservations_and_unknown_totals(
    tmp_path, monkeypatch
):
    store, _, batch, probe, factory, _, _, _, requests, _ = prepared(
        tmp_path, monkeypatch, behavior="unknown_usage"
    )
    try:
        result = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "FINISHED" and result.report.summary.passed == 3
        assert result.model_requests_started == len(requests) == 6
        assert result.report.usage.cost_usd_total is None
        assert result.report.usage.input_tokens.total is None
        for run_id in result.allocated_agent_run_ids:
            assert all(
                r.status == "SETTLED" and r.accounted_tokens == 2112
                for r in store.model_requests(run_id)
            )
    finally:
        store.close()


@pytest.mark.parametrize("state", ["CREATED", "RUNNING", "RECOVERY_REQUIRED", "cancel_requested"])
async def test_existing_unsettled_controller_stops_before_probe_or_credential_lookup(
    tmp_path, monkeypatch, state
):
    store, registry, batch, probe, factory, _, probes, models, requests, _ = prepared(
        tmp_path, monkeypatch
    )
    item = batch.definition.inputs[0]
    ref = TrialReference(plan_id=batch.definition.plan_id, trial_id=item.trial_id)
    _, run, _ = build_live_run(
        batch.state_dir,
        item.config,
        prepare_live_model(item.config),
        FIXTURES / "F01/agent_visible",
        item.task,
        lambda _: None,
        store,
        probe(item.config.sandbox),
        client=factory(ref, "agent"),
        trial=ref,
    )
    if state == "cancel_requested":
        store.request_cancel(run.run_id)
    elif state != "CREATED":
        store.transition(run.run_id, RunStatus.RUNNING)
        if state == "RECOVERY_REQUIRED":
            store.transition(run.run_id, RunStatus.RECOVERY_REQUIRED)
    count = len(probes)
    monkeypatch.setattr(
        "coding_harness.evaluation.live_runner.prepare_live_model",
        lambda _: pytest.fail("Unsettled prior run"),
    )
    try:
        result = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "ATTENTION" and result.items[0].agent_run_id == run.run_id
        assert len(probes) == count and not requests and len(models) == 1
        assert len(registry.bindings(batch.definition.plan_id)) == 1
    finally:
        store.close()


async def test_approval_wait_cannot_be_activated_by_repeating_the_batch(tmp_path, monkeypatch):
    def change(index, config):
        config["policy"] = {"profile": "ask_writes"}

    store, registry, batch, probe, factory, _, probes, _, requests, _ = prepared(
        tmp_path, monkeypatch, modify_config=change
    )
    try:
        first = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert first.status == "WAITING_APPROVAL" and len(first.allocated_agent_run_ids) == 1
        assert not first.allocated_grading_run_ids and len(requests) == 1
        grant = store.approvals(first.allocated_agent_run_ids[0])[0]
        store.decide_approval(grant.run_id, grant.approval_id, True, utc_now())
        count = len(probes)
        second = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert second.status == "WAITING_APPROVAL" and len(probes) == count
        assert len(requests) == len(registry.bindings(batch.definition.plan_id)) == 1
        assert store.approvals(grant.run_id)[0].consumed_at is None
    finally:
        store.close()


async def test_allocation_then_metadata_failure_retains_identity_and_stops_remaining(
    tmp_path, monkeypatch
):
    store, registry, batch, probe, factory, _, _, models, requests, _ = prepared(
        tmp_path, monkeypatch
    )
    monkeypatch.setattr(
        "coding_harness.bootstrap.LocalArtifacts",
        lambda *args: (_ for _ in ()).throw(OSError("SYNTHETIC")),
    )
    try:
        result = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "ATTENTION" and len(result.allocated_agent_run_ids) == 1
        assert len(registry.bindings(batch.definition.plan_id)) == 1
        assert store.read_run(result.allocated_agent_run_ids[0]).status == RunStatus.CREATED
        assert not models and not requests and not result.allocated_grading_run_ids
    finally:
        store.close()


async def test_plan_lock_conflict_does_not_even_resolve_models(tmp_path, monkeypatch):
    store, registry, batch, probe, factory, _, _, _, requests, _ = prepared(tmp_path, monkeypatch)
    locks = batch.state_dir / "locks"
    locks.mkdir()
    monkeypatch.setattr(
        "coding_harness.evaluation.live_runner.prepare_live_model",
        lambda _: pytest.fail("No model settings while another batch owns plan"),
    )
    try:
        with FileLock(
            locks / f"evaluation-{content_hash(batch.definition.plan_id)}.lock", timeout=0
        ):
            with pytest.raises(Timeout):
                await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert not requests and registry.bindings(batch.definition.plan_id) == []
    finally:
        store.close()


async def test_unlogged_container_blocks_grading_and_next_paid_trial(tmp_path, monkeypatch):
    store, _, batch, probe, factory, _, _, _, requests, _ = prepared(tmp_path, monkeypatch)
    ref = TrialReference(
        plan_id=batch.definition.plan_id, trial_id=batch.definition.inputs[0].trial_id
    )
    client = factory(ref, "agent")
    original = client.call

    async def calls(arguments, **kwargs):
        if arguments[0] == "ps":
            return DockerOutput(0, b"unknown-container", b"")
        return await original(arguments, **kwargs)

    client.call = calls
    try:
        result = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "ATTENTION" and len(requests) == 2
        assert result.items[0].error_code == "BATCH_EXECUTION_INVENTORY_NOT_EMPTY"
        assert len(result.allocated_agent_run_ids) == 1 and not result.allocated_grading_run_ids
    finally:
        store.close()


async def test_cancel_during_mock_model_wait_never_starts_next_trial(tmp_path, monkeypatch):
    store, registry, batch, probe, factory, _, _, _, requests, entered = prepared(
        tmp_path, monkeypatch, behavior="hold"
    )
    runner = LiveBatchRunner(batch, probe=probe, client_factory=factory)
    task = asyncio.create_task(runner.run())
    try:
        await asyncio.wait_for(entered.wait(), 10)
        assert runner.active_run_id is not None
        store.request_cancel(runner.active_run_id)
        result = await asyncio.wait_for(task, 10)
        assert result.status == "ATTENTION" and len(requests) == 1
        assert len(result.allocated_agent_run_ids) == 1 and not result.allocated_grading_run_ids
        assert len(registry.bindings(batch.definition.plan_id)) == 1
        assert not runner._models
        assert store.model_requests(runner.active_run_id)[0].status != "SETTLED"
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        store.close()


async def test_price_expiry_after_models_resolved_is_checked_again_before_dispatch(
    tmp_path, monkeypatch
):
    store, _, batch, probe, factory, _, _, _, requests, _ = prepared(tmp_path, monkeypatch)
    original = LiveBatchRunner._prepare_models

    def expire(self, control):
        original(self, control)
        monkeypatch.setattr(
            "coding_harness.models.budget.utc_now", lambda: datetime(2100, 1, 1, tzinfo=UTC)
        )

    monkeypatch.setattr(LiveBatchRunner, "_prepare_models", expire)
    try:
        result = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "ATTENTION" and not requests and not result.allocated_agent_run_ids
        assert result.items[0].error_code == "MODEL_PRICE_NOT_CURRENT"
    finally:
        store.close()


async def test_completed_agents_can_get_only_new_graders_without_model_credentials(
    tmp_path, monkeypatch
):
    store, _, batch, probe, factory, _, _, _, requests, _ = prepared(tmp_path, monkeypatch)
    try:
        for item in batch.definition.inputs:
            reference = TrialReference(plan_id=batch.definition.plan_id, trial_id=item.trial_id)
            application, run, _ = build_live_run(
                batch.state_dir,
                item.config,
                prepare_live_model(item.config),
                FIXTURES / "F01/agent_visible",
                item.task,
                lambda _: None,
                store,
                probe(item.config.sandbox),
                client=factory(reference, "agent"),
                trial=reference,
            )
            await application.execute(run.run_id)
            assert store.read_run(run.run_id).status == RunStatus.COMPLETED
        assert len(requests) == 6
        for name in ("HARNESS_MODEL_API_KEY", "HARNESS_MODEL_ID", "HARNESS_MODEL_BASE_URL"):
            monkeypatch.delenv(name)
        result = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "FINISHED" and result.report.summary.passed == 3
        assert not result.allocated_agent_run_ids and len(result.allocated_grading_run_ids) == 3
        assert result.new_agent_model_requests_started == 0
        assert result.model_requests_started == len(requests) == 6
    finally:
        store.close()


@pytest.mark.parametrize("damage", ["setup", "ledger"])
async def test_missing_prior_evidence_stops_before_any_new_model_or_probe(
    tmp_path, monkeypatch, damage
):
    store, _, batch, probe, factory, _, probes, models, requests, _ = prepared(
        tmp_path, monkeypatch
    )
    item = batch.definition.inputs[0]
    reference = TrialReference(plan_id=batch.definition.plan_id, trial_id=item.trial_id)
    application, run, _ = build_live_run(
        batch.state_dir,
        item.config,
        prepare_live_model(item.config),
        FIXTURES / "F01/agent_visible",
        item.task,
        lambda _: None,
        store,
        probe(item.config.sandbox),
        client=factory(reference, "agent"),
        trial=reference,
    )
    await application.execute(run.run_id)
    if damage == "setup":
        (batch.state_dir / run.run_id / "run-setup.json").unlink()
    else:
        turn_id = store.model_requests(run.run_id)[-1].model_turn_id
        store.db.execute("DELETE FROM model_requests WHERE model_turn_id=?", (turn_id,))
    count = len(probes)
    try:
        result = await LiveBatchRunner(batch, probe=probe, client_factory=factory).run()
        assert result.status == "ATTENTION" and not result.allocated_agent_run_ids
        assert len(probes) == count and len(models) == 1 and len(requests) == 2
        assert result.items[0].error_code == (
            "LIVE_BATCH_EXISTING_SETUP_UNAVAILABLE"
            if damage == "setup"
            else "LIVE_MODEL_LEDGER_REQUIRES_ATTENTION"
        )
    finally:
        store.close()


@pytest.mark.parametrize("when", ["before", "after_preflight"])
async def test_mutated_prepared_input_is_not_adopted_as_a_new_manifest(tmp_path, monkeypatch, when):
    store, registry, batch, probe, factory, _, _, _, requests, _ = prepared(tmp_path, monkeypatch)
    runner = LiveBatchRunner(batch, probe=probe, client_factory=factory)
    if when == "before":
        runner.prepared.definition.inputs.reverse()
    else:
        count = 0

        def mutate(sandbox):
            nonlocal count
            count += 1
            value = probe(sandbox)
            if count == 1:
                runner.prepared.definition.inputs.reverse()
            return value

        runner.probe = mutate
    try:
        with pytest.raises(BatchRejected, match="BATCH_PREPARED_INPUT_CHANGED"):
            await runner.run()
        assert not requests and registry.bindings(batch.definition.plan_id) == []
    finally:
        store.close()


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("success", 0),
        ("grading_failure", 7),
        ("http_error", 6),
        ("missing_key", 2),
        ("blocked", 4),
        ("ask", 8),
    ],
)
def test_explicit_cli_live_execution_statuses_use_only_mock_http_and_fake_docker(
    tmp_path, monkeypatch, scenario, expected
):
    def change(index, config):
        if scenario == "ask":
            config["policy"] = {"profile": "ask_writes"}

    store, _, batch, probe, factory, _, _, _, requests, _ = prepared(
        tmp_path,
        monkeypatch,
        behavior="http_error" if scenario == "http_error" else None,
        failed="F01-2" if scenario == "grading_failure" else None,
        modify_config=change,
    )
    inputs = tmp_path / "live-inputs"
    inputs.mkdir()
    (inputs / "inputs.json").write_text(batch.definition.model_dump_json())
    if scenario in {"missing_key", "blocked"}:
        monkeypatch.delenv("HARNESS_MODEL_API_KEY")
    if scenario == "blocked":
        normal = probe

        def probe(sandbox):
            return normal(sandbox).model_copy(
                update={
                    "memory_limit": False,
                    "blockers": ["MEMORY_LIMIT_UNAVAILABLE"],
                }
            )

    monkeypatch.setattr(
        "coding_harness.cli.main.Options.config",
        lambda _: pytest.fail("Use the preregistered input configuration"),
    )
    monkeypatch.setattr(
        "coding_harness.cli.main.LiveBatchRunner",
        lambda p: LiveBatchRunner(p, probe=probe, client_factory=factory),
    )
    try:
        result = CliRunner().invoke(
            app,
            [
                "--state-dir",
                str(batch.state_dir),
                "eval",
                "run-live",
                "--registered-plan",
                batch.definition.plan_id,
                "--inputs-dir",
                str(inputs),
                "--fixtures",
                str(FIXTURES),
                "--json",
            ],
        )
        assert result.exit_code == expected, (result.output, result.exception)
        data = json.loads(result.stdout)
        assert SECRET not in result.output
        if scenario == "missing_key":
            assert data["error_code"] == "MODEL_API_KEY_MISSING"
        else:
            assert data["provider"] == "openai_compatible"
            assert data["model_requests_started"] == len(requests)
        if scenario in {"missing_key", "blocked"}:
            assert not requests and store.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        store.close()


def test_cli_provider_mismatch_missing_state_and_interrupt_do_not_start_models(
    tmp_path, monkeypatch
):
    store, _, batch, _, _, _, _, models, requests, _ = prepared(tmp_path, monkeypatch)
    inputs = tmp_path / "live-inputs"
    inputs.mkdir()
    (inputs / "inputs.json").write_text(batch.definition.model_dump_json())
    args = [
        "--registered-plan",
        batch.definition.plan_id,
        "--inputs-dir",
        str(inputs),
        "--fixtures",
        str(FIXTURES),
        "--json",
    ]
    runner = CliRunner()
    try:
        wrong = runner.invoke(
            app, ["--state-dir", str(batch.state_dir), "eval", "run-scripted", *args]
        )
        assert wrong.exit_code == 2
        absent = tmp_path / "absent"
        missing = runner.invoke(app, ["--state-dir", str(absent), "eval", "run-live", *args])
        assert missing.exit_code == 6 and not absent.exists()

        class Interrupted:
            active_run_id = "run_" + "a" * 32

            def __init__(self, prepared):
                pass

            async def run(self):
                raise KeyboardInterrupt()

        monkeypatch.setattr("coding_harness.cli.main.LiveBatchRunner", Interrupted)
        interrupted = runner.invoke(
            app, ["--state-dir", str(batch.state_dir), "eval", "run-live", *args]
        )
        assert interrupted.exit_code == 6
        assert json.loads(interrupted.stdout)["error_code"] == "STOP_NOT_CONFIRMED"
        assert not models and not requests
    finally:
        store.close()


@pytest.mark.parametrize(
    "scenario,expected",
    [(None, 0), ("grading_failure", 7), ("http_error", 6), ("blocked", 4), ("missing_key", 2)],
)
def test_explicit_live_cli_uses_pinned_inputs_and_precise_exit_codes(
    tmp_path, monkeypatch, scenario, expected
):
    store, _, batch, probe, factory, _, _, _, requests, _ = prepared(
        tmp_path,
        monkeypatch,
        failed="F01-2" if scenario == "grading_failure" else None,
        behavior="http_error" if scenario == "http_error" else None,
    )
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "inputs.json").write_text(batch.definition.model_dump_json())
    monkeypatch.setattr(
        "coding_harness.cli.main.Options.config",
        lambda _: pytest.fail("Use pinned batch config, not current default config"),
    )
    base_probe = probe
    if scenario == "blocked":

        def probe(sandbox):
            return base_probe(sandbox).model_copy(
                update={"memory_limit": False, "blockers": ["MEMORY_LIMIT_UNAVAILABLE"]}
            )

    if scenario in {"blocked", "missing_key"}:
        monkeypatch.delenv("HARNESS_MODEL_API_KEY")
    monkeypatch.setattr(
        "coding_harness.cli.main.LiveBatchRunner",
        lambda p: LiveBatchRunner(p, probe=probe, client_factory=factory),
    )
    args = [
        "--state-dir",
        str(batch.state_dir),
        "eval",
        "run-live",
        "--registered-plan",
        batch.definition.plan_id,
        "--inputs-dir",
        str(inputs),
        "--fixtures",
        str(FIXTURES),
        "--json",
    ]
    try:
        result = CliRunner().invoke(app, args)
        assert result.exit_code == expected, (result.output, result.exception)
        assert (
            SECRET not in result.stdout
            and "CANARY_PROVIDER_BODY_NEVER_PERSIST" not in result.stdout
        )
        value = json.loads(result.stdout)
        if scenario == "blocked":
            assert value["status"] == "BLOCKED_ENVIRONMENT" and not requests
        elif scenario == "missing_key":
            assert value["error_code"] == "MODEL_API_KEY_MISSING" and not requests
        else:
            assert value["provider"] == "openai_compatible"
            assert value["model_requests_started"] == len(requests)
        if scenario in {"blocked", "missing_key"}:
            assert store.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        store.close()
