"""Reproducible offline retrieval evaluation with synthetic project fixtures."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from coding_harness.memory.experience_encoder import Encoder, local_encoder
from coding_harness.memory.experience_rank import (
    Candidate,
    _normalized,
    _overlap,
    _terms,
    _unit,
    expired,
    rank,
)

_FIXTURE = Path(__file__).resolve().parents[3] / "evals" / "experience" / "cases.json"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _baseline(query: str, items: list[Candidate]) -> list[str]:
    matches = _overlap(_normalized(query), [_terms(item) for item in items])
    weighted = [(-weight, item.id) for item, weight in zip(items, matches, strict=True) if weight]
    return [key for _, key in sorted(weighted)[:3]]


def _measure(expected: list[set[str]], retrieved: list[list[str]]) -> dict[str, float | int]:
    recall = reciprocal = 0.0
    negatives = mistakes = returned = relevant = 0
    for labels, hits in zip(expected, retrieved, strict=True):
        returned += len(hits[:3])
        relevant += len(labels.intersection(hits[:3]))
        if not labels:
            negatives += 1
            mistakes += bool(hits)
            continue
        recall += len(labels.intersection(hits[:3])) / len(labels)
        reciprocal += next((1 / i for i, key in enumerate(hits[:3], 1) if key in labels), 0.0)
    positives = len(expected) - negatives
    if not positives or not negatives:
        raise ValueError("Both positive and irrelevant queries are required")
    return {
        "positive_queries": positives,
        "irrelevant_queries": negatives,
        "recall_at_3": round(recall / positives, 4),
        "mrr_at_3": round(reciprocal / positives, 4),
        "returned_precision": round(relevant / max(1, returned), 4),
        "false_positives": mistakes,
        "irrelevant_false_positive_rate": round(mistakes / negatives, 4),
    }


def evaluate(
    fixture: Path = _FIXTURE,
    *,
    encoder: Encoder | None = None,
    details: bool = False,
) -> dict[str, Any]:
    data = json.loads(fixture.read_text(encoding="utf-8"))
    items = [
        Candidate(
            row["id"],
            row["kind"],
            row["summary"],
            tuple(row["terms"]),
            _NOW - timedelta(days=row["age_days"]),
            row.get("uses", 0),
            row.get("occurrences", 1),
        )
        for row in data["items"]
    ]
    ids = {item.id for item in items if not expired(item, _NOW)}
    queries = [case["query"] for case in data["queries"]]
    expected = [set(case["relevant"]) for case in data["queries"]]
    if len(ids) != len(items) or any(labels - ids for labels in expected):
        raise ValueError("The fixture contains invalid judgments or duplicate/expired candidates")
    results: dict[str, list[list[str]]] = {
        "lexical": [_baseline(query, items) for query in queries],
        "ranked": [[row.id for row in rank(q, items, _NOW)] for q in queries],
    }
    if encoder is not None:
        # A static test corpus can be encoded once per invocation. Production
        # queries don't share a cache across projects or outlive the worker.
        cache: dict[str, Sequence[float]] = {}
        failed = False

        def cached(texts: list[str]) -> list[Sequence[float]]:
            nonlocal failed
            missing = list(dict.fromkeys(text for text in texts if text not in cache))
            if missing:
                try:
                    cache.update(zip(missing, map(_unit, encoder(missing)), strict=True))
                    if len({len(v) for v in cache.values()}) != 1:
                        raise ValueError("Inconsistent encoder dimensions")
                except Exception:
                    failed = True
                    raise
            return [cache[t] for t in texts]

        results["hybrid"] = [
            [row.id for row in rank(q, items, _NOW, embed=cached)] for q in queries
        ]
        if failed:
            raise ValueError("Local encoder failed during evaluation")
    report: dict[str, Any] = {
        "candidates": len(items),
        "metrics": {name: _measure(expected, hits) for name, hits in results.items()},
    }
    if details:
        report["queries"] = [
            {
                "query": query,
                "relevant": sorted(expected[i]),
                **{name: hits[i] for name, hits in results.items()},
            }
            for i, query in enumerate(queries)
        ]
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--embeddings", action="store_true", help="Also evaluate installed local MiniLM"
    )
    parser.add_argument("--details", action="store_true", help="Show individual retrievals")
    parser.add_argument("--fixture", type=Path, default=_FIXTURE)
    args = parser.parse_args()
    model = local_encoder() if args.embeddings else None
    if args.embeddings and model is None:
        parser.error("Pinned local MiniLM unavailable. No downloads were attempted.")
    print(json.dumps(evaluate(args.fixture, encoder=model, details=args.details), indent=2))


if __name__ == "__main__":
    main()
