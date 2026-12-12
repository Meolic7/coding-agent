"""Optional, offline MiniLM encoder for small project-memory batches."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from functools import lru_cache
from pathlib import Path

# Same pinned files as scripts/install_study_model.py. Never fetch or load project models.
_REVISION = "2c4055b12046f11709e9df2c122e59ffbdc2f900"
_DIRECTORY = Path(__file__).resolve().parents[3] / "artifacts" / "study-models" / _REVISION
_MODEL = "66fc00f5f29afcaff34092e1bdd20008ca3918265a82fb9695a551e510cc4ebc"
_TOKENIZER = "b60b6b43406a48bf3638526314f3d232d97058bc93472ff2de930d43686fa441"

type Encoder = Callable[[list[str]], Sequence[Sequence[float]]]


def _verified(path: Path, digest: str, maximum: int) -> bytes:
    # Deserialize the same bytes that passed the hash check.
    if not path.is_file() or path.is_symlink():
        raise ValueError("Missing local encoder artifact")
    with path.open("rb") as source:
        data = source.read(maximum + 1)
    if len(data) > maximum or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Unexpected local encoder artifact")
    return data


@lru_cache(maxsize=1)
def _load(directory: Path) -> Encoder:
    model = _verified(directory / "model_quantized.onnx", _MODEL, 128 << 20)
    tokenizer_data = _verified(directory / "tokenizer.json", _TOKENIZER, 18 << 20)
    import numpy as np
    import onnxruntime as ort  # type: ignore[import-untyped]
    from tokenizers import Tokenizer

    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    session = ort.InferenceSession(model, options, providers=["CPUExecutionProvider"])
    tokenizer = Tokenizer.from_buffer(tokenizer_data)
    tokenizer.enable_truncation(max_length=128)
    tokenizer.no_padding()

    def encode(texts: list[str]) -> list[list[float]]:
        if len(texts) > 65:
            raise ValueError("Expected at most one query and 64 candidates")
        rows: list[list[float]] = []
        for start in range(0, len(texts), 8):
            batch = tokenizer.encode_batch([text[:1024] for text in texts[start : start + 8]])
            width = max(len(row.ids) for row in batch)
            tokens = np.full((len(batch), width), 1, dtype=np.int64)
            mask = np.zeros_like(tokens)
            for i, row in enumerate(batch):
                tokens[i, : len(row.ids)] = row.ids
                mask[i, : len(row.ids)] = 1
            hidden = session.run(
                ["last_hidden_state"],
                {
                    "input_ids": tokens,
                    "attention_mask": mask,
                    "token_type_ids": np.zeros_like(tokens),
                },
            )[0]
            pooled = (np.asarray(hidden) * mask[:, :, None]).sum(axis=1)
            norms = np.linalg.norm(pooled, axis=1, keepdims=True)
            rows.extend((pooled / np.maximum(norms, 1e-12)).tolist())
        return rows

    return encode


def local_encoder() -> Encoder | None:
    """Keep the keyword fallback available with absent, damaged or unsupported models."""
    try:
        return _load(_DIRECTORY)
    except Exception:
        return None
