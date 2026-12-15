"""Evaluate a frozen pair without changing the solver or loading project history."""

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

from coding_harness.config import Config
from coding_harness.runtime.run_setup import load_setup
from coding_harness.state.sqlite import SQLiteStore


@dataclass(frozen=True)
class Receipt:
    baseline: str
    tokens: int
    complete: bool
    cost_usd: Decimal | None
    finished: bool = True


def receipt(
    state: Path,
    run_id: str,
    issue: str,
    profile: Config,
    image: str,
    model: str,
    endpoint_hash: str,
) -> Receipt:
    """Bind the comparison to the actual solver, imported workspace and usage ledger."""
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        setup = load_setup(store, state, run_id)
        run = store.read_run(run_id)
        events = store.events(run_id)
        ledger = store.model_requests(run_id)
    expected = profile.model_copy(
        update={"sandbox": profile.sandbox.model_copy(update={"image": image})}
    )
    prepared = [e.payload for e in events if e.kind == "workspace.prepared"]
    if (
        setup.config != expected
        or setup.image_id != image
        or setup.model_profile is None
        or setup.model_profile.model != model
        or setup.model_profile.endpoint_hash != endpoint_hash
        or run.parent_run_id
        or run.inherit_session_history
        or run.task_text.strip() != issue.strip()
        or len(prepared) != 1
        or prepared[0].get("image_id") != image
        or not isinstance(prepared[0].get("manifest_hash"), str)
        or any(e.kind.startswith(("desktop.", "context.experience_selected")) for e in events)
    ):
        raise ValueError("Unexpected solver, configuration, history or workspace")

    complete = bool(ledger) and len(ledger) == run.model_turns
    tokens = 0
    priced = profile.pricing is not None
    with localcontext() as context:
        context.prec = 60
        cost = Decimal(0)
        for record in ledger:
            usage = record.usage
            if record.status == "RESERVED":
                complete = False
            if not usage or usage.source != "provider":
                complete = False
                continue
            tokens += (usage.input_tokens or 0) + (usage.output_tokens or 0)
            if usage.input_tokens is None or usage.output_tokens is None:
                complete = False
            if (
                usage.cost_source == "configured_price"
                and usage.cost_usd is not None
                and profile.pricing is not None
                and usage.price_revision == profile.pricing.revision
            ):
                cost += Decimal(usage.cost_usd)
            else:
                priced = False
    return Receipt(
        str(prepared[0]["manifest_hash"]),
        tokens,
        complete,
        cost if priced else None,
        run.status in {"COMPLETED", "BUDGET_EXCEEDED"},
    )


@dataclass(frozen=True)
class Trial:
    outcome: str
    usage: Receipt | None


def _summary(arm: Mapping[str, Trial], priced: bool) -> dict[str, Any]:
    solved = sum(t.outcome == "resolved" for t in arm.values())
    receipts = [t.usage for t in arm.values() if t.usage]
    tokens = sum(r.tokens for r in receipts)
    missing = [
        iid
        for iid, trial in arm.items()
        if not trial.usage
        or not trial.usage.complete
        or not trial.usage.finished
        or (priced and trial.usage.cost_usd is None)
        or trial.outcome not in {"resolved", "unresolved", "empty"}
    ]
    cost = sum((r.cost_usd for r in receipts if r.cost_usd is not None), Decimal(0))
    return {
        "planned": len(arm),
        "resolved": solved,
        "pass_rate": solved / len(arm),
        "incomplete": missing,
        "confirmed_tokens": tokens,
        "tokens_per_resolved": tokens / solved if solved and not missing else None,
        "cost_usd": str(cost) if priced and not missing else None,
        "usd_per_resolved": str(cost / solved) if priced and solved and not missing else None,
    }


def assess(
    baseline: Mapping[str, Trial], candidate: Mapping[str, Trial], *, priced: bool
) -> dict[str, Any]:
    """Keep failures in the denominator. Unknowns cannot make a candidate look better."""
    if not baseline or baseline.keys() != candidate.keys():
        raise ValueError("Expected a complete pair of planned tasks")
    gains, regressions = [], []
    for iid, old in baseline.items():
        new = candidate[iid]
        if old.usage and new.usage and old.usage.baseline != new.usage.baseline:
            raise ValueError("Paired tasks used different workspace contents")
        if old.outcome in {"unresolved", "empty"} and new.outcome == "resolved":
            gains.append(iid)
        if old.outcome == "resolved" and new.outcome in {"unresolved", "empty"}:
            regressions.append(iid)
    with localcontext() as context:
        context.prec = 60
        before, after = _summary(baseline, priced), _summary(candidate, priced)
    metric = "usd_per_resolved" if priced else "tokens_per_resolved"
    if before["incomplete"] or after["incomplete"]:
        reason = "incomplete_evidence"
    elif regressions:
        reason = "regression"
    elif not after["resolved"]:
        reason = "no_resolutions"
    elif not before["resolved"]:
        reason = "first_resolution"
    else:
        # Compare ratios without rounding repeating quotients in the JSON display.
        total = "cost_usd" if priced else "confirmed_tokens"
        with localcontext() as context:
            context.prec = 60
            old_cost = Decimal(before[total]) * after["resolved"]
            new_cost = Decimal(after[total]) * before["resolved"]
        if new_cost > old_cost:
            reason = "higher_cost_per_resolution"
        elif gains or new_cost < old_cost:
            reason = "improvement"
        else:
            reason = "no_improvement"
    return {
        "baseline": before,
        "candidate": after,
        "gains": gains,
        "regressions": regressions,
        "outcomes": {
            iid: [trial.outcome, candidate[iid].outcome] for iid, trial in baseline.items()
        },
        "metric": metric,
        "reason": reason,
        "passed": reason in {"first_resolution", "improvement"},
    }
