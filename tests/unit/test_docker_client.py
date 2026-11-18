import asyncio
import sys

import pytest

from coding_harness.runtime.docker_client import BoundedProcess, DockerRPCError

pytestmark = pytest.mark.unit


class FakeProcess:
    def __init__(self, stdout=b"", stderr=b"", *, hang=False):
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        self.stdout.feed_data(stdout)
        self.stderr.feed_data(stderr)
        self.returncode = None
        self.stdin = None
        self.killed = False
        if not hang:
            self.stdout.feed_eof()
            self.stderr.feed_eof()

    async def wait(self):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def kill(self):
        self.killed, self.returncode = True, -9
        self.stdout.feed_eof()
        self.stderr.feed_eof()


async def test_combined_capture_is_bounded_while_both_streams_are_drained(monkeypatch):
    process = FakeProcess(b"a" * 2000, b"b" * 2000)
    calls = []

    async def spawn(*argv, **kwargs):
        calls.append((argv, kwargs))
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    result = await BoundedProcess("docker").call(["start", "literal $(command)"], limit=100)
    assert len(result.stdout) + len(result.stderr) == 100 and result.truncated
    assert calls[0][0] == ("docker", "start", "literal $(command)")
    assert "shell" not in calls[0][1]


async def test_transport_timeout_reaps_client_without_claiming_remote_stop(monkeypatch):
    process = FakeProcess(hang=True)

    async def spawn(*args, **kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(TimeoutError):
        await BoundedProcess("docker").call(["start", "id"], timeout_seconds=0.01)
    assert process.killed and process.returncode == -9


async def test_copy_limits_are_checked_before_writing_excess_bytes(monkeypatch, tmp_path):
    process = FakeProcess(b"12345")

    async def spawn(*args, **kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    path = tmp_path / "candidate.tar"
    with pytest.raises(DockerRPCError, match="SIZE_LIMIT"):
        await BoundedProcess("docker").copy_out(["cp", "id:/workspace/.", "-"], path, limit=4)
    assert path.stat().st_size <= 4 and process.killed


async def test_existing_destination_fails_before_starting_a_process(monkeypatch, tmp_path):
    async def spawn(*args, **kwargs):
        raise AssertionError("must not spawn")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    path = tmp_path / "existing"
    path.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        await BoundedProcess("docker").copy_out(["cp", "id:/workspace/.", "-"], path)
    assert path.read_bytes() == b"keep"


async def test_real_trusted_child_process_is_reaped_on_deadline(monkeypatch):
    original = asyncio.create_subprocess_exec
    children = []

    async def record_child(*args, **kwargs):
        child = await original(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_child)
    with pytest.raises(TimeoutError):
        await BoundedProcess(sys.executable).call(
            ["-I", "-c", "import time; time.sleep(30)"],
            timeout_seconds=0.05,
        )
    assert children and all(child.returncode is not None for child in children)
