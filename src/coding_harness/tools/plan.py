from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from coding_harness.contracts.types import Contract, Event


class PlanStep(Contract):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=250)]
    status: Literal["pending", "in_progress", "completed", "blocked"]


class UpdatePlan(Contract):
    steps: list[PlanStep] = Field(min_length=1, max_length=12)
    explanation: str | None = Field(default=None, max_length=500, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def single_active(self) -> "UpdatePlan":
        if sum(step.status == "in_progress" for step in self.steps) > 1:
            raise ValueError("Only one plan step can be in progress")
        return self


def latest_plan(events: list[Event]) -> UpdatePlan | None:
    for event in reversed(events):
        if event.kind == "plan.updated":
            return UpdatePlan.model_validate(event.payload)
    return None
