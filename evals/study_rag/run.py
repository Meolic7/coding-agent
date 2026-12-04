"""Measure evidence retrieval at the study notebook's answer-generation boundary."""

import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import nullcontext
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import study_desktop as desktop  # noqa: E402

MODEL = "deepseek-flash"
GROUPS = ("original", "paraphrase", "zh")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.replace(path)


def digest(data):
    return hashlib.sha256(data).hexdigest()


class CandidatesReady(Exception):
    """Stop before generating an answer or writing any conversation history."""

    def __init__(self, passages):
        self.passages = passages


class KeywordFailure(ValueError):
    """A real keyword request stopped the notebook before candidate delivery."""


def candidates_before_answer(model, messages, *, update):
    raise CandidatesReady(json.loads(messages[-1]["content"])["本轮资料"])


def prepare(corpus, lib, book, cases):
    titles = {}
    for paper in load(HERE / "papers.json"):
        pdf = (corpus / (paper["version"] + ".pdf")).read_bytes()
        if digest(pdf) != paper["sha256"]:
            raise ValueError(f"Wrong PDF version for {paper['id']}")
        source = lib.add(book, paper["title"], "pdf", pdf)
        titles[source] = paper["id"]

    with lib.db() as db:
        pages = {
            (titles[r["source"]], r["number"]): r["text"]
            for r in db.execute("SELECT source, number, text FROM pages")
        }
        chunks = db.execute("SELECT COUNT(*) FROM passages").fetchone()[0]

    if len({case["id"] for case in cases}) != len(cases):
        raise ValueError("Duplicate case ID")
    for case in cases:
        if set(case["questions"]) != set(GROUPS) or not case["evidence"]:
            raise ValueError(case["id"])
        for gold in case["evidence"]:
            page = pages[case["paper"], gold["page"]]
            span = page[gold["start"] : gold["end"]]
            if not span or digest(span.encode()) != gold["sha256"]:
                raise ValueError(f"Evidence offsets changed for {case['id']}")
    return titles, pages, chunks


def score(passages, case, titles, pages):
    candidates = []
    first = None
    for rank, passage in enumerate(passages, 1):
        paper, page = titles[passage["source"]], passage["page"]
        text = pages[paper, page]
        excerpt = passage["excerpt"]
        if "start" in passage:
            start, end = passage["start"], passage["end"]
            if not 0 <= start < end <= len(text) or text[start:end] != excerpt:
                raise ValueError(f"Invalid excerpt offsets in {paper} page {page}")
        else:
            start = text.index(excerpt)
            if text.find(excerpt, start + 1) != -1:
                raise ValueError(f"Ambiguous excerpt in {paper} page {page}")
            end = start + len(excerpt)
        hit = paper == case["paper"] and any(
            page == gold["page"] and start <= gold["start"] and end >= gold["end"]
            for gold in case["evidence"]
        )
        if hit and first is None:
            first = rank
        candidates.append([paper, page, start, end])
    return first, candidates


def measure(app, book, case, group, titles, pages, fetch_keywords):
    lib = app._library
    question = case["questions"][group]
    passes = []
    expansion = None
    error = None

    def keywords(query, model):
        nonlocal expansion, error
        try:
            expansion = fetch_keywords(query, model)
        except KeywordFailure as exc:
            error = str(exc)
            raise
        return expansion

    def retrieve(book, terms, source=None, **options):
        found = original_retrieve(book, terms, source, **options)
        passes.append(score(found, case, titles, pages)[0])
        return found

    original_retrieve = lib.retrieve
    # Patch only the terminal answer call. The keyword service still uses its real
    # model transport during live capture, via the unmodified complete function.
    complete = desktop.services.complete

    def completion(model, messages, *limits, **options):
        if "update" in options:
            return candidates_before_answer(model, messages, **options)
        return complete(model, messages, *limits, **options)

    with (
        patch.object(lib, "retrieve", retrieve),
        patch.object(desktop.services, "keywords", keywords),
        patch.object(desktop.services, "complete", completion),
    ):
        try:
            app.action("ask", {"book": book, "question": question})
        except CandidatesReady as stop:
            rank, candidates = score(stop.passages, case, titles, pages)
        except KeywordFailure as failure:
            rank, candidates, error = None, [], str(failure)
        else:
            raise RuntimeError("Retrieval boundary was not observed")
    return dict(
        case=case["id"],
        group=group,
        rank=rank,
        initial_rank=passes[0],
        expansion=expansion,
        keyword_error=error,
        candidates=candidates,
    )


def evaluate(args, directory):
    if args.live and args.cache is None:
        raise ValueError("--live needs an explicit --cache path for its keyword responses")
    cache_path = args.cache or HERE / "keywords.json"
    cached = load(cache_path) if cache_path.exists() else {"model": MODEL, "queries": {}}
    if cached["model"] != MODEL:
        raise ValueError("Keyword model mismatch")
    live_keywords = desktop.services.keywords
    errors = cached.setdefault("errors", {})

    def fetch_keywords(query, model):
        if query not in cached["queries"] and query not in errors:
            if not args.live:
                raise RuntimeError(f"Missing recorded expansion for {query}")
            try:
                cached["queries"][query] = live_keywords(query, model)
            except (ValueError, httpx.HTTPError) as exc:
                errors[query] = str(exc)
            save(cache_path, cached)
        if query in errors:
            raise KeywordFailure(errors[query])
        return cached["queries"][query]

    cases = load(HERE / "cases.json")
    db_path = Path(directory) / "study.sqlite3"
    app = desktop.StudyDesktop(
        db_path,
        lambda: MODEL,
        lambda: None,
        lambda: None,
        retrieval=args.retrieval,
        chunking=args.chunking,
    )
    book = app.action("create", {"title": "NLP pretraining"})["book"]
    lib = app._library
    titles, pages, chunks = prepare(args.corpus, lib, book, cases)
    rows = []
    with (
        patch.object(lib, "answer_context", lambda book, hits: hits)
        if args.raw_windows
        else nullcontext()
    ):
        for case in cases:
            for group in GROUPS:
                rows.append(measure(app, book, case, group, titles, pages, fetch_keywords))
    summary = {}
    for group in GROUPS:
        subset = [r for r in rows if r["group"] == group]
        summary[group] = dict(
            questions=len(subset),
            top1=sum(r["rank"] == 1 for r in subset),
            top6=sum(r["rank"] is not None for r in subset),
            initial_top6=sum(r["initial_rank"] is not None for r in subset),
            expansions=sum(r["expansion"] is not None for r in subset),
            errors=sum(r["keyword_error"] is not None for r in subset),
        )
    return dict(
        model=MODEL,
        sqlite=sqlite3.sqlite_version,
        pypdfium2=version("pypdfium2"),
        pages=len(pages),
        chunks=chunks,
        summary=summary,
        rows=rows,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=ROOT / "artifacts/study-rag")
    parser.add_argument("--retrieval", choices=("bm25", "hybrid"), default="bm25")
    parser.add_argument("--chunking", choices=("fixed", "page_sentence"), default="fixed")
    parser.add_argument(
        "--raw-windows", action="store_true", help="Replay the pre-expansion retrieval control"
    )
    parser.add_argument("--live", action="store_true", help="Call the configured keyword service")
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        result = evaluate(args, directory)
    if not args.raw_windows and args.chunking == "fixed":
        result["answer_context"] = "expanded_merged"
    if args.chunking != "fixed":
        result["chunking"] = args.chunking
    if args.retrieval == "hybrid":
        from study_embeddings import ENCODER

        result.update(retrieval="hybrid", encoder=ENCODER, onnxruntime=version("onnxruntime"))
    save(args.output, result)
    print(json.dumps(result["summary"], indent=2))
