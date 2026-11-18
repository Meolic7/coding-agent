"""APP02 with actual Docker candidates and an interrupted approved host writeback."""

import asyncio
import os
import sys
from contextlib import closing

import pytest

from coding_harness.applying.execute import apply_in_worker
from coding_harness.applying.prepare import prepare_apply, prepare_apply_resume
from coding_harness.applying.recovery import recovery_review_in_worker
from coding_harness.applying.recovery_decision import recovery_decision_in_worker
from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config, SandboxConfig
from coding_harness.contracts.apply_recovery import ApplyRecoveryChoice
from coding_harness.contracts.types import (
    RunStatus,
    StopReason,
    TextDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.policy.approvals import ApprovalService
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux host writeback interruption case"),
]

_CRASH_AFTER_SECOND_WRITE = """
import os
import sys
from pathlib import Path
from coding_harness.applying.execute import execute_apply
from coding_harness.state.apply import ApplyOperations

original = ApplyOperations.file_completed
completed = 0
def interrupt(self, *args, **kwargs):
    global completed
    if completed == 1:
        os._exit(91)
    original(self, *args, **kwargs)
    completed += 1
ApplyOperations.file_completed = interrupt
execute_apply(Path(sys.argv[1]), sys.argv[2])
"""


async def test_app02_approved_docker_export_resumes_only_unwritten_files(tmp_path):
    sandbox = SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE"))
    report = await asyncio.to_thread(docker_report, sandbox)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)

    project, state = tmp_path / "project", tmp_path / "control"
    project.mkdir()
    baselines = {name: f"# old {name}\n" for name in ("a.py", "b.py", "c.py")}
    candidates = {name: f"# new {name}\n" for name in baselines}
    for name, baseline in baselines.items():
        (project / name).write_bytes(baseline.encode())
    script = ScriptDefinition(
        turns=[
            _tool(
                "edit_file",
                {
                    "path": name,
                    "operation": "update",
                    "expected_hash": content_hash(baseline),
                    "content": candidates[name],
                },
            )
            for name, baseline in baselines.items()
        ]
        + [[TextDelta(text="Prepared three edits"), TurnCompleted(stop_reason=StopReason.END)]],
    )
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        application, run, workspace = build_docker_run(
            state,
            Config(sandbox=sandbox),
            script,
            project,
            "APP02",
            lambda _: None,
            store,
            report,
        )
        try:
            assert (await application.execute(run.run_id)).run.status == RunStatus.COMPLETED
            plan = (await prepare_apply(state, run.run_id, project)).operation
            ApprovalService(store).decide(run.run_id, plan.approval_id, True)
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-c",
                _CRASH_AFTER_SECOND_WRITE,
                str(state),
                plan.operation_id,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, error = await asyncio.wait_for(child.communicate(), 20)
                assert child.returncode == 91, error
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.communicate()

            interrupted = await apply_in_worker(state, plan.operation_id)
            assert interrupted.status == "APPLY_INCOMPLETE" and interrupted.files_written is None
            assert [item.state for item in interrupted.file_journal] == ["APPLIED", "INTENT"]
            observed = await recovery_review_in_worker(state, plan.operation_id, project)
            assert [item.assessment for item in observed.entries] == [
                "RECORDED_RESULT_OBSERVED",
                "UNRESOLVED_INTENT",
                "NOT_DISPATCHED",
            ]
            versions = {name: (project / name).stat().st_ino for name in ("a.py", "b.py")}
            assert (project / "c.py").read_bytes() == baselines["c.py"].encode()
            decision = await recovery_decision_in_worker(
                state,
                plan.operation_id,
                project,
                observed.decision_evidence_hash,
                ApplyRecoveryChoice.ACCEPT_RESULT,
            )
            resume = (
                await prepare_apply_resume(state, plan.operation_id, project, decision.decision_id)
            ).operation
            ApprovalService(store).decide(run.run_id, resume.approval_id, True)
            result = await apply_in_worker(state, resume.operation_id)
            assert result.status == "APPLIED" and result.files_written == 1
            assert all(
                (project / name).read_bytes() == candidate.encode()
                for name, candidate in candidates.items()
            )
            assert {name: (project / name).stat().st_ino for name in versions} == versions
            assert ApplyOperations(store).view(plan.operation_id) == interrupted
            assert store.read_run(run.run_id).status == RunStatus.COMPLETED
            assert store.model_requests(run.run_id) == []
        finally:
            if workspace.ready:
                await workspace.cleanup()
