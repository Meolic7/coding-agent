from pathlib import Path

import pytest

pytestmark = pytest.mark.contract


@pytest.fixture
def bench(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals/study_rag"))
    import qasper

    return qasper


def test_qasper_requires_a_whole_locatable_annotation(bench):
    def annotation(*highlights, evidence=(), unanswerable=False):
        return {
            "answer": {
                "highlighted_evidence": list(highlights),
                "evidence": list(evidence),
                "unanswerable": unanswerable,
            }
        }

    text = "same A same B"
    qa = {
        "answers": [
            annotation("A", "absent"),
            annotation("same"),
            annotation("B", "B"),
            annotation("A", evidence=["FLOAT SELECTED: Table 1"]),
            annotation("A", unanswerable=True),
        ]
    }
    refs, reasons = bench.evidence(text, qa)
    assert refs == [[(12, 13)]]
    assert set(reasons) == {"unmapped_or_ambiguous", "figure_or_table", "unanswerable"}


def test_qasper_ranking_respects_boundaries_cutoff_and_alternative_references(bench):
    windows = [(0, 6), (0, 6), (10, 12), (11, 13), (15, 17), (18, 20), (29, 36)]
    # Partial highlights and two overlapping windows cannot stand in for one full highlight.
    assert bench.ranking(windows, [[(10, 13)]]) == {"first": None, "coverage6": 0}
    # Do not combine the retrieved half of one annotation with half of another.
    partial = bench.ranking(windows, [[(0, 6), (30, 32)], [(15, 16), (21, 23)]])
    assert partial == {"first": 1, "coverage6": 0.5}
    late = bench.ranking(windows, [[(30, 33)]])
    assert late == {"first": 7, "coverage6": 0}
    summary = bench.summary([{"r": partial}, {"r": late}], "r")
    assert (summary["hit1"], summary["hit6"], summary["hit20"]) == (1, 1, 2)
    assert (summary["mrr6"], summary["mean_coverage6"], summary["complete6"]) == (0.5, 0.25, 0)
