"""Declared trial plans and summaries of recorded evidence, never model performance promises."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, model_validator

from coding_harness.contracts.types import Budget, Contract, RunStatus, Usage

type Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type RunId = Annotated[str, Field(pattern=r"^run_[a-f0-9]{32}$")]
type TrialOutcome = Literal[
    "PASSED",
    "FAILED_TESTS",
    "INVALID_CHANGESET",
    "MODEL_ERROR",
    "TIMEOUT",
    "BUDGET_EXCEEDED",
    "INFRA_ERROR",
    "CANCELLED",
    "NOT_RUN",
    "NOT_GRADED",
    "INCOMPLETE",
    "EVIDENCE_ERROR",
]


class TrialSlot(Contract):
    trial_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    fixture_id: str = Field(pattern=r"^F(?:0[1-9]|10)$")
    fixture_version: str = Field(min_length=1, max_length=128)
    fixture_manifest_hash: Digest
    variant: str = Field(default="baseline", pattern=r"^[A-Za-z0-9_-]{1,64}$")
    repetition: int = Field(ge=1, le=1000)
    expected_model_config_hash: Digest
    expected_config_revision: Digest | None = None
    expected_budget_hash: Digest
    expected_task_hash: Digest
    expected_policy_revision: str = Field(min_length=1, max_length=128)
    expected_agent_image_id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    agent_run_id: RunId | None = None
    grading_run_id: RunId | None = None


class EvaluationPlan(Contract):
    schema_version: Literal[1] = 1
    plan_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    declared_harness_commit: str = Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
    declared_prompt_hash: Digest
    declared_parameter_hash: Digest
    memory_namespace: Literal["disabled"] = "disabled"
    trials: list[TrialSlot] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def unique_trials(self) -> EvaluationPlan:
        ids = [trial.trial_id for trial in self.trials]
        cells = [
            (trial.fixture_id, trial.fixture_version, trial.variant, trial.repetition)
            for trial in self.trials
        ]
        runs = [
            run
            for trial in self.trials
            for run in (trial.agent_run_id, trial.grading_run_id)
            if run
        ]
        if (
            len(ids) != len(set(ids))
            or len(cells) != len(set(cells))
            or len(runs) != len(set(runs))
        ):
            raise ValueError("Trial IDs, task repetitions and run bindings must be unique")
        if any(
            trial.grading_run_id is not None and trial.agent_run_id is None for trial in self.trials
        ):
            raise ValueError("Grading requires an Agent source binding")
        return self


class TrialReport(Contract):
    trial_id: str
    fixture_id: str
    fixture_version: str
    variant: str
    repetition: int
    outcome: TrialOutcome
    reason: str | None = None
    agent_run_id: str | None = None
    grading_run_id: str | None = None
    agent_status: RunStatus | None = None
    provider: Literal["scripted", "anthropic", "openai_compatible", "unknown"] = "unknown"
    model: str | None = None
    request_prompt_hashes: list[str] = Field(default_factory=list)
    model_config_hash: str | None = None
    config_revision: str | None = None
    budget: Budget | None = None
    task_hash: str | None = None
    policy_revision: str | None = None
    agent_image_id: str | None = None
    grading_image_id: str | None = None
    grading_sandbox_config_hash: str | None = None
    final_manifest_hash: str | None = None
    model_turns: int = 0
    model_requests_started: int = 0
    tool_calls: int = 0
    usage: list[Usage] = Field(default_factory=list)
    usage_unavailable: bool = True
    unsettled_model_requests: int = 0
    model_accounting_incomplete: bool = False
    agent_preparation_seconds_estimated: float | None = None
    agent_after_preparation_seconds_estimated: float | None = None
    grading_preparation_seconds: float | None = None
    grading_execution_seconds: float | None = None
    grading_total_seconds: float | None = None
    source_evidence_hash: str | None = None


class TokenSummary(Contract):
    reported_sum: int
    unknown_records: int
    total: int | None


class UsageSummary(Contract):
    input_tokens: TokenSummary
    output_tokens: TokenSummary
    cached_input_tokens: TokenSummary
    model_turns: int
    model_requests_started: int
    tool_calls: int
    reported_request_count: int
    unreported_model_turns: int
    unavailable_trials: int
    unsettled_model_requests: int
    model_accounting_incomplete_trials: int
    usage_source_records: dict[str, int]
    known_cost_usd_subtotal: str
    unknown_cost_records: int
    cost_usd_total: str | None


class OutcomeSummary(Contract):
    planned: int
    passed: int
    end_to_end_success_rate: float
    outcomes: dict[str, int]
    completed_agent_failed_tests: int
    completed_agent_grading_errors: int


class RegistryEvidence(Contract):
    registered_plan_hash: Digest
    registered_record_hash: Digest
    registered_at: datetime
    bindings_hash: Digest
    allocated_agents: int = Field(ge=0)
    allocated_graders: int = Field(ge=0)
    declarations: Literal["EXTERNAL_DECLARATION_NOT_ATTESTED"] = "EXTERNAL_DECLARATION_NOT_ATTESTED"


class EvaluationReport(Contract):
    schema_version: Literal[1] = 1
    status: Literal["RECORDED_EVIDENCE_REPORT"] = "RECORDED_EVIDENCE_REPORT"
    plan_id: str
    plan_hash: Digest
    plan_provenance: Literal["EXTERNAL_DECLARATION_NOT_ATTESTED", "REGISTERED_IN_LOCAL_STATE"] = (
        "EXTERNAL_DECLARATION_NOT_ATTESTED"
    )
    registry: RegistryEvidence | None = None
    declared_harness_commit: str
    declared_prompt_hash: str
    declared_parameter_hash: str
    memory_namespace: Literal["disabled"] = "disabled"
    summary: OutcomeSummary
    by_task: dict[str, OutcomeSummary]
    by_variant: dict[str, OutcomeSummary]
    by_provider: dict[str, OutcomeSummary]
    usage: UsageSummary
    trials: list[TrialReport]
    model_requests_in_report: Literal[0] = 0
