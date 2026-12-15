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


def test_lite_rejects_changed_task_or_broken_environment_before_model(
    paired, tmp_path, monkeypatch
):
    import lite_env

    ids = ["demo__one-1", "demo__two-2"]
    rows = [
        {"instance_id": iid, "base_commit": "public-base", "problem_statement": iid + "\n"}
        for iid in ids
    ]
    pins = {
        iid: {
            "base_commit": "public-base",
            "task_sha256": paired.digest((lite_env.TASK_PREFIX + iid + "\n").encode()),
        }
        for iid in ids
    }
    monkeypatch.setattr(lite_env, "BASELINE", pins)
    assert paired.select_cases("lite", rows[::-1]) == rows
    with pytest.raises(ValueError, match="changed dataset"):
        paired.select_cases("lite", [rows[0], rows[1] | {"problem_statement": ids[1]}])
    with pytest.raises(ValueError, match="Missing"):
        paired.select_cases("lite", rows[:1])

    args = SimpleNamespace(
        split="lite",
        runtime=paired.ROOT,
        dataset=tmp_path / "dataset.json",
        resources=tmp_path / "resources.json",
        out=tmp_path / "results",
    )
    cases = {}
    for iid in ids:
        (tmp_path / iid).mkdir()
        cases[iid] = {"project": iid, "image": "sha256:" + "0" * 64}
    paired.save(args.resources, cases)
    paired.save(args.dataset, rows)
    visited = []

    def probe(iid, project, image):
        visited.append(iid)
        if iid == ids[1]:
            raise ValueError("cannot collect tests")
        return {"public_test": "ok"}

    monkeypatch.setattr(lite_env, "preflight", probe)
    monkeypatch.setattr(
        "coding_harness.config.load_config", lambda *a: pytest.fail("model config accessed")
    )
    with pytest.raises(ValueError, match="cannot collect"):
        paired.run_arm(args)
    assert visited == ids
    assert not args.out.exists()


def test_lite_build_metadata_is_part_of_clean_solver_baseline(paired, tmp_path, monkeypatch):
    import lite_env

    iid = "pytest-dev__pytest-7432"
    project = tmp_path / "project"
    source = project / "src/_pytest/__init__.py"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"from ._version import version\n")
    baseline = lite_env.create_snapshot(project, tmp_path / "original")
    monkeypatch.setitem(lite_env.BASELINE, iid, {"source_manifest_sha256": baseline.manifest_hash})
    with pytest.raises(ValueError, match=lite_env.VERSION_FILE):
        lite_env.check_manifest(iid, baseline)
    generated = project / lite_env.VERSION_FILE
    generated.write_bytes(lite_env.version_file(lite_env.CASES[iid]["scm_version"]))
    clean = lite_env.create_snapshot(project, tmp_path / "clean")
    lite_env.check_manifest(iid, clean)
    assert clean.manifest_hash != baseline.manifest_hash
    generated.write_bytes(b"version = 'changed'\n")
    with pytest.raises(ValueError, match=lite_env.VERSION_FILE):
        lite_env.check_manifest(
            iid, lite_env.create_snapshot(project, tmp_path / "changed-version")
        )
    generated.write_bytes(lite_env.version_file(lite_env.CASES[iid]["scm_version"]))
    source.write_bytes(b"# unexpected change\n")
    with pytest.raises(ValueError, match="differs from the frozen baseline"):
        lite_env.check_manifest(iid, lite_env.create_snapshot(project, tmp_path / "changed-code"))


def test_lite_rejects_unverified_input_before_extraction(paired, tmp_path, monkeypatch):
    import lite_env

    iid = "demo__one-1"
    monkeypatch.setattr(lite_env, "CASES", {iid: {"source_tar_sha256": "0" * 64}})
    inputs = tmp_path / "inputs"
    (inputs / iid).mkdir(parents=True)
    (inputs / iid / "source.tar").write_bytes(b"tampered archive")
    out = tmp_path / "output"
    with pytest.raises(ValueError, match="archive hash mismatch"):
        lite_env.prepare(inputs, tmp_path, out)
    assert not (out / "resources.json").exists()


@pytest.fixture
def solver_arms(paired, tmp_path, monkeypatch):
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
    streams = (stream for _ in range(6) for stream in (edit(CREATE), final(), final()))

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
    return options, ids


def test_paired_runner_through_cli_and_patch_bound_score(paired, tmp_path, solver_arms):
    options, ids = solver_arms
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


def test_strategy_evaluation_rechecks_real_cli_arms_and_gates_holdout(
    paired, tmp_path, solver_arms, monkeypatch, capsys
):
    options, ids = solver_arms
    suite = paired.read(paired.SUITE)
    suite["holdout"] = {i.replace("demo", "other"): suite["dev"][i] for i in ids}
    paired.save(paired.SUITE, suite)
    with pytest.raises(ValueError, match="overlap"):
        paired.evaluate([])
    suite["holdout"] = {
        i: {**pin, "issue_sha256": paired.digest(f"Fix {i}".encode())}
        for i, pin in suite["holdout"].items()
    }
    paired.save(paired.SUITE, suite)
    settings = (
        '[pricing]\nmodel="cli-fixture"\ninput_per_million="1"\noutput_per_million="1"\n'
        'source="test"\nvalid_from="2020-01-01"\nvalid_until="2099-12-31"\n'
        + options.config.read_text(encoding="utf-8")
    )
    options.vary = "model.system_prompt_version"
    logs = tmp_path / "logs"

    def run_pair(split):
        options.split = split
        pair = []
        for version in (7, 8):
            options.out = tmp_path / f"{split}-{version}"
            options.config.write_text(settings + f"system_prompt_version={version}\n")
            paired.run_arm(options)
            metadata = paired.read(options.out / "arm.json")
            iid = metadata["controls"]["instances"][0]
            patch = json.loads((options.out / "predictions.jsonl").read_text().splitlines()[0])
            evidence = logs / metadata["label"] / iid
            evidence.mkdir(parents=True)
            paired.save(evidence / "report.json", {iid: {"resolved": version == 8}})
            (evidence / "patch.diff").write_bytes(patch["model_patch"].encode())
            pair.append((options.out, logs))
        return pair

    dev = run_pair("dev")
    assert paired.evaluate(dev)["decision"] == "evaluate_holdout"
    with pytest.raises(ValueError, match="distinct runs"):
        paired.evaluate(dev, dev)
    with pytest.raises(ValueError, match="distinct runs"):
        paired.evaluate([dev[0], dev[0]])
    assert paired.evaluate(dev[::-1], [None])["decision"] == "keep_baseline"
    rows = paired.read(options.dataset)
    for row in rows:
        row["instance_id"] = row["instance_id"].replace("demo", "other")
        row["problem_statement"] = "Fix " + row["instance_id"]
    paired.save(options.dataset, rows)
    paired.save(
        options.resources,
        {i: {"project": "project", "image": report().image_id} for i in suite["holdout"]},
    )
    holdout = run_pair("holdout")
    with pytest.raises(ValueError, match="frozen development"):
        paired.evaluate(dev, holdout[::-1])
    capsys.readouterr()
    argv = ["paired", "evaluate"]
    for split, pair in (("dev", dev), ("holdout", holdout)):
        for folder, source in pair:
            argv.extend(["--" + split, str(folder), str(source)])
    monkeypatch.setattr(sys, "argv", argv)
    paired.main()
    result = json.loads(capsys.readouterr().out)
    assert "private grader sentinel" not in str(result)
    assert result["decision"] == "review_candidate"
    assert result["dev"]["gains"] == ids[:1]
    assert result["holdout"]["candidate"]["tokens_per_resolved"] == 36
    assert result["holdout"]["candidate"]["usd_per_resolved"] == "0.000036"
    assert result["dev"]["candidate"]["pass_rate"] == 0.5

    path = dev[1][0] / "arm.json"
    original = paired.read(path)
    metadata = paired.read(path)
    metadata["controls"]["model"] = "different"
    paired.save(path, metadata)
    with pytest.raises(ValueError, match="Unexpected solver"):
        paired.evaluate(dev)
    paired.save(path, original)
    config = dev[1][0] / "solver.json"
    profile = paired.read(config)
    profile["run"]["max_total_tokens"] += 1
    paired.save(config, profile)
    with pytest.raises(ValueError, match="budget"):
        paired.evaluate(dev)


def test_strategy_controls_isolate_memory_and_preserve_other_settings(paired, solver_arms):
    from coding_harness.config import load_config

    options, _ = solver_arms
    config = load_config(options.config, options.config)
    vary = "model.tool_result_format"
    default, version = paired.strategy_controls(config, vary)
    assert version == "full"
    lean = config.model.model_copy(update={"tool_result_format": "lean"})
    assert paired.strategy_controls(config.model_copy(update={"model": lean}), vary) == (
        default,
        "lean",
    )
    with options.config.open("a", encoding="utf-8") as f:
        f.write(
            '[context]\nstrategy="none"\nmax_input_tokens=2048\n[memory]\nmode="observed_all"\n'
        )
    options.vary = vary
    with pytest.raises(ValueError, match="without memory"):
        paired.run_arm(options)
    assert not options.out.exists()


def test_verified_baseline_reused_across_axes_only_for_one_real_change(
    paired, solver_arms, tmp_path
):
    options, _ = solver_arms
    suite = paired.read(paired.SUITE)
    paired.save(paired.SUITE, {**suite, "holdout": {}})
    initial = options.config.read_text()
    seen = set()

    def arm(name, axis, settings):
        options.vary = "model." + axis
        options.out = tmp_path / name
        options.config.write_text(initial + settings, encoding="utf-8")
        paired.run_arm(options)
        return paired.strategy_arm(options.out, tmp_path / "logs", "dev", seen)

    baseline = arm("baseline", "system_prompt_version", "system_prompt_version=7\n")
    original = (options.out / "arm.json").read_bytes()
    variant = arm(
        "balanced", "tool_result_format", 'system_prompt_version=7\ntool_result_format="balanced"\n'
    )
    strategy, assessment = paired.assess_pair(baseline, variant)
    assert strategy["vary"] == "model.tool_result_format"
    assert strategy["baseline"] == "full" and strategy["candidate"] == "balanced"
    assert assessment["reason"] == "incomplete_evidence"
    assert (tmp_path / "baseline/arm.json").read_bytes() == original
    both = arm("both", "tool_result_format", 'system_prompt_version=8\ntool_result_format="lean"\n')
    with pytest.raises(ValueError, match="one varied setting"):
        paired.assess_pair(baseline, both)


def test_optimizer_mines_live_dev_then_freezes_one_winner_and_rechecks_on_export(
    paired, solver_arms, tmp_path, monkeypatch, capsys
):
    import optimize

    options, ids = solver_arms
    monkeypatch.setattr(paired, "ROOT", options.runtime)
    rows = paired.read(options.dataset)
    held = []
    for row in rows:
        iid = row["instance_id"].replace("demo", "other")
        held.append({**row, "instance_id": iid, "problem_statement": "Fix " + iid})
    suite = paired.read(paired.SUITE)
    suite["holdout"] = {
        r["instance_id"]: {
            "issue_sha256": paired.digest(r["problem_statement"].encode()),
            "base_commit": r["base_commit"],
        }
        for r in held
    }
    paired.save(paired.SUITE, suite)
    paired.save(options.dataset, rows + held)
    resources = paired.read(options.resources)
    resources.update({iid: resources[ids[0]] for iid in suite["holdout"]})
    paired.save(options.resources, resources)
    original = options.config.read_bytes()
    out = tmp_path / "cycle"
    started = []

    def grade(arm, *, python, timeout):
        assert python == Path(sys.executable) and timeout > 0
        started.append((arm.parent.name, arm.name))
        if arm.parent.name == "holdout":
            assert paired.read(out / "selection.json")["winner"] == "candidate-2"
        prediction = json.loads((arm / "predictions.jsonl").read_text().splitlines()[0])
        logs = arm / "logs"
        iid = prediction["instance_id"]
        evidence = logs / prediction["model_name_or_path"] / iid
        evidence.mkdir(parents=True)
        paired.save(evidence / "report.json", {iid: {"resolved": arm.name == "candidate-2"}})
        (evidence / "patch.diff").write_bytes(prediction["model_patch"].encode())
        return logs

    monkeypatch.setattr(optimize.optimizer_grader, "preflight", lambda _: None)
    monkeypatch.setattr(optimize.optimizer_grader, "grade", grade)

    def cli(*argv):
        capsys.readouterr()
        monkeypatch.setattr(sys, "argv", ["optimize", *map(str, argv)])
        optimize.main()
        return json.loads(capsys.readouterr().out)

    run_args = [
        "run",
        "--out",
        out,
        "--config",
        options.config,
        "--dataset",
        options.dataset,
        "--resources",
        options.resources,
        "--grader-python",
        sys.executable,
        "--token-limit",
    ]
    with pytest.raises(SystemExit):
        cli(*run_args, 500000)
    with pytest.raises(SystemExit):
        cli(*run_args, 499999, "--live")
    paired.save(options.resources, {i: resources[i] for i in ids})
    with pytest.raises(SystemExit):
        cli(*run_args, 500000, "--live")
    paired.save(options.resources, resources)
    assert not started and not out.exists()
    result = cli(*run_args, 500000, "--live")
    assert started == [
        ("dev", "baseline"),
        ("dev", "candidate-1"),
        ("dev", "candidate-2"),
        ("holdout", "baseline"),
        ("holdout", "candidate-2"),
    ]
    assert result["decision"] == "review_candidate"
    assert result["dev"]["candidate-2"]["gains"] == ids[:1]
    assert "private grader sentinel" not in str(result)
    assert paired.read(out / "plan.json")["history"] == {"unresolved": 1, "empty": 1}
    rerun = cli(
        "plan",
        "--dev",
        out / "dev/baseline",
        out / "dev/baseline/logs",
        "--config",
        options.config,
        "--out",
        tmp_path / "rerun",
    )
    assert rerun == paired.read(out / "plan.json")
    assert cli("review", out) == result
    assert len(started) == 5
    export = tmp_path / "approved.json"
    cli("review", out, "--export", export)
    assert optimize.profile(export).model.system_prompt_version == 7
    assert options.config.read_bytes() == original
    with pytest.raises(SystemExit):
        cli("review", out, "--export", export)

    saved = paired.read(out / "report.json")
    paired.save(out / "report.json", {**saved, "decision": "keep_baseline"})
    with pytest.raises(SystemExit):
        cli("review", out)
    paired.save(out / "report.json", saved)
    patch = next((out / "holdout/candidate-2/logs").rglob("patch.diff"))
    patch.write_bytes(b"tampered")
    with pytest.raises(SystemExit):
        cli("review", out, "--export", tmp_path / "untrusted.json")
    assert not (tmp_path / "untrusted.json").exists() and len(started) == 5


def test_optimizer_stops_before_the_next_task_on_missing_receipts(
    paired, solver_arms, tmp_path, monkeypatch
):
    options, ids = solver_arms
    original = paired.subprocess.run

    def lose_receipt(argv, *, stdout, **kwargs):
        import io

        output = io.BytesIO()
        original(argv, stdout=output, **kwargs)
        summary = json.loads(output.getvalue())
        summary["model_requests"] = []
        summary["run"]["model_turns"] = 0
        stdout.write(json.dumps(summary).encode())

    monkeypatch.setattr(paired.subprocess, "run", lose_receipt)
    paired.run_arm(options, stop_on_unknown_usage=True)
    info = paired.read(options.out / ids[0] / "attempt.json")
    assert not info["complete_usage"]
    assert not (options.out / ids[1]).exists()
    assert paired.score(options.out, tmp_path / "logs")["outcomes"][ids[1]] == "not_recorded"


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


def test_strip_test_diffs_filters_test_files_and_keeps_production_hunks(paired):
    unified = (
        "--- a/sphinx/ext/autodoc/__init__.py\n"
        "+++ b/sphinx/ext/autodoc/__init__.py\n"
        "@@ -1,3 +1,3 @@\n"
        " header\n"
        "---- old separator line\n"
        "+--- new separator line\n"
        " footer\n"
        "--- /dev/null\n"
        "+++ b/tests/roots/test-ext-autodoc/target/empty_all.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+__all__ = []\n"
        "+def f(): pass\n"
        "--- a/pylint/testutils/checker.py\n"
        "+++ b/pylint/testutils/checker.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
        "--- a/testing/code/test_excinfo.py\n"
        "+++ b/testing/code/test_excinfo.py\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n"
    )
    filtered, excluded = paired.strip_test_diffs(unified)
    assert excluded == [
        "tests/roots/test-ext-autodoc/target/empty_all.py",
        "testing/code/test_excinfo.py",
    ]
    assert "sphinx/ext/autodoc/__init__.py" in filtered
    assert "pylint/testutils/checker.py" in filtered
    assert "---- old separator line" in filtered
    assert "empty_all.py" not in filtered
    assert "test_excinfo.py" not in filtered

    git_patch = (
        "diff --git a/test_zz_repro.py b/test_zz_repro.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/test_zz_repro.py\n"
        "@@ -0,0 +1 @@\n"
        "+assert True\n"
        "diff --git a/src/app.py b/src/app.py\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1 +1 @@\n"
        "-1\n"
        "+2\n"
    )
    filtered_git, excluded_git = paired.strip_test_diffs(git_patch)
    assert excluded_git == ["test_zz_repro.py"]
    assert "src/app.py" in filtered_git and "test_zz_repro.py" not in filtered_git


def test_production_only_prompt_mode_avoids_test_file_instruction(paired):
    row = {"instance_id": "demo__one-1", "problem_statement": "Fix bug\n"}
    baseline = paired.task_text("lite", row)
    prod = paired.task_text("lite", row, prompt_mode="production-only")
    assert "make the changes needed for testing" in baseline
    assert "do not leave new or modified test files" in prod
    assert prod.endswith("Fix bug\n")
