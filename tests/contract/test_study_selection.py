"""Ground selected passages before using the notebook model or saving a citation."""

import importlib
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract


@pytest.fixture
def reader(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    study = importlib.import_module("study_desktop")
    app = study.StudyDesktop(
        tmp_path / "study.db", lambda: "test", lambda: None, lambda: None, retrieval="bm25"
    )
    book = app.action("create", {"title": "private notebook"})["book"]
    raw = "不相关的内容" + " " * 5994 + "仅这一页\nThe  attention\nscore.\n附录不发给模型"
    sid = app._library.add(book, "paper.txt", "txt", raw.encode())
    request = dict(book=book, source=sid, page=2, text="The attention score.", action="translate")
    return study, app, request


@pytest.mark.parametrize("action", ["translate", "ask"])
def test_selected_passage_is_exact_persistent_and_independent_of_current_mode(
    reader, monkeypatch, action
):
    study, app, request = reader
    book = request["book"]
    app.action("mode", dict(book=book, mode="跨论文比较"))
    original = "The  attention\nscore."
    app._library.record(book, "other questions", "other answer", "互动家教", [])
    calls = []

    def complete(model, messages, *, update, limit):
        assert model == "test"
        assert ("翻译" in messages[0]["content"]) == (action == "translate")
        calls.append(json.loads(messages[1]["content"]))
        assert len(messages) == 2
        update("注意力")
        assert app.action("progress", {})["text"] == "注意力"
        assert app.action("read", request)["text"].startswith("仅这一页")
        return "注意力分数。"

    monkeypatch.setattr(study.services, "complete", complete)
    result = app.action("selection", dict(request, action=action, question="这句话指什么？"))
    label = "翻译为中文" if action == "translate" else "这句话指什么？"
    assert calls == [{"所选原文": original, "问题": label}]
    assert result["books"][0]["mode"] == "跨论文比较"
    turn = study.Library(app.path, retrieval="bm25").snapshot(book)["lessons"][-1]
    assert turn["question"] == label and turn["answer"] == "注意力分数。"
    assert turn["refs"] == [
        dict(
            n=1,
            selected=True,
            start=5,
            end=5 + len(original),
            source=request["source"],
            page=2,
            title="paper.txt",
            kind="txt",
            excerpt=original,
        )
    ]
    saved = app.action("keep", dict(book=book, lesson=turn["id"]))["sources"][-1]
    assert original in app.action("read", dict(book=book, source=saved["id"], page=1))["text"]


@pytest.mark.parametrize(
    "changes",
    [
        {"text": "完全不在该页的文字"},
        {"text": " "},
        {"text": "\x02"},
        {"text": "1" * 4001},
        {"source": -1},
        {"page": 1},
        {"page": True},
        {"offset": -1},
        {"offset": 0},
        {"offset": "wrong"},
        {"action": "ask", "question": "  "},
        {"action": "unexpected"},
        {"book": 2},
    ],
)
def test_invalid_or_cross_book_selection_never_invokes_model(reader, changes, monkeypatch):
    study, app, request = reader
    app.action("create", {"title": "other"})
    monkeypatch.setattr(study.services, "complete", lambda *a, **kw: pytest.fail("unexpected call"))
    with pytest.raises(ValueError):
        app.action("selection", request | changes)
    assert not app.action("open", request)["lessons"]


def test_repeated_selection_uses_the_chosen_occurrence_and_original_page_offsets(
    reader, monkeypatch
):
    study, app, request = reader
    book = request["book"]
    text = "🔎 A B\n例 A\x02 B"
    source = app._library.add(book, "repeated", "txt", text.encode())
    monkeypatch.setattr(study.services, "complete", lambda *args, **kw: "示例")
    answer = app.action("selection", dict(request, page=1, source=source, text="A B", offset=4))
    ref = answer["lessons"][-1]["refs"][0]
    assert ref["excerpt"] == "A B"
    assert text[ref["start"] : ref["end"]] == "A\x02 B"


def test_selection_failure_leaves_no_partial_lesson_and_can_retry(reader, monkeypatch):
    study, app, request = reader

    def fail(*args, update, **kwargs):
        update("incomplete")
        raise ValueError("中断")

    monkeypatch.setattr(study.services, "complete", fail)
    with pytest.raises(ValueError, match="中断"):
        app.action("selection", request)
    assert not app.busy and not app.action("open", request)["lessons"]

    def retry(*args, **kwargs):
        assert app.action("progress", {})["text"] == ""
        return "译文"

    monkeypatch.setattr(study.services, "complete", retry)
    assert len(app.action("selection", request)["lessons"]) == 1
