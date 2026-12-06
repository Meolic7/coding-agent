"""Read-only preparation of public live-model inputs; never resolves secrets or runs a trial."""

import json
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator

from coding_harness.config import Config
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.reporting import Digest
from coding_harness.contracts.types import Contract, ModelBudgetProfile, content_hash
from coding_harness.evaluation.batch import (
    BatchRejected,
    PreparedBatch,
    validate_batch_registration,
)
from coding_harness.evaluation.files import EvaluationDirectory, parse_control_json
from coding_harness.models.budget import validate_profile_budget
from coding_harness.models.configuration import public_model_descriptor


class LiveTrialInput(Contract):
    trial_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    task: str = Field(min_length=1, max_length=65536)
    config: Config
    profile: ModelBudgetProfile

    @model_validator(mode="after")
    def coherent_public_profile(self) -> "LiveTrialInput":
        if not self.task.strip() or len(self.task.encode()) > 65536:
            raise ValueError("LIVE_BATCH_TASK_INVALID")
        model, profile = self.config.model, self.profile
        if model is None:
            raise ValueError("LIVE_BATCH_MODEL_CONFIGURATION_REQUIRED")
        if (
            not profile.model
            or len(profile.model) > 256
            or any(not 33 <= ord(c) <= 126 for c in profile.model)
            or profile.model in {"YOUR_MODEL_ID", "REQUIRED_MODEL_ID", "..."}
        ):
            raise ValueError("LIVE_BATCH_MODEL_ID_INVALID")
        descriptor = public_model_descriptor(model, profile.model, profile.endpoint_hash)
        if (
            profile.configuration_hash
            != content_hash(json.dumps(descriptor, sort_keys=True, ensure_ascii=True))
            or profile.provider != model.provider
            or profile.context_window_tokens != model.context_window_tokens
            or profile.max_input_tokens != model.max_input_tokens
            or profile.max_output_tokens != model.max_output_tokens
            or profile.output_token_field != model.output_token_field
            or profile.price != self.config.pricing
        ):
            raise ValueError("LIVE_BATCH_PUBLIC_PROFILE_MISMATCH")
        if self.config.context is not None and (
            model.context_window_tokens
            <= model.max_output_tokens + self.config.context.reserve_tool_result_tokens
        ):
            raise ValueError("CONTEXT_RESERVE_EXCEEDS_WINDOW")
        return self


class LiveBatch(Contract):
    schema_version: Literal["live-batch-v1"] = "live-batch-v1"
    provider: Literal["openai_compatible", "anthropic"] = "openai_compatible"
    plan_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    registered_plan_hash: Digest
    inputs: list[LiveTrialInput] = Field(min_length=1, max_length=1000)

    @field_validator("inputs")
    @classmethod
    def unique_trials(cls, value: list[LiveTrialInput]) -> list[LiveTrialInput]:
        if len({item.trial_id for item in value}) != len(value):
            raise ValueError("LIVE_BATCH_DUPLICATE_TRIAL")
        return value

    @model_validator(mode="after")
    def coherent_provider(self) -> "LiveBatch":
        if any(item.profile.provider != self.provider for item in self.inputs):
            raise ValueError("LIVE_BATCH_PUBLIC_PROFILE_MISMATCH")
        return self

    @property
    def manifest_hash(self) -> str:
        return content_hash(self.model_dump_json())


def load_live_batch(directory: Path) -> LiveBatch:
    try:
        with EvaluationDirectory(directory) as control:
            raw = control.read_relative("inputs.json", 8 << 20)
        parse_control_json(raw)
        return LiveBatch.model_validate_json(raw)
    except (OSError, ValueError, RecursionError):
        raise BatchRejected("LIVE_BATCH_INPUT_INVALID") from None


def prepare_live_batch(
    definition: LiveBatch, fixtures: Path, state_dir: Path
) -> PreparedBatch[LiveBatch]:
    definition = LiveBatch.model_validate_json(definition.model_dump_json())
    # Validate every public reservation before any state access. Prices are checked on each
    # inspection, not just at manifest creation; the report is never authority to spend later.
    for item in definition.inputs:
        try:
            validate_profile_budget(item.profile, item.config.run)
        except HarnessError as exc:
            raise BatchRejected(exc.error.code) from None
    record, root, bundles = validate_batch_registration(
        definition.plan_id,
        definition.registered_plan_hash,
        {
            item.trial_id: (item.config, item.task, item.profile.identity_hash)
            for item in definition.inputs
        },
        fixtures,
        state_dir,
    )
    return PreparedBatch(definition, record, root, state_dir, bundles)


def inspect_live_batch(definition: LiveBatch, fixtures: Path, state_dir: Path) -> dict[str, object]:
    prepared = prepare_live_batch(definition, fixtures, state_dir)
    definition, record = prepared.definition, prepared.record
    inputs = {item.trial_id: item for item in definition.inputs}
    cost_limits = [item.config.run.max_cost_usd for item in definition.inputs]
    with localcontext() as context:
        # Each amount has up to 24 whole and 18 fractional digits; at most 1,000 terms.
        # Keep the result exact even when the embedding application's Decimal precision is low.
        context.prec = 80
        total_cost = (
            None
            if any(value is None for value in cost_limits)
            else format(
                sum((Decimal(value) for value in cost_limits if value is not None), Decimal(0)),
                "f",
            )
        )
    return {
        "status": "LIVE_BATCH_VALIDATED_NOT_EXECUTED",
        "provider": definition.provider,
        "plan_id": definition.plan_id,
        "registered_plan_hash": record.plan_hash,
        "manifest_hash": definition.manifest_hash,
        "trials": [
            {
                "trial_id": slot.trial_id,
                "fixture_id": slot.fixture_id,
                "config_revision": slot.expected_config_revision,
                "model_config_hash": slot.expected_model_config_hash,
                "public_profile": inputs[slot.trial_id].profile.model_dump(mode="json"),
            }
            for slot in record.plan.trials
        ],
        "declared_total_token_limit": sum(
            item.config.run.max_total_tokens or 0 for item in definition.inputs
        ),
        "declared_total_cost_limit_usd": total_cost,
        "trials_without_cost_limit": sum(value is None for value in cost_limits),
        "credential_validation": "NOT_RUN",
        "endpoint_validation": "DECLARED_HASH_ONLY",
        "docker_validation": "NOT_RUN",
        "execution_authorized": False,
        "runs_allocated": 0,
        "live_model_requests": 0,
    }
