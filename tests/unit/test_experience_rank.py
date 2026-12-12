from __future__ import annotations

import hashlib
import json
import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from coding_harness.memory import experience_encoder as enc
from coding_harness.memory import experience_eval as evaluation
from coding_harness.memory.experience_rank import Candidate, expired, importance, rank

pytestmark = pytest.mark.unit
NOW = datetime(2026, 2, 1, tzinfo=UTC)
TEST = Candidate("t", "test", "根目录运行 pytest", ("pytest", "tests/test_session_store.py"), NOW)
BUILD = Candidate("b", "build", "前端构建成功", ("npm", "run", "build", "frontend"), NOW)
FAIL = Candidate("f", "failure", "上次测试失败", ("pytest", "PermissionError"), NOW)
REPAIR = Candidate(
    "r", "recovery", "测试复跑成功", ("pytest", "AssertionError", "src/routes.py"), NOW
)
STRUCTURE = Candidate("s", "structure", "目录 src", ("src/util.py",), NOW)
CHANGE = Candidate("c", "change", "配置改动", ("config/命令行.toml",), NOW)
ALL = [TEST, BUILD, FAIL, REPAIR, STRUCTURE, CHANGE]


@pytest.mark.parametrize(
    ("query", "target"),
    [
        ("如何跑回归用例？", "t"),
        ("我要给前端打包", "b"),
        ("how do I build the frontend?", "b"),
        ("why did we hit a permission error?", "f"),
        ("上次出现断言失败怎么解决？", "r"),
        ("show me the directory layout", "s"),
        ("这份命令行配置改过吗？", "c"),
        ("SessionStore", "t"),
        (r"tests\test_session_store.py", "t"),
        ("ｐｙｔｅｓｔ", "t"),
    ],
)
def test_intent_and_code_identifiers(query: str, target: str) -> None:
    result = rank(query, ALL, NOW)
    assert result[0].id == target
    assert all(0 <= item.score <= item.relevance <= 1 for item in result)


@pytest.mark.parametrize(
    "query",
    [
        "",
        "  ",
        "你好！",
        "hello",
        "什么时候吃饭",
        "tell me a joke",
        "Test my vocabulary",
        "Build me a house",
    ],
)
def test_frequent_items_do_not_admit_unrelated_queries(query: str) -> None:
    assert not rank(query, [replace(c, uses=999, occurrences=999) for c in ALL], NOW)


@pytest.mark.parametrize(
    ("kind", "ttl"),
    [
        ("test", 180),
        ("build", 180),
        ("failure", 45),
        ("structure", 60),
        ("change", 45),
        ("recovery", 120),
    ],
)
def test_hard_expiry_is_not_extended_by_repeated_recall(kind: str, ttl: int) -> None:
    item = replace(TEST, kind=kind, uses=999, occurrences=999)
    last = NOW + timedelta(days=ttl)
    assert not expired(item, last - timedelta(seconds=1))
    assert expired(item, last)
    assert importance(item, last) == 0
    assert 0 < importance(item, NOW + timedelta(days=1)) < importance(item, NOW) <= 1
    assert not rank("pytest", [item], last)


def test_weak_usage_signal_and_tiebreak() -> None:
    assert importance(TEST, NOW) < importance(replace(TEST, uses=1), NOW)
    assert importance(replace(TEST, uses=100), NOW) == importance(replace(TEST, uses=999), NOW)
    old = replace(TEST, id="old", uses=999, created=NOW - timedelta(days=65))
    newer = replace(TEST, id="a")
    matches = rank("pytest", [TEST, newer, old], NOW, limit=2)
    assert [row.id for row in matches] == ["a", "t"]
    assert matches == rank("pytest", [old, newer, TEST], NOW, limit=2)
    assert not rank("pytest", ALL, NOW, limit=0)
    assert not rank("pytest", [replace(TEST, kind="unknown")], NOW)


def test_dense_recall_without_literal_overlap_and_expired_privacy() -> None:
    def vectors(texts: list[str]) -> list[list[float]]:
        assert len(texts) == 3
        assert not any("expired" in t for t in texts)
        assert max(map(len, texts)) <= 1024
        return [[3, 4], [0, -3], [6, 8]]

    old = replace(TEST, created=NOW - timedelta(days=200), summary="expired")
    out = rank("one off paraphrase " * 400, [old, TEST, BUILD], NOW, embed=vectors)
    assert [match.id for match in out] == ["b"]


def test_dense_reorders_shared_concepts() -> None:
    pair = [TEST, replace(TEST, id="z")]
    assert rank("怎么运行测试？", pair, NOW)[0].id == "t"
    out = rank("怎么运行测试？", pair, NOW, embed=lambda _: [[1, 0], [0, 1], [1, 0]])
    assert [match.id for match in out] == ["z", "t"]


@pytest.mark.parametrize(
    "vectors",
    [
        [[1.0], [0.0], [1.0]],
        [[1.0], [math.nan], [1.0]],
        [[1.0], [math.inf], [1.0]],
        [[], [], []],
        [[1.0], [1.0, 1.0], [1.0]],
        [[1.0]],
    ],
)
def test_broken_vectors_fall_back_as_a_batch(vectors: list[list[float]]) -> None:
    expected = rank("pytest", [TEST, BUILD], NOW)
    assert rank("pytest", [TEST, BUILD], NOW, embed=lambda _: vectors) == expected


def test_encoder_failure_and_unavailable_assets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def broken(texts: list[str]) -> list[list[float]]:
        raise RuntimeError("model not available")

    assert rank("pytest", ALL, NOW, embed=broken) == rank("pytest", ALL, NOW)
    monkeypatch.setattr(enc, "_DIRECTORY", tmp_path)
    assert enc.local_encoder() is None
    path = tmp_path / "model_quantized.onnx"
    path.write_bytes(b"not the model")
    assert enc.local_encoder() is None
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        enc._verified(path, sha, 3)
    assert enc._verified(path, sha, 13) == b"not the model"
    with pytest.raises(ValueError, match="encoder failed"):
        evaluation.evaluate(encoder=broken)
    with pytest.raises(ValueError, match="encoder failed"):
        evaluation.evaluate(encoder=lambda texts: [[math.nan]] * len(texts))


def test_metrics_use_only_positive_labels_for_recall() -> None:
    out = evaluation._measure([{"a", "b"}, {"c"}, set(), set()], [["x", "a"], [], ["y"], []])
    assert out == {
        "positive_queries": 2,
        "irrelevant_queries": 2,
        "false_positives": 1,
        "recall_at_3": 0.25,
        "mrr_at_3": 0.25,
        "returned_precision": 0.3333,
        "irrelevant_false_positive_rate": 0.5,
    }


def test_offline_eval_is_repeatable_and_not_a_constant() -> None:
    report = evaluation.evaluate()
    assert report == evaluation.evaluate()
    baseline = report["metrics"]["lexical"]
    measured = report["metrics"]["ranked"]
    assert 0 <= baseline["mrr_at_3"] < measured["mrr_at_3"] <= 1
    assert measured["recall_at_3"] > baseline["recall_at_3"]
    assert "hybrid" not in report["metrics"]


def test_mislabelled_fixtures_fail(tmp_path: Path) -> None:
    fixture = tmp_path / "cases.json"
    fixture.write_text(
        json.dumps({"items": [], "queries": [{"query": "hello", "relevant": ["missing"]}]})
    )
    with pytest.raises(ValueError, match="invalid judgments"):
        evaluation.evaluate(fixture)
