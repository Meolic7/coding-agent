"""Offline diagnosis only. No score, patch or task text is used as a prompt."""

from dataclasses import asdict

import pytest

from coding_harness.config import Config
from coding_harness.evolution.proposals import propose

pytestmark = pytest.mark.unit
PROMPT = "model.system_prompt_version"
FORMAT = "model.tool_result_format"


def profile(version=7, mode="balanced"):
    return Config.model_validate(
        {
            "model": {
                "provider": "openai_compatible",
                "context_window_tokens": 64000,
                "max_output_tokens": 2048,
                "output_token_field": "max_tokens",
                "supports_tools": True,
                "system_prompt_version": version,
                "tool_result_format": mode,
            },
            "run": {"max_total_tokens": 100000},
        }
    )


def run(key, **extra):
    return {
        "run_id": key,
        "grade": "unresolved",
        "status": "COMPLETED",
        "stop_reason": "COMPLETED",
        "read_calls": 3,
        "edit_succeeded": 1,
        "edit_failed": 0,
        "command_calls": 1,
        "post_edit_verifications": 1,
        **extra,
    }


def stopped(key, **extra):
    return run(key, status="BUDGET_EXCEEDED", stop_reason="MODEL_TOKEN_BUDGET", **extra)


@pytest.mark.parametrize(
    "bad",
    [
        stopped("solved", grade="resolved"),
        run("ungraded", grade=None),
        run("not-scored", grade="ungraded"),
        run("infra", grade="infra_failure"),
        run("unknown", complete_usage=False),
        run("interrupted", status="CANCELLED"),
        run("timeout", status="FAILED", stop_reason="MODEL_REQUEST_TIMEOUT"),
        run("conflict", stop_reason="EXECUTION_UNCERTAIN"),
        run("usage", status="BUDGET_EXCEEDED", stop_reason="unexpected"),
        run("bad-count", read_calls=True),
        run("invalid", command_calls=0),
        run("missing", edit_failed=None),
        {"grade": "unresolved"},
    ],
)
def test_no_usable_graded_failure_means_no_proposal(bad):
    assert propose(profile(), [bad]) == []
    assert propose(profile(), [bad, stopped("ok")]) == propose(profile(), [stopped("ok")])


def test_model_is_required_and_no_normalization_of_untrusted_text():
    with pytest.raises(ValueError, match="model"):
        propose(Config(), [run("abc")])
    assert propose(profile(), []) == []
    row = run("secret-run", label="secret-case", signals=["private"], task="secret task")
    proposals = propose(profile(), [row])
    assert proposals
    assert "secret" not in repr(proposals) and "private" not in repr(proposals)


@pytest.mark.parametrize(("mode", "next_mode"), [("full", "balanced"), ("balanced", "lean")])
def test_size_pressure_ranks_shorter_format_and_keeps_a_prompt_control(mode, next_mode):
    proposals = propose(profile(7, mode), [stopped("one")])
    assert [(p.setting, p.value) for p in proposals] == [(FORMAT, next_mode), (PROMPT, 8)]
    assert "size_pressure_with_tools=1" in proposals[0].signals


@pytest.mark.parametrize("mode", ["compact", "lean"])
def test_restore_detail_separately_from_pressure_and_treat_ties_conservatively(mode):
    config = profile(8, mode)
    assert [(p.setting, p.value) for p in propose(config, [run("one")])] == [
        (FORMAT, "balanced"),
        (PROMPT, 7),
    ]
    assert [p.setting for p in propose(config, [run("one"), stopped("two")])] == [PROMPT]


def test_prompt_priority_tracks_failures_without_assuming_commands_ran_tests():
    config = profile(6)
    empty = run("empty", grade="empty", edit_succeeded=0, post_edit_verifications=0)
    no_cmd = run("changed", post_edit_verifications=0)
    failed = run("retries", edit_failed=2)
    assert [p.value for p in propose(config, [empty, no_cmd, failed])] == [8, 7]
    rows = [empty, no_cmd, run("other", last_post_edit_verification_ok=True)]
    proposals = propose(config, rows)
    assert [p.value for p in proposals] == [7, 8]
    assert "edited_without_later_command=1" in proposals[0].signals
    rows[-1]["last_post_edit_verification_ok"] = False
    assert propose(config, rows) == proposals


def test_order_duplicates_and_conflicting_grades_cannot_inflate_support():
    rows = [run("late"), stopped("first"), stopped("next")]
    config = profile(6, "full")
    expected = propose(config, rows)
    assert len(expected) == 3
    repeated = [*rows, *rows, stopped("conflict"), stopped("conflict", grade="resolved")]
    assert propose(config, repeated) == expected
    assert propose(config, list(reversed(repeated))) == expected
    assert all("graded_failures=3" in row.signals for row in expected)


@pytest.mark.parametrize("mode", ["full", "compact", "lean", "balanced"])
@pytest.mark.parametrize("version", [1, 6, 7, 8])
def test_candidates_are_valid_distinct_single_setting_changes(mode, version):
    config = profile(version, mode)
    baseline = config.model_dump(mode="json")
    proposals = propose(config, [run("after-edit"), stopped("limit"), stopped("also")])
    assert 1 <= len(proposals) <= 3
    assert len({(p.setting, p.value) for p in proposals}) == len(proposals)
    for p in proposals:
        assert (
            p.reason and p.signals and set(asdict(p)) == {"setting", "value", "reason", "signals"}
        )
        assert p.setting in (PROMPT, FORMAT)
        raw = config.model_dump(mode="json")
        raw["model"][p.setting.split(".")[1]] = p.value
        candidate = Config.model_validate(raw)
        assert candidate != config
        assert candidate.run == config.run and candidate.policy == config.policy
    assert config.model_dump(mode="json") == baseline
