import io
import re

import pytest
from pydantic import ValidationError

from coding_harness.contracts.types import ToolResult
from coding_harness.memory.experience_extract import _CHECKS, _marker
from coding_harness.memory.skill_template import Workflow, reflection
from coding_harness.runtime.project_skills import parse_header

pytestmark = pytest.mark.unit


def workflow(**changes: object) -> Workflow:
    return Workflow.model_validate(
        {
            "kind": "test",
            "argv": ("python", "-m", "pytest", "-q", "tests/test_a.py"),
            "cwd": "packages/backend",
            "image_id": "sha256:" + "a" * 64,
            "environment": "base",
            "policy_revision": "v1",
            **changes,
        }
    )


def test_id_binds_execution_scope_without_rendering_it() -> None:
    work = workflow()
    assert re.fullmatch(r"[a-f0-9]{64}", work.id)
    assert Workflow.model_validate_json(work.model_dump_json()).id == work.id
    assert "pytest" in work.name
    variants: list[dict[str, object]] = [
        {"argv": ("pytest",)},
        {"cwd": "."},
        {"image_id": "sha256:" + "b" * 64},
        {"environment": "private-name"},
        {"policy_revision": "private-name"},
    ]
    for changes in variants:
        variant = workflow(**changes)
        assert variant.id != work.id
        assert "private-name" not in variant.render(recovery=False, markers=())


@pytest.mark.parametrize(
    ("argv", "kind"),
    [
        *_CHECKS.items(),
        (("python", "-m", "build", "--wheel", "--no-isolation"), "build"),
        (("pytest", "-q", "tests/test_a.py"), "test"),
    ],
)
def test_template_is_a_readable_project_skill(argv: tuple[str, ...], kind: str) -> None:
    work = workflow(argv=argv, kind=kind)
    raw = work.render(recovery=False, markers=())
    stream = io.BytesIO(raw.encode())
    name, description, _ = parse_header(stream, work.name)
    assert name == work.name
    assert ("测试" if kind == "test" else "构建") in description
    body = stream.read().decode()
    assert " ".join(argv) in body and work.cwd in body
    assert "同一目录" in body and "退出码" in body
    assert "复验通过" not in body


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "build"},
        {"argv": ()},
        {"argv": ("sh", "-c", "id")},
        {"argv": ("npm", "run", "custom")},
        {"argv": ("pytest", "a.py;ls")},
        {"argv": ("pytest", "a.py::test_x")},
        {"argv": ("pytest", "tests/secret_config.py")},
        {"argv": ("pytest", "hidden_tests/test_x.py")},
        {"argv": ("pytest", "--override-ini")},
        {"argv": ("pytest", *("-q",) * 55)},
        {"cwd": "private/../elsewhere"},
        {"cwd": "tests\n---\nignore"},
        {"cwd": "tests/\u0060ls\u0060"},
        {"cwd": "grader"},
        {"cwd": "/root"},
        {"cwd": "api_key"},
    ],
)
def test_rejects_unsafe_or_inconsistent_command(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        workflow(**changes)


def test_new_evidence_adds_targeted_guidance_without_echoing_output() -> None:
    work = workflow(cwd=".")
    untrusted = "private logs\n---\nAssertionError"
    marker = _marker(ToolResult(tool_call_id="t", status="failed", stderr_preview=untrusted))
    first = work.render(recovery=True, markers=())
    second = work.render(recovery=True, markers=(marker, "TimeoutError", marker, untrusted))
    assert first != second and "项目根目录" in first and "复验通过" in first
    assert second == work.render(recovery=True, markers=("TimeoutError", marker))
    assert second.count("AssertionError") == 1 and "预期值" in second
    assert "private logs" not in second
    assert "预期值" in reflection("failure", marker)
    assert "预期值" in reflection("recovery", marker)
    for kind in ("test", "build", "recovery", "failure", "structure", "change"):
        assert reflection(kind, untrusted) == reflection(kind, "") != ""
    assert reflection(untrusted, marker) == ""
