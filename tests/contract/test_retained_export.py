import json
from unittest.mock import AsyncMock

import pytest

from coding_harness.contracts.errors import ExecutionUncertain
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.docker_recovery import VOLUME_ATTEMPT_LABEL, DockerReconciler
from coding_harness.runtime.retained_export import settled_volume

pytestmark = pytest.mark.contract


@pytest.mark.parametrize(
    "running,foreign,wrong_volume",
    [(True, False, False), (False, True, False), (False, False, True)],
)
async def test_reexport_refuses_unsettled_or_foreign_mounts(
    monkeypatch, running, foreign, wrong_volume
):
    volume = ("volume", "timestamp", {VOLUME_ATTEMPT_LABEL: "other" if wrong_volume else "owner"})
    monkeypatch.setattr(
        DockerReconciler, "volume_inventory", AsyncMock(return_value=(volume, ["cid"]))
    )
    record = {
        "id": "cid",
        "labels": {
            "com.coding-harness.managed": "true",
            "com.coding-harness.run": "other" if foreign else "run",
        },
        "state": {
            "Running": running,
            "Paused": False,
            "Status": "running" if running else "exited",
        },
    }
    client = AsyncMock()
    client.call.return_value = DockerOutput(0, json.dumps(record).encode(), b"")
    with pytest.raises(ExecutionUncertain):
        await settled_volume(client, "run", "owner")
    assert all(call.args[0][0] == "inspect" for call in client.call.await_args_list)


async def test_readonly_helper_is_required_for_postcopy_check(monkeypatch):
    volume = ("volume", "timestamp", {VOLUME_ATTEMPT_LABEL: "owner"})
    monkeypatch.setattr(DockerReconciler, "volume_inventory", AsyncMock(return_value=(volume, [])))
    client = AsyncMock()
    assert await settled_volume(client, "run", "owner") == (volume, {})
    with pytest.raises(ExecutionUncertain):
        await settled_volume(client, "run", "owner", helper_id="missing")


async def test_failed_copy_records_reason_and_stage(system, store, tmp_path, monkeypatch):
    from test_docker_workspace import workspace_for

    _, _, _, run = system([])
    workspace, client = workspace_for(tmp_path, run, store)
    workspace.ready = client.volume_exists = True
    workspace.root.mkdir(parents=True)
    monkeypatch.setattr(client, "copy_out", AsyncMock(side_effect=TimeoutError("copy timed out")))
    with pytest.raises(TimeoutError):
        await workspace.export()
    errors = [e for e in store.events(run.run_id) if e.kind == "workspace.export_error"]
    assert errors[-1].payload == {
        "stage": "从任务卷复制文件",
        "detail": "TimeoutError: copy timed out",
    }
