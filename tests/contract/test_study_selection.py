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

    def complete(model, messages, *, limit, update=None):
        assert model == "test"
        assert ("翻译" in messages[0]["content"]) == (action == "translate")
        calls.append(json.loads(messages[1]["content"]))
        assert len(messages) == 2
        if action == "translate":
            assert update is None
            assert app.action("progress", {})["text"] == ""
        else:
            update("注意力")
            assert app.action("progress", {})["text"] == "注意力"
        inside = app.action("read", request)
        assert inside["text"].startswith("仅这一页") and inside["translations"] == []
        return "注意力分数。"

    monkeypatch.setattr(study.services, "complete", complete)
    result = app.action("selection", dict(request, action=action, question="这句话指什么？"))
    label = "翻译为中文" if action == "translate" else "这句话指什么？"
    assert calls == [{"所选原文": original, "问题": label}]
    reopened = study.Library(app.path, retrieval="bm25")
    snapshot = reopened.snapshot(book)
    assert snapshot["books"][0]["mode"] == "跨论文比较"
    if action == "translate":
        saved = dict(
            source=request["source"],
            page=2,
            start=5,
            end=5 + len(original),
            excerpt=original,
            answer="注意力分数。",
        )
        assert result == {"translation": saved, "cached": False}
        assert reopened.read(book, request["source"], 2)["translations"] == [saved]
        assert [r["question"] for r in snapshot["lessons"]] == ["other questions"]
        return
    assert result == snapshot and reopened.read(book, request["source"], 2)["translations"] == []
    turn = result["lessons"][-1]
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
    replies = iter(["第二处", "第一处"])
    monkeypatch.setattr(study.services, "complete", lambda *args, **kw: next(replies))
    request = dict(request, page=1, source=source, text="A B", offset=4)
    ref = app.action("selection", request)["translation"]
    assert ref["excerpt"] == "A B" and ref["answer"] == "第二处"
    assert text[ref["start"] : ref["end"]] == "A\x02 B"
    first = app.action("selection", dict(request, offset=1))["translation"]
    assert first["answer"] == "第一处"
    assert app.action("read", request)["translations"] == [first, ref]
    assert app.action("selection", request) == {"translation": ref, "cached": True}


@pytest.mark.parametrize("action", ["ask", "translate"])
def test_selection_failure_leaves_no_partial_lesson_and_can_retry(reader, monkeypatch, action):
    study, app, request = reader
    request = dict(request, action=action, question="说明")

    def fail(*args, update=None, **kwargs):
        if update:
            update("incomplete")
        raise ValueError("中断")

    monkeypatch.setattr(study.services, "complete", fail)
    with pytest.raises(ValueError, match="中断"):
        app.action("selection", request)
    assert not app.busy and not app.action("open", request)["lessons"]
    assert not app.action("read", request)["translations"]

    def retry(*args, **kwargs):
        assert app.action("progress", {})["text"] == ""
        return "译文"

    monkeypatch.setattr(study.services, "complete", retry)
    result = app.action("selection", request)
    if action == "ask":
        assert len(result["lessons"]) == 1
    else:
        assert not result["cached"] and result["translation"]["answer"] == "译文"


def test_translation_cache_is_scoped_by_notebook_source_page_and_range(reader, monkeypatch):
    study, app, request = reader
    book = request["book"]
    second = app.action("create", {"title": "其他笔记本"})["book"]
    raw = b"same words".ljust(6000) + b"same words"
    source = app._library.add(book, "book.txt", "txt", raw)
    other_source = app._library.add(book, "other.txt", "txt", b"same words")
    other_book_source = app._library.add(second, "book.txt", "txt", raw)
    selection = dict(request, source=source, page=1, text="same words", offset=0)
    calls = []

    def complete(*args, **kwargs):
        calls.append("called")
        return "相同的词语"

    monkeypatch.setattr(study.services, "complete", complete)
    result = app.action("selection", selection)
    app.action("chunking", dict(book=book, chunking="page_sentence"))
    restarted = study.StudyDesktop(
        app.path, lambda: pytest.fail("model was consulted"), None, None, retrieval="bm25"
    )
    for item in (
        dict(selection, page=2),
        dict(selection, source=other_source),
        dict(selection, book=second, source=other_book_source),
    ):
        assert restarted.action("read", item)["translations"] == []
    with pytest.raises(ValueError):
        restarted.action("selection", dict(selection, book=second))
    assert restarted.action("selection", dict(selection, text="same\nwords")) == dict(
        result, cached=True
    )
    assert restarted.action("read", selection)["translations"] == [result["translation"]]
    assert calls == ["called"] and not restarted.action("open", selection)["lessons"]


def test_upgrade_seeds_only_verified_translations_and_preserves_prior_lessons(reader, monkeypatch):
    study, app, request = reader
    lib, book = app._library, request["book"]
    other = lib.create("other")
    ref = dict(source=request["source"], page=2, excerpt="The  attention\nscore.", selected=True)
    exact = dict(ref, start=5, end=5 + len(ref["excerpt"]))
    lib.record(book, "翻译为中文", "最早译文", "选段翻译", [ref])
    lib.record(book, "翻译为中文", "之前译文", "选段翻译", [exact])
    lib.record(book, "翻译为中文", "错误选段", "选段翻译", [dict(exact, end=7)])
    lib.record(other, "翻译为中文", "其他笔记本", "选段翻译", [exact])
    lib.record(book, "翻译为中文", "没有位置", "选段翻译", [dict(ref, excerpt="e")])
    lib.record(book, "翻译为中文", "无偏移", "选段翻译", [dict(ref, excerpt="仅这一页")])
    original = lib.snapshot(book)["lessons"]
    with lib.db() as db:
        db.execute("DROP TABLE translations")
        db.execute("PRAGMA user_version=1")
    restarted = study.StudyDesktop(lib.path, lambda: "test", None, None, retrieval="bm25")
    monkeypatch.setattr(study.services, "complete", lambda *a, **kw: pytest.fail("model"))
    assert restarted.action("open", request)["lessons"] == original
    rows = restarted.action("read", request)["translations"]
    assert [r["answer"] for r in rows] == ["无偏移", "之前译文"]
    assert restarted.action("selection", request)["cached"]

    def ask(model, messages, *, update):
        assert len(messages) == 2
        return "答案"

    monkeypatch.setattr(study.services, "complete", ask)
    restarted.action("ask", dict(book=book, source=request["source"], question="仅这一页"))


def test_empty_or_stale_translation_never_cached(reader, monkeypatch):
    study, app, request = reader
    monkeypatch.setattr(study.services, "complete", lambda *a, **kw: "   ")
    with pytest.raises(ValueError, match="没有返回译文"):
        app.action("selection", request)
    assert app.action("read", request)["translations"] == []

    def changed(*args, **kwargs):
        with app._library.db() as db:
            db.execute("UPDATE pages SET text='changed' WHERE number=2")
        return "过时的译文"

    monkeypatch.setattr(study.services, "complete", changed)
    with pytest.raises(ValueError, match="已变化"):
        app.action("selection", request)
    assert app.action("read", request)["translations"] == []
