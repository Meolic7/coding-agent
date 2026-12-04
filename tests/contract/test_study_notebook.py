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


@pytest.mark.parametrize(
    ("body", "level"),
    [("One sentence. " * 200, "sentence"), ("oneword " * 340, "word"), ("很" * 2400, "character")],
)
def test_structure_offsets_and_fallbacks(study, body, level):
    import study_chunks

    pages = ["# Parent\n## Child\n\n" + body + "\n\n## Next\nOther text.", "Continued here."]
    chunks = list(study_chunks.split_pages(pages, "md", {}))
    assert level in {chunk.split_level for _, chunk in chunks}
    for number, page in enumerate(pages, 1):
        covered = 0
        for n, chunk in chunks:
            if n != number:
                continue
            assert chunk.start >= covered and not page[covered : chunk.start].strip()
            assert 0 < chunk.end - chunk.start <= study_chunks.MAX_CHARS
            assert chunk.paragraph_start <= chunk.paragraph_end
            if body[:8] in page[chunk.start : chunk.end]:
                assert chunk.section == ("Parent", "Child")
            covered = chunk.end
        assert not page[covered:].strip()
    assert chunks[-1][1].section == ("Parent", "Next")


def test_office_heading_metadata_and_slide_scope(study, tmp_path):
    def archive(parts):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as z:
            for path, xml in parts.items():
                z.writestr(path, xml)
        return buffer.getvalue()

    lib = study.Library(tmp_path / "study.db", retrieval="bm25")
    book = lib.create("Research")
    word = archive(
        {
            "word/document.xml": '<doc><p><pPr><pStyle val="custom"/></pPr><r><t>Findings</t></r>'
            "</p><p><r><t>WordEvidence</t></r></p></doc>",
            "word/styles.xml": '<styles><style styleId="custom"><name val="Heading 2"/>'
            "</style></styles>",
        }
    )
    sid = lib.add(book, "report", "docx", word)
    ref = lib.retrieve(book, "WordEvidence", sid)[0]
    assert ref["section"] == ["Findings"]
    assert lib.read(book, sid, 1)["text"][ref["start"] : ref["end"]] == ref["excerpt"]
    slides = archive(
        {
            "ppt/slides/slide1.xml": '<slide><sp><nvSpPr><nvPr><ph type="title"/></nvPr></nvSpPr>'
            "<p><t>Results</t></p></sp><sp><p><t>SlideOne</t></p></sp></slide>",
            "ppt/slides/slide2.xml": "<slide><sp><p><t>SlideTwo</t></p></sp></slide>",
        }
    )
    sid = lib.add(book, "slides", "pptx", slides)
    assert lib.retrieve(book, "SlideOne", sid)[0]["section"] == ["Results"]
    assert lib.retrieve(book, "SlideTwo", sid)[0]["section"] == []


def test_change_existing_book_preserves_reader_history_and_rolls_back(study, tmp_path, monkeypatch):
    path = tmp_path / "library.db"
    lib = study.Library(path, retrieval="bm25", chunking="fixed")
    book = lib.create("Old book")
    other = lib.create("Other book")
    source = lib.add(book, "Paper", "md", b"# Setup\n\nfirst\n\n## Data\n\nEvidence", "imported")
    lib.add(other, "Untouched", "txt", b"Evidence")
    other_refs = lib.retrieve(other, "Evidence")
    old_refs = lib.retrieve(book, "Evidence")
    lib.record(book, "Q", "A", "old", old_refs)
    lib.annotate(book, source, 1, "My note")
    page = lib.read(book, source, 1)
    with lib.db() as db:
        db.execute("ALTER TABLE books DROP COLUMN chunking")
        old_id = db.execute("SELECT rowid FROM passages WHERE source=?", (source,)).fetchone()[0]
        db.execute("INSERT INTO study_vectors VALUES(?,?,?)", ("old", old_id, b"old-vector"))
    app = study.StudyDesktop(path, lambda: "unused", lambda: None, lambda: None, retrieval="bm25")
    assert all(b["chunking"] == "fixed" for b in app.action("open", {})["books"])
    app.action("chunking", {"book": book, "chunking": "structure"})
    lib = app._library
    ref = lib.retrieve(book, "Evidence")[0]
    assert ref["section"] == ["Setup", "Data"] and ref["origin"] == "imported"
    assert page["text"][ref["start"] : ref["end"]] == ref["excerpt"]
    assert lib.read(book, source, 1) == page
    assert lib.snapshot(book)["lessons"][0]["refs"] == old_refs
    assert lib.retrieve(other, "Evidence") == other_refs
    with lib.db() as db:
        assert db.execute("SELECT COUNT(*) FROM study_vectors").fetchone()[0] == 0
    with monkeypatch.context() as m:

        def interrupted(*args):
            raise RuntimeError("interrupted")

        m.setattr(lib, "_index", interrupted)
        lib.set_chunking(book, "structure")  # idempotent
        with pytest.raises(RuntimeError, match="interrupted"):
            lib.set_chunking(book, "fixed")
    assert lib.retrieve(book, "Evidence") == [ref]
    lib.set_chunking(book, "fixed")
    assert lib.retrieve(book, "Evidence") == old_refs
