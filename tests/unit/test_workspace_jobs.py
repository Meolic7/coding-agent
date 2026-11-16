import os

import pytest

from coding_harness.runtime.workspace_jobs import run_job

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        os.open not in os.supports_dir_fd,
        reason="M1 snapshot jobs need Linux/POSIX descriptor APIs",
    ),
]


async def test_fixed_subprocess_jobs_roundtrip_without_executing_project_code(tmp_path):
    project = tmp_path / "项目"
    project.mkdir()
    (project / "source.py").write_text(
        "raise AssertionError('never import project')\n", encoding="utf-8"
    )
    snapshot = tmp_path / "snapshot"
    response = await run_job("snapshot", project, snapshot)
    assert response["manifest_hash"]
    archive = tmp_path / "snapshot.tar"
    await run_job("archive", snapshot, archive)
    result = await run_job("export", archive, snapshot, tmp_path / "changes")
    assert result["complete"] is True
    assert '"changes": []' in (tmp_path / "changes" / "changes.json").read_text(encoding="utf-8")


async def test_job_timeout_is_enforced_by_reaping_the_worker(monkeypatch, tmp_path):
    calls = []

    async def stalled(self, *args, **kwargs):
        calls.append(kwargs["timeout_seconds"])
        raise TimeoutError("injected transport deadline")

    monkeypatch.setattr("coding_harness.runtime.workspace_jobs.BoundedProcess.call", stalled)
    with pytest.raises(TimeoutError):
        await run_job("snapshot", tmp_path, tmp_path / "out", timeout_seconds=0.01)
    assert calls == [0.01]


async def test_project_root_symlink_is_not_canonicalized_past_snapshot_validation(tmp_path):
    from coding_harness.runtime.workspaces import WorkspaceError

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(WorkspaceError):
        await run_job("snapshot", link, tmp_path / "snapshot")
    assert not (tmp_path / "snapshot" / "manifest.json").exists()
