"""Grader orchestration with fake Docker/XML evidence; never executes fixture modules."""

import json
import os
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from test_docker_runner import IMAGE, report
from test_docker_workspace import VolumeDocker

from coding_harness.config import SandboxConfig
from coding_harness.contracts.types import RunStatus
from coding_harness.evaluation.candidates import CandidateRejected
from coding_harness.evaluation.catalog import load_fixture
from coding_harness.evaluation.docker_grader import DockerGrader
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.docker_plan import SandboxUnavailable

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        os.open not in os.supports_dir_fd, reason="Grader snapshot adapter needs POSIX"
    ),
]
ROOT = Path(__file__).resolve().parents[2] / "evals" / "local10" / "F01"


def bundle():
    fixture = load_fixture(ROOT, "F01")
    return replace(fixture, manifest=fixture.manifest.model_copy(update={"image_ref": IMAGE}))


class GradingDocker(VolumeDocker):
    def __init__(
        self, fixture, *, failed=False, missing=False, tamper=False, hang=False, cancel=None
    ):
        super().__init__("unbound")
        self.fixture, self.failed = fixture, failed
        self.missing, self.tamper = missing, tamper
        self.hang_command, self.cancel_callback = hang, cancel
        self.grade_commands = []

    async def call(self, arguments, **kwargs):
        if arguments[0] == "start" and self.command[:1] == ["env"]:
            self.calls.append(arguments)
            self.grade_commands.append(self.command)
            self.status, self.exit_code = "running", 1 if self.failed else 0
            if self.cancel_callback:
                self.cancel_callback(self.run_id)
            if self.hang_command:
                await self.stop_event.wait()
                return DockerOutput(0, b"stopped", b"")
            self.status = "exited"
            xml = "<testsuites><testsuite>"
            for node_id in self.fixture.manifest.fail_to_pass + self.fixture.manifest.pass_to_pass:
                path, name = node_id.split("::")
                outcome = (
                    "<failure>synthetic assertion</failure>"
                    if (self.failed and node_id in self.fixture.manifest.fail_to_pass)
                    else ""
                )
                xml += f'<testcase classname="{path[:-3].replace("/", ".")}" name="{name}">'
                xml += outcome + "</testcase>"
            xml += "</testsuite></testsuites>"
            if not self.missing:
                self.volume["grader/results.xml"] = xml.encode()
            if self.tamper:
                self.volume["grader/test_case.py"] += b"\n# untrusted runtime modification\n"
            return DockerOutput(self.exit_code, b"synthetic stdout is not a grading decision", b"")
        return await super().call(arguments, **kwargs)


def backend(fixture, store, tmp_path, client):
    return DockerGrader(
        tmp_path / "control",
        SandboxConfig(image=IMAGE),
        report().model_copy(update={"image_reference": IMAGE}),
        store,
        client=client,
    )


@pytest.mark.parametrize("failed", [False, True])
async def test_grade_uses_fresh_candidate_and_trusted_tests_with_realistic_lifecycle(
    store,
    tmp_path,
    failed,
):
    fixture = bundle()
    client = GradingDocker(fixture, failed=failed)
    result = await backend(fixture, store, tmp_path, client).evaluate(
        fixture,
        fixture.original if failed else fixture.reference,
        "original" if failed else "reference",
    )
    assert result.status == ("FAILED_TESTS" if failed else "PASSED")
    assert len(result.tests) == 2 and result.model_requests == 0
    assert store.read_run(result.run_id).status == RunStatus.COMPLETED
    assert store.read_run(result.run_id).model_turns == 0
    assert store.read_run(result.run_id).tool_calls == 1
    assert json.loads(store.read_run(result.run_id).final_output)["status"] == result.status
    assert len(client.grade_commands) == 1
    argv = client.grade_commands[0]
    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1" in argv
    assert "--noconftest" in argv and "--junitxml=grader/results.xml" in argv
    assert not any("reference" in path for path in client.volume)
    assert client.volume["grader/test_case.py"] == fixture.grader_files[0].data
    assert (ROOT / "agent_visible/pagination.py").read_bytes() == next(
        f.data for f in fixture.original.files if f.entry.path == "pagination.py"
    )


@pytest.mark.parametrize(
    "flags,expected,code",
    [
        ({"missing": True}, "INFRA_ERROR", "GRADING_REPORT_MISSING"),
        ({"tamper": True}, "INVALID_CHANGESET", "GRADING_TEST_FILES_MODIFIED"),
    ],
)
async def test_missing_report_or_modified_trusted_test_cannot_pass(
    store,
    tmp_path,
    flags,
    expected,
    code,
):
    fixture = bundle()
    result = await backend(fixture, store, tmp_path, GradingDocker(fixture, **flags)).evaluate(
        fixture,
        fixture.reference,
        "reference",
    )
    assert result.status == expected and result.error_code == code


async def test_timeout_is_confirmed_before_returning_a_timeout_result(store, tmp_path):
    fixture = bundle()
    fixture = replace(
        fixture, manifest=fixture.manifest.model_copy(update={"grader_timeout_seconds": 1})
    )
    client = GradingDocker(fixture, hang=True)
    result = await backend(fixture, store, tmp_path, client).evaluate(
        fixture,
        fixture.reference,
        "reference",
    )
    assert result.status == "TIMEOUT" and result.error_code == "COMMAND_TIMEOUT"
    assert any(args[0] == "stop" for args in client.calls)
    assert client.status != "running"


async def test_cancel_is_persisted_and_confirmed_without_scoring_the_partial_report(
    store, tmp_path
):
    fixture = bundle()
    client = GradingDocker(fixture, cancel=store.request_cancel)
    result = await backend(fixture, store, tmp_path, client).evaluate(
        fixture,
        fixture.reference,
        "reference",
    )
    assert result.status == "CANCELLED"
    assert store.read_run(result.run_id).status == RunStatus.CANCELLED
    assert store.read_run(result.run_id).cleanup_status == "WORKSPACE_RETAINED"


async def test_unknown_create_retains_recovery_state_and_never_replays(store, tmp_path):
    fixture = bundle()
    client = GradingDocker(fixture)
    client.fail_create = True
    result = await backend(fixture, store, tmp_path, client).evaluate(
        fixture,
        fixture.reference,
        "reference",
    )
    assert result.status == "INFRA_ERROR" and result.error_code == "GRADING_EXECUTION_UNCERTAIN"
    assert store.read_run(result.run_id).status == RunStatus.RECOVERY_REQUIRED
    assert not client.grade_commands and client.volume_exists


async def test_preflight_case_and_image_binding_reject_before_run_or_volume_creation(
    store, tmp_path
):
    fixture = bundle()
    client = GradingDocker(fixture)
    grader = backend(fixture, store, tmp_path, client)
    with pytest.raises(CandidateRejected, match="GRADING_CASE_BINDING_MISMATCH"):
        await grader.evaluate(fixture, fixture.original, "reference")
    grader.report = grader.report.model_copy(
        update={
            "status": "BLOCKED_ENVIRONMENT",
            "memory_limit": False,
        }
    )
    with pytest.raises(SandboxUnavailable):
        await grader.evaluate(fixture, fixture.reference, "reference")
    assert store.db.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
    assert not client.calls


async def test_failed_authoritative_commit_never_returns_a_passing_result(
    store,
    tmp_path,
    monkeypatch,
):
    fixture = bundle()
    original = store.transition

    def fail(run_id, status, **updates):
        if status == RunStatus.COMPLETED:
            raise sqlite3.OperationalError("injected grading commit failure")
        return original(run_id, status, **updates)

    monkeypatch.setattr(store, "transition", fail)
    with pytest.raises(sqlite3.OperationalError):
        await backend(fixture, store, tmp_path, GradingDocker(fixture)).evaluate(
            fixture,
            fixture.reference,
            "reference",
        )
    run_id = store.db.execute("SELECT run_id FROM runs").fetchone()[0]
    assert store.read_run(run_id).status == RunStatus.RUNNING
    assert store.read_run(run_id).final_output is None
    assert not any(event.kind == "run.completed" for event in store.events(run_id))


async def test_original_reference_and_empty_have_distinct_run_and_volume_identities(
    store, tmp_path
):
    fixture = bundle()
    from coding_harness.evaluation.validation import validate_fixture

    clients = []

    class FreshBackend:
        async def evaluate(self, bundle, candidate, case):
            client = GradingDocker(bundle, failed=case != "reference")
            clients.append(client)
            return await backend(bundle, store, tmp_path, client).evaluate(bundle, candidate, case)

    validation = await validate_fixture(fixture, FreshBackend())
    assert validation.status == "VALIDATED"
    assert len({row.run_id for row in validation.results}) == 3
    volumes = [
        next(args[-1] for args in client.calls if args[:2] == ["volume", "create"])
        for client in clients
    ]
    assert len(set(volumes)) == 3
    assert all(not any("reference/" in path for path in client.volume) for client in clients)


async def test_candidate_grading_binds_authoritative_source_and_keeps_source_terminal(
    tmp_path,
):
    from test_candidate_source import synthetic_source

    from coding_harness.evaluation.sources import load_agent_candidate

    state, store, source_run, real_fixture, _ = synthetic_source(tmp_path)
    try:
        fixture = replace(
            real_fixture, manifest=real_fixture.manifest.model_copy(update={"image_ref": IMAGE})
        )
        candidate, source = load_agent_candidate(fixture, state, store, source_run.run_id)
        before = store.read_run(source_run.run_id), store.events(source_run.run_id)
        grader = DockerGrader(
            state,
            SandboxConfig(image=IMAGE),
            report().model_copy(update={"image_reference": IMAGE}),
            store,
            client=GradingDocker(fixture),
        )
        grade = await grader.evaluate(fixture, candidate, "candidate", source=source)
        assert grade.status == "PASSED" and grade.source == source
        assert grade.run_id != source.run_id
        assert (store.read_run(source_run.run_id), store.events(source_run.run_id)) == before
    finally:
        store.close()


async def test_candidate_without_source_or_with_modified_evidence_cannot_start_grading(tmp_path):
    from test_candidate_source import synthetic_source

    from coding_harness.evaluation.sources import load_agent_candidate

    state, store, source_run, real_fixture, _ = synthetic_source(tmp_path)
    try:
        fixture = replace(
            real_fixture, manifest=real_fixture.manifest.model_copy(update={"image_ref": IMAGE})
        )
        candidate, source = load_agent_candidate(fixture, state, store, source_run.run_id)
        client = GradingDocker(fixture)
        grader = DockerGrader(
            state,
            SandboxConfig(image=IMAGE),
            report().model_copy(update={"image_reference": IMAGE}),
            store,
            client=client,
        )
        with pytest.raises(CandidateRejected, match="GRADING_SOURCE_BINDING_REQUIRED"):
            await grader.evaluate(fixture, candidate, "candidate")
        with pytest.raises(CandidateRejected, match="GRADING_SOURCE_EVIDENCE_MISMATCH"):
            await grader.evaluate(
                fixture,
                candidate,
                "candidate",
                source=source.model_copy(update={"model_config_hash": "0" * 64}),
            )
        assert not client.calls
        assert store.db.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    finally:
        store.close()
