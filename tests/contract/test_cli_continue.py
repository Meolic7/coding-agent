"""Offline fake Docker transport only; these checks do not establish real isolation."""

import asyncio
import hashlib
import json
import os
import shutil
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from test_cli_docker import scenario
from test_cli_live import config as live_config
from test_cli_live import environment
from test_docker_runner import report
from test_docker_workspace import VolumeDocker
from typer.testing import CliRunner

from coding_harness.bootstrap import build_approval_continuation
from coding_harness.cli.main import app
from coding_harness.config import Config
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.types import RunStatus, utc_now
from coding_harness.models.openai_compatible import OpenAICompatibleModel
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.run_setup import SetupRejected, load_setup
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot adapter"),
]


class FingerprintDocker(VolumeDocker):
    def __init__(self):
        super().__init__("unbound")
        self.extra_inventory = False
        self.missing_volume = False

    async def call(self, arguments, **kwargs):
        if arguments[0] == "ps" and self.extra_inventory:
            self.calls.append(arguments)
            return DockerOutput(0, b"unknown-container", b"")
        if arguments[:2] == ["volume", "inspect"] and self.missing_volume:
            self.calls.append(arguments)
            return DockerOutput(1, b"", b"missing")
        result = await super().call(arguments, **kwargs)
        if arguments[0] == "start" and self.command[-1:] == ["fingerprint"]:
            return DockerOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "manifest_hash": hashlib.sha256(
                            json.dumps(
                                {p: raw.hex() for p, raw in self.volume.items()}, sort_keys=True
                            ).encode()
                        ).hexdigest(),
                        "bytes": sum(map(len, self.volume.values())),
                        "files": len(self.volume),
                        "entries": len(self.volume),
                    }
                ).encode(),
                b"",
            )
        return result


def diagnostics(sandbox):
    return report().model_copy(
        update={
            "image_reference": sandbox.image,
            "worker_protocol": "1",
            "workspace_fingerprint_version": "1",
        }
    )


def invoke(state, *arguments):
    return CliRunner().invoke(app, ["--state-dir", str(state), *arguments, "--json"])


def paused(tmp_path, monkeypatch, *, two_writes=False, run_budget=None):
    project, script, _ = scenario(tmp_path)
    if not two_writes:
        definition = json.loads(script.read_text())
        definition["turns"].pop(2)
        script.write_text(json.dumps(definition))
    config = Config.model_validate(
        {
            "policy": {"profile": "ask_writes"},
            "run": run_budget or {},
            "sandbox": {"image": "registry.invalid/worker@sha256:" + "a" * 64},
        }
    )
    monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: config)
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor",
        lambda sandbox: {"docker": diagnostics(sandbox).model_dump()},
    )
    transport = FingerprintDocker()
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: transport)
    state = tmp_path / "state"
    result = invoke(
        state, "run", "--project", str(project), "--task", "repair", "--script", str(script)
    )
    assert result.exit_code == 8, (result.output, result.exception)
    data = json.loads(result.stdout)
    assert data["run"]["status"] == "WAITING_APPROVAL" and data["artifacts"] == {}
    run_id = data["run"]["run_id"]
    store = SQLiteStore(state / "state.sqlite3")
    grant = store.approvals(run_id)[0]
    assert [a.status for a in store.attempts(run_id)] == ["SUCCEEDED", "PREPARED"]
    assert data["run"]["model_turns"] == 2 and data["run"]["tool_calls"] == 2
    store.close()
    return state, project, transport, run_id, grant, config


def decide(state, run_id, grant, *, deny=False):
    args = ["approve", run_id, grant.approval_id] + (["--deny"] if deny else [])
    result = invoke(state, *args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["operation_executed"] is False


def test_continue_reopens_original_volume_and_cursor_without_host_project(tmp_path, monkeypatch):
    state, project, transport, run_id, grant, config = paused(tmp_path, monkeypatch)
    setup = json.loads((state / run_id / "run-setup.json").read_text())
    assert setup["config"]["policy"]["profile"] == "ask_writes"
    assert setup["image_id"] == report().image_id
    calls = list(transport.calls)
    decide(state, run_id, grant)
    assert transport.calls == calls and transport.volume["code.py"] == b"return_value = 1\n"
    shutil.rmtree(project)
    monkeypatch.setattr(
        "coding_harness.cli.main.Options.config",
        lambda _: pytest.fail("Continue must not read a current default config"),
    )
    result = invoke(state, "continue", run_id)
    assert result.exit_code == 0, (result.output, result.exception)
    summary = json.loads(result.stdout)
    assert summary["run"]["status"] == "COMPLETED"
    assert summary["run"]["model_turns"] == 3 and summary["run"]["tool_calls"] == 2
    assert summary["run"]["budget"] == config.run.model_dump(mode="json")
    assert [a["status"] for a in summary["attempts"]] == ["SUCCEEDED", "SUCCEEDED"]
    assert transport.volume["code.py"] == b"return_value = 2\n"
    assert len([a for a in transport.calls if a[:3] == ["cp", "--archive", "-"]]) == 1
    store = SQLiteStore.read_only(state / "state.sqlite3")
    assert store.approvals(run_id)[0].consumed_at is not None
    events = store.events(run_id)
    assert sum(e.kind == "workspace.prepared" for e in events) == 1
    assert sum(e.kind == "workspace.reopened" for e in events) == 1
    assert sum(e.kind == "workspace.exported" for e in events) == 1
    assert len(store.db.execute("SELECT data FROM runs").fetchall()) == 1
    assert load_setup(store, state, run_id).config == config
    store.close()
    assert invoke(state, "continue", run_id).exit_code == 2


def test_pending_continuation_is_readonly_without_docker_or_credentials(tmp_path, monkeypatch):
    state, _, transport, run_id, _, _ = paused(tmp_path, monkeypatch)
    before = (state / "state.sqlite3").read_bytes()
    calls = list(transport.calls)
    monkeypatch.setattr("coding_harness.cli.main.doctor", lambda _: pytest.fail("No Docker probe"))
    monkeypatch.setattr("coding_harness.bootstrap.resolve_model", lambda _: pytest.fail("No env"))
    result = invoke(state, "continue", run_id)
    assert result.exit_code == 8, result.output
    assert json.loads(result.stdout)["operation_executed"] is False
    assert before == (state / "state.sqlite3").read_bytes() and transport.calls == calls


def test_multiple_pause_cycles_preserve_tool_reservations_and_turn_budget(tmp_path, monkeypatch):
    state, _, transport, run_id, grant, _ = paused(
        tmp_path,
        monkeypatch,
        two_writes=True,
        run_budget={"max_tool_calls": 3, "max_model_turns": 4},
    )
    decide(state, run_id, grant)
    second = invoke(state, "continue", run_id)
    assert second.exit_code == 8, second.output
    store = SQLiteStore(state / "state.sqlite3")
    grant2 = store.approvals(run_id)[-1]
    assert grant2.approval_id != grant.approval_id and len(store.attempts(run_id)) == 3
    assert store.read_run(run_id).model_turns == 3
    store.close()
    decide(state, run_id, grant2)
    final = invoke(state, "continue", run_id)
    assert final.exit_code == 0, final.output
    summary = json.loads(final.stdout)
    assert summary["run"]["tool_calls"] == 3 and summary["run"]["model_turns"] == 4
    assert all(a["status"] == "SUCCEEDED" for a in summary["attempts"])
    assert len([a for a in transport.calls if a[:3] == ["cp", "--archive", "-"]]) == 1


def test_denial_pairs_result_without_executing_edit(tmp_path, monkeypatch):
    state, _, transport, run_id, grant, _ = paused(tmp_path, monkeypatch)
    decide(state, run_id, grant, deny=True)
    result = invoke(state, "continue", run_id)
    assert result.exit_code == 0, result.output
    summary = json.loads(result.stdout)
    assert summary["attempts"][-1]["status"] == "DENIED"
    assert transport.volume["code.py"] == b"return_value = 1\n"


@pytest.mark.parametrize(
    "mutation",
    [
        "setup",
        "script",
        "setup_symlink",
        "script_symlink",
        "blob",
        "manifest",
        "inventory",
        "volume",
        "exported",
    ],
)
def test_invalid_control_or_workspace_stays_paused_without_reimport(
    tmp_path, monkeypatch, mutation
):
    state, _, transport, run_id, grant, _ = paused(tmp_path, monkeypatch)
    decide(state, run_id, grant)
    if mutation in {"setup", "script", "setup_symlink", "script_symlink"}:
        target = (
            state
            / run_id
            / ("run-setup.json" if mutation.startswith("setup") else "run-script.json")
        )
        if mutation.endswith("symlink"):
            copy = tmp_path / "external.json"
            target.rename(copy)
            target.symlink_to(copy)
        else:
            target.write_text("{}")
    elif mutation == "blob":
        next((state / "runs" / run_id / "snapshot/blobs").iterdir()).write_bytes(b"tampered")
    elif mutation == "manifest":
        (state / "runs" / run_id / "snapshot/manifest.json").write_text("{}")
    elif mutation == "inventory":
        transport.extra_inventory = True
    elif mutation == "volume":
        transport.missing_volume = True
    else:
        store = SQLiteStore(state / "state.sqlite3")
        store.event(run_id, "workspace.export_intent", {})
        store.close()
    before = len([a for a in transport.calls if a[0] in {"create", "cp"}])
    result = invoke(state, "continue", run_id)
    assert result.exit_code in {2, 6}, (result.output, result.exception)
    assert len([a for a in transport.calls if a[0] in {"create", "cp"}]) == before
    store = SQLiteStore.read_only(state / "state.sqlite3")
    assert store.read_run(run_id).status == RunStatus.WAITING_APPROVAL
    assert store.approvals(run_id)[0].consumed_at is None
    store.close()


def test_changed_workspace_refuses_grant_before_any_edit(tmp_path, monkeypatch):
    state, _, transport, run_id, grant, _ = paused(tmp_path, monkeypatch)
    decide(state, run_id, grant)
    transport.volume["new.py"] = b"external modification"
    result = invoke(state, "continue", run_id)
    assert result.exit_code == 8, result.output
    summary = json.loads(result.stdout)
    assert summary["run"]["status"] == "WAITING_APPROVAL"
    assert transport.volume["code.py"] == b"return_value = 1\n"


@pytest.mark.parametrize("blocker", ["resource", "capability"])
def test_preflight_failure_preserves_decided_pause_and_never_resolves_keys(
    tmp_path, monkeypatch, blocker
):
    state, _, transport, run_id, grant, _ = paused(tmp_path, monkeypatch)
    decide(state, run_id, grant)
    calls = list(transport.calls)
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor",
        lambda sandbox: {
            "docker": diagnostics(sandbox)
            .model_copy(
                update={"memory_limit": False}
                if blocker == "resource"
                else {"workspace_fingerprint_version": None}
            )
            .model_dump()
        },
    )
    monkeypatch.setattr("coding_harness.bootstrap.resolve_model", lambda _: pytest.fail("No env"))
    result = invoke(state, "continue", run_id)
    assert result.exit_code == 4, result.output
    assert transport.calls == calls


def test_expired_checkpoint_and_unsettled_ledger_cannot_activate(tmp_path, monkeypatch):
    state, _, _, run_id, grant, _ = paused(tmp_path, monkeypatch)
    store = SQLiteStore(state / "state.sqlite3")
    with pytest.raises(ApprovalRejected, match="APPROVAL_EXPIRED"):
        store.validate_approval_wait(run_id, grant.expires_at + timedelta(seconds=1))
    monkeypatch.setattr(store, "model_requests", lambda _: [SimpleNamespace(status="RESERVED")])
    with pytest.raises(ApprovalRejected, match="MODEL_RESERVATION_UNSETTLED"):
        store.begin_approval_continuation(run_id, utc_now())
    assert store.read_run(run_id).status == RunStatus.WAITING_APPROVAL
    store.close()


def test_stale_controller_cursor_and_busy_lock_do_not_replay(tmp_path, monkeypatch):
    state, _, transport, run_id, grant, _ = paused(tmp_path, monkeypatch)
    decide(state, run_id, grant)
    with run_lock(state / "locks", run_id):
        locked = invoke(state, "continue", run_id)
        assert locked.exit_code == 6, locked.output
    store = SQLiteStore(state / "state.sqlite3")
    setup = load_setup(store, state, run_id)
    expected = store.read_run(run_id)
    application, _, _ = build_approval_continuation(
        state,
        setup,
        expected,
        lambda _: None,
        store,
        diagnostics(setup.config.sandbox.model_copy(update={"image": setup.image_id})),
        client=transport,
    )
    with store.transaction():
        store._save_run(
            expected.model_copy(
                update={"active_seconds_elapsed": expected.active_seconds_elapsed + 1}
            )
        )
    calls = list(transport.calls)
    with pytest.raises(SetupRejected, match="CONTINUATION_STATE_CHANGED"):
        asyncio.run(application.continue_approval(run_id))
    assert transport.calls == calls
    store.close()


@pytest.mark.parametrize("run_id", ["../../escape", "run_bad", "run_" + "0" * 32])
def test_missing_or_invalid_run_never_creates_state(tmp_path, run_id):
    state = tmp_path / "absent"
    result = invoke(state, "continue", run_id)
    assert result.exit_code == 2 and not state.exists()


def test_original_model_turn_budget_is_not_reset_by_continue(tmp_path, monkeypatch):
    state, _, transport, run_id, grant, _ = paused(
        tmp_path, monkeypatch, run_budget={"max_model_turns": 2}
    )
    decide(state, run_id, grant)
    result = invoke(state, "continue", run_id)
    assert result.exit_code == 5, result.output
    summary = json.loads(result.stdout)
    assert summary["run"]["status"] == "BUDGET_EXCEEDED"
    assert summary["run"]["model_turns"] == 2
    assert transport.volume["code.py"] == b"return_value = 2\n"


def test_explicit_configuration_override_and_legacy_missing_setup_rejected(tmp_path, monkeypatch):
    state, _, transport, run_id, grant, _ = paused(tmp_path, monkeypatch)
    decide(state, run_id, grant)
    calls = list(transport.calls)
    monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: Config())
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "--config",
            str(tmp_path / "override.toml"),
            "continue",
            run_id,
            "--json",
        ],
    )
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error_code"] == "CONTINUATION_CONFIGURATION_OVERRIDE"
    (state / run_id / "run-setup.json").unlink()
    result = invoke(state, "continue", run_id)
    assert result.exit_code == 2 and transport.calls == calls


def test_initial_ask_capability_preflight_precedes_state_and_model_environment(
    tmp_path, monkeypatch
):
    project, _, _ = scenario(tmp_path)
    monkeypatch.setattr(
        "coding_harness.cli.main.Options.config",
        lambda _: live_config(policy={"profile": "ask_writes"}),
    )
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor", lambda _: {"docker": report().model_dump()}
    )
    monkeypatch.setattr("coding_harness.bootstrap.resolve_model", lambda _: pytest.fail("No env"))
    state = tmp_path / "never-created"
    result = invoke(state, "run", "--project", str(project), "--task", "repair")
    assert result.exit_code == 4 and not state.exists()


@pytest.mark.parametrize("changed", [None, "model", "endpoint", "ledger"])
def test_live_continuation_reuses_profile_and_financial_ledger_with_mock_http_only(
    tmp_path, monkeypatch, changed
):
    project, _, original = scenario(tmp_path)
    environment(monkeypatch)
    config = live_config(policy={"profile": "ask_writes"})
    monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: config)
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor",
        lambda sandbox: {"docker": diagnostics(sandbox).model_dump()},
    )
    transport = FingerprintDocker()
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: transport)
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "edit",
                        "type": "function",
                        "function": {
                            "name": "edit_file",
                            "arguments": json.dumps(
                                {
                                    "path": "code.py",
                                    "operation": "update",
                                    "expected_hash": hashlib.sha256(original.encode()).hexdigest(),
                                    "content": "fixed\n",
                                }
                            ),
                        },
                    }
                ]
            }
            reason = "tool_calls"
        else:
            delta, reason = {"content": "Candidate ready."}, "stop"
        events = [
            {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]},
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
        ]
        raw = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=httpx.ByteStream(raw.encode()),
        )

    monkeypatch.setattr(
        "coding_harness.bootstrap.OpenAICompatibleModel",
        lambda settings: OpenAICompatibleModel(
            settings, transport_factory=lambda: httpx.MockTransport(respond)
        ),
    )
    state = tmp_path / "live-state"
    result = invoke(state, "run", "--project", str(project), "--task", "repair")
    assert result.exit_code == 8, (result.output, result.exception)
    run_id = json.loads(result.stdout)["run"]["run_id"]
    store = SQLiteStore(state / "state.sqlite3")
    grant = store.approvals(run_id)[0]
    first_row = store.model_requests(run_id)[0]
    assert first_row.status == "SETTLED" and first_row.accounted_tokens == 12
    if changed == "ledger":
        with store.transaction():
            store.db.execute(
                "UPDATE model_requests SET data=? WHERE run_id=?",
                (first_row.model_copy(update={"status": "RESERVED"}).model_dump_json(), run_id),
            )
    store.close()
    public = (state / run_id / "run-setup.json").read_text()
    assert "synthetic-live-secret" not in public and "https://fixture.invalid" not in public
    decide(state, run_id, grant)
    if changed == "model":
        monkeypatch.setenv("HARNESS_MODEL_ID", "changed-model")
    elif changed == "endpoint":
        monkeypatch.setenv("HARNESS_MODEL_BASE_URL", "https://different.invalid/v1")
    calls = list(transport.calls)
    result = invoke(state, "continue", run_id)
    if changed:
        assert result.exit_code == 2, result.output
        assert len(requests) == 1 and transport.calls == calls
        assert transport.volume["code.py"] == original.encode()
    else:
        assert result.exit_code == 0, (result.output, result.exception)
        summary = json.loads(result.stdout)
        assert len(requests) == 2 and len(summary["model_requests"]) == 2
        assert summary["model_requests"][0] == first_row.model_dump(mode="json")
        assert all(row["accounted_tokens"] == 12 for row in summary["model_requests"])
        assert requests[-1]["messages"][-1]["role"] == "tool"
        assert all(row["cost_usd"] == "0.000028" for row in summary["usage"])
        assert transport.volume["code.py"] == b"fixed\n"
    assert "synthetic-live-secret" not in result.output
