"""Local multilingual passage vectors and reciprocal rank fusion for study notebooks."""

import heapq
from functools import lru_cache

import numpy as np
from install_study_model import MODEL_DIR, REVISION

# Change this key when the model, input text, pooling or serialization changes.
ENCODER = f"multilingual-minilm:{REVISION}:title-body-window-mean-v1"
DEPTH = 24


def model_installed():
    return all((MODEL_DIR / name).is_file() for name in ("model_quantized.onnx", "tokenizer.json"))


@lru_cache(maxsize=1)
def encoder():
    import onnxruntime as ort
    from tokenizers import Tokenizer

    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    session = ort.InferenceSession(
        str(MODEL_DIR / "model_quantized.onnx"), options, providers=["CPUExecutionProvider"]
    )
    tokenizer = Tokenizer.from_file(str(MODEL_DIR / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=128)
    tokenizer.no_padding()
    return session, tokenizer


def encode(texts):
    session, tokenizer = encoder()
    vectors = np.zeros((len(texts), 384), dtype=np.float32)
    windows = []
    for index, encoded in enumerate(tokenizer.encode_batch(texts)):
        windows.extend((index, part.ids) for part in [encoded, *encoded.overflowing])
    for offset in range(0, len(windows), 12):
        batch = windows[offset : offset + 12]
        width = max(len(ids) for _, ids in batch)
        inputs = np.full((len(batch), width), 1, dtype=np.int64)  # tokenizer's <pad>
        mask = np.zeros_like(inputs)
        for i, (_, ids) in enumerate(batch):
            inputs[i, : len(ids)] = ids
            mask[i, : len(ids)] = 1
        hidden = session.run(
            ["last_hidden_state"],
            {"input_ids": inputs, "attention_mask": mask, "token_type_ids": np.zeros_like(inputs)},
        )[0]
        for i, (index, ids) in enumerate(batch):
            vectors[index] += hidden[i, : len(ids)].sum(axis=0)
    # Cosine-normalizing the token sum is equivalent to normalizing the weighted mean.
    return vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)


def dense_ranking(db, filters, args, query):
    join = " FROM passages p LEFT JOIN study_vectors v ON v.passage=p.rowid AND v.encoder=? "
    scoped = [ENCODER, *args]
    last = 0
    db.execute("BEGIN")
    while pending := db.execute(
        "SELECT p.rowid, s.title, p.excerpt"
        + join
        + " JOIN sources s ON s.id=p.source WHERE "
        + filters
        + " AND p.rowid>? AND v.passage IS NULL ORDER BY p.rowid LIMIT 16",
        [*scoped, last],
    ).fetchall():
        db.rollback()  # Release the read snapshot while encoding this batch.
        vectors = encode([f"{r['title']}\n{r['excerpt']}" for r in pending])
        db.executemany(
            "INSERT OR IGNORE INTO study_vectors(encoder,passage,vector) "
            "SELECT ?,p.rowid,? FROM passages p WHERE p.rowid=?",
            [
                (ENCODER, v.astype("<f4", copy=False).tobytes(), r[0])
                for r, v in zip(pending, vectors, strict=True)
            ],
        )
        db.commit()
        last = pending[-1][0]
        db.execute("BEGIN")  # Pin the final dense, lexical and citation reads together.

    question = encode([query])[0]
    rows = db.execute(
        "SELECT p.rowid,v.vector" + join + " WHERE " + filters + " AND v.passage IS NOT NULL",
        scoped,
    )

    def scores():
        while batch := rows.fetchmany(256):
            matrix = np.stack([np.frombuffer(row[1], dtype="<f4") for row in batch])
            for row, similarity in zip(batch, matrix @ question, strict=True):
                yield float(similarity), -row[0]

    return [-negative_id for _, negative_id in heapq.nlargest(DEPTH, scores())]


def fuse(lexical, semantic, *, limit=6):
    scores = {}
    for ranking in (lexical, semantic):
        for rank, passage in enumerate(ranking, 1):
            scores[passage] = scores.get(passage, 0.0) + 1 / (10 + rank)
    return sorted(scores, key=lambda pid: -scores[pid])[:limit]
