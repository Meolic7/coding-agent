import pytest

from coding_harness.bootstrap import demo_turns
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.types import ErrorInfo, RunStatus

pytestmark = pytest.mark.contract


async def test_finalizer_runs_while_state_is_running_and_before_completion(system, store):
    app, _, _, run = system(demo_turns("success"))
    observed = []

    class Finalizer:
        async def finalize(self, run_id, final_output):
            observed.append((store.read_run(run_id).status, store.read_run(run_id).phase))
            assert final_output
            store.event(run_id, "test.artifacts_saved")

    app.loop.finalizer = Finalizer()
    result = await app.execute(run.run_id)
    assert result.run.status == RunStatus.COMPLETED
    assert observed == [(RunStatus.RUNNING, "finalizing")]
    assert [event.kind for event in store.events(run.run_id)][-2:] == [
        "test.artifacts_saved",
        "run.completed",
    ]


async def test_export_failure_never_commits_completed(system):
    app, _, _, run = system(demo_turns("success"))

    class FailingFinalizer:
        async def finalize(self, run_id, final_output):
            raise HarnessError(
                ErrorInfo(
                    code="EXPORT_FAILED", layer="environment", message="Injected export failure"
                )
            )

    app.loop.finalizer = FailingFinalizer()
    result = await app.execute(run.run_id)
    assert result.run.status == RunStatus.FAILED
    assert result.run.error.code == "EXPORT_FAILED"
