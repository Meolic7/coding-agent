import json

import pytest
from test_docker_workspace import workspace_for

from coding_harness.contracts.errors import ExecutionUncertain, HarnessError
from coding_harness.contracts.types import new_id
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.docker_recovery import VOLUME_ATTEMPT_LABEL

pytestmark = pytest.mark.contract


@pytest.mark.parametrize("wrong_owner", [True, False])
async def test_timeout_retries_reads_and_reconciles_single_create(
    system, store, tmp_path, wrong_owner
):
    _, _, _, run = system([])
    workspace, client = workspace_for(tmp_path, run, store)
    original = client.call
    counts = {"ls": 0, "create": 0, "inspect": 0}
    attempt = new_id("attempt")

    async def delayed(args, **kwargs):
        operation = args[1]
        counts[operation] += 1
        assert kwargs["timeout_seconds"] == 30
        if operation in ("ls", "inspect") and counts[operation] == 1:
            raise TimeoutError
        output = await original(args, **kwargs)
        if operation == "create":
            raise TimeoutError  # Daemon created it, response lost.
        if operation == "inspect" and wrong_owner:
            data = json.loads(output.stdout)
            data["labels"][VOLUME_ATTEMPT_LABEL] = "foreign"
            return DockerOutput(0, json.dumps(data).encode(), b"")
        return output

    client.call = delayed
    if wrong_owner:
        with pytest.raises(ExecutionUncertain):
            await workspace._provision_volume(attempt)
    else:
        await workspace._provision_volume(attempt)
    assert counts == {"ls": 2, "create": 1, "inspect": 2}
    stages = [e.payload for e in store.events(run.run_id) if e.kind == "workspace.stage_finished"]
    assert [s["status"] for s in stages] == [
        "TIMEOUT",
        "SUCCEEDED",
        "TIMEOUT",
        "TIMEOUT",
        "FAILED" if wrong_owner else "SUCCEEDED",
    ]
    assert all(s["seconds"] >= 0 for s in stages)


async def test_query_timeouts_stop_before_create(system, store, tmp_path):
    _, _, _, run = system([])
    workspace, client = workspace_for(tmp_path, run, store)
    calls = []

    async def unavailable(args, **kwargs):
        calls.append(args[:2])
        raise TimeoutError

    client.call = unavailable
    with pytest.raises(HarnessError) as error:
        await workspace._provision_volume(new_id("attempt"))
    assert error.value.error.code == "DOCKER_VOLUME_QUERY_TIMEOUT"
    assert calls == [["volume", "ls"]] * 2
    assert not workspace.control_uncertain
