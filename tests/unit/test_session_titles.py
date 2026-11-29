import importlib
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def titles(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    return importlib.import_module("session_titles")


def test_title_includes_opening_topic_and_chronological_recent_prose(titles, monkeypatch):
    calls = []
    opening = "定位 CSV 导入报错。"
    recent = [
        {"role": "user", "text": opening},
        {"role": "tool", "text": "private tool result"},
        {"role": "assistant", "text": "建议过滤空行。\n\n验证记录\nprivate tool trace"},
        {"role": "user", "text": "按你说的做", "key": "do not send other fields"},
    ]

    def complete(model, messages, *, limit):
        assert model == "test-model" and limit <= 80
        assert [m["role"] for m in messages] == ["system", "user"]
        calls.append(json.loads(messages[1]["content"]))
        return '{"title":"修复 CSV 空行导入"}'

    monkeypatch.setattr(titles.study_services, "complete", complete)
    assert titles.generate_session_title("test-model", opening, recent) == "修复 CSV 空行导入"
    assert calls == [
        {
            "opening_task": opening,
            "recent": [
                {"role": "assistant", "text": "建议过滤空行。"},
                {"role": "user", "text": "按你说的做"},
            ],
        }
    ]


def test_title_input_is_bounded_and_excludes_sensitive_excerpts(titles, monkeypatch):
    captured = []

    def complete(model, messages, *, limit):
        captured.append(json.loads(messages[1]["content"]))
        return '{"title":null}'

    monkeypatch.setattr(titles.study_services, "complete", complete)
    recent = [
        *[{"role": "user", "text": str(i) * 800} for i in range(9)],
        {"role": "user", "text": "请读配置\nAPI_KEY=sensitive"},
        {"role": "assistant", "text": "这次运行失败\nAuthorization: Bearer sensitive"},
        {"role": "tool", "text": "sensitive"},
    ]
    assert (
        titles.generate_session_title("test", "整理\n```\nsensitive\n```\n" + "资料" * 500, recent)
        is None
    )
    (data,) = captured
    assert len(data["opening_task"]) <= 640
    assert len(data["recent"]) == 4
    assert all(len(x["text"]) <= 320 for x in data["recent"])
    assert "sensitive" not in str(data)


def test_empty_or_generic_input_avoids_extra_request(titles, monkeypatch):
    monkeypatch.setattr(titles.study_services, "complete", lambda *a, **kw: pytest.fail("API call"))
    assert titles.generate_session_title("test", " \n ") is None
    assert titles.generate_session_title("test", "按你说的做。") is None
    assert titles.generate_session_title("test", "DEEPSEEK_API_KEY=sensitive") is None


def test_json_wrapper_is_accepted_without_changing_the_title(titles, monkeypatch):
    monkeypatch.setattr(
        titles.study_services, "complete", lambda *a, **kw: '```json\n{"title":"修复目录选择"}\n```'
    )
    assert titles.generate_session_title("test", "修复目录选择时崩溃") == "修复目录选择"


@pytest.mark.parametrize(
    "response",
    [
        "未返回 JSON",
        '{"title":null}',
        '{"title":17}',
        '{"title":"聊天记录"}',
        '{"title":"第一行\\n第二行"}',
        '{"title":"---"}',
        '{"title":"提取 API_KEY=sensitive"}',
        json.dumps({"title": "会话" * 21}),
        json.dumps({"title": "中文\u202e标题"}),
    ],
)
def test_invalid_title_keeps_fallback(titles, monkeypatch, response):
    monkeypatch.setattr(titles.study_services, "complete", lambda *a, **kw: response)
    assert titles.generate_session_title("test", "修复同屏批注的滚动同步") is None


def test_provider_failure_keeps_fallback(titles, monkeypatch):
    def unavailable(*args, **kwargs):
        raise ConnectionError("private provider details")

    monkeypatch.setattr(titles.study_services, "complete", unavailable)
    assert titles.generate_session_title("test", "检查布局") is None
