import asyncio
import json

import pytest

from coding_harness.contracts.types import (
    StopReason,
    TextDelta,
    ToolCallDelta,
    ToolResult,
    TurnCompleted,
)
from coding_harness.core.active_clock import active_timeout, approval_time
from coding_harness.runtime.dependency_approval import (
    DependencyApproval,
    decide,
    package_for,
    pending_request,
)
from coding_harness.runtime.dependency_images import ImageCache, recipe_for
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.contract


def command(argv, verification=None):
    args = {"argv": argv}
    if verification:
        args["verification"] = verification
    return [
        ToolCallDelta(index=0, tool_name="run_command", arguments_json=json.dumps(args)),
        TurnCompleted(stop_reason=StopReason.TOOLS),
    ]


@pytest.mark.parametrize("choice", ["skip", "install", "build_failure"])
async def test_real_check_approval_preserves_workspace_and_decision(
    system, store, tmp_path, choice
):
    probe = ("python", "-c", "import playwright")
    check = ("python", "tests/acceptance.py")
    missing = (1, "", "ModuleNotFoundError: No module named 'playwright'")
    runner = InMemoryRunner({"index.html": "original"}, {probe: missing, check: missing})
    title = "新增待办后刷新页面"
    executions_at_release = []

    async def release():
        executions_at_release.append(len(runner.executions))

    runner.release_idle_container = release

    class Images:
        installs = 0

        async def current(self):
            return "base", set()

        async def install(self, package):
            assert package == "playwright"
            self.installs += 1
            if choice == "build_failure":
                raise ValueError("registry unavailable")
            runner.command_results[check] = (0, "persisted", "")
            return "with-browser"

    images = Images()
    turns = [
        command(probe, title),
        command(probe, title),
        command(check),
        command(check, title),
        command(check, title),
        [TextDelta(text="Final"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    app, _, _, run = system(turns, runner=runner)
    runner.run_id = run.run_id
    runner.task_image = None
    app.loop.tools.dependency_approval = DependencyApproval(store, runner, images)
    task = asyncio.create_task(app.execute(run.run_id))
    try:
        async with asyncio.timeout(10):
            while (pending := pending_request(store.events(run.run_id))) is None:
                if task.done():
                    pytest.fail(str(task.result()))
                await asyncio.sleep(0.02)
            assert pending.payload["check"] == title
            assert len(runner.executions) == 3
            trace = read_trace(tmp_path / "control", run.run_id)
            assert trace.dependency_request["request"] == pending.payload["request"]
            decision = "skip" if choice == "skip" else "install"
            with pytest.raises(ValueError):
                decide(store, run.run_id, "stale", decision)
            decide(store, run.run_id, pending.payload["request"], decision)
            with pytest.raises(ValueError):
                decide(store, run.run_id, pending.payload["request"], decision)
            result = await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert result.run.status == "COMPLETED"
    kinds = [event.kind for event in store.events(run.run_id)]
    assert kinds.count("dependency.requested") == 1
    assert images.installs == (choice != "skip")
    assert executions_at_release == ([3] if choice == "install" else [])
    assert runner.files["index.html"] == "original"
    trace = read_trace(tmp_path / "control", run.run_id)
    assert not trace.dependency_request
    if choice == "install":
        assert "dependency.ready" in kinds and kinds.count("dependency.rechecked") == 1
        assert runner.task_image == "with-browser" and trace.verification == ""
    else:
        assert title in trace.verification
        assert ("dependency.failed" in kinds) == (choice == "build_failure")


async def test_approval_wait_suspends_and_restores_active_deadline():
    async with active_timeout(0.1) as clock:
        with approval_time():
            await asyncio.sleep(0.16)
        assert clock.excluded >= 0.15
        assert clock.deadline.when() is not None
        await asyncio.sleep(0)


def test_diagnostic_must_be_the_test_blocker():
    action = normalize("run_command", {"argv": ["python", "tests/test_core.py"]})
    result = ToolResult(
        tool_call_id="c",
        status="failed",
        exit_code=1,
        stderr_preview="ModuleNotFoundError: No module named 'playwright'\n"
        "During handling of the above exception...\nAssertionError: wrong total",
    )
    assert package_for(action, result) is None


async def test_concurrent_builds_publish_one_image_per_base(tmp_path):
    base = "sha256:" + "1" * 64
    child = "sha256:" + "2" * 64

    class Docker:
        built = 0

        async def call(self, argv, **kwargs):
            if argv[:2] == ["image", "inspect"]:
                if not self.built:
                    return DockerOutput(1, b"", b"No such image")
                metadata = json.dumps(child) + " " + json.dumps(base + ",apt:make")
                return DockerOutput(0, metadata.encode(), b"")
            if argv[0] == "build":
                assert argv[-1] == "-"
                assert b"apt-get install -y --no-install-recommends make" in kwargs["input_bytes"]
                await asyncio.sleep(0.02)
                self.built += 1
            return DockerOutput(0, b"", b"")

    docker = Docker()
    first, other = (ImageCache(tmp_path, base, docker) for _ in range(2))
    images = await asyncio.gather(first.install("apt:make"), other.install("apt:make"))
    assert images == [child, child] and docker.built == 1
    assert await other.current() == (child, {"apt:make"})
    for invalid in ["apt:foo;id", "apt:--option", "http://example.org/pkg"]:
        with pytest.raises(ValueError):
            recipe_for(invalid)
