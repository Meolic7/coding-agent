"""Unit tests for workspace_jobs per-operation default timeouts."""

import pytest

from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.workspace_jobs import (
    DEFAULT_JOB_TIMEOUT_SECONDS,
    HEAVY_JOB_TIMEOUT_SECONDS,
    default_timeout,
    run_job,
)

pytestmark = pytest.mark.unit


async def test_heavy_workspace_jobs_use_extended_default_timeout(monkeypatch, tmp_path):
    observed: list[tuple[str, float]] = []

    async def fake_call(self, argv, *, timeout_seconds, limit):
        observed.append((argv[3], timeout_seconds))
        return DockerOutput(0, b'{"status": "ok"}', b"")

    monkeypatch.setattr("coding_harness.runtime.workspace_jobs.BoundedProcess.call", fake_call)

    for op in ("snapshot", "archive", "volume-archive", "export", "capture"):
        assert default_timeout(op) == HEAVY_JOB_TIMEOUT_SECONDS
        await run_job(op, tmp_path)
    for op in ("verify-export", "verify-diff", "blocked", "checkpoint"):
        assert default_timeout(op) == DEFAULT_JOB_TIMEOUT_SECONDS
        await run_job(op, tmp_path)
    await run_job("export", tmp_path, timeout_seconds=12.5)

    assert observed == [
        ("snapshot", 180.0),
        ("archive", 180.0),
        ("volume-archive", 180.0),
        ("export", 180.0),
        ("capture", 180.0),
        ("verify-export", 30.0),
        ("verify-diff", 30.0),
        ("blocked", 30.0),
        ("checkpoint", 30.0),
        ("export", 12.5),
    ]
