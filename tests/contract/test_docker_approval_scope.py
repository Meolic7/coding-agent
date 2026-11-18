"""Independent fake transport; this does not prove real Docker quiescence or isolation."""

import json
import os

import pytest
from test_docker_workspace import workspace_for

from coding_harness.contracts.errors import ApprovalRejected, ExecutionUncertain, HarnessError
from coding_harness.contracts.types import RunStatus, content_hash
from coding_harness.runtime.docker_approvals import DockerApprovalBinder
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.tools.schema import normalize

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        os.open not in os.supports_dir_fd, reason="POSIX workspace snapshot adapter"
    ),
]


async def prepared(system, store, tmp_path):
    _, _, _, run = system([])
    store.transition(run.run_id, RunStatus.RUNNING)
    workspace, client = workspace_for(tmp_path, run, store)
    new_report = workspace.runner.report.model_copy(
        update={"workspace_fingerprint_version": "1", "worker_protocol": "1"}
    )
    workspace.runner.report = workspace.exporter.report = new_report
    project = tmp_path / "project"
    project.mkdir()
    (project / "code.py").write_bytes(b"# inert\n")
    await workspace.prepare(project)
    original = client.call
    client.fingerprint_output = None
    client.extra_inventory = False
    client.after_fingerprint = lambda: None

    async def calls(arguments, **kwargs):
        if arguments[0] == "ps" and client.extra_inventory:
            client.calls.append(arguments)
            return DockerOutput(0, b"unknown-resource", b"")
        value = await original(arguments, **kwargs)
        if arguments[0] == "start" and client.command[-1:] == ["fingerprint"]:
            client.after_fingerprint()
            if client.fingerprint_output is not None:
                return client.fingerprint_output
            return DockerOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "manifest_hash": content_hash(
                            json.dumps(
                                {p: raw.hex() for p, raw in client.volume.items()}, sort_keys=True
                            )
                        ),
                        "bytes": sum(map(len, client.volume.values())),
                        "files": len(client.volume),
                        "entries": len(client.volume),
                    }
                ).encode(),
                b"",
            )
        return value

    client.call = calls
    action = normalize("run_command", {"argv": ["pytest", "-q"]})
    return run, workspace, client, action


async def test_binding_uses_readonly_helper_current_files_image_and_scope(system, store, tmp_path):
    run, workspace, client, action = await prepared(system, store, tmp_path)
    binder = DockerApprovalBinder(workspace)
    before = dict(client.volume)
    first = await binder.bind(run.run_id, "operation", action)
    again = await binder.bind(run.run_id, "operation", action)
    assert first == again and client.volume == before
    client.volume["new.py"] = b"# modified\n"
    changed = await binder.bind(run.run_id, "operation", action)
    assert (
        changed.baseline_hash != first.baseline_hash
        and changed.artifact_hash == first.artifact_hash
    )
    creates = [args for args in client.calls if args[0] == "create" and args[-1] == "fingerprint"]
    assert len(creates) == 3 and all(
        "readonly" in args[args.index("--mount") + 1] for args in creates
    )
    kinds = [event.kind for event in store.events(run.run_id)]
    assert kinds.count("workspace.fingerprinted") == 3
    assert not workspace.exporter.identities and not workspace.runner.identities
    assert not any(args[0] == "exec" for args in client.calls)


@pytest.mark.parametrize(
    "blocked",
    [
        "capability",
        "resource",
        "unknown_resource",
        "pending_rpc",
        "uncertain",
        "wrong_volume",
        "not_running",
    ],
)
async def test_blockers_prevent_fingerprint_container_creation(system, store, tmp_path, blocked):
    run, workspace, client, action = await prepared(system, store, tmp_path)
    if blocked == "capability":
        report = workspace.runner.report.model_copy(update={"workspace_fingerprint_version": None})
        workspace.runner.report = workspace.exporter.report = report
    elif blocked == "resource":
        report = workspace.runner.report.model_copy(update={"memory_limit": False})
        workspace.runner.report = workspace.exporter.report = report
    elif blocked == "unknown_resource":
        client.extra_inventory = True
    elif blocked == "pending_rpc":
        workspace.runner.active["pending"] = object()
    elif blocked == "uncertain":
        workspace.runner.uncertain_launches = True
    elif blocked == "wrong_volume":
        workspace.volume_name = "foreign"
    else:
        store.transition(run.run_id, RunStatus.RECOVERY_REQUIRED)
    before = len([args for args in client.calls if args[0] == "create"])
    with pytest.raises((HarnessError, ExecutionUncertain, ApprovalRejected)):
        await DockerApprovalBinder(workspace).bind(run.run_id, "operation", action)
    assert len([args for args in client.calls if args[0] == "create"]) == before


@pytest.mark.parametrize(
    "raw",
    [
        b"{}",
        b"[]",
        b'{"schema_version":1,"schema_version":1}',
        b'{"schema_version":true}',
        b'{"schema_version":2}',
        b'{"bytes":NaN}',
        b"not-json",
    ],
)
async def test_invalid_or_partial_worker_results_never_form_a_binding(system, store, tmp_path, raw):
    run, workspace, client, action = await prepared(system, store, tmp_path)
    client.fingerprint_output = DockerOutput(0, raw, b"")
    with pytest.raises(HarnessError, match="WORKSPACE_FINGERPRINT_FAILED"):
        await DockerApprovalBinder(workspace).bind(run.run_id, "operation", action)
    assert not workspace.exporter.identities
    assert store.events(run.run_id)[-1].kind == "workspace.fingerprint_failed"


@pytest.mark.parametrize("change", ["inventory", "readonly", "limits"])
async def test_post_capture_drift_is_rejected(system, store, tmp_path, change):
    run, workspace, client, action = await prepared(system, store, tmp_path)

    def mutate():
        if change == "inventory":
            client.extra_inventory = True
        elif change == "readonly":
            workspace.runner.readonly = True
        else:
            workspace.runner.config = workspace.runner.config.model_copy(update={"pids_limit": 256})

    client.after_fingerprint = mutate
    with pytest.raises(ExecutionUncertain):
        await DockerApprovalBinder(workspace).bind(run.run_id, "operation", action)


@pytest.mark.parametrize("fault", ["exit", "truncated", "stderr"])
async def test_failed_or_truncated_execution_does_not_become_a_fingerprint(
    system, store, tmp_path, fault
):
    run, workspace, client, action = await prepared(system, store, tmp_path)
    body = json.dumps(
        {"schema_version": 1, "manifest_hash": "0" * 64, "bytes": 0, "files": 0, "entries": 0}
    ).encode()
    client.fingerprint_output = DockerOutput(
        7 if fault == "exit" else 0,
        body,
        b"unexpected" if fault == "stderr" else b"",
        truncated=fault == "truncated",
    )
    if fault == "exit":
        client.after_fingerprint = lambda: setattr(client, "exit_code", 7)
    with pytest.raises(HarnessError, match="WORKSPACE_FINGERPRINT_FAILED"):
        await DockerApprovalBinder(workspace).bind(run.run_id, "operation", action)


async def test_fingerprint_audit_failure_keeps_resource_identity_for_reconciliation(
    system, store, tmp_path, monkeypatch
):
    run, workspace, _, action = await prepared(system, store, tmp_path)
    original = store._event

    def fail(run_id, kind, payload=None):
        if kind == "workspace.fingerprinted":
            raise OSError("synthetic control storage failure")
        return original(run_id, kind, payload)

    monkeypatch.setattr(store, "_event", fail)
    with pytest.raises(OSError):
        await DockerApprovalBinder(workspace).bind(run.run_id, "operation", action)
    assert workspace.exporter.identities
    assert any(event.kind == "workspace.execution_created" for event in store.events(run.run_id))
