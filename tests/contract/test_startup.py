import pytest
from filelock import Timeout

from coding_harness.bootstrap import demo_turns
from coding_harness.contracts.errors import ExecutionUncertain, HarnessError
from coding_harness.contracts.types import ErrorInfo, RunStatus
from coding_harness.state.locks import run_lock

pytestmark = pytest.mark.contract


async def test_preparation_is_running_under_same_run_lock_before_model_request(
    system, store, tmp_path
):
    app, _, model, run = system(demo_turns("success"))
    observed = []

    class Preparer:
        async def prepare(self, run_id):
            assert not model.requests
            current = store.read_run(run_id)
            observed.append((current.status, current.phase))
            with pytest.raises(Timeout):
                with run_lock(tmp_path / "locks", run_id):
                    pass

    app.preparer = Preparer()
    result = await app.execute(run.run_id)
    assert observed == [(RunStatus.RUNNING, "preparing")]
    assert result.run.status == RunStatus.COMPLETED


@pytest.mark.parametrize("uncertain", [False, True])
async def test_preparation_failure_never_schedules_model_or_tools(system, uncertain):
    app, runner, model, run = system(demo_turns("success"))

    class Preparer:
        async def prepare(self, run_id):
            if uncertain:
                raise ExecutionUncertain("injected lost RPC")
            raise HarnessError(
                ErrorInfo(
                    code="SNAPSHOT_REJECTED", layer="environment", message="injected snapshot error"
                )
            )

    app.preparer = Preparer()
    result = await app.execute(run.run_id)
    assert result.run.status == (RunStatus.RECOVERY_REQUIRED if uncertain else RunStatus.FAILED)
    assert not runner.executions and not model.requests
    with pytest.raises(ValueError, match="transition"):
        await app.execute(run.run_id)
