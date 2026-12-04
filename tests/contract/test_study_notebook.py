import importlib
import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest

pytestmark = pytest.mark.contract


def test_model_transport_joins_stream_and_reports_truncation(study, monkeypatch):
    service = study.services
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-fixture")
    reason = "stop"

    def reply(request):
        assert request.url.host == "api.deepseek.com"
        assert json.loads(request.content)["stream"]
        frames = [{"choices": [{"delta": {"content": s}}]} for s in ["第一", "课"]]
        frames.append({"choices": [{"delta": {}, "finish_reason": reason}]})
        return httpx.Response(
            200,
            text="".join("data: " + json.dumps(f) + "\n\n" for f in frames) + "data: [DONE]\n\n",
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(reply), **kw)
    )
    chunks = []
    assert service.complete("test", [], update=chunks.append) == "第一课"
    assert chunks == ["第一", "课"]
    reason = "length"
    with pytest.raises(ValueError, match="不完整"):
        service.complete("test", [])


@pytest.fixture
def study(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    return importlib.import_module("study_desktop")


def test_local_teaching_roundtrip(study, tmp_path, monkeypatch):
    source = tmp_path / "词汇.md"
    source.write_text("环境科学\n" + "森林覆盖。" * 1200 + "\n光合作用产生氧气。", encoding="utf-8")
    export = tmp_path / "讲义.md"
    db = tmp_path / "library.sqlite3"
    app = study.StudyDesktop(db, lambda: "test", lambda: source, lambda: export)
    book = app.action("create", {"title": "生物学"})["book"]

    def act(name, **kw):
        return app.action(name, {"book": book, **kw})

    assert act("open")["books"][0]["mode"] == "互动家教"
    uploaded = act("upload")["sources"][0]
    assert uploaded["pages"] == 2
    assert len(act("upload")["sources"]) == 1
    inside = []

    def teach(model, messages, *, update):
        inside.append(messages)
        update("光合作用")
        assert act("progress")["text"] == "光合作用"
        return "光合作用产生氧气。[1]"

    monkeypatch.setattr(study.services, "complete", teach)
    turn = act("ask", question="光合作用", source=uploaded["id"])["lessons"][0]
    ref = turn["refs"][0]
    assert ref["page"] == 2 and "光合作用" in ref["excerpt"]
    assert ref["excerpt"] in act("read", source=ref["source"], page=2)["text"]
    act("mode", mode="练习测验")
    act("ask", question="继续", source=uploaded["id"])
    assert inside[0][0] != inside[1][0] and inside[1][2]["content"] == turn["answer"]
    assert act("keep", lesson=turn["id"])["sources"][-1]["kind"] == "chat"
    act("export", lesson=turn["id"])
    assert ref["title"] in export.read_text(encoding="utf-8-sig")
    other = app.action("create", {"title": "独立笔记本"})["book"]
    assert not app.action("open", {"book": other})["sources"]
    with pytest.raises(ValueError):
        app.action("read", {"book": other, "source": ref["source"], "page": 2})
    reopened = study.Library(db).snapshot(book)
    assert len(reopened["lessons"]) == 2


def test_recommendations_select_only_returned_arxiv_ids(study, monkeypatch):
    services = study.services
    monkeypatch.setattr(
        services,
        "arxiv_get",
        lambda *args: (
            b"""<feed xmlns="http://www.w3.org/2005/Atom">
      <entry><title>Attention</title><id>http://arxiv.org/abs/1706.03762v7</id>
      <summary>Transformers</summary></entry></feed>"""
        ),
    )
    replies = iter(
        [
            "transformer attention",
            json.dumps([{"id": "made-up"}, {"id": "1706.03762v7", "reason": "先了解注意力机制"}]),
        ]
    )
    monkeypatch.setattr(services, "complete", lambda *args: next(replies))
    assert services.recommend("学习目标", "test")[0]["reason"] == "先了解注意力机制"
    assert services.paper_id("https://arxiv.org/pdf/1706.03762v7.pdf") == "1706.03762v7"


def test_research_scope_citations_and_concurrent_reader(study, tmp_path, monkeypatch):
    app = study.StudyDesktop(tmp_path / "study.db", lambda: "test", lambda: None, lambda: None)
    book = app.action("create", {"title": "比较实验"})["book"]
    lib = app._library
    ids = [lib.add(book, title, "txt", title.encode()) for title in ("文献甲", "文献乙", "文献丙")]

    def act(name, **values):
        return app.action(name, dict(book=book, **values))

    prompts = []
    evidence = []

    def complete(model, messages, *, update):
        prompts.append(messages[0]["content"])
        evidence.append(json.loads(messages[-1]["content"])["本轮资料"])
        act("annotate", source=ids[0], page=1, note="如何验证？")
        assert act("read", source=ids[0], page=1)["note"] == "如何验证？"
        return "依据 [1]"

    monkeypatch.setattr(study.services, "complete", complete)
    act("mode", mode="跨论文比较")
    with pytest.raises(ValueError, match="2 至 8"):
        act("ask", question="比较", sources=ids[:1])
    act("ask", question="比较", sources=ids[:2])
    assert {p["source"] for p in evidence[-1]} == set(ids[:2])
    act("mode", mode="单篇精读")
    act("ask", question="精读", source=ids[2])
    assert {p["source"] for p in evidence[-1]} == {ids[2]}
    act("mode", mode="实验规划")
    result = act("ask", question="设计实验", source=ids[0])
    assert len(set(prompts)) == 3 and result["lessons"][-1]["refs"][0]["source"] == ids[0]
    assert study.Library(lib.path).read(book, ids[0], 1)["note"] == "如何验证？"


@pytest.mark.parametrize(
    ("kind", "part"), [("docx", "word/document.xml"), ("pptx", "ppt/slides/slide1.xml")]
)
def test_office_text(study, tmp_path, kind, part):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(part, '<root xmlns="urn:example"><p><r><t>原文内容</t></r></p></root>')
    lib = study.Library(tmp_path / "study.db")
    book = lib.create("资料")
    source = lib.add(book, "上传", kind, buf.getvalue())
    assert lib.read(book, source, 1)["text"] == "原文内容"


def test_hybrid_backfills_scoped_passages_and_reuses_vectors(study, tmp_path, monkeypatch):
    import numpy as np
    import study_embeddings as embeddings

    path = tmp_path / "library.db"
    monkeypatch.setattr(embeddings, "model_installed", lambda: False)
    old = study.Library(path)
    assert old.retrieval == "bm25"
    book = old.create("existing")
    old.add(book, "document", "txt", b"weather")
    target = old.add(book, "paper", "txt", b"physician")
    other = old.create("private")
    old.add(other, "private", "txt", b"another physician")
    with old.db() as db:
        db.execute("DROP TABLE study_vectors")

    calls = []

    def encode(texts):
        calls.extend(texts)
        return np.array(
            [[1, 0] if "physician" in t or "doctor" in t else [0, 1] for t in texts],
            dtype=np.float32,
        )

    monkeypatch.setattr(embeddings, "model_installed", lambda: True)
    monkeypatch.setattr(embeddings, "encode", encode)
    lib = study.Library(path)
    assert lib.retrieval == "hybrid"
    assert lib.retrieve(book, "doctor", target)[0]["source"] == target
    assert calls == ["paper\nphysician", "doctor"]
    calls.clear()
    assert study.Library(path).retrieve(book, "doctor")[0]["source"] == target
    assert calls == ["document\nweather", "doctor"]
    calls.clear()
    assert lib.add(book, "paper", "txt", b"physician") == target
    lib.retrieve(book, "expanded words", semantic_query="doctor")
    assert calls == ["doctor"]
    assert lib.retrieve(other, "doctor", target) == []


def test_page_chunks_prefer_whole_paragraphs_then_sentences(study):
    from study_chunks import page_chunks

    paragraphs = ["first\nwrapped line", "next paragraph", "末" * 1080]
    page = "\n\n".join(paragraphs)
    chunks = list(page_chunks(page, "pdf"))
    assert [page[c.start : c.end] for c in chunks] == ["\n\n".join(paragraphs[:2]), paragraphs[2]]
    assert [(c.paragraph_start, c.paragraph_end) for c in chunks] == [(1, 2), (3, 3)]
    assert all(c.split_level == "paragraph" for c in chunks)

    sentences = [
        "甲" * 650 + "。",
        "According to Fig. 2, the score was 3.14. " + "乙" * 555 + "！”",
    ]
    page = "".join(sentences)
    chunks = list(page_chunks(page, "pdf"))
    assert [page[c.start : c.end] for c in chunks] == [
        sentences[0] + "According to Fig. 2, the score was 3.14.",
        "乙" * 555 + "！”",
    ]
    assert all(c.split_level == "sentence" for c in chunks)
    assert list(page_chunks("  \n\n", "pdf")) == []


@pytest.mark.parametrize(
    ("size", "spans"),
    [
        (1100, [(0, 1100)]),
        (1101, [(0, 1100), (950, 1101)]),
        (2050, [(0, 1100), (950, 2050)]),
        (2250, [(0, 1100), (950, 2050), (1900, 2250)]),
    ],
)
def test_page_window_fallback(study, size, spans):
    from study_chunks import page_chunks

    page = "段" * size + "\n\n下一段。"
    chunks = list(page_chunks(page, "pdf"))
    assert [(c.start, c.end) for c in chunks[:-1]] == spans
    assert all(c.split_level == ("window" if size > 1100 else "paragraph") for c in chunks[:-1])
    assert page[chunks[-1].start : chunks[-1].end] == "下一段。"
    assert chunks[-1].paragraph_start == 2


def test_switch_chunking_and_migrate_retired_notebooks(study, tmp_path, monkeypatch):
    path = tmp_path / "library.db"
    app = study.StudyDesktop(path, lambda: "test", lambda: None, lambda: None, retrieval="bm25")
    book = app.action("create", {"title": "papers"})["book"]
    lib = app._library
    data = ("前" * 6000 + "evidence on page two.").encode()
    source = lib.add(book, "paper", "txt", data)
    strategy = {"book": book, "chunking": "page_sentence"}
    app.action("chunking", strategy)
    ref = lib.retrieve(book, "evidence", source)[0]
    assert ref["page"] == 2
    page = lib.read(book, source, 2)["text"]
    assert page[ref["start"] : ref["end"]] == ref["excerpt"] == "evidence on page two."
    lib.annotate(book, source, 2, "批注")
    lib.record(book, "question", "answer", "单篇精读", [ref])
    other = lib.create("other")
    lib.set_chunking(other, "page_sentence")
    lib.add(other, "other", "txt", b"another source")

    def ids(db, target):
        return [r[0] for r in db.execute("SELECT rowid FROM passages WHERE book=?", (target,))]

    with lib.db() as db:
        retired_ids = ids(db, book)
        other_ids = ids(db, other)
        db.executemany(
            "INSERT INTO study_vectors VALUES('test',?,x'00')",
            [(i,) for i in retired_ids + other_ids],
        )
        db.execute("UPDATE books SET chunking='structure' WHERE id=?", (book,))
    restored = study.Library(path, retrieval="bm25")
    state = restored.snapshot(book)
    assert {b["id"]: b["chunking"] for b in state["books"]} == {
        book: "fixed",
        other: "page_sentence",
    }
    assert state["lessons"][0]["refs"] == [ref]
    assert restored.read(book, source, 2)["note"] == "批注"
    assert restored.add(book, "paper", "txt", data) == source
    with restored.db() as db:
        fixed_ids = ids(db, book)
        assert set(fixed_ids).isdisjoint(retired_ids)
        assert ids(db, other) == other_ids
        assert [r[0] for r in db.execute("SELECT passage FROM study_vectors")] == other_ids

    def fail(*args):
        raise RuntimeError("test rollback")

    monkeypatch.setattr(restored, "_index", fail)
    with pytest.raises(RuntimeError, match="test rollback"):
        restored.set_chunking(book, "page_sentence")
    with restored.db() as db:
        assert ids(db, book) == fixed_ids
        assert restored._book_chunking(db, book) == "fixed"


def test_upgrade_keeps_vectors_and_locates_repeated_fixed_windows(study, tmp_path):
    path = tmp_path / "old.db"
    lib = study.Library(path, retrieval="bm25")
    book = lib.create("existing notebook")
    text = " " * 1100 + "x" * 4500
    source = lib.add(book, "paper", "txt", text.encode())
    with lib.db() as db:
        before = list(map(tuple, db.execute("SELECT rowid,excerpt FROM passages ORDER BY rowid")))
        db.executemany(
            "INSERT INTO study_vectors VALUES('kept',?,x'1234')", [(i,) for i, _ in before]
        )
        db.execute("DELETE FROM passage_details")
        db.execute("PRAGMA user_version=0")
    restored = study.Library(path, retrieval="bm25")
    with restored.db() as db:
        assert before == list(
            map(tuple, db.execute("SELECT rowid,excerpt FROM passages ORDER BY rowid"))
        )
        assert db.execute("SELECT COUNT(*) FROM study_vectors WHERE vector=x'1234'").fetchone()[
            0
        ] == len(before)
    hits = restored.retrieve(book, "paper", source)
    assert sorted(r["start"] for r in hits) == [1100, 1900, 2850, 3800, 4750]
    for ref in hits:
        assert text[ref["start"] : ref["end"]] == ref["excerpt"]
    hit = next(r for r in hits if r["start"] == 2850)
    (merged,) = restored.answer_context(book, [hit])
    assert (merged["start"], merged["end"]) == (2650, 4150)


def test_context_merges_in_page_order_and_cites_in_retrieval_order(study, tmp_path, monkeypatch):
    app = study.StudyDesktop(
        tmp_path / "study.db", lambda: "test", lambda: None, lambda: None, retrieval="bm25"
    )
    book = app.action("create", {"title": "citations"})["book"]
    lib = app._library
    a = lib.add(book, "first", "txt", b"a" * 6000 + b"next page")
    b = lib.add(book, "second", "txt", b"other source")

    def hit(source, page, start, end):
        doc = lib.read(book, source, page)
        return dict(
            source=source,
            page=page,
            title=doc["title"],
            kind=doc["kind"],
            origin="",
            start=start,
            end=end,
            excerpt=doc["text"][start:end],
        )

    # Three out-of-order windows form one group, with a disjoint hit later on the same page.
    selected = [
        hit(a, 1, 1900, 3000),
        hit(b, 1, 0, 12),
        hit(a, 2, 0, 9),
        hit(a, 1, 4750, 5850),
        hit(a, 1, 0, 1100),
        hit(a, 1, 950, 2050),
    ]
    monkeypatch.setattr(lib, "retrieve", lambda *args, **kwargs: selected)

    def answer(model, messages, *, update):
        refs = json.loads(messages[-1]["content"])["本轮资料"]
        assert [(r["n"], r["source"], r["page"], r["start"], r["end"]) for r in refs] == [
            (1, a, 1, 0, 3200),
            (2, b, 1, 0, 12),
            (3, a, 2, 0, 9),
            (4, a, 1, 4550, 6000),
        ]
        return "Supported by [1] and [4]."

    monkeypatch.setattr(study.services, "complete", answer)
    lesson = app.action("ask", dict(book=book, question="Compare the evidence"))["lessons"][-1]
    assert [(r["n"], len(r["excerpt"])) for r in lesson["refs"]] == [(1, 3200), (4, 1450)]
