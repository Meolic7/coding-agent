import pytest

from coding_harness.contracts.types import ExecutionRequest, new_id
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.docker


async def test_managed_shell_jobs_and_timeout_on_protocol_v1(docker_environment):
    env = docker_environment
    runner, run = env["runner"], env["run"]
    await runner.release_idle_container()
    runner.config = runner.config.model_copy(
        update={
            "persistent_shell": True,
            "background_processes": True,
            "command_timeout_seconds": 4,
        }
    )

    async def call(name, args):
        request = ExecutionRequest(
            run_id=run.run_id,
            attempt_id=new_id("attempt"),
            tool_call_id=new_id("call"),
            action=normalize(name, args, background_processes=True),
        )
        ident = await runner.prepare_execution(request)
        result = await runner.execute(request)
        await runner.result_committed(ident)
        return result

    async def shell(script, seconds=60):
        return await call(
            "run_command", {"argv": ["bash", "-c", script], "timeout_seconds": seconds}
        )

    first = await shell("mkdir -p example && cd example && export TASK_TEST=yes")
    assert first.status == "succeeded", first
    second = await shell('printf "%s" "$TASK_TEST:$PWD"; echo err >&2; false')
    assert (second.exit_code, second.stdout_preview, second.stderr_preview.strip()) == (
        1,
        "yes:/workspace/example",
        "err",
    )

    async def job(action, **args):
        return await call("background_process", dict(action=action, **args))

    params = {"argv": ["bash", "-c", "echo first; echo second; sleep 90"]}
    started = await job("start", **params)
    another = await job("start", **params)
    assert another.status == "succeeded" and (await job("start", **params)).status == "failed"
    jid = started.data["job_id"]
    assert (await job("poll", job_id=jid, max_bytes=6)).data["output"] == "first\n"
    assert "second" in (await job("stop", job_id=jid)).data["output"]
    assert not (await job("poll", job_id=jid)).data["running"]
    timeout = await shell("sleep 60", 180)
    assert timeout.error and timeout.error.code == "COMMAND_TIMEOUT"
    clean = await shell('echo "$PWD:${TASK_TEST-unset}"')
    assert clean.stdout_preview.strip() == "/workspace:unset"
    assert (await job("poll", job_id=another.data["job_id"])).status == "failed"
    pending = await job("start", **params)
    assert pending.status == "succeeded"
    await runner.ensure_quiescent()
    assert runner.task_container is None
