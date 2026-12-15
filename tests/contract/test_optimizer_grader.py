"""Exercise the official-grader boundary with a local Python stand-in and no Docker."""

import hashlib
import importlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

_FAKE = """
import argparse, json, os, sys
from pathlib import Path

assert sys.flags.isolated and sys.flags.utf8_mode
assert not any(k in os.environ for k in (
    "CUSTOM_SOLVER_TOKEN", "HTTP_PROXY", "HARNESS_DESKTOP_EXPERIENCE", "PYTHONPATH"
))
assert Path(os.environ["DOCKER_CONFIG"]).parent == Path.cwd()
parser = argparse.ArgumentParser()
for key in ("dataset_name", "predictions_path", "run_id", "max_workers"):
    parser.add_argument("--" + key, required=True)
a = parser.parse_args()
assert a.max_workers == "1"
case = json.loads(Path(a.dataset_name).read_text())[0]["instance_id"]
pred = json.loads(Path(a.predictions_path).read_text())
assert pred["instance_id"] == case
print("private grader stdout")
print("private grader stderr", file=sys.stderr)
logs = Path("logs/run_evaluation") / a.run_id / pred["model_name_or_path"] / case
logs.mkdir(parents=True)
(logs / "patch.diff").write_bytes(pred["model_patch"].encode())
(logs / "report.json").write_text(json.dumps({case: {"resolved": True}}))
"""


@pytest.fixture
def grading(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals/swebench"))
    grader = importlib.import_module("optimizer_grader")
    script = tmp_path / "fake grader.py"
    script.write_text(_FAKE, encoding="utf-8")
    monkeypatch.setattr(grader, "_GRADER", script)
    arm = tmp_path / "arm & 测试"
    arm.mkdir()
    (arm / "predictions.jsonl").write_text(
        json.dumps({"model_name_or_path": "demo", "instance_id": "a", "model_patch": "一\n"}),
        encoding="utf-8",
    )
    (arm / "grader-dataset.json").write_text('[{"instance_id":"a"}]', encoding="utf-8")
    return grader, arm


def test_fresh_runs_are_private_and_match_paired_score(grading, monkeypatch, capfd):
    grader, arm = grading
    paired = importlib.import_module("paired")
    for key in ("CUSTOM_SOLVER_TOKEN", "HTTP_PROXY", "HARNESS_DESKTOP_EXPERIENCE", "PYTHONPATH"):
        monkeypatch.setenv(key, "private sentinel")
    paired.save(
        arm / "arm.json",
        {"label": "demo", "controls": {"instances": ["a"]}, "revision": "dev", "varied_value": 7},
    )
    (arm / "a").mkdir()
    paired.save(
        arm / "a/attempt.json",
        {
            "export": "submitted",
            "solver": "COMPLETED",
            "known_tokens": 10,
            "complete_usage": True,
            "patch_sha256": hashlib.sha256("一\n".encode()).hexdigest(),
        },
    )
    paths = [grader.grade(arm, python=Path(sys.executable), timeout=30) for _ in range(2)]
    assert paths[0].name != paths[1].name
    assert paths[0].parents[2] != paths[1].parents[2]
    for path in paths:
        assert path.is_relative_to(arm)
        assert paired.score(arm, path)["resolved"] == 1
        output = (path.parents[2] / "grader.log").read_text(encoding="utf-8")
        assert "private grader stdout" in output and "private grader stderr" in output
    assert capfd.readouterr() == ("", "")


@pytest.mark.parametrize(
    ("script", "error"),
    [("raise SystemExit(3)", "code 3"), ("print('ok')", "did not produce")],
)
def test_no_previous_or_missing_results_on_failure(grading, script, error):
    grader, arm = grading
    grader._GRADER.write_text(script, encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        grader.grade(arm, python=Path(sys.executable), timeout=30)


def test_limits_and_missing_inputs(grading, monkeypatch):
    grader, arm = grading

    def timeout(command, **kwargs):
        assert kwargs["timeout"] == 12 and not kwargs.get("shell")
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(ValueError, match="timed out"):
        grader.grade(arm, python=Path(sys.executable), timeout=12)
    with pytest.raises(ValueError, match="positive"):
        grader.grade(arm, python=Path(sys.executable), timeout=0)
    with pytest.raises(ValueError, match="executable"):
        grader.grade(arm, python=arm / "missing", timeout=12)
    (arm / "predictions.jsonl").rename(arm / "partial.jsonl")
    with pytest.raises(ValueError, match="inputs"):
        grader.grade(arm, python=Path(sys.executable), timeout=12)


def test_missing_grader_detected_in_isolated_environment(grading, monkeypatch):
    grader, _ = grading
    monkeypatch.setenv("MODEL_KEY", "private")

    def fail(argv, **kwargs):
        assert "-I" in argv and "MODEL_KEY" not in kwargs["env"]
        assert "swebench.harness.run_evaluation" in argv[-1]
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(ValueError, match="docker and swebench"):
        grader.preflight(Path(sys.executable))
