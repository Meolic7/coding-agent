"""A reopened task keeps the original skill mount decision, even after settings change."""

import importlib
from pathlib import Path

import pytest

from coding_harness.contracts.types import Budget, RunStatus, content_hash
from coding_harness.core.application import Application
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.project_skills import Skill, publish
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


@pytest.mark.parametrize("shared", [False, True])
def test_reopen_uses_recorded_catalog_instead_of_current_library(
    store: SQLiteStore, tmp_path: Path, shared: bool
) -> None:
    run = Application.initialize_run(
        store, "请用$check", Budget(), content_hash("model"), content_hash("project"), "docker"
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    root = ".global-skills" if shared else ".agents/skills"
    skill = Skill("check", "Verify", f"{root}/check/SKILL.md", 5, implicit=False)
    publish(store, run.run_id, [skill], {})

    workspace: DockerWorkspace
    workspace, _ = importlib.import_module("test_docker_workspace").workspace_for(
        tmp_path, run, store
    )
    if not shared:
        # Even if a library has since appeared, a project-only volume has no library subpath.
        workspace.skill_library = tmp_path / "new-library"
        workspace.skill_library.mkdir()
    workspace._reopened()
    assert workspace.runner.global_skills is shared
    assert not workspace.exporter.global_skills
