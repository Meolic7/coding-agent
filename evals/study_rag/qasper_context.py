"""Compare delivered evidence against the same raw fixed-window hits, with offline QASPER inputs."""

import argparse
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

import qasper
import run


def spans(refs, pages, bases):
    result = []
    for ref in refs:
        page = ref["page"]
        a, b = ref["start"], ref["end"]
        if pages[page][a:b] != ref["excerpt"] or not 0 <= a < b <= len(pages[page]):
            raise ValueError("Invalid delivered citation offsets")
        result.append((bases[page] + a, bases[page] + b))
    return result


def evaluate(archive):
    papers = qasper.corpus(archive)
    selected = sorted(papers, key=lambda p: run.digest(p.encode()))[:48]
    variants = run.load(run.HERE / "qasper-variants.json")
    records = []
    groups = defaultdict(list)
    for index, pid in enumerate(selected):
        paper = papers[pid]
        text = qasper.paper_text(paper)
        with TemporaryDirectory() as tmp:
            lib = run.desktop.Library(Path(tmp) / "paper.db", retrieval="hybrid")
            book = lib.create("QASPER")
            src = lib.add(book, paper["title"], "txt", text.encode())
            with lib.db() as db:
                pages = dict(
                    db.execute(
                        "SELECT number,text FROM pages WHERE source=? ORDER BY number", (src,)
                    )
                )
            bases = {}
            offset = 0
            for number, page in pages.items():
                bases[number] = offset
                offset += len(page)
            for qa in paper["qas"]:
                gold, _ = qasper.evidence(text, qa)
                if not gold:
                    continue
                qid = qa["question_id"]
                for form, question in {
                    "original": qa["question"].strip(),
                    **variants.get(qid, {}),
                }.items():
                    raw = lib.retrieve(book, question, src)
                    delivered = lib.answer_context(book, raw)
                    row = dict(paper=pid, question=qid, form=form)
                    for label, refs in (("raw", raw), ("delivered", delivered)):
                        ranges = spans(refs, pages, bases)
                        row[label] = qasper.ranking(ranges, gold)
                        row[label]["chars"] = sum(b - a for a, b in ranges)
                        row[label]["spans"] = ranges
                    records.append(row)
                    if form == "original":
                        groups["test32" if index < 32 else "held_out16"].append(row)
                    if qid in variants:
                        groups["paired_" + form].append(row)
    summary = {}
    for group, rows in groups.items():
        summary[group] = {}
        for label in ("raw", "delivered"):
            values = [r[label] for r in rows]
            summary[group][label] = dict(
                n=len(values),
                hit=sum(v["first"] is not None for v in values),
                complete=sum(v["coverage6"] == 1 for v in values),
                mean_chars=round(sum(v["chars"] for v in values) / len(values)),
            )
    return dict(test_sha256=qasper.TEST_SHA, papers=selected, summary=summary, rows=records)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=qasper.ARCHIVE)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = evaluate(args.archive)
    run.save(args.output, result)
    print(result["summary"])
