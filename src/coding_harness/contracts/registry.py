"""Local preregistration evidence, distinct from attested source or remote model results."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from coding_harness.contracts.reporting import Digest, EvaluationPlan, RunId
from coding_harness.contracts.types import Contract, content_hash, utc_now


class TrialReference(Contract):
    plan_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    trial_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")


class RegisteredPlan(Contract):
    schema_version: Literal[1] = 1
    plan: EvaluationPlan
    plan_hash: Digest
    baseline_hashes: dict[str, Digest]
    registered_at: datetime = Field(default_factory=utc_now)
    package_version: str
    controller_contract: Literal["trial-registry-v1"] = "trial-registry-v1"

    @model_validator(mode="after")
    def unbound_plan(self) -> RegisteredPlan:
        if (
            self.plan_hash != content_hash(self.plan.model_dump_json())
            or any(t.agent_run_id or t.grading_run_id for t in self.plan.trials)
            or any(t.expected_config_revision is None for t in self.plan.trials)
            or set(self.baseline_hashes) != {t.fixture_id for t in self.plan.trials}
            or self.registered_at.utcoffset() is None
        ):
            raise ValueError("Registered plans must be unbound, complete and hash matched")
        return self

    @property
    def record_hash(self) -> str:
        return content_hash(self.model_dump_json())


class TrialBinding(Contract):
    schema_version: Literal[1] = 1
    reference: TrialReference
    role: Literal["agent", "grader"]
    run_id: RunId
    session_id: str = Field(pattern=r"^session_[a-f0-9]{32}$")
    allocated_at: datetime = Field(default_factory=utc_now)
    registered_record_hash: Digest
    config_revision: Digest | None = None

    @model_validator(mode="after")
    def aware_time(self) -> TrialBinding:
        if self.allocated_at.utcoffset() is None:
            raise ValueError("Allocation time must be timezone aware")
        if (self.role == "agent") != (self.config_revision is not None):
            raise ValueError("Only Agent allocations pin their complete public configuration")
        return self

    @property
    def binding_hash(self) -> str:
        return content_hash(self.model_dump_json())
