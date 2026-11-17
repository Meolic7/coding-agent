"""Public live-model declarations only: no network, Docker, credentials or target execution."""

import json
import os
from datetime import UTC, datetime
from decimal import Decimal, localcontext

import pytest
from test_model_budget import planner, price
from test_trial_registry import FIXTURES, setup
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.config import Config
from coding_harness.contracts.types import content_hash
from coding_harness.evaluation.batch import BatchRejected
from coding_harness.evaluation.candidates import CandidateRejected
from coding_harness.evaluation.live_batch import (
    LiveBatch,
    LiveTrialInput,
    inspect_live_batch,
    load_live_batch,
)
from coding_harness.evaluation.registry import prepare_registration

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX fixture reader"),
]


def prepared(tmp_path, monkeypatch, *, priced=True, mixed_cost=False, cost_limit="0.010001"):
    store, registry, previous, state, _, old, _, task, _ = setup(tmp_path, monkeypatch)
    model = planner(price() if priced else None)
    inputs, slots = [], []
    for index, slot in enumerate(previous.plan.trials):
        config = Config.model_validate(
            {
                **old.model_dump(),
                "model": model.settings.config,
                "pricing": model.profile.price,
                "run": {
                    "max_total_tokens": 1000,
                    "max_cost_usd": cost_limit if priced and not (mixed_cost and index) else None,
                },
            }
        )
        inputs.append(
            LiveTrialInput(trial_id=slot.trial_id, task=task, config=config, profile=model.profile)
        )
        slots.append(
            slot.model_copy(
                update={
                    "expected_config_revision": config.revision,
                    "expected_model_config_hash": model.profile.identity_hash,
                    "expected_budget_hash": content_hash(config.run.model_dump_json()),
                }
            )
        )
    record = registry.register(
        prepare_registration(
            previous.plan.model_copy(update={"plan_id": "live-inspection", "trials": slots}),
            FIXTURES,
        )
    )
    definition = LiveBatch(
        plan_id=record.plan.plan_id, registered_plan_hash=record.plan_hash, inputs=inputs
    )
    return store, registry, state, definition


def forbid_execution(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Inspection attempted credentials, provider construction, Docker or writes")

    original_get = os.environ.get

    def get(key, *args):
        if key.startswith("HARNESS_MODEL_"):
            forbidden()
        return original_get(key, *args)

    monkeypatch.setattr(os.environ, "get", get)
    monkeypatch.setattr("coding_harness.bootstrap.prepare_live_model", forbidden)
    monkeypatch.setattr("coding_harness.runtime.docker_client.DockerCLI", forbidden)
    monkeypatch.setattr("coding_harness.runtime.doctor.docker_report", forbidden)
    monkeypatch.setattr("httpx.AsyncClient", forbidden)
    monkeypatch.setattr("coding_harness.state.sqlite.SQLiteStore.__init__", forbidden)


def test_inspection_is_read_only_complete_without_secrets_and_preserves_public_identity(
    tmp_path, monkeypatch
):
    store, registry, state, definition = prepared(tmp_path, monkeypatch)
    before = list(store.db.iterdump())
    forbid_execution(monkeypatch)
    result = inspect_live_batch(definition, FIXTURES, state)
    assert result["status"] == "LIVE_BATCH_VALIDATED_NOT_EXECUTED"
    assert len(result["trials"]) == 3
    assert result["declared_total_token_limit"] == 3000
    assert result["declared_total_cost_limit_usd"] == "0.030003"
    assert result["trials_without_cost_limit"] == 0
    assert result["execution_authorized"] is False
    assert result["credential_validation"] == result["docker_validation"] == "NOT_RUN"
    assert result["endpoint_validation"] == "DECLARED_HASH_ONLY"
    assert result["live_model_requests"] == result["runs_allocated"] == 0
    assert "synthetic-secret" not in json.dumps(result)
    assert "fixture.invalid" not in json.dumps(result)
    assert list(store.db.iterdump()) == before
    assert registry.bindings(definition.plan_id) == []
    profile = definition.inputs[0].profile
    expected = {
        "provider": "openai_compatible",
        "model": profile.model,
        "endpoint_hash": profile.endpoint_hash,
        "configuration": definition.inputs[0].config.model.model_dump(mode="json"),
    }
    assert profile.configuration_hash == content_hash(
        json.dumps(expected, sort_keys=True, ensure_ascii=True)
    )
    store.close()


@pytest.mark.parametrize("priced,mixed,count", [(False, False, 3), (True, True, 2)])
def test_missing_cost_limits_are_unknown_not_zero(tmp_path, monkeypatch, priced, mixed, count):
    store, _, state, definition = prepared(tmp_path, monkeypatch, priced=priced, mixed_cost=mixed)
    result = inspect_live_batch(definition, FIXTURES, state)
    assert result["declared_total_cost_limit_usd"] is None
    assert result["trials_without_cost_limit"] == count
    store.close()


@pytest.mark.parametrize("drift", ["task", "missing", "plan_hash", "model_hash", "config"])
def test_registration_mismatches_do_not_mutate_any_control(tmp_path, monkeypatch, drift):
    store, _, state, definition = prepared(tmp_path, monkeypatch)
    raw = definition.model_dump(mode="json")
    if drift == "task":
        raw["inputs"][-1]["task"] = "different task"
    elif drift == "missing":
        raw["inputs"].pop()
    elif drift == "plan_hash":
        raw["registered_plan_hash"] = "0" * 64
    elif drift == "config":
        raw["inputs"][-1]["config"]["run"]["max_model_turns"] = 2
    else:
        item = raw["inputs"][-1]
        item["profile"]["endpoint_hash"] = "a" * 64
        descriptor = {
            "provider": "openai_compatible",
            "model": item["profile"]["model"],
            "endpoint_hash": item["profile"]["endpoint_hash"],
            "configuration": item["config"]["model"],
        }
        item["profile"]["configuration_hash"] = content_hash(json.dumps(descriptor, sort_keys=True))
    changed = LiveBatch.model_validate_json(json.dumps(raw))
    before = list(store.db.iterdump())
    with pytest.raises(BatchRejected, match="BATCH_"):
        inspect_live_batch(changed, FIXTURES, state)
    assert list(store.db.iterdump()) == before
    store.close()


@pytest.mark.parametrize(
    "field,value",
    [
        ("configuration_hash", "0" * 64),
        ("endpoint_hash", "0" * 64),
        ("context_window_tokens", 129),
        ("max_output_tokens", 9),
        ("output_token_field", "max_completion_tokens"),
        ("model", "..."),
        ("model", "contains space"),
    ],
)
def test_profiles_must_match_the_declared_public_configuration(tmp_path, monkeypatch, field, value):
    store, _, _, definition = prepared(tmp_path, monkeypatch)
    raw = definition.model_dump(mode="json")
    raw["inputs"][-1]["profile"][field] = value
    with pytest.raises(ValueError):
        LiveBatch.model_validate_json(json.dumps(raw))
    store.close()


@pytest.mark.parametrize(
    "budget,code",
    [
        ({"max_total_tokens": None}, "MODEL_TOKEN_BUDGET_REQUIRED"),
        ({"max_total_tokens": 135}, "MODEL_TOKEN_BUDGET"),
        ({"max_cost_usd": "0.000001"}, "MODEL_COST_BUDGET"),
    ],
)
def test_every_trial_reservation_is_checked_before_state_access(
    tmp_path, monkeypatch, budget, code
):
    store, _, state, definition = prepared(tmp_path, monkeypatch)
    raw = definition.model_dump(mode="json")
    raw["inputs"][-1]["config"]["run"].update(budget)
    changed = LiveBatch.model_validate_json(json.dumps(raw))
    with pytest.raises(BatchRejected, match=code):
        inspect_live_batch(changed, FIXTURES, tmp_path / "absent-state")
    assert not (tmp_path / "absent-state").exists()
    store.close()


def test_no_price_cannot_claim_a_money_limit(tmp_path, monkeypatch):
    store, _, state, definition = prepared(tmp_path, monkeypatch, priced=False)
    raw = definition.model_dump(mode="json")
    raw["inputs"][-1]["config"]["run"]["max_cost_usd"] = "1"
    changed = LiveBatch.model_validate_json(json.dumps(raw))
    with pytest.raises(BatchRejected, match="MODEL_PRICE_REQUIRED"):
        inspect_live_batch(changed, FIXTURES, state)
    store.close()


def test_prices_are_rechecked_at_inspection_not_manifest_creation(tmp_path, monkeypatch):
    store, _, state, definition = prepared(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "coding_harness.models.budget.utc_now", lambda: datetime(2100, 1, 1, tzinfo=UTC)
    )
    with pytest.raises(BatchRejected, match="MODEL_PRICE_NOT_CURRENT"):
        inspect_live_batch(definition, FIXTURES, state)
    store.close()


def test_memory_is_forbidden_and_context_reserve_is_validated(tmp_path, monkeypatch):
    store, _, state, definition = prepared(tmp_path, monkeypatch)
    raw = definition.model_dump(mode="json")
    item = raw["inputs"][-1]
    item["config"]["context"] = {
        "strategy": "recent_only",
        "max_input_tokens": 128,
        "reserve_tool_result_tokens": 120,
    }
    with pytest.raises(ValueError, match="CONTEXT_RESERVE_EXCEEDS_WINDOW"):
        LiveBatch.model_validate_json(json.dumps(raw))
    item["config"]["context"]["reserve_tool_result_tokens"] = 0
    item["config"]["memory"] = {"mode": "observed_test_commands"}
    changed = LiveBatch.model_validate_json(json.dumps(raw))
    with pytest.raises(BatchRejected, match="EVALUATION_MEMORY_DISABLED"):
        inspect_live_batch(changed, FIXTURES, state)
    store.close()


@pytest.mark.parametrize("malformed", ["duplicate_trial", "extra_secret", "script", "version"])
def test_live_manifest_strictly_separates_public_inputs(tmp_path, monkeypatch, malformed):
    store, _, _, definition = prepared(tmp_path, monkeypatch)
    raw = definition.model_dump(mode="json")
    if malformed == "duplicate_trial":
        raw["inputs"][1]["trial_id"] = raw["inputs"][0]["trial_id"]
    elif malformed == "extra_secret":
        raw["inputs"][0]["api_key"] = "DO_NOT_ACCEPT"
    elif malformed == "script":
        raw["inputs"][0]["script"] = {"turns": []}
    else:
        raw["schema_version"] = True
    with pytest.raises(ValueError):
        LiveBatch.model_validate_json(json.dumps(raw))
    store.close()


@pytest.mark.parametrize("malformed", ["duplicate_json", "symlink", "oversized"])
def test_input_loading_is_bounded_and_no_follow(tmp_path, monkeypatch, malformed):
    store, _, _, definition = prepared(tmp_path, monkeypatch)
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    path = inputs / "inputs.json"
    if malformed == "duplicate_json":
        path.write_text('{"schema_version":"live-batch-v1","schema_version":"live-batch-v1"}')
    elif malformed == "symlink":
        outside = tmp_path / "outside.json"
        outside.write_text(definition.model_dump_json())
        path.symlink_to(outside)
    else:
        with path.open("wb") as stream:
            stream.truncate((8 << 20) + 1)
    with pytest.raises((BatchRejected, CandidateRejected)):
        load_live_batch(inputs)
    store.close()


def test_cli_inspection_and_wrong_plan_and_missing_state(tmp_path, monkeypatch):
    store, _, state, definition = prepared(tmp_path, monkeypatch)
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "inputs.json").write_text(definition.model_dump_json())
    assert load_live_batch(inputs) == definition
    before = list(store.db.iterdump())
    forbid_execution(monkeypatch)
    args = [
        "eval",
        "inspect-live",
        "--registered-plan",
        definition.plan_id,
        "--inputs-dir",
        str(inputs),
        "--fixtures",
        str(FIXTURES),
        "--json",
    ]
    runner = CliRunner()
    valid = runner.invoke(app, ["--state-dir", str(state), *args])
    assert valid.exit_code == 0, valid.output
    assert json.loads(valid.stdout)["live_model_requests"] == 0
    args[3] = "wrong-plan"
    invalid = runner.invoke(app, ["--state-dir", str(state), *args])
    assert invalid.exit_code == 2
    assert json.loads(invalid.stdout)["error_code"] == "BATCH_PLAN_SELECTION_MISMATCH"
    args[3] = definition.plan_id
    absent = tmp_path / "absent"
    missing = runner.invoke(app, ["--state-dir", str(absent), *args])
    assert missing.exit_code == 6
    assert not absent.exists()
    assert list(store.db.iterdump()) == before
    store.close()


def test_totals_are_exact_decimal_limits_not_predicted_charges(tmp_path, monkeypatch):
    store, _, state, definition = prepared(tmp_path, monkeypatch)
    result = inspect_live_batch(definition, FIXTURES, state)
    assert Decimal(result["declared_total_cost_limit_usd"]) == 3 * Decimal("0.010001")
    assert "cost_usd" not in result and "actual_cost" not in result
    store.close()


def test_large_fractional_limits_remain_exact_under_a_low_ambient_precision(tmp_path, monkeypatch):
    store, _, state, definition = prepared(
        tmp_path, monkeypatch, cost_limit="999999999999999999999999.000000000000000001"
    )
    with localcontext() as context:
        context.prec = 8
        result = inspect_live_batch(definition, FIXTURES, state)
        assert context.prec == 8
    assert result["declared_total_cost_limit_usd"] == "2999999999999999999999997.000000000000000003"
    store.close()
