from decimal import Decimal

import pytest

from coding_harness.evolution.strategy import Receipt, Trial, assess

pytestmark = pytest.mark.unit


def trial(outcome, tokens=10, usd=None, *, complete=True):
    price = Decimal(usd) if usd is not None else None
    return Trial(outcome, Receipt("same", tokens, complete, price))


def test_cost_includes_every_planned_attempt_and_uses_configured_prices():
    before = {"a": trial("resolved", 3, "0.01"), "b": trial("unresolved", 97, "0.11")}
    after = {"a": trial("resolved", 20, "0.10"), "b": trial("resolved", 90, "0.14")}
    result = assess(before, after, priced=True)
    assert result["baseline"]["usd_per_resolved"] == "0.12"
    assert result["baseline"]["tokens_per_resolved"] == 100
    assert result["gains"] == ["b"]
    assert result["passed"]
    after["b"] = trial("resolved", 5, "0.15")
    assert assess(before, after, priced=True)["reason"] == "higher_cost_per_resolution"
    assert assess(before, after, priced=False)["passed"]


def test_no_trade_of_regressions_for_net_wins_or_token_savings():
    before = {"a": trial("resolved", 100), "b": trial("empty"), "c": trial("unresolved")}
    after = {"a": trial("empty"), "b": trial("resolved"), "c": trial("resolved")}
    result = assess(before, after, priced=False)
    assert not result["passed"]
    assert result["regressions"] == ["a"]
    assert result["gains"] == ["b", "c"]
    assert result["reason"] == "regression"


@pytest.mark.parametrize(
    "gap",
    [
        Trial("not_recorded", None),
        Trial("missing", None),
        trial("ungraded"),
        trial("infra_failure"),
        Trial("empty", Receipt("same", 0, True, None, finished=False)),
        trial("unresolved", complete=False),
    ],
)
def test_missing_evidence_is_visible_and_blocks_a_recommendation(gap):
    before = {"a": trial("unresolved"), "b": trial("unresolved")}
    after = {"a": trial("resolved"), "b": gap}
    result = assess(before, after, priced=False)
    assert result["reason"] == "incomplete_evidence"
    assert not result["passed"]
    assert result["candidate"]["planned"] == 2
    assert result["candidate"]["incomplete"] == ["b"]
    assert result["candidate"]["tokens_per_resolved"] is None
    assert result["baseline"]["tokens_per_resolved"] is None


def test_ties_and_missing_prices_do_not_imply_improvement():
    before = {"a": trial("resolved")}
    after = {"a": trial("resolved", 9)}
    assert assess(before, after, priced=False)["passed"]
    assert not assess(before, before, priced=False)["passed"]
    assert assess(before, after, priced=True)["reason"] == "incomplete_evidence"
    assert assess({"a": trial("empty")}, {"a": trial("empty")}, priced=False)["reason"] == (
        "no_resolutions"
    )


def test_pair_requires_same_cases_and_imported_contents():
    baseline = {"a": trial("resolved")}
    with pytest.raises(ValueError, match="planned tasks"):
        assess(baseline, {"b": trial("resolved")}, priced=False)
    other = Trial("resolved", Receipt("different", 10, True, None))
    with pytest.raises(ValueError, match="workspace contents"):
        assess(baseline, {"a": other}, priced=False)
