"""Bounded, project-local follow-up evidence shared by observations and skill revisions."""

from collections.abc import Collection
from typing import Literal

from pydantic import Field

from coding_harness.contracts.types import Contract
from coding_harness.memory.experience_extract import CheckEvidence

_WINDOW = 32
Outcome = Literal["shown", "passed", "detected", "invalid"]


class Feedback(Contract):
    # One receipt per run even if the view was sent repeatedly. Keep the last 32
    # in insertion order so concurrent conversations can settle independently.
    recent: dict[str, Outcome] = Field(default_factory=dict, max_length=_WINDOW)

    def shown(self, run_id: str) -> "Feedback":
        if run_id in self.recent:
            return self
        recent = dict(self.recent)
        if len(recent) == _WINDOW:
            del recent[next(iter(recent))]
        recent[run_id] = "shown"
        return Feedback(recent=recent)

    def settle(self, run_id: str, check: CheckEvidence) -> "Feedback":
        result = check.outcome()
        if result is None or self.recent.get(run_id) != "shown":
            return self
        return Feedback(recent={**self.recent, run_id: result})

    def discard(self, runs: Collection[str]) -> "Feedback":
        return Feedback(recent={k: v for k, v in self.recent.items() if k not in runs})

    def counts(self) -> dict[str, int]:
        results: list[str] = list(self.recent.values())
        return {key: results.count(key) for key in ("passed", "detected", "invalid")}

    @property
    def adjustment(self) -> float:
        # A failed assertion is useful verification too. Shrink small samples
        # toward neutral and never let popularity bypass the relevance gate.
        counts = self.counts()
        valid = counts["passed"] + counts["detected"]
        bad = counts["invalid"]
        return (0.15 * valid - 0.45 * bad) / (valid + bad + 2)
