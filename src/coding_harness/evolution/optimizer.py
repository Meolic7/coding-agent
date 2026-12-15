"""Bounded, deterministic experiments on one model setting at a time."""

import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from fractions import Fraction
from typing import Any

from coding_harness.config import Config
from coding_harness.evolution.proposals import Proposal, propose

MAX_CANDIDATES = 3
_VALUES: dict[str, tuple[str | int, ...]] = {
    "model.system_prompt_version": (7, 8),
    "model.tool_result_format": ("full", "compact", "balanced", "lean"),
}


def variant(profile: Config, setting: str, value: str | int) -> Config:
    """Only rebuild the requested model field. Never expand permissions or budgets."""
    if not profile.model or value not in _VALUES.get(setting, ()):
        raise ValueError("Unsupported strategy setting or value")
    field = setting.split(".")[1]
    if getattr(profile.model, field) == value:
        raise ValueError("The candidate must differ from the baseline")
    raw = profile.model_dump(mode="json")
    raw["model"][field] = value
    return Config.model_validate_json(json.dumps(raw))


def experiments(
    profile: Config, rows: Sequence[Mapping[str, Any]], limit: int
) -> list[tuple[Proposal, Config]]:
    if not 1 <= limit <= MAX_CANDIDATES:
        raise ValueError("Choose between one and three candidates")
    return [(p, variant(profile, p.setting, p.value)) for p in propose(profile, rows)[:limit]]


def reservation(profile: Config, dev: int, holdout: int, limit: int) -> dict[str, int]:
    """Count one shared baseline and at most one holdout comparison."""
    cap = profile.run.max_total_tokens
    if not cap or min(dev, holdout) < 1 or not 1 <= limit <= MAX_CANDIDATES:
        raise ValueError("Expected two nonempty splits, a candidate limit and a token budget")
    attempts = dev * (1 + limit) + holdout * 2
    return {"max_attempts": attempts, "tokens_per_task": cap, "planned_tokens": attempts * cap}


def select(results: Mapping[str, Mapping[str, Any]]) -> str | None:
    """Only complete dev evidence can nominate a winner. Ties retain proposal order."""
    best: tuple[int, Fraction] | None = None
    winner = None
    for name, report in results.items():
        if not report["passed"]:
            continue
        candidate = report["candidate"]
        solved = candidate["resolved"]
        total = (
            candidate["cost_usd"]
            if report["metric"] == "usd_per_resolved"
            else candidate["confirmed_tokens"]
        )
        score = (-solved, Fraction(Decimal(total)) / solved)
        if best is None or score < best:
            best, winner = score, name
    return winner
