"""Synthetic registrations and fake Docker/XML only; never calls a real model or target code."""

import asyncio
import json
import os
import shutil
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from test_docker_grader import GradingDocker
from test_docker_runner import report
from test_docker_workspace import VolumeDocker
from typer.testing import CliRunner

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.cli.main import app
from coding_harness.config import Config
from coding_harness.contracts.registry import TrialReference
from coding_harness.contracts.reporting import EvaluationPlan, TrialSlot
from coding_harness.contracts.types import (
    Budget,
    RunStatus,
    StopReason,
    TextDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.evaluation.catalog import load_fixture
from coding_harness.evaluation.docker_grader import DockerGrader
from coding_harness.evaluation.registry import prepare_registration
from coding_harness.evaluation.reporting import summarize_registered_plan
from coding_harness.evaluation.sources import load_agent_candidate
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.trials import RegistryRejected, TrialRegistry

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot adapter"),
]
FIXTURES = Path(__file__).resolve().parents[2] / "evals/local10"


def setup(tmp_path, monkeypatch, repetitions=3):
    bundle = load_fixture(FIXTURES / "F01", "F01")
    image = bundle.manifest.image_ref
    monkeypatch.setattr("test_docker_runner.IMAGE", image)
    config = Config.model_validate({"sandbox": {"image": image}})
    original = {f.entry.path: f for f in bundle.original.files}
    turns = [
        _tool(
            "edit_file",
            {
                "path": f.entry.path,
                "operation": "update",
                "expected_hash": original[f.entry.path].entry.content_hash,
                "content": f.data.decode(),
            },
        )
        for f in bundle.reference.files
        if f.data != original[f.entry.path].data
    ]
    turns += [
        [
            TextDelta(text="Synthetic candidate; not independently graded."),
            TurnCompleted(stop_reason=StopReason.END),
        ]
    ]
    script = ScriptDefinition(turns=turns)
    task = "SYNTHETIC registered task"
    slots = [
        TrialSlot(
            trial_id=f"F01-{i}",
            fixture_id="F01",
            fixture_version=bundle.manifest.version,
            fixture_manifest_hash=content_hash(bundle.manifest.model_dump_json()),
            repetition=i,
            expected_model_config_hash=content_hash(f"scripted:{script.digest}:{config.revision}"),
            expected_config_revision=config.revision,
            expected_budget_hash=content_hash(config.run.model_dump_json()),
            expected_task_hash=content_hash(task),
            expected_policy_revision=config.policy_revision,
            expected_agent_image_id=image,
        )
        for i in range(1, repetitions + 1)
    ]
    plan = EvaluationPlan(
        plan_id="registered-test",
        declared_harness_commit="a" * 40,
        declared_prompt_hash=content_hash("externally-declared"),
        declared_parameter_hash=content_hash("externally-declared-params"),
        trials=slots,
    )
    state = tmp_path / "state"
    store = SQLiteStore(state / "state.sqlite3")
    registry = TrialRegistry(store)
    record = registry.register(prepare_registration(plan, FIXTURES))
    project = tmp_path / "project"
    shutil.copytree(FIXTURES / "F01/agent_visible", project)
    return store, registry, record, state, bundle, config, script, task, project


def allocate(registry, record, *, trial=1, **changes):
    slot = record.plan.trials[trial - 1]
    args = dict(
        task="SYNTHETIC registered task",
        budget=Budget(),
        model_hash=slot.expected_model_config_hash,
        project_id=content_hash("project"),
        policy_revision=slot.expected_policy_revision,
        image_id=slot.expected_agent_image_id,
        config_revision=slot.expected_config_revision,
    )
    args.update(changes)
    return registry.allocate_agent(
        TrialReference(plan_id=record.plan.plan_id, trial_id=slot.trial_id), **args
    )


def test_registration_fixes_denominator_is_idempotent_and_never_executes(tmp_path, monkeypatch):
    store, registry, record, state, _, _, _, _, _ = setup(tmp_path, monkeypatch)
    try:
        later = record.model_copy(
            update={"registered_at": record.registered_at + timedelta(seconds=10)}
        )
        assert registry.register(later) == record
        assert store.db.execute("SELECT COUNT(*) FROM evaluation_events").fetchone()[0] == 1
        assert registry.bindings(record.plan.plan_id) == []
        result = summarize_registered_plan(record.plan.plan_id, FIXTURES, state)
        assert result.summary.planned == 3 and result.summary.outcomes == {"NOT_RUN": 3}
        assert result.plan_provenance == "REGISTERED_IN_LOCAL_STATE"
        assert result.registry.registered_record_hash == record.record_hash
        assert result.registry.declarations == "EXTERNAL_DECLARATION_NOT_ATTESTED"
        assert result.usage.cost_usd_total is None
        assert store.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        changed = record.plan.model_copy(update={"trials": record.plan.trials[:-1]})
        with pytest.raises(RegistryRejected, match="IMMUTABLE"):
            registry.register(prepare_registration(changed, FIXTURES))
    finally:
        store.close()


@pytest.mark.parametrize(
    "change", ["model_hash", "task", "budget", "policy_revision", "image_id", "config_revision"]
)
def test_wrong_allocation_configuration_has_no_partial_run_or_session(
    tmp_path, monkeypatch, change
):
    store, registry, record, *_ = setup(tmp_path, monkeypatch)
    try:
        value = Budget(max_tool_calls=1) if change == "budget" else "wrong"
        with pytest.raises(RegistryRejected, match="MISMATCH"):
            allocate(registry, record, **{change: value})
        for table in ["sessions", "runs", "messages", "evaluation_bindings"]:
            assert store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert registry.bindings(record.plan.plan_id) == []
    finally:
        store.close()


def test_two_connections_allocate_once_and_repetitions_have_fresh_sessions(tmp_path, monkeypatch):
    store, registry, record, state, *_ = setup(tmp_path, monkeypatch)
    other = SQLiteStore(state / "state.sqlite3")
    try:
        run = allocate(registry, record)
        with pytest.raises(RegistryRejected, match="ALREADY_ALLOCATED"):
            allocate(TrialRegistry(other), record)
        second = allocate(TrialRegistry(other), record, trial=2)
        assert run.session_id != second.session_id and run.run_id != second.run_id
        assert len(registry.bindings(record.plan.plan_id)) == 2
        assert [m.role for m in store.messages(run.run_id)] == ["user"]
        assert store.attempts(run.run_id) == [] and store.model_requests(run.run_id) == []
        result = summarize_registered_plan(record.plan.plan_id, FIXTURES, state)
        assert result.summary.outcomes == {"INCOMPLETE": 2, "NOT_RUN": 1}
    finally:
        other.close()
        store.close()


@pytest.mark.parametrize("failure", ["registration", "allocation", "run_event"])
def test_failed_audit_rolls_back_entire_registration_or_allocation(tmp_path, monkeypatch, failure):
    store, registry, record, *_ = setup(tmp_path, monkeypatch)
    try:

        def fail(*args, **kwargs):
            raise OSError("synthetic audit failure")

        if failure == "run_event":
            monkeypatch.setattr(store, "_event", fail)
        else:
            monkeypatch.setattr(registry, "_event", fail)
        if failure == "registration":
            new = record.model_copy(
                update={"plan": record.plan.model_copy(update={"plan_id": "another"})}
            )
            new = new.model_copy(update={"plan_hash": content_hash(new.plan.model_dump_json())})
            with pytest.raises(OSError):
                registry.register(new)
            assert store.db.execute("SELECT COUNT(*) FROM evaluation_plans").fetchone()[0] == 1
        else:
            with pytest.raises(OSError):
                allocate(registry, record)
        for table in ["sessions", "runs", "messages", "evaluation_bindings"]:
            assert store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    finally:
        store.close()


@pytest.mark.parametrize(
    "tamper",
    [
        "record",
        "missing_binding",
        "binding_identity",
        "run",
        "run_anchor",
        "allocation_event",
        "history_gap",
    ],
)
def test_registry_or_run_evidence_changes_refuse_registered_report(tmp_path, monkeypatch, tamper):
    store, registry, record, state, *_ = setup(tmp_path, monkeypatch)
    try:
        run = allocate(registry, record)
        if tamper == "record":
            modified = record.model_copy(update={"package_version": "tampered"})
            store.db.execute("UPDATE evaluation_plans SET data=?", (modified.model_dump_json(),))
        elif tamper == "missing_binding":
            store.db.execute("DELETE FROM evaluation_bindings")
        elif tamper == "binding_identity":
            binding = registry.bindings(record.plan.plan_id)[0]
            store.db.execute(
                "UPDATE evaluation_bindings SET data=?",
                (binding.model_copy(update={"run_id": "run_" + "0" * 32}).model_dump_json(),),
            )
        elif tamper == "run":
            store._save_run(run.model_copy(update={"task_text": "replacement"}))
        elif tamper == "run_anchor":
            store.db.execute("DELETE FROM events WHERE run_id=? AND seq=2", (run.run_id,))
        elif tamper == "allocation_event":
            store.db.execute("UPDATE evaluation_events SET data='{}' WHERE seq=2")
        else:
            store.db.execute("UPDATE evaluation_events SET seq=4 WHERE seq=2")
        with pytest.raises(RegistryRejected):
            summarize_registered_plan(record.plan.plan_id, FIXTURES, state)
    finally:
        store.close()


def test_cli_register_status_and_report_are_offline_and_readonly_after_registration(
    tmp_path, monkeypatch
):
    store, _, record, state, *_ = setup(tmp_path, monkeypatch)
    store.close()
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    (plan_dir / "plan.json").write_text(record.plan.model_dump_json())
    monkeypatch.setattr("coding_harness.cli.main.doctor", lambda _: pytest.fail("No Docker"))
    monkeypatch.setattr(
        "coding_harness.cli.main.Options.config", lambda _: pytest.fail("No env or config")
    )
    runner = CliRunner()
    prefix = ["--state-dir", str(state), "eval"]
    registered = runner.invoke(
        app,
        [*prefix, "register", "--plan-dir", str(plan_dir), "--fixtures", str(FIXTURES), "--json"],
    )
    assert registered.exit_code == 0, registered.output
    assert json.loads(registered.stdout)["runs_started"] == 0
    before = (state / "state.sqlite3").read_bytes()
    status = runner.invoke(app, [*prefix, "trials", record.plan.plan_id, "--json"])
    assert status.exit_code == 0, status.output
    report_result = runner.invoke(
        app,
        [
            *prefix,
            "report",
            "--registered-plan",
            record.plan.plan_id,
            "--fixtures",
            str(FIXTURES),
            "--json",
        ],
    )
    assert report_result.exit_code == 0, report_result.output
    assert json.loads(report_result.stdout)["summary"]["planned"] == 3
    assert (state / "state.sqlite3").read_bytes() == before


async def test_registered_agent_and_grader_use_fresh_workspaces_and_retained_denominator(
    tmp_path, monkeypatch
):
    store, registry, record, state, bundle, config, script, task, project = setup(
        tmp_path, monkeypatch
    )
    original = {
        str(p.relative_to(project)): p.read_bytes() for p in project.rglob("*") if p.is_file()
    }
    reference = TrialReference(plan_id=record.plan.plan_id, trial_id="F01-1")
    docker_report = report().model_copy(update={"image_reference": bundle.manifest.image_ref})
    client = VolumeDocker("unbound")
    try:
        application, run, _ = build_docker_run(
            state,
            config,
            script,
            project,
            task,
            lambda _: None,
            store,
            docker_report,
            client=client,
            trial=reference,
        )
        completed = await application.execute(run.run_id)
        assert completed.run.status == RunStatus.COMPLETED
        candidate, source = load_agent_candidate(bundle, state, store, run.run_id)
        grader_client = GradingDocker(bundle)
        grade = await DockerGrader(
            state, config.sandbox, docker_report, store, client=grader_client, trial=reference
        ).evaluate(bundle, candidate, "candidate", source=source)
        assert grade.status == "PASSED"  # Synthetic XML, not a real Docker/model score.
        calls = list(grader_client.calls)
        with pytest.raises(RegistryRejected, match="ALREADY_ALLOCATED"):
            await DockerGrader(
                state, config.sandbox, docker_report, store, client=grader_client, trial=reference
            ).evaluate(bundle, candidate, "candidate", source=source)
        assert grader_client.calls == calls
        reference2 = reference.model_copy(update={"trial_id": "F01-2"})
        application2, run2, _ = build_docker_run(
            state,
            config,
            script,
            project,
            task,
            lambda _: None,
            store,
            docker_report,
            client=VolumeDocker("unbound"),
            trial=reference2,
        )
        assert [m.role for m in store.messages(run2.run_id)] == ["user"]
        assert (await application2.execute(run2.run_id)).run.status == RunStatus.COMPLETED
        candidate2, _ = load_agent_candidate(bundle, state, store, run2.run_id)
        assert candidate2.review.final_manifest_hash == candidate.review.final_manifest_hash
        assert run.session_id != run2.session_id
        bindings = registry.bindings(record.plan.plan_id)
        assert len({b.session_id for b in bindings}) == 3 and len({b.run_id for b in bindings}) == 3
        assert {
            str(p.relative_to(project)): p.read_bytes() for p in project.rglob("*") if p.is_file()
        } == original
        result = summarize_registered_plan(record.plan.plan_id, FIXTURES, state)
        assert result.summary.planned == 3 and result.summary.passed == 1
        assert result.summary.outcomes == {"NOT_RUN": 1, "NOT_GRADED": 1, "PASSED": 1}
        assert result.registry.allocated_agents == 2 and result.registry.allocated_graders == 1
        assert result.registry.registered_plan_hash == record.plan_hash
        assert (
            result.plan_hash != record.plan_hash
        )  # The report also hashes the immutable bindings.
        assert not any("reference" in p for p in client.volume)
        assert store.read_run(grade.run_id).session_id != run.session_id
    finally:
        store.close()


async def test_wrong_imported_baseline_stops_before_model_and_cannot_reallocate_slot(
    tmp_path, monkeypatch
):
    store, registry, record, state, bundle, config, script, task, project = setup(
        tmp_path, monkeypatch
    )
    reference = TrialReference(plan_id=record.plan.plan_id, trial_id="F01-1")
    next(project.glob("*.py")).write_text("raise RuntimeError('must not import')\n")
    try:
        application, run, _ = build_docker_run(
            state,
            config,
            script,
            project,
            task,
            lambda _: None,
            store,
            report().model_copy(update={"image_reference": bundle.manifest.image_ref}),
            client=VolumeDocker("unbound"),
            trial=reference,
        )
        outcome = await application.execute(run.run_id)
        assert (
            outcome.run.status == RunStatus.FAILED
            and outcome.run.error.code == "TRIAL_BASELINE_MISMATCH"
        )
        assert outcome.run.model_turns == 0 and store.attempts(run.run_id) == []
        with pytest.raises(RegistryRejected, match="ALREADY_ALLOCATED"):
            allocate(registry, record)
        assert summarize_registered_plan(record.plan.plan_id, FIXTURES, state).summary.outcomes == {
            "INFRA_ERROR": 1,
            "NOT_RUN": 2,
        }
    finally:
        store.close()


def test_cli_registered_script_execution_and_duplicate_selection(tmp_path, monkeypatch):
    store, _, record, state, bundle, config, script, task, project = setup(tmp_path, monkeypatch)
    store.close()
    monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: config)
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor",
        lambda _: {
            "docker": report()
            .model_copy(update={"image_reference": bundle.manifest.image_ref})
            .model_dump()
        },
    )
    client = VolumeDocker("unbound")
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: client)
    script_file = tmp_path / "script.json"
    script_file.write_text(script.model_dump_json())
    args = [
        "--state-dir",
        str(state),
        "run",
        "--project",
        str(project),
        "--task",
        task,
        "--script",
        str(script_file),
        "--registered-plan",
        record.plan.plan_id,
        "--trial-id",
        "F01-1",
        "--json",
    ]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    calls = list(client.calls)
    duplicate = CliRunner().invoke(app, args)
    assert duplicate.exit_code == 2 and client.calls == calls
    assert json.loads(duplicate.stdout)["error_code"] == "TRIAL_SLOT_ALREADY_ALLOCATED"


def test_cli_registered_grading_allocates_the_actual_backend_and_source(tmp_path, monkeypatch):
    store, registry, record, state, bundle, config, script, task, project = setup(
        tmp_path, monkeypatch
    )
    reference = TrialReference(plan_id=record.plan.plan_id, trial_id="F01-1")
    docker_report = report().model_copy(update={"image_reference": bundle.manifest.image_ref})
    try:
        application, run, _ = build_docker_run(
            state,
            config,
            script,
            project,
            task,
            lambda _: None,
            store,
            docker_report,
            client=VolumeDocker("unbound"),
            trial=reference,
        )
        assert asyncio.run(application.execute(run.run_id)).run.status == RunStatus.COMPLETED
        monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: config)
        monkeypatch.setattr(
            "coding_harness.cli.main.doctor", lambda _: {"docker": docker_report.model_dump()}
        )
        monkeypatch.setattr(
            "coding_harness.cli.main.DockerGrader",
            lambda *args, **kwargs: DockerGrader(*args, client=GradingDocker(bundle), **kwargs),
        )
        result = CliRunner().invoke(
            app,
            [
                "--state-dir",
                str(state),
                "eval",
                "grade-candidate",
                run.run_id,
                "--fixtures",
                str(FIXTURES),
                "--fixture",
                "F01",
                "--registered-plan",
                reference.plan_id,
                "--trial-id",
                reference.trial_id,
                "--json",
            ],
        )
        assert result.exit_code == 0, (result.output, result.exception)
        assert len(registry.bindings(record.plan.plan_id)) == 2
        assert json.loads(result.stdout)["grading"]["model_requests"] == 0
        assert summarize_registered_plan(reference.plan_id, FIXTURES, state).summary.passed == 1
    finally:
        store.close()


@pytest.mark.parametrize("invalid", ["bound", "fixture_hash"])
def test_bound_plan_and_bad_fixture_registration_create_no_state(tmp_path, monkeypatch, invalid):
    store, _, record, _, _, _, _, _, _ = setup(tmp_path, monkeypatch)
    store.close()
    plan_dir = tmp_path / "bound-plan"
    plan_dir.mkdir()
    bound = record.plan.model_copy(
        update={
            "trials": [record.plan.trials[0].model_copy(update={"agent_run_id": "run_" + "0" * 32})]
        }
    )
    if invalid == "fixture_hash":
        bound = record.plan.model_copy(
            update={
                "trials": [
                    record.plan.trials[0].model_copy(update={"fixture_manifest_hash": "0" * 64})
                ]
            }
        )
    (plan_dir / "plan.json").write_text(bound.model_dump_json())
    absent = tmp_path / "absent"
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(absent),
            "eval",
            "register",
            "--plan-dir",
            str(plan_dir),
            "--fixtures",
            str(FIXTURES),
            "--json",
        ],
    )
    assert result.exit_code == 2 and not absent.exists()


def test_grader_cannot_bind_an_unallocated_or_different_agent(tmp_path, monkeypatch):
    store, registry, record, *_ = setup(tmp_path, monkeypatch)
    reference = TrialReference(plan_id=record.plan.plan_id, trial_id="F01-1")
    try:
        args = dict(
            agent_run_id="run_" + "0" * 32,
            task="Synthetic grade",
            budget=Budget(),
            model_hash=content_hash("grader"),
            project_id=content_hash("baseline"),
        )
        with pytest.raises(RegistryRejected, match="SOURCE_BINDING_MISSING"):
            registry.allocate_grader(reference, **args)
        allocate(registry, record)
        with pytest.raises(RegistryRejected, match="SOURCE_BINDING_MISSING"):
            registry.allocate_grader(reference, **args)
        assert len(registry.bindings(record.plan.plan_id)) == 1
        assert store.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    finally:
        store.close()


def test_registered_run_preflight_does_not_allocate_slot_or_resolve_credentials(
    tmp_path, monkeypatch
):
    store, registry, record, state, _, config, _, task, project = setup(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: config)
        monkeypatch.setattr(
            "coding_harness.cli.main.doctor",
            lambda _: {
                "docker": report()
                .model_copy(update={"status": "BLOCKED_ENVIRONMENT", "memory_limit": False})
                .model_dump()
            },
        )
        monkeypatch.setattr(
            "coding_harness.bootstrap.resolve_model",
            lambda _: pytest.fail("No credentials before preflight"),
        )
        result = CliRunner().invoke(
            app,
            [
                "--state-dir",
                str(state),
                "run",
                "--project",
                str(project),
                "--task",
                task,
                "--registered-plan",
                record.plan.plan_id,
                "--trial-id",
                "F01-1",
                "--json",
            ],
        )
        assert result.exit_code == 4 and registry.bindings(record.plan.plan_id) == []
        assert store.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        store.close()


def test_registration_uses_storage_timestamp_and_clock_rollback_blocks_allocation(
    tmp_path, monkeypatch
):
    store, registry, record, *_ = setup(tmp_path, monkeypatch)
    try:
        prepared = prepare_registration(
            record.plan.model_copy(update={"plan_id": "timestamped"}), FIXTURES
        )
        past = prepared.registered_at - timedelta(days=10)
        saved = registry.register(prepared.model_copy(update={"registered_at": past}))
        assert saved.registered_at > past
        monkeypatch.setattr(
            "coding_harness.state.trials.utc_now",
            lambda: record.registered_at - timedelta(seconds=1),
        )
        with pytest.raises(RegistryRejected, match="CLOCK_BEFORE_REGISTRATION"):
            allocate(registry, record)
        assert registry.bindings(record.plan.plan_id) == []
    finally:
        store.close()


def test_schema_four_migration_failure_is_atomic_and_readonly_queries_do_not_upgrade(
    tmp_path, monkeypatch
):
    store, _, record, state, *_ = setup(tmp_path, monkeypatch)
    store.db.execute("DROP TABLE evaluation_bindings")
    store.db.execute("DROP TABLE evaluation_events")
    store.db.execute("DROP TABLE evaluation_plans")
    store.db.execute("DROP TABLE rollback_events")
    store.db.execute("DROP TABLE rollback_operations")
    store.db.execute("DROP TABLE apply_events")
    store.db.execute("DROP TABLE apply_operations")
    store.db.execute("DELETE FROM schema_migrations WHERE version>=5")
    store.close()
    reader = SQLiteStore.read_only(state / "state.sqlite3")
    with pytest.raises(RegistryRejected, match="SCHEMA_REQUIRED"):
        TrialRegistry(reader)
    reader.close()
    original = SQLiteStore._apply_migration

    def fail(self, version):
        original(self, version)
        if version == 5:
            raise sqlite3.OperationalError("synthetic registry migration failure")

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStore, "_apply_migration", fail)
        with pytest.raises(sqlite3.OperationalError):
            SQLiteStore(state / "state.sqlite3")
    with sqlite3.connect(state / "state.sqlite3") as db:
        assert db.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 4
        assert (
            db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'evaluation_%'").fetchall()
            == []
        )
    upgraded = SQLiteStore(state / "state.sqlite3")
    assert upgraded.db.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 7
    upgraded.close()
