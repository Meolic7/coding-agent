"""Only a fully reproducible, completed run can release its last working copy."""

import importlib
import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from coding_harness.contracts.types import RunCancellation, RunStatus
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.export_cleanup import retire_exported_volume
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


@pytest.mark.parametrize(
    "fault",
    [
        "success",
        "blob",
        "patch",
        "late_mount",
        "recreated",
        "foreign_label",
        "running",
        "failed",
        "budget",
        "unconfirmed",
        "recovery",
        "cancelled",
    ],
)
async def test_retire_only_verified_detached_export(
    tmp_path: Path, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = importlib.import_module("test_desktop_retention").seed
    status = {
        "running": RunStatus.RUNNING,
        "failed": RunStatus.FAILED,
        "budget": RunStatus.BUDGET_EXCEEDED,
        "recovery": RunStatus.RECOVERY_REQUIRED,
        "cancelled": RunStatus.CANCELLED,
    }.get(fault, RunStatus.COMPLETED)
    state, rid, attempt = seed(
        tmp_path, changed=True, status=RunStatus.RUNNING if fault == "cancelled" else status
    )
    root = state / "runs" / rid
    patch = root / "changes" / "changes.patch"
    if fault == "blob":
        next((root / "changes" / "blobs").iterdir()).write_bytes(b"bad")
    if fault == "patch":
        patch.write_bytes(b"forged")
    client = importlib.import_module("test_cleanup").CleanupDocker(rid)
    client.volume_attempt = attempt
    client.leave_volume = fault == "unconfirmed"
    call = client.call
    reads = 0

    async def docker(args: list[str], **kwargs: Any) -> DockerOutput:
        nonlocal reads
        if args[:2] == ["volume", "inspect"]:
            reads += 1
            if reads == 2:
                client.foreign_mount = fault == "late_mount"
                if fault == "recreated":
                    client.created_at = "later"
            if fault == "foreign_label":
                raw = json.loads((await call(args, **kwargs)).stdout)
                raw["Labels"]["com.docker.compose.project"] = "someone-else"
                return DockerOutput(0, json.dumps(raw).encode(), b"")
        output: DockerOutput = await call(args, **kwargs)
        return output

    monkeypatch.setattr(client, "call", docker)
    with run_lock(state / "locks", rid), closing(SQLiteStore(state / "state.sqlite3")) as store:
        if fault == "cancelled":
            store.request_cancel(rid)
            store.record_cancel(
                RunCancellation(run_id=rid, stopped=True, cleanup_status="WORKSPACE_RETAINED")
            )
        assert await retire_exported_volume(store, client, root, rid) is (fault == "success")
        run = store.read_run(rid)
        assert run.status == status
        assert (run.cleanup_status == "CLEANED") is (fault == "success")
        assert not (tmp_path / "project" / "pending.txt").exists()
        if fault == "success":
            assert "+new" in patch.read_text()
            assert not await retire_exported_volume(store, client, root, rid)
            assert sum(e.kind == "workspace.cleaned" for e in store.events(rid)) == 1
        elif status == RunStatus.COMPLETED:
            assert any(e.kind == "workspace.cleanup_blocked" for e in store.events(rid))
    removed = [args for args in client.calls if "rm" in args]
    assert removed == (
        [["volume", "rm", "harness-" + rid]] if fault in {"success", "unconfirmed"} else []
    )
