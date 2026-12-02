import importlib
import json
from pathlib import Path

import pytest

from coding_harness.memory.saved_rules import SavedRule

pytestmark = pytest.mark.unit
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


@pytest.fixture
def extraction(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("preference_extraction")


def test_regular_task_does_not_call_provider(extraction, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Ordinary task made a preference request")

    monkeypatch.setattr(extraction.study_services, "complete", unexpected)
    assert not extraction.may_request_preference("这次改一下左边按钮。")
    assert extraction.extract_preference("test", [], "这次改一下左边按钮。") is None


@pytest.mark.parametrize(
    "message",
    [
        "以后都这样做",
        "之后都记得先测试",
        "之后的修改都按这个习惯",
        "今后别再用这种格式",
        "我更喜欢简短说明",
        "Going forward, use that format.",
        "我改口了，直接用中文。",
        "把之前的约定换成中文。",
        "不对，改用西班牙语。",
        "I changed my mind, make it a table.",
        "Actually, use bullet points instead.",
        "Update my saved preference to use plain text.",
    ],
)
def test_durable_requests_forward_nearby_dialogue_as_data(extraction, monkeypatch, message):
    expected = "回答先写结论，再给出一个例子。"
    history = [
        {"role": "assistant", "text": "unrelated old turn"},
        *[{"role": "user", "text": "ordinary context " * 150} for _ in range(8)],
        {"role": "assistant", "text": "我先写结论，再给出一个例子。", "artifact": "internal"},
        {"role": "tool", "text": "tool output to exclude"},
    ]

    def respond(model, messages, limit):
        assert model == "selected-model" and 0 < limit <= 512
        assert [m["role"] for m in messages] == ["system", "user"]
        payload = json.loads(messages[1]["content"])
        assert payload["latest_user"] == message
        assert payload["history"][-1] == {"role": "assistant", "text": history[-2]["text"]}
        assert (
            len(payload["history"]) <= 6 and sum(len(x["text"]) for x in payload["history"]) <= 4800
        )
        assert "tool output" not in str(payload) and "unrelated old" not in str(payload)
        return "```json\n" + json.dumps({"rule": expected}) + "\n```"

    monkeypatch.setattr(extraction.study_services, "complete", respond)
    assert extraction.may_request_preference(message)
    assert extraction.extract_preference("selected-model", history, message) == (
        extraction.PreferenceProposal(expected, ())
    )


def test_ambiguous_reference_and_unrelated_cue_can_yield_no_candidate(extraction, monkeypatch):
    monkeypatch.setattr(extraction.study_services, "complete", lambda *a, **k: '{"rule":null}')
    assert extraction.extract_preference("test", [], "以后都这样做") is None
    assert extraction.extract_preference("test", [], "修复程序每次启动时的报错") is None


@pytest.mark.parametrize(
    "raw", ["truncated", "{}", "[]", '{"rule":42}', '{"rule":" "}', '{"rule":"x","scope":"global"}']
)
def test_invalid_reply_is_not_a_rule(extraction, monkeypatch, raw):
    monkeypatch.setattr(extraction.study_services, "complete", lambda *a, **k: raw)
    with pytest.raises(ValueError, match="格式无效"):
        extraction.extract_preference("test", [], "以后默认用中文")


def test_extraction_failure_does_not_echo_raw_errors(extraction, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("sensitive test data")

    monkeypatch.setattr(extraction.study_services, "complete", broken)
    with pytest.raises(ValueError, match="检查模型连接及凭据") as err:
        extraction.extract_preference("test", [], "以后默认用中文")
    assert "sensitive test data" not in str(err.value)


@pytest.fixture
def applicable():
    return [
        SavedRule("id-global", "global", "每份报告的正文只能用英语。", 2, "private-origin-a"),
        SavedRule("id-local", "project", "项目报告使用纯英文撰写。", 1, "private-origin-b"),
        SavedRule("id-layout", "project", "每份报告都附上变更统计。", 5, "private-origin-c"),
        SavedRule("id-issue", "global", "给上游发的 issue 都用英语。", 1, "private-origin-d"),
    ]


def test_correction_compares_all_applicable_rules_in_one_request(
    extraction, monkeypatch, applicable
):
    seen = []

    def complete(model, messages, limit):
        payload = json.loads(messages[-1]["content"])
        seen.append(payload)
        assert model == "selected-model"
        assert payload["existing_rules"] == [
            {"ref": index, "text": rule.text, "scope": rule.scope}
            for index, rule in enumerate(applicable, 1)
        ]
        assert all(
            rule.id not in str(messages) and rule.origin not in str(messages) for rule in applicable
        )
        return '{"rule":"今后每份报告的正文都用中文。","conflicts":[2,1,2]}'

    monkeypatch.setattr(extraction.study_services, "complete", complete)
    result = extraction.extract_preference(
        "selected-model", [], "我改口了，报告的正文统一写中文。", applicable
    )
    assert len(seen) == 1
    assert result == extraction.PreferenceProposal(
        "今后每份报告的正文都用中文。", ("id-global", "id-local")
    )


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"rule": "报告附变更统计。", "conflicts": []}, "报告附变更统计。"),
        ({"rule": "内部讲义都用双语。", "conflicts": []}, "内部讲义都用双语。"),
        ({"rule": None, "conflicts": []}, None),
    ],
)
def test_comparison_can_leave_compatible_rules_alone(
    extraction, monkeypatch, applicable, raw, expected
):
    monkeypatch.setattr(extraction.study_services, "complete", lambda *a, **k: json.dumps(raw))
    result = extraction.extract_preference("test", [], "以后都这样做", applicable)
    assert result == (extraction.PreferenceProposal(expected, ()) if expected else None)


@pytest.mark.parametrize(
    "reply",
    [
        {"rule": "改用中文。"},
        {"rule": "改用中文。", "conflicts": "id-global"},
        {"rule": "改用中文。", "conflicts": ["1"]},
        {"rule": "改用中文。", "conflicts": ["id-global"]},
        {"rule": "改用中文。", "conflicts": [True]},
        {"rule": "改用中文。", "conflicts": [1, 5]},
        {"rule": "改用中文。", "conflicts": [0]},
        {"rule": None, "conflicts": [1]},
    ],
)
def test_rejects_missing_or_unbound_conflict_decisions(extraction, monkeypatch, applicable, reply):
    monkeypatch.setattr(extraction.study_services, "complete", lambda *a, **k: json.dumps(reply))
    with pytest.raises(ValueError, match="格式无效"):
        extraction.extract_preference("test", [], "以后改用中文。", applicable)
