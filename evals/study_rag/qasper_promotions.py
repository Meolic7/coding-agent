"""Compare top-six selection on identical frozen QASPER hybrid candidate pools."""

import argparse
import json
from collections import defaultdict
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import qasper
import qasper_context
import rerank
import run
import study_embeddings as embeddings
from install_study_model import install

ENGLISH = "cross-encoder/ms-marco-MiniLM-L6-v2"
REVISION = "233902d25c440f23af6f7d6e94d2946bac0bee0a"
FILES = {
    "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
    f"onnx/{rerank.WEIGHTS}": "c80a8b34256ea453093d612e3ac48d3d965a0c0a48c7906709af8b8e28461bf9",
}
MODEL_DIR = rerank.MODEL_DIR.parent / REVISION


def strategies(multi, routed):
    hybrid = list(range(len(multi)))
    if sorted(multi) != hybrid or sorted(routed) != hybrid:
        raise ValueError("Reranker changed the candidate pool")
    # Project RRF uses k=10. Keep hybrid order on ties; never count one model twice.
    fused = embeddings.fuse(hybrid, routed, limit=len(hybrid))
    return {
        "hybrid": hybrid,
        "multilingual": multi,
        "routed": routed,
        "rrf": fused,
        "keep2_rrf": hybrid[:2] + [i for i in fused if i >= 2],
    }


def score(rows, policy):
    before = [r["results"]["hybrid"] for r in rows]
    after = [r["results"][policy] for r in rows]
    out = dict(n=len(rows), eligible=sum(6 < (v["first"] or 99) <= 20 for v in before))
    for name in ("raw", "delivered"):
        key = "first" if name == "raw" else "delivered_first"
        old = [(r[key] or 99) <= 6 for r in before]
        new = [(r[key] or 99) <= 6 for r in after]
        out[name] = dict(
            hit=sum(new),
            gained=sum(b and not a for a, b in zip(old, new, strict=True)),
            lost=sum(a and not b for a, b in zip(old, new, strict=True)),
        )
    out.update(
        complete=sum(v["delivered_coverage"] == 1 for v in after),
        mrr6=sum(1 / v["first"] for v in after if (v["first"] or 99) <= 6) / len(after),
    )
    return out


def evaluate(archive):
    data = qasper.corpus(archive)
    archive_rows = {}
    for name in ("qasper-test32.json", "qasper-paired24.json"):
        for r in run.load(run.HERE / name)["rows"]:
            archive_rows[r["question"], r["group"]] = r
    context = run.load(run.HERE / "qasper-answer-context.json")
    prior = {(r["question"], r["form"]): r for r in context["rows"]}
    variants = run.load(run.HERE / "qasper-variants.json")
    english = rerank.Reranker(MODEL_DIR, FILES, "[PAD]")
    multi = rerank.Reranker()
    records = []
    groups = defaultdict(list)
    for index, pid in enumerate(context["papers"]):
        paper = data[pid]
        text = qasper.paper_text(paper)
        with TemporaryDirectory() as tmp:
            lib = run.desktop.Library(Path(tmp) / "paper.db", retrieval="hybrid", chunking="fixed")
            book = lib.create("QASPER")
            src = lib.add(book, paper["title"], "txt", text.encode())
            pages, bases = qasper_context.page_offsets(lib, src)
            for qa in paper["qas"]:
                qid = qa["question_id"]
                gold, _ = qasper.evidence(text, qa)
                if not gold:
                    continue
                for form, question in {
                    "original": qa["question"].strip(),
                    **variants.get(qid, {}),
                }.items():
                    with patch.object(
                        embeddings, "fuse", partial(embeddings.fuse, limit=rerank.POOL)
                    ):
                        candidates = lib.retrieve(book, question, src)
                    spans = qasper_context.spans(candidates, pages, bases)
                    old = prior[qid, form]
                    if [list(s) for s in spans[:6]] != old["raw"]["spans"]:
                        raise ValueError(f"Hybrid control drift: {qid} {form}")
                    historical = archive_rows.get((qid, form))
                    if historical:
                        if [list(s) for s in spans] != historical["pool"] or gold != [
                            [tuple(s) for s in ref] for ref in historical["gold"]
                        ]:
                            raise ValueError("Historical pool or gold drift")
                        multi_order = historical["order"]
                    else:
                        multi_order = multi.order(question, candidates)
                    routed = multi_order if form == "zh" else english.order(question, candidates)
                    orders = strategies(multi_order, routed)
                    row = dict(paper=pid, question=qid, form=form, pool=spans, results={})
                    for name, order in orders.items():
                        raw = qasper.ranking([spans[i] for i in order], gold)
                        refs = lib.answer_context(book, [candidates[i] for i in order[:6]])
                        sent = qasper_context.spans(refs, pages, bases)
                        delivered = qasper.ranking(sent, gold)
                        if (
                            name == "hybrid"
                            and [list(s) for s in sent] != old["delivered"]["spans"]
                        ):
                            raise ValueError("Answer-context control drift")
                        row["results"][name] = dict(
                            order=[i + 1 for i in order],
                            first=raw["first"],
                            delivered_first=delivered["first"],
                            delivered_coverage=delivered["coverage6"],
                        )
                    records.append(row)
                    if form == "original":
                        groups["test32" if index < 32 else "held_out16"].append(row)
                    if qid in variants:
                        groups["paired_" + form].append(row)
        print(f"{index + 1}/48", flush=True)
    if {(r["question"], r["form"]) for r in records} != set(prior):
        raise ValueError("Question set drift")
    summary = {g: {p: score(rows, p) for p in rows[0]["results"]} for g, rows in groups.items()}
    # Freeze the choice on the 32-paper cohort. The other 16 papers have no vote.
    main = summary["test32"]
    base = main["hybrid"]
    viable = [
        p
        for p, v in main.items()
        if v["raw"]["hit"] > base["raw"]["hit"]
        and v["delivered"]["hit"] >= base["delivered"]["hit"]
    ]
    chosen = max(
        viable,
        key=lambda p: (
            main[p]["raw"]["hit"],
            main[p]["delivered"]["hit"],
            main[p]["complete"],
            main[p]["mrr6"],
        ),
        default="hybrid",
    )
    return dict(
        test_sha256=qasper.TEST_SHA,
        embedding=embeddings.ENCODER,
        multilingual_revision=rerank.REVISION,
        english_revision=REVISION,
        selected=chosen,
        summary=summary,
        rows=records,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=qasper.ARCHIVE)
    parser.add_argument("--install-model", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.install_model:
        install(MODEL_DIR, f"https://huggingface.co/{ENGLISH}/resolve/{REVISION}", FILES)
    if args.output:
        result = evaluate(args.archive)
        run.save(args.output, result)
        print(json.dumps(result["summary"]))
    elif not args.install_model:
        parser.error("Specify --output or --install-model")
