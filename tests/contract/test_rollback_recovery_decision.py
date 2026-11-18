"""Record bounded observations of interrupted rollback without rewriting the journal."""

import asyncio
import json
import sys
from contextlib import closing

import pytest
from test_rollback_execution import _CRASH, inspect_rollback, prepared
from typer.testing import CliRunner

from coding_harness.applying.native import lock_project
from coding_harness.applying.rollback_execute import settle_rollback_after_exit
from coding_harness.applying.rollback_recovery import inspect_rollback_recovery
from coding_harness.applying.rollback_recovery_decision import (
    read_rollback_decision,
    record_rollback_decision,
)
from coding_harness.cli.main import app
from coding_harness.contracts.rollback_recovery import RollbackRecoveryChoice
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.state.apply import ApplyOperationRejected
from coding_harness.state.rollback_recovery_decision import RollbackRecoveryDecisionRejected
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux real rollback crash windows"),
]


async def crash_rollback(tmp_path, inverse, boundary):
    original = {} if inverse == "delete" else {"data": b"old\n"}
    proposed = {} if inverse == "create" else {"data": b"new\n"}
    state, run, project, _, rollback = await prepared(
        tmp_path, original=original, proposed=proposed
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", _CRASH, str(state), rollback.rollback_id, boundary
    )
    try:
        assert await asyncio.wait_for(process.wait(), 15) == 91
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    settle_rollback_after_exit(state, rollback.rollback_id)
    return state, run, project, rollback


def snapshot(project):
    return {
        file.relative_to(project): (file.stat().st_ino, file.read_bytes())
        for file in project.rglob("*")
        if file.is_file()
    }


@pytest.mark.parametrize("inverse", ["create", "update", "delete"])
@pytest.mark.parametrize("boundary", ["before", "after"])
async def test_accepts_only_the_observed_choice_and_preserves_unknown_history(
    tmp_path, inverse, boundary
):
    state, run, project, rollback = await crash_rollback(tmp_path, inverse, boundary)
    key = rollback.rollback_id
    before = inspect_rollback(state, key)
    files = snapshot(project)
    review = inspect_rollback_recovery(state, key, project)
    assert review.pending_decision is not None and read_rollback_decision(state, key) is None
    want, wrong = RollbackRecoveryChoice.ACCEPT_BEFORE, RollbackRecoveryChoice.ACCEPT_RESTORED
    if boundary == "after":
        want, wrong = wrong, want
    with pytest.raises(RollbackRecoveryDecisionRejected, match="CHOICE_NOT_SUPPORTED"):
        record_rollback_decision(state, key, project, review.decision_evidence_hash, wrong)
    decision = record_rollback_decision(state, key, project, review.decision_evidence_hash, want)
    assert decision.entry == review.pending_decision
    assert not decision.continuation_authorized and decision.files_written == 0
    assert decision == record_rollback_decision(
        state, key, project, review.decision_evidence_hash, want
    )
    assert decision == read_rollback_decision(state, key)
    assert inspect_rollback(state, key) == before and before.files_written is None
    assert snapshot(project) == files
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        audit = [e for e in store.events(run.run_id) if e.kind == "rollback.recovery_decided"]
        assert len(audit) == 1 and audit[0].payload == decision.model_dump(mode="json")


async def test_decision_refuses_a_stale_observation_and_changed_target(tmp_path):
    state, _, project, rollback = await crash_rollback(tmp_path, "update", "before")
    key = rollback.rollback_id
    review = inspect_rollback_recovery(state, key, project)
    (project / "data").write_bytes(b"local user change\n")
    with pytest.raises(RollbackRecoveryDecisionRejected, match="EVIDENCE_CHANGED"):
        record_rollback_decision(
            state, key, project, review.decision_evidence_hash, RollbackRecoveryChoice.ACCEPT_BEFORE
        )
    observed = inspect_rollback_recovery(state, key, project)
    with pytest.raises(RollbackRecoveryDecisionRejected, match="CHOICE_NOT_SUPPORTED"):
        record_rollback_decision(
            state,
            key,
            project,
            observed.decision_evidence_hash,
            RollbackRecoveryChoice.ACCEPT_BEFORE,
        )
    assert read_rollback_decision(state, key) is None
    assert (project / "data").read_bytes() == b"local user change\n"


async def test_cli_registers_a_decision_and_inspects_it_without_a_project(tmp_path):
    state, _, project, rollback = await crash_rollback(tmp_path, "update", "after")
    cli = CliRunner()
    prefix = ["--state-dir", str(state)]
    key = rollback.rollback_id
    history = inspect_rollback(state, key)
    versions = snapshot(project)
    review = await asyncio.to_thread(
        cli.invoke,
        app,
        [*prefix, "review-rollback-recovery", key, "--project", str(project), "--json"],
    )
    assert review.exit_code == 6, review.output
    digest = json.loads(review.output)["decision_evidence_hash"]
    arguments = [
        *prefix,
        "record-rollback-recovery",
        key,
        "--project",
        str(project),
        "--decision-evidence-hash",
        digest,
        "--choice",
        "accept-restored",
        "--json",
    ]
    result = await asyncio.to_thread(cli.invoke, app, arguments)
    assert result.exit_code == 0, result.output
    decision = json.loads(result.output)
    assert decision["choice"] == "accept-restored" and decision["files_written"] == 0
    assert inspect_rollback(state, key) == history and snapshot(project) == versions
    project.rename(tmp_path / "moved project")
    inspected = await asyncio.to_thread(
        cli.invoke, app, [*prefix, "inspect-rollback-recovery-decision", key, "--json"]
    )
    assert inspected.exit_code == 0 and json.loads(inspected.output) == decision


async def test_registration_respects_the_project_writer_lock(tmp_path):
    state, _, project, rollback = await crash_rollback(tmp_path, "update", "before")
    key = rollback.rollback_id
    evidence = inspect_rollback_recovery(state, key, project).decision_evidence_hash
    with EvaluationDirectory(project) as directory:
        assert directory.descriptor is not None
        lock_project(directory.descriptor)
        with pytest.raises(ApplyOperationRejected, match="APPLY_PROJECT_CONTROLLER_ACTIVE"):
            record_rollback_decision(
                state, key, project, evidence, RollbackRecoveryChoice.ACCEPT_BEFORE
            )
    assert read_rollback_decision(state, key) is None
