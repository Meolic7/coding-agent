"""Offline comparison of hybrid RRF and cross-encoder reranking on fixed top-20 pools."""

import argparse
import hashlib
import json
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import numpy as np
import onnxruntime as ort
import run
import study_embeddings as embeddings
from install_study_model import install
from tokenizers import Tokenizer

MODEL = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"
REVISION = "1427fd652930e4ba29e8149678df786c240d8825"
MODEL_DIR = run.ROOT / "artifacts/study-models" / REVISION
WEIGHTS = "model_quint8_avx2.onnx"
FILES = {
    "tokenizer.json": "62c24cdc13d4c9952d63718d6c9fa4c287974249e16b7ade6d5a85e7bbb75626",
    f"onnx/{WEIGHTS}": "6c2513767fb63d008a4377bef7a7a3555433d9436342bb53e35a3a72ffc52d4b",
}
POOL = 20
BATCH = 4


class Reranker:
    def __init__(self, model_dir=MODEL_DIR, files=FILES, pad_token="<pad>"):
        for name, expected in files.items():
            with (model_dir / Path(name).name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"Wrong reranker file: {name}")
        self.tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512, strategy="only_second")
        self.tokenizer.enable_padding(
            pad_id=self.tokenizer.token_to_id(pad_token), pad_token=pad_token
        )
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        self.session = ort.InferenceSession(
            str(model_dir / WEIGHTS), options, providers=["CPUExecutionProvider"]
        )
        self.inputs = [node.name for node in self.session.get_inputs()]

    def order(self, question, passages):
        scores = []
        for start in range(0, len(passages), BATCH):
            pairs = [
                (question, p["title"] + "\n" + p["excerpt"])
                for p in passages[start : start + BATCH]
            ]
            encoded = self.tokenizer.encode_batch(pairs)
            arrays = {
                "input_ids": [e.ids for e in encoded],
                "attention_mask": [e.attention_mask for e in encoded],
                "token_type_ids": [e.type_ids for e in encoded],
            }
            inputs = {name: np.asarray(arrays[name], dtype=np.int64) for name in self.inputs}
            logits = self.session.run(["logits"], inputs)[0]
            if logits.shape != (len(encoded), 1) or not np.isfinite(logits).all():
                raise ValueError(f"Invalid relevance logits: {logits.shape}")
            scores.extend(logits[:, 0].tolist())
        return sorted(range(len(scores)), key=scores.__getitem__, reverse=True)


def metrics(rows, key):
    ranks = [r[key] for r in rows if r[key] is not None and r[key] <= 6]
    return {
        "hit1": ranks.count(1),
        "hit6": len(ranks),
        "mrr6": sum(1 / r for r in ranks) / len(rows),
    }


def evaluate(args):
    cases = run.load(run.HERE / "cases.json")
    frozen = run.load(args.control or run.HERE / "hybrid.json")
    if frozen.get("chunking", "fixed") != args.chunking:
        raise ValueError("Control and reranker must use the same chunking")
    control = {(r["case"], r["group"]): r for r in frozen["rows"]}
    reranker = Reranker()
    reranker.order("What is recall?", [{"title": "Retrieval", "excerpt": "Retrieving evidence."}])
    records = []
    with TemporaryDirectory() as directory:
        lib = run.desktop.Library(
            Path(directory) / "study.db", retrieval="hybrid", chunking=args.chunking
        )
        book = lib.create("NLP pretraining")
        titles, pages, _ = run.prepare(args.corpus, lib, book, cases)
        with patch.object(embeddings, "fuse", partial(embeddings.fuse, limit=POOL)):
            for case in cases:
                for group in run.GROUPS:
                    old = control[case["id"], group]
                    question = case["questions"][group]
                    terms = f"{old['expansion']} {question}" if old["expansion"] else question
                    passages = lib.retrieve(book, terms, semantic_query=question)
                    before, locations = run.score(passages, case, titles, pages)
                    if len(passages) != POOL or locations[:6] != old["candidates"]:
                        raise ValueError(f"Candidate drift: {case['id']} {group}")
                    started = perf_counter()
                    order = reranker.order(question, passages)
                    elapsed = (perf_counter() - started) * 1000
                    after, _ = run.score([passages[i] for i in order], case, titles, pages)
                    if (before is None) != (after is None):
                        raise ValueError("Candidate pool changed during reranking")
                    records.append(
                        dict(
                            case=case["id"],
                            group=group,
                            before=before,
                            after=after,
                            input_positions=[i + 1 for i in order],
                            ms=round(elapsed, 2),
                        )
                    )
    summary = {}
    for group in (*run.GROUPS, "all"):
        subset = [r for r in records if group == "all" or r["group"] == group]
        covered = [r for r in subset if r["before"] is not None]
        summary[group] = dict(
            questions=len(subset),
            in_pool=len(covered),
            before=metrics(subset, "before"),
            after=metrics(subset, "after"),
            gained=sum(r["before"] > 6 >= r["after"] for r in covered),
            lost=sum(r["after"] > 6 >= r["before"] for r in covered),
            median_ms=round(float(np.median([r["ms"] for r in subset])), 1),
            p95_ms=round(float(np.percentile([r["ms"] for r in subset], 95)), 1),
        )
    return dict(
        model=MODEL,
        revision=REVISION,
        onnxruntime=ort.__version__,
        threads=4,
        pool=POOL,
        batch=BATCH,
        max_tokens=512,
        summary=summary,
        rows=records,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install-model", action="store_true")
    parser.add_argument("--chunking", choices=("fixed", "page_sentence"), default="fixed")
    parser.add_argument("--control", type=Path, help="Hybrid run for the selected chunking")
    parser.add_argument("--corpus", type=Path, default=run.ROOT / "artifacts/study-rag")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.install_model:
        install(MODEL_DIR, f"https://huggingface.co/{MODEL}/resolve/{REVISION}", FILES)
    if args.output:
        result = evaluate(args)
        if args.chunking != "fixed":
            result["chunking"] = args.chunking
        run.save(args.output, result)
        print(json.dumps(result["summary"], indent=2))
    elif not args.install_model:
        parser.error("Pass --output to evaluate or --install-model to prepare the encoder.")
