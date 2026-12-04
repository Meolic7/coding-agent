"""External single-paper retrieval validation on QASPER v0.3 test annotations."""

import argparse
import json
import tarfile
from collections import Counter
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import rerank
import run
import study_embeddings as embeddings

TEST_SHA = "6e29ad410e6e39aa1936017fb965b30a20eb2e7751997f55b97c9d281aa884e5"
ARCHIVE = run.ROOT / "artifacts/study-rag/qasper-test-v0.3.tgz"


def corpus(archive):
    with tarfile.open(archive, "r:gz") as dataset:
        raw = dataset.extractfile("qasper-test-v0.3.json").read()
    if run.digest(raw) != TEST_SHA:
        raise ValueError("Unexpected QASPER test JSON checksum")
    return json.loads(raw)


def normalized(value):
    return " ".join((value or "").split())


def paper_text(paper):
    parts = [normalized(paper["abstract"])]
    for section in paper["full_text"]:
        parts.append(normalized(section["section_name"]))
        parts.extend(map(normalized, section["paragraphs"]))
    return "\n\n".join(filter(None, parts))


def evidence(text, qa):
    # Each complete text-only annotation is an alternative reference. An unmappable
    # highlight disqualifies its annotation, never just the inconvenient highlight.
    alternatives = []
    reasons = set()
    for annotation in qa["answers"]:
        answer = annotation["answer"]
        highlights = list(dict.fromkeys(map(normalized, answer["highlighted_evidence"])))
        if answer["unanswerable"]:
            reasons.add("unanswerable")
        elif any(s.startswith("FLOAT SELECTED") for s in answer["evidence"] + highlights):
            reasons.add("figure_or_table")
        elif not highlights or not all(highlights):
            reasons.add("no_highlight")
        else:
            spans = []
            for h in highlights:
                start = text.find(h)
                if start < 0 or text.find(h, start + 1) != -1:
                    reasons.add("unmapped_or_ambiguous")
                    break
                spans.append((start, start + len(h)))
            else:
                alternatives.append(sorted(set(spans)))
    return alternatives, sorted(reasons)


def locate(lib, book, source):
    # Offsets are in the normalized paper. Read actual indexed pages and verify
    # legacy fixed windows against the stored excerpts, including repeated text.
    found = {}
    base = 0
    with lib.db() as db:
        for page in db.execute(
            "SELECT number,text FROM pages WHERE source=? ORDER BY number", (source,)
        ):
            text = page["text"]
            for i in range(0, len(text), 950):
                raw = text[i : i + 1100]
                if excerpt := raw.strip():
                    start = base + i + len(raw) - len(raw.lstrip())
                    found.setdefault((page["number"], excerpt), []).append(
                        (start, start + len(excerpt))
                    )
            base += len(text)
        actual = Counter(
            (r["page"], r["excerpt"])
            for r in db.execute(
                "SELECT page,excerpt FROM passages WHERE book=? AND source=?", (book, source)
            )
        )
    if actual != Counter({k: len(v) for k, v in found.items()}):
        raise ValueError("Indexed windows differ from the fixed-window protocol")
    return found


def ranking(spans, alternatives):
    ranks = [
        [
            next((i for i, (left, right) in enumerate(spans, 1) if left <= a and b <= right), None)
            for a, b in reference
        ]
        for reference in alternatives
    ]
    first = min((r for ref in ranks for r in ref if r), default=None)
    coverage = max(sum(r is not None and r <= 6 for r in ref) / len(ref) for ref in ranks)
    return dict(first=first, coverage6=coverage)


def summary(rows, key):
    n = len(rows)
    values = [r[key] for r in rows]
    ranks = [v["first"] for v in values if v["first"]]
    return dict(
        n=n,
        hit1=ranks.count(1),
        hit6=sum(r <= 6 for r in ranks),
        hit20=len(ranks),
        mrr6=sum(1 / r for r in ranks if r <= 6) / n,
        mean_coverage6=sum(v["coverage6"] for v in values) / n,
        complete6=sum(v["coverage6"] == 1 for v in values),
    )


def evaluate(args):
    data = corpus(args.archive)
    papers = sorted(data, key=lambda p: run.digest(p.encode()))[: args.papers]
    variants = run.load(args.variants) if args.variants else {}
    rows, excluded = [], []
    model = rerank.Reranker()
    for index, pid in enumerate(papers):
        p = data[pid]
        text = paper_text(p)
        with TemporaryDirectory() as tmp:
            lib = run.desktop.Library(Path(tmp) / "paper.db", retrieval="hybrid", chunking="fixed")
            book = lib.create("QASPER")
            src = lib.add(book, p["title"], "txt", text.encode())
            offsets = locate(lib, book, src)
            for qa in p["qas"]:
                qid = qa["question_id"]
                if args.variants and qid not in variants:
                    continue
                alternatives, reasons = evidence(text, qa)
                if not alternatives:
                    excluded.append(dict(paper=pid, question=qid, reasons=reasons))
                    continue
                questions = {"original": qa["question"].strip(), **variants.get(qid, {})}
                for group, question in questions.items():
                    passages = lib.retrieve(book, question, src)
                    spans = []
                    for passage in passages:
                        options = offsets[passage["page"], passage["excerpt"]]
                        if len(options) != 1:
                            raise ValueError(f"Ambiguous returned window in {pid}")
                        spans.append(options[0])
                    order = model.order(question, passages)
                    if sorted(order) != list(range(len(spans))):
                        raise ValueError("Reranker changed the pool")
                    rows.append(
                        dict(
                            paper=pid,
                            question=qid,
                            group=group,
                            gold=alternatives,
                            pool=spans,
                            order=order,
                            hybrid=ranking(spans, alternatives),
                            reranked=ranking([spans[i] for i in order], alternatives),
                        )
                    )
        print(f"{index + 1}/{len(papers)} papers, {len(rows)} queries", flush=True)
    if variants and set(variants) != {r["question"] for r in rows}:
        raise ValueError("Some paired items were missing")
    groups = {g: [r for r in rows if r["group"] == g] for g in sorted({r["group"] for r in rows})}
    report = {
        g: {k: summary(subset, k) for k in ("hybrid", "reranked")} for g, subset in groups.items()
    }
    return dict(
        dataset="QASPER v0.3 test",
        sha256=TEST_SHA,
        papers=papers,
        embedding=embeddings.ENCODER,
        reranker=rerank.REVISION,
        summary=report,
        excluded=excluded,
        rows=rows,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=ARCHIVE)
    parser.add_argument("--papers", type=int, default=32, choices=range(1, 417), metavar="1..416")
    parser.add_argument("--variants", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with patch.object(embeddings, "fuse", partial(embeddings.fuse, limit=rerank.POOL)):
        result = evaluate(args)
    run.save(args.output, result)
    print(json.dumps(result["summary"], indent=2))
