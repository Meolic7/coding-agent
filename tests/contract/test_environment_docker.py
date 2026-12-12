"""Opt-in Docker acceptance for desktop environment changes, without a model or packages."""

import asyncio
import os
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config, SandboxConfig
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted, content_hash
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.dependency_approval import decide, pending_request
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.doctor import docker_report
from coding_harness.runtime.environment_build import EnvironmentCache
from coding_harness.runtime.environment_plan import make_plan
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker
MANIFEST = "requirements.txt"
FIRST = "# offline test\n"
SECOND = "# offline test changed\n"
CHECK = """\
import socket, sys
from pathlib import Path
assert sys.prefix == '/opt/project', sys.prefix
assert {name for _, name in socket.if_nameindex()} == {'lo'}
print(sys.prefix)
"""


def _script() -> ScriptDefinition:
    check = (
        CHECK
        + f"assert Path({MANIFEST!r}).read_text() == {SECOND!r}\n"
        + "assert Path('keep.txt').read_text() == 'retained'\n"
    )
    background = check + "Path('/tmp/background-ready').touch()\n"
    verify = (
        check
        + """\
import time
for _ in range(100):
    if Path('/tmp/background-ready').is_file():
        break
    time.sleep(0.05)
else:
    raise AssertionError('Background did not confirm the isolated environment')
"""
    )
    return ScriptDefinition(
        turns=[
            _tool("read_file", {"path": MANIFEST}),
            _tool("run_command", {"argv": ["python", "-c", CHECK]}),
            _tool("edit_file", {"operation": "create", "path": "keep.txt", "content": "retained"}),
            _tool("read_file", {"path": MANIFEST}),
            _tool(
                "edit_file",
                {
                    "operation": "update",
                    "path": MANIFEST,
                    "expected_hash": content_hash(FIRST),
                    "content": SECOND,
                },
            ),
            _tool("run_command", {"argv": ["python", "-c", check]}),
            _tool("background_process", {"action": "start", "argv": ["python", "-c", background]}),
            _tool("run_command", {"argv": ["python", "-c", verify]}),
            [TextDelta(text="Verified."), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )


async def test_manifest_rebuild_retains_offline_workspace_and_reuses_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_DESKTOP_VERIFICATION", "1")
    monkeypatch.setenv("HARNESS_DESKTOP_ENVIRONMENT", "1")
    config = Config(
        sandbox=SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE"), background_processes=True)
    )
    report = await asyncio.to_thread(docker_report, config.sandbox)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)
    assert report.image_id is not None
    state = tmp_path / "state"
    project = tmp_path / ("offline-" + uuid4().hex)
    project.mkdir()
    (project / MANIFEST).write_bytes(FIRST.encode())
    project_id = content_hash(str(project.resolve()))
    plans = [
        make_plan({MANIFEST: data.encode()}, report.image_id, project_id)
        for data in (FIRST, SECOND)
    ]
    client = DockerCLI()
    cache = EnvironmentCache(state, report.image_id, client)
    for plan in plans:
        assert await cache.lookup(plan) is None
    try:
        with closing(SQLiteStore(state / "state.sqlite3")) as store:
            # Fresh runs share the same project fingerprint but no workspace volume.
            for expected_requests in (2, 0):
                app, run, workspace = build_docker_run(
                    state,
                    config,
                    _script(),
                    project,
                    "Check project environment",
                    lambda _: None,
                    store,
                    report,
                    client=client,
                )
                task = asyncio.create_task(app.execute(run.run_id))
                approvals: list[str] = []
                try:
                    async with asyncio.timeout(600):
                        while not task.done():
                            event = pending_request(store.events(run.run_id))
                            if event:
                                assert event.payload.get("kind") == "environment"
                                assert len(approvals) < expected_requests
                                request = event.payload["request"]
                                assert isinstance(request, str) and request not in approvals
                                approvals.append(request)
                                decide(store, run.run_id, request, "install")
                            await asyncio.sleep(0.1)
                        summary = await task
                    assert summary.run.status == "COMPLETED", summary.run.error
                    attempts = store.attempts(run.run_id)
                    assert not [a for a in attempts if a.status != "SUCCEEDED"]
                    commands = [a.result for a in attempts if a.action.tool_name == "run_command"]
                    assert len(commands) == 3
                    for result in commands:
                        assert result and result.exit_code == 0
                        assert result.stdout_preview.strip() == "/opt/project"
                    assert len(approvals) == expected_requests
                    assert (project / MANIFEST).read_bytes() == FIRST.encode()
                    assert not (project / "keep.txt").exists()
                    patch = (workspace.root / "changes/changes.patch").read_text(encoding="utf-8")
                    assert "+retained" in patch and "+" + SECOND in patch
                    first, second = await cache.lookup(plans[0]), await cache.lookup(plans[1])
                    assert first and second and first != second
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    if workspace.volume_created:
                        await workspace.cleanup()
    finally:
        # Only remove the two initially absent, unique per-test manifest tags.
        await asyncio.gather(*(cache.clean(plan) for plan in plans))
