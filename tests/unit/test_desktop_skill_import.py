"""Windows skill installation operates only on temporary workspaces and local fixtures."""

import importlib
import sys
from pathlib import Path
from types import ModuleType

import pytest

from coding_harness.runtime.windows_files import WindowsFiles

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop"),
]

SKILL = "\ufeff---\r\nname: check-ui\r\ndescription: 检查页面\r\n---\r\nRead references/notes.md."
POLICY = b"policy:\n  allow_implicit_invocation: false\n"


@pytest.fixture
def importer(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    return importlib.import_module("desktop_skill_import")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "项目"
    path.mkdir()
    return path


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "下载的技能"
    path.mkdir()
    (path / "SKILL.md").write_bytes(SKILL.encode())
    return path


@pytest.mark.parametrize("parent", [".", ".agents", ".agents/skills"])
def test_explicit_preview_then_atomic_folder_install(
    importer: ModuleType, project: Path, source: Path, parent: str
) -> None:
    (project / parent).mkdir(parents=True, exist_ok=True)
    (source / "references").mkdir()
    (source / "references/notes.md").write_bytes(b"notes")
    (source / "scripts").mkdir()
    (source / "scripts/main.py").write_bytes(b"raise RuntimeError('must not run')")
    (source / "assets").mkdir()
    (source / "assets/a.bin").write_bytes(b"\x00\xff")
    (source / "__pycache__").mkdir()
    (source / "__pycache__/foo.pyc").write_bytes(b"cache")
    plan = importer.prepare_import(project, source, "folder")
    assert plan.name == "check-ui" and plan.description == "检查页面" and plan.implicit
    assert plan.count == 4 and plan.size == sum(
        len(p.read_bytes()) for p in source.rglob("*") if p.is_file() and p.suffix != ".pyc"
    )
    assert not list((project / parent).iterdir())
    assert plan.destination == project / ".agents/skills/check-ui"
    plan.install()
    assert sorted(
        p.relative_to(plan.destination).as_posix()
        for p in plan.destination.rglob("*")
        if p.is_file()
    ) == ["SKILL.md", "assets/a.bin", "references/notes.md", "scripts/main.py"]
    for path in ("SKILL.md", "assets/a.bin", "references/notes.md", "scripts/main.py"):
        assert (plan.destination / path).read_bytes() == (source / path).read_bytes()
    assert not list(project.glob(".import-skill-*"))
    with pytest.raises(ValueError, match="同名"):
        plan.install()


def test_single_file_respects_policy_without_importing_siblings(
    importer: ModuleType, project: Path, source: Path
) -> None:
    (source / "agents").mkdir()
    (source / "agents/openai.yaml").write_bytes(POLICY)
    (source / ".env").write_bytes(b"secret")
    plan = importer.prepare_import(project, source / "SKILL.md", "file")
    assert not plan.implicit and plan.count == 2
    plan.install()
    assert (plan.destination / "agents/openai.yaml").read_bytes() == POLICY
    assert not (plan.destination / ".env").exists()


@pytest.mark.parametrize("file", ["SKILL.md", "agents/openai.yaml", "references/more.md"])
def test_revalidate_changes_before_commit(
    importer: ModuleType, project: Path, source: Path, file: str
) -> None:
    plan = importer.prepare_import(project, source, "folder")
    (source / file).parent.mkdir(exist_ok=True)
    if file == "agents/openai.yaml":
        (source / file).write_bytes(POLICY)
    else:
        with (source / file).open("ab") as out:
            out.write(b"\nchanged")
    with pytest.raises(ValueError, match="发生变化"):
        plan.install()
    assert not list(project.iterdir())


def test_does_not_replace_concurrent_destination(
    importer: ModuleType, project: Path, source: Path
) -> None:
    plan = importer.prepare_import(project, source, "folder")
    plan.destination.mkdir(parents=True)
    sentinel = plan.destination / "SKILL.md"
    sentinel.write_bytes(b"new")
    with pytest.raises(ValueError, match="同名"):
        plan.install()
    assert sentinel.read_bytes() == b"new"


@pytest.mark.parametrize(
    "name", ["../outside", "NUL", "con", "A_B", "a" * 65, "build", "folder/foo"]
)
def test_reject_bad_target(importer: ModuleType, project: Path, source: Path, name: str) -> None:
    (source / "SKILL.md").write_bytes(SKILL.replace("check-ui", name).encode())
    with pytest.raises(ValueError):
        importer.prepare_import(project, source, "folder")
    assert not list(project.iterdir())


@pytest.mark.parametrize(
    "file", [".env.private", "id_rsa", "client.pem", "credentials.json", "huge.bin"]
)
def test_no_partial_import_of_unsafe_or_large_attachments(
    importer: ModuleType, project: Path, source: Path, file: str
) -> None:
    (source / file).write_bytes(b"a" * (2 * 1024 * 1024 + 1) if file == "huge.bin" else b"private")
    with pytest.raises(ValueError):
        importer.prepare_import(project, source, "folder")
    assert not list(project.iterdir())


@pytest.mark.parametrize("where", ["source", "destination", "policy"])
def test_directory_junction_is_never_followed(
    importer: ModuleType, project: Path, source: Path, tmp_path: Path, where: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    target = {
        "source": source / "references",
        "destination": project / ".agents",
        "policy": source / "agents",
    }[where]
    importlib.import_module("_winapi").CreateJunction(str(outside), str(target))
    try:
        with pytest.raises(ValueError):
            if where == "policy":
                importer.prepare_import(project, source / "SKILL.md", "file")
            else:
                importer.prepare_import(project, source, "folder")
        assert not list(outside.iterdir())
    finally:
        target.rmdir()


@pytest.mark.parametrize("kind", ["folder", "file"])
def test_hardlinked_source_is_rejected(
    importer: ModuleType, project: Path, source: Path, tmp_path: Path, kind: str
) -> None:
    (tmp_path / "another").hardlink_to(source / "SKILL.md")
    with pytest.raises(ValueError):
        importer.prepare_import(project, source if kind == "folder" else source / "SKILL.md", kind)


def test_failed_publication_leaves_no_project_changes(
    importer: ModuleType, project: Path, source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = importer.prepare_import(project, source, "folder")

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("simulated")

    monkeypatch.setattr(WindowsFiles, "move_directory", fail)
    with pytest.raises(ValueError):
        plan.install()
    assert not list(project.iterdir())
