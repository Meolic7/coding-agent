"""Exercise the selection boundary and spending guard with scripted trial evidence."""

import importlib
import sys
from argparse import Namespace
from pathlib import Path

import pytest

from coding_harness.evolution.strategy import Receipt, Trial

pytestmark = pytest.mark.contract


@pytest.fixture
def cycle(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "evals/swebench"))
    optimizer = importlib.import_module("optimize")
    config = root / "model.deepseek.toml"
    cfg = optimizer.profile(config)
    output = tmp_path / "cycle"
    plan = tmp_path / "plan"
    plan.mkdir()
    optimizer.write_json(plan / "baseline.json", cfg.model_dump(mode="json"))
    rows = [
        dict(
            run_id="case-1",
            grade="unresolved",
            status="BUDGET_EXCEEDED",
            stop_reason="MODEL_TOKEN_BUDGET",
            edit_succeeded=0,
            edit_failed=0,
            command_calls=0,
            post_edit_verifications=0,
            read_calls=7,
        )
    ]
    spec = optimizer.plan(plan, cfg, rows, 3)
    assert len(spec["candidates"]) == 2
    assert spec["reservation"]["max_attempts"] == 25
    args = Namespace(
        out=output,
        plan=plan,
        command="run",
        config=config,
        max_candidates=2,
        live=True,
        dataset=config,
        resources=config,
        grader_python=Path(sys.executable),
        grader_timeout=30,
        token_limit=spec["reservation"]["planned_tokens"],
    )
    launches = []
    outcomes = {}

    def launch(args, split, name, axis, expected):
        launches.append((split, name))
        if split == "holdout":
            assert (output / "selection.json").is_file()

    def arm(out, split, name, axis, expected, seen):
        data, value = optimizer.paired.strategy_controls(expected, axis)
        meta = {
            "controls": {
                "split": split,
                "vary": axis,
                "config": optimizer.paired.fingerprint(data),
                "endpoint_hash": "example",
                "model": "fixture",
            },
            "revision": "f" * 40,
            "varied_value": value,
        }
        outcome = outcomes.get((split, name), "unresolved")
        trials = {"demo": Trial(outcome, Receipt("baseline", 1000, True, None))}
        return optimizer.paired.StrategyArm(meta, trials, expected)

    monkeypatch.setattr(optimizer.paired, "check_inputs", lambda *args: None)
    monkeypatch.setattr(optimizer.optimizer_grader, "preflight", lambda _: None)
    monkeypatch.setattr(optimizer, "launch", launch)
    monkeypatch.setattr(optimizer, "read_arm", arm)
    return optimizer, args, launches, outcomes


@pytest.mark.parametrize(
    ("bad_arm", "reason", "count"),
    [
        (("dev", "baseline"), "incomplete_baseline", 1),
        (("dev", "candidate-1"), "incomplete_candidate", 2),
        (None, "no_dev_winner", 3),
        (("holdout", "baseline"), "incomplete_holdout_baseline", 4),
        (("holdout", "candidate-1"), "incomplete_evidence", 5),
    ],
)
def test_no_extra_trials_after_missing_evidence_or_no_dev_gain(cycle, bad_arm, reason, count):
    optimizer, args, calls, outcomes = cycle
    if bad_arm:
        outcomes["dev", "candidate-1"] = "resolved"
        outcomes[bad_arm] = "ungraded"
    report = optimizer.run_or_review(args)
    assert report["decision"] == "keep_baseline"
    assert report["reason"] == reason
    assert len(calls) == count
    review = Namespace(command="review", out=args.out, export=args.out / "untrusted.json")
    with pytest.raises(ValueError, match="verified winner"):
        optimizer.run_or_review(review)
    assert len(calls) == count and not review.export.exists()


def test_reject_the_winner_without_retrying_on_holdout(cycle):
    optimizer, args, calls, outcomes = cycle
    outcomes["dev", "candidate-1"] = outcomes["dev", "candidate-2"] = "resolved"
    outcomes["holdout", "baseline"] = "resolved"
    result = optimizer.run_or_review(args)
    assert result["winner"] == "candidate-1"
    assert result["reason"] == "regression" and result["decision"] == "keep_baseline"
    assert calls[-2:] == [("holdout", "baseline"), ("holdout", "candidate-1")]
    assert len(calls) == 5


def test_plan_cannot_change_another_setting_or_exceed_the_limit(cycle):
    optimizer, args, calls, _ = cycle
    args.token_limit -= 1
    with pytest.raises(ValueError, match="reservation"):
        optimizer.run_or_review(args)
    args.token_limit += 1
    file = args.plan / "candidate-1.json"
    changed = optimizer.paired.read(file)
    changed["run"]["max_model_turns"] += 1
    optimizer.paired.save(file, changed)
    with pytest.raises(ValueError, match="candidate configuration"):
        optimizer.run_or_review(args)
    assert not calls and not args.out.exists()


def test_no_failures_produces_no_plan_to_execute(cycle, tmp_path):
    optimizer, args, *_ = cycle
    result = optimizer.plan(tmp_path, optimizer.profile(args.config), [], 2)
    assert result["decision"] == "keep_baseline"
    assert result["candidates"] == [] and result["reservation"] is None
