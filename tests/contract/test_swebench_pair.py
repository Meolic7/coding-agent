import importlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_cli_docker import ready
from test_cli_live import environment
from test_docker_runner import report
from test_incident_replays import CREATE, edit, final
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.models.openai_compatible import OpenAICompatibleModel

pytestmark = pytest.mark.contract


@pytest.fixture
def paired(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals" / "swebench"))
    return importlib.import_module("paired")


def test_pinned_verified_split_is_disjoint(paired):
    suite = paired.read(paired.SUITE)
    assert len(suite["dev"]) == len(suite["holdout"]) == 5
    assert suite["dev"].keys().isdisjoint(suite["holdout"])
    assert all(len({i.split("__")[0] for i in rows}) == 5 for rows in suite.values())


def test_paired_runner_through_cli_and_patch_bound_score(paired, tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    package = project / "src" / "coding_harness"
    package.mkdir(parents=True)
    (package / "__main__.py").write_text("# test checkout\n")
    for command in [
        ["init", "-q"],
        ["add", "src"],
        [
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=f@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "fixture",
        ],
    ]:
        subprocess.run(["git", "-C", str(project), *command], check=True)
    base = paired.git(project, "rev-parse", "HEAD")
    ids = ["demo__one-1", "demo__two-2"]
    rows = [
        {
            "instance_id": i,
            "problem_statement": "Fix " + i,
            "base_commit": base,
            "test_patch": "private grader sentinel",
        }
        for i in ids
    ]
    suite = tmp_path / "suite.json"
    paired.save(
        suite,
        {
            "dev": {
                r["instance_id"]: {
                    "base_commit": base,
                    "issue_sha256": paired.digest(r["problem_statement"].encode()),
                }
                for r in rows
            }
        },
    )
    monkeypatch.setattr(paired, "SUITE", suite)
    with pytest.raises(ValueError, match="changed dataset"):
        paired.select_cases("dev", [rows[0] | {"problem_statement": "changed"}, rows[1]])
    options = SimpleNamespace(
        out=tmp_path / "arm",
        dataset=tmp_path / "dataset.json",
        resources=tmp_path / "resources.json",
        config=tmp_path / "model.toml",
        runtime=project,
        split="dev",
        vary=None,
    )
    paired.save(options.dataset, rows)
    paired.save(
        options.resources, {i: {"project": "project", "image": report().image_id} for i in ids}
    )
    options.config.write_text(
        '[run]\nmax_total_tokens=50000\n[model]\nprovider="openai_compatible"\n'
        "context_window_tokens=2048\nmax_output_tokens=64\n"
        'output_token_field="max_tokens"\nsupports_tools=true\n',
        encoding="utf-8",
    )
    environment(monkeypatch)
    streams = iter([edit(CREATE), final(), final()])

    def wire_reply(request):
        assert b"private grader sentinel" not in request.content
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=next(streams)
        )

    monkeypatch.setattr(
        "coding_harness.bootstrap.OpenAICompatibleModel",
        lambda cfg: OpenAICompatibleModel(
            cfg, transport_factory=lambda: httpx.MockTransport(wire_reply)
        ),
    )

    # Substitute the solver subprocess with the real CLI in this process so its HTTP and
    # Docker boundaries can share the ordinary offline fakes. Git commands stay real.
    def dispatch(argv, *, stdout, **kwargs):
        assert argv[:3] == [sys.executable, "-m", "coding_harness"]
        ready(monkeypatch)
        monkeypatch.setattr(
            "coding_harness.cli.main.doctor",
            lambda sandbox: {"docker": report().model_dump() | {"image_reference": sandbox.image}},
        )
        result = CliRunner().invoke(app, argv[3:])
        assert result.exit_code == 0, result.stdout[-1000:]
        stdout.write(result.stdout.encode("utf-8"))

    monkeypatch.setattr(
        paired, "subprocess", SimpleNamespace(check_output=subprocess.check_output, run=dispatch)
    )
    paired.run_arm(options)
    predictions = [
        json.loads(line)
        for line in (options.out / "predictions.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [p["instance_id"] for p in predictions] == ids
    assert "+verified" in predictions[0]["model_patch"] and predictions[1]["model_patch"] == ""
    with pytest.raises(FileExistsError):
        paired.run_arm(options)
    logs = tmp_path / "logs"
    assert paired.score(options.out, logs)["outcomes"][ids[0]] == "ungraded"
    evidence = logs / predictions[0]["model_name_or_path"] / ids[0]
    evidence.mkdir(parents=True)
    paired.save(evidence / "report.json", {ids[0]: {"resolved": True, "infra_failure": False}})
    (evidence / "patch.diff").write_bytes(predictions[0]["model_patch"].encode())
    score = paired.score(options.out, logs)
    assert (score["resolved"], score["planned"], score["empty_patches"]) == (1, 2, 1)
    assert score["tokens_per_resolved"] == score["confirmed_tokens"] == 36
    (evidence / "patch.diff").write_bytes(b"other candidate")
    with pytest.raises(ValueError, match="grader patch differs"):
        paired.score(options.out, logs)


def test_compare_counts_missing_evidence_and_rejects_changed_controls(paired, tmp_path):
    arms = []
    ids = ["one", "two"]
    controls = {"instances": ids, "config": "same", "vary": None}
    for name in ("before", "after"):
        folder = tmp_path / name
        folder.mkdir()
        paired.save(
            folder / "arm.json",
            {"controls": controls, "revision": name, "label": name, "varied_value": None},
        )
        (folder / "one").mkdir()
        paired.save(
            folder / "one/attempt.json",
            {
                "solver": "MODEL_TOKEN_BUDGET",
                "export": "submitted",
                "known_tokens": 10,
                "complete_usage": False,
                "patch_sha256": paired.digest(b"patch"),
            },
        )
        evidence = tmp_path / "logs" / name / "one"
        evidence.mkdir(parents=True)
        paired.save(evidence / "report.json", {"one": {"resolved": name == "after"}})
        (evidence / "patch.diff").write_bytes(b"patch")
        arms.append((folder, tmp_path / "logs"))
    report = paired.compare(arms)
    assert report["changed_outcomes"] == {"one": ["unresolved", "resolved"]}
    assert report["arms"][1]["solver_stops"]["one"] == "MODEL_TOKEN_BUDGET"
    assert report["arms"][1]["outcomes"]["two"] == "not_recorded"
    assert report["arms"][1]["tokens_per_resolved"] is None
    assert report["arms"][1]["confirmed_tokens"] == 10
    assert report["arms"][1]["trials_with_unknown_usage"] == 2
    path = arms[1][0] / "arm.json"
    metadata = paired.read(path)
    metadata["controls"]["config"] = "different budget"
    paired.save(path, metadata)
    with pytest.raises(ValueError, match="Non-matching"):
        paired.compare(arms)
