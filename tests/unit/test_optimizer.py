import json
from decimal import Decimal

import pytest
from test_evolution_proposals import profile, run

from coding_harness.config import load_config
from coding_harness.evolution.optimizer import experiments, reservation, select, variant
from coding_harness.evolution.strategy import Receipt, Trial, assess

pytestmark = pytest.mark.unit


def test_variants_are_runnable_and_never_change_the_budget(tmp_path):
    cfg = profile(version=6, mode="full")
    candidates = experiments(cfg, [run("example")], 3)
    assert candidates
    for proposal, changed in candidates:
        field = proposal.setting.split(".")[1]
        assert getattr(changed.model, field) == proposal.value
        restored = changed.model.model_copy(update={field: getattr(cfg.model, field)})
        assert changed.model_copy(update={"model": restored}) == cfg
        output = tmp_path / "candidate.json"
        output.write_text(changed.model_dump_json(), encoding="utf-8")
        assert load_config(output, output) == changed
    assert not experiments(cfg, [], 1)
    assert json.loads(cfg.model_dump_json())["model"]["system_prompt_version"] == 6


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("run.max_total_tokens", 8),
        ("model.system_prompt_version", 7),
        ("model.system_prompt_version", 99),
        ("model.tool_result_format", "invalid"),
        ("policy.profile", "workspace"),
    ],
)
def test_setting_allowlist_and_noops(setting, value):
    with pytest.raises(ValueError):
        variant(profile(), setting, value)


def test_reservation_is_for_all_tasks_including_both_holdout_arms():
    cfg = profile()
    assert reservation(cfg, 5, 4, 2) == {
        "max_attempts": 23,
        "tokens_per_task": 100000,
        "planned_tokens": 2300000,
    }
    for limit in (0, 4):
        with pytest.raises(ValueError):
            reservation(cfg, 5, 4, limit)
        with pytest.raises(ValueError):
            experiments(cfg, [], limit)


def test_selection_uses_solved_count_then_per_solution_cost_then_proposal_order():
    def arm(outcomes, tokens, cost):
        return {
            i: Trial("resolved" if good else "unresolved", Receipt("files", tokens, True, cost))
            for i, good in zip("abc", outcomes, strict=True)
        }

    old = arm([1, 0, 0], 100, Decimal("1.0"))
    variants = {
        "regression": arm([0, 1, 1], 1, Decimal("0.01")),
        "one": arm([1, 0, 0], 2, Decimal("0.01")),
        "two": arm([1, 1, 0], 80, Decimal("1.4")),
        "also_two": arm([1, 0, 1], 90, Decimal("1.2")),
    }
    reports = {k: assess(old, v, priced=False) for k, v in variants.items()}
    assert select(reports) == "two"
    assert select({"regression": reports["regression"]}) is None
    reports = {k: assess(old, v, priced=True) for k, v in variants.items()}
    assert select(reports) == "also_two"
    assert select({"first": reports["two"], "second": reports["two"]}) == "first"
