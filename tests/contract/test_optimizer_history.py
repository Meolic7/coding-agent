"""Use the CLI fixture's durable SQLite history and frozen patch with a legacy layout."""

import importlib.util
import json
from pathlib import Path

import pytest
import test_swebench_pair as fixtures

pytestmark = pytest.mark.contract
paired = fixtures.paired
solver_arms = fixtures.solver_arms


@pytest.fixture
def history():
    path = Path(__file__).resolve().parents[2] / "evals/swebench/history.py"
    spec = importlib.util.spec_from_file_location("optimizer_history", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def archive(tmp_path, paired, solver_arms):
    options, ids = solver_arms
    arm = tmp_path / "history"
    options.out = arm / "runs"
    paired.run_arm(options)
    pins = paired.read(paired.SUITE)
    pins["holdout"] = {"other__repo-123": {"issue_sha256": "a" * 64}}
    paired.save(paired.SUITE, pins)
    summary = {}
    for iid in ids:
        folder = options.out / iid
        run = paired.read(folder / "agent.json")["run"]
        attempt = paired.read(folder / "attempt.json")
        summary[iid] = {
            "raw": {
                "instance_id": iid,
                "run_id": run["run_id"],
                "variant": "raw",
                "result": "unresolved" if iid == ids[0] else "empty",
                "resolved": False,
                "patch_sha256": attempt["patch_sha256"],
            },
            "filtered": {"variant": "filtered", "result": "resolved", "resolved": True},
        }
    paired.save(arm / "summary.json", summary)
    log = arm / "logs/run_evaluation/fixture/arm-raw" / ids[0]
    log.mkdir(parents=True)
    paired.save(
        log / "report.json",
        {ids[0]: {"resolved": False, "patch_successfully_applied": True, "infra_failure": False}},
    )
    one = json.loads((options.out / "predictions.jsonl").read_bytes().splitlines()[0])
    (log / "patch.diff").write_bytes(one["model_patch"].encode())
    return arm, ids, log


def test_history_recovers_raw_grades_and_only_discloses_telemetry(archive, paired, history):
    arm, ids, log = archive
    rows = history.load_history(arm, suite=paired.SUITE)
    assert [r["grade"] for r in rows] == ["unresolved", "empty"]
    assert rows[0]["status"] == "COMPLETED" and rows[0]["edit_succeeded"] == 1
    assert all(r["complete_usage"] for r in rows)
    assert not any(k in rows[0] for k in ("label", "signals", "tool_counts", "task_text"))
    assert not any(i in str(rows) for i in (*ids, "private grader sentinel"))

    # The independent test report overrides all proxy labels.
    paired.save(log / "report.json", {ids[0]: {"infra_failure": True}})
    assert history.load_history(arm, suite=paired.SUITE) == rows[1:]
    paired.save(
        log / "report.json", {ids[0]: {"resolved": True, "patch_successfully_applied": True}}
    )
    with pytest.raises(ValueError, match="independent grader"):
        history.load_history(arm, suite=paired.SUITE)


def test_history_blocks_tampered_evidence_and_holdout_aliases(archive, paired, history):
    arm, ids, log = archive
    path = arm / "summary.json"
    data = paired.read(path)
    for key, value, reason in (
        ("patch_sha256", "0" * 64, "solver export"),
        ("instance_id", ids[1], "solver or grade"),
        ("variant", "filtered", "solver or grade"),
        ("run_id", "../untrusted", "solver or grade"),
    ):
        changed = {ids[0]: {"raw": data[ids[0]]["raw"] | {key: value}}}
        paired.save(path, changed)
        with pytest.raises(ValueError, match=reason):
            history.load_history(arm, suite=paired.SUITE)
    paired.save(path, data)
    (log / "patch.diff").write_bytes(b"another candidate")
    with pytest.raises(ValueError, match="independent grader"):
        history.load_history(arm, suite=paired.SUITE)
    pins = paired.read(paired.SUITE)
    pins["holdout"] = {"disguised__other-2": pins["dev"][ids[0]]}
    paired.save(paired.SUITE, pins)
    with pytest.raises(ValueError, match="reserved task"):
        history.load_history(arm, suite=paired.SUITE)


def test_reject_unknown_and_reserved_ids_before_opening_a_run(tmp_path, history):
    suite = history.HERE / "paired-suite.json"
    for key in ("../bad", "not__pinned-42", "django__django-10097"):
        (tmp_path / "summary.json").write_text(json.dumps({key: {}}))
        with pytest.raises(ValueError, match="pinned"):
            history.load_history(tmp_path, suite=suite)
    (tmp_path / "summary.json").write_text(
        json.dumps({"pallets__flask-5014": {"raw": {"result": "ungraded"}}})
    )
    assert history.load_history(tmp_path, suite=suite) == []
