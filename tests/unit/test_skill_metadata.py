"""A native file picker has no trusted directory name until metadata validation."""

import io

import pytest

from coding_harness.runtime.project_skills import parse_header, parse_policy

pytestmark = pytest.mark.unit


def header(name: str) -> io.BytesIO:
    return io.BytesIO(
        f"\ufeff---\r\nname: {name}\r\ndescription: >-\r\n  检查\r\n  代码\r\n---\r\n规则".encode()
    )


def test_import_name_is_derived_and_workspace_enforces_the_same_name() -> None:
    skill = header("check-2")
    assert parse_header(skill) == ("check-2", "检查 代码", 7)
    assert skill.read() == "规则".encode()
    assert parse_header(header("check-2"), "check-2")[0] == "check-2"
    with pytest.raises(ValueError, match="目录名"):
        parse_header(header("check-2"), "different")


@pytest.mark.parametrize(
    "name",
    ["../escape", "a--b", "A", "-start", "tail-", "a_b", "a" * 65, "[]", "abc\nname: xyz", ""],
)
def test_import_does_not_turn_invalid_metadata_into_a_path(name: str) -> None:
    with pytest.raises(ValueError):
        parse_header(header(name))


def test_import_and_workspace_share_explicit_invocation_policy() -> None:
    assert not parse_policy(io.BytesIO(b"policy:\n  allow_implicit_invocation: false"))
    assert parse_policy(io.BytesIO(b"interface:\n  display_name: Example"))
    with pytest.raises(ValueError):
        parse_policy(io.BytesIO(b"policy:\n  allow_implicit_invocation: maybe"))
