"""The only file grant to a desktop task is its own frozen, read-only skill snapshot."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest

from coding_harness.config import SandboxConfig
from coding_harness.runtime.docker_plan import create_plan
from coding_harness.runtime.doctor import DockerReport
from coding_harness.runtime.global_skills import prepare_catalog
from coding_harness.runtime.project_skills import catalog

pytestmark = pytest.mark.unit

BODY = b"---\nname: audit\ndescription: Inspect totals\n---\nRead references/note.txt."
GUARD = b"policy:\n  allow_implicit_invocation: false"
DEST = "library/.global-skills/audit/"


def project_archive(root: Path, **files: bytes) -> Path:
    path = root / "import.tar"
    with tarfile.open(path, "w") as archive:
        for name, content in {"README.md": b"repo", **files}.items():
            info = tarfile.TarInfo("project/" + name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return path


@pytest.fixture
def library(tmp_path: Path) -> Path:
    root = tmp_path / "user" / ".agents" / "skills"
    skill = root / "audit"
    (skill / "references").mkdir(parents=True)
    (skill / "agents").mkdir()
    (skill / "SKILL.md").write_bytes(BODY)
    (skill / "references/note.txt").write_bytes(b"original note")
    (skill / "agents/openai.yaml").write_bytes(GUARD)
    (root / "unrelated.txt").write_bytes(b"not a skill")
    return root


@pytest.mark.parametrize("task", ["audit", "$audit-old", "$audit_extra", "abc$audit", "$$audit"])
def test_uninvoked_explicit_skill_never_enters_container(
    tmp_path: Path, library: Path, task: str
) -> None:
    path = project_archive(tmp_path)
    before = path.read_bytes()
    skills, skipped, _, _ = prepare_catalog(path, library, task)
    assert not skills and not skipped
    assert path.read_bytes() == before


def test_only_selected_skill_is_frozen_alongside_the_workspace(
    tmp_path: Path, library: Path
) -> None:
    path = project_archive(tmp_path)
    task = "请用$audit，检查金额，再用 $audit。"
    skills, skipped, _, _ = prepare_catalog(path, library, task)
    assert not skipped
    assert [(s.name, s.implicit, s.path) for s in skills] == [
        ("audit", False, ".global-skills/audit/SKILL.md")
    ]
    prompt, names = catalog(task, skills)
    assert names == ["audit"] and ".global-skills/audit/SKILL.md" in prompt
    assert "/coding-agent/.global-skills/" in prompt
    assert all(value not in prompt for value in ("original note", "Read references", str(library)))
    (library / "audit/references/note.txt").write_bytes(b"new host data")
    with tarfile.open(path, "r:") as tar:
        files = {item.name for item in tar if item.isfile()}
        assert files == {
            "project/README.md",
            DEST + "SKILL.md",
            DEST + "agents/openai.yaml",
            DEST + "references/note.txt",
        }
        ref = tar.extractfile(DEST + "references/note.txt")
        assert ref and ref.read() == b"original note"
        assert tar.getmember("library").uid == 10001


def test_project_skill_shadows_whole_bundle_even_when_explicit_only(
    tmp_path: Path, library: Path
) -> None:
    (library / "audit/agents/openai.yaml").write_bytes(b"policy: {}")
    path = project_archive(
        tmp_path,
        **{
            ".agents/skills/audit/SKILL.md": BODY.replace(b"Inspect totals", b"Local totals"),
            ".agents/skills/audit/agents/openai.yaml": GUARD,
        },
    )
    before = path.read_bytes()
    skills, skipped, _, _ = prepare_catalog(path, library, "check totals")
    assert not skipped and len(skills) == 1 and skills[0].description == "Local totals"
    assert catalog("check totals", skills) == ("", [])
    assert path.read_bytes() == before


def test_global_implicit_matching_is_respected_and_invalid_policy_is_not_relaxed(
    tmp_path: Path, library: Path
) -> None:
    policy = library / "audit/agents/openai.yaml"
    policy.write_bytes(b"policy: {}")
    skills, skipped, _, _ = prepare_catalog(project_archive(tmp_path), library, "Inspect totals")
    assert skills and skills[0].implicit and not skipped
    policy.write_bytes(b"policy:\n  allow_implicit_invocation: maybe")
    skills, skipped, _, _ = prepare_catalog(project_archive(tmp_path), library, "$audit")
    assert not skills and "global/audit" in skipped


def test_no_grant_for_cli_or_virtual_path_collision(tmp_path: Path, library: Path) -> None:
    path = project_archive(tmp_path, **{".GLOBAL-skills/existing.txt": b"project owned"})
    assert prepare_catalog(path, None, "$audit")[:2] == ([], {})
    skills, skipped, _, _ = prepare_catalog(path, library, "$audit")
    assert not skills and "global" in skipped
    with tarfile.open(path) as tar:
        assert all(name.startswith("project/") for name in tar.getnames())


def test_volume_layout_for_global_skills_uses_no_host_mount() -> None:
    image = "sha256:" + "e" * 64
    report = DockerReport.model_validate(
        dict(
            status="PREFLIGHT_READY_NOT_VERIFIED",
            daemon_reachable=True,
            server_os="linux",
            memory_limit=True,
            pids_limit=True,
            cpu_limit=True,
            seccomp=True,
            image_status="AVAILABLE",
            image_id=image,
            blockers=[],
        )
    )
    rid, aid = "run_" + "a" * 32, "attempt_" + "b" * 32
    with pytest.raises(ValueError, match="isolated"):
        create_plan(SandboxConfig(), report, rid, aid, ["true"], global_skills=True)
    plan = create_plan(
        SandboxConfig(), report, rid, aid, ["true"], project_subpath=True, global_skills=True
    )
    args = plan.argv
    mounts = [args[index + 1] for index, s in enumerate(args) if s == "--mount"]
    assert mounts == [
        f"type=volume,src=harness-{rid},dst=/workspace,volume-nocopy,volume-subpath=project",
        f"type=volume,src=harness-{rid},dst=/coding-agent,volume-nocopy,readonly,volume-subpath=library",
    ]
    assert args[args.index("--network") + 1] == "none"
