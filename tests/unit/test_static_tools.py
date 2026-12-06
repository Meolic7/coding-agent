import json

import pytest

from coding_harness.config import Config
from coding_harness.tools.diagnostics import parse_issues
from coding_harness.tools.schema import definitions, normalize

pytestmark = pytest.mark.unit


def test_static_tools_require_explicit_configuration():
    assert "code_intelligence" not in Config().model_dump()
    assert {"repo_map", "diagnostics"}.isdisjoint(t.name for t in definitions())
    assert normalize("repo_map", {}, code_intelligence=True).arguments == {}


@pytest.mark.parametrize(
    "kind,output",
    [
        ("mypy", "/tmp/src/a.py:3:2: error: invalid return  [return-value]"),
        ("tsc", "a.py(3,2): error TS1001: Example"),
        (
            "pyright",
            json.dumps(
                {
                    "generalDiagnostics": [
                        {
                            "file": "/tmp/src/a.py",
                            "range": {"start": {"line": 2, "character": 1}},
                            "message": "Example",
                            "severity": "error",
                        }
                    ]
                }
            ),
        ),
        (
            "ruff",
            json.dumps(
                [
                    {
                        "filename": "/tmp/src/a.py",
                        "location": {"row": 3, "column": 2},
                        "code": "F821",
                        "message": "Example",
                    }
                ]
            ),
        ),
    ],
)
def test_diagnostics_are_scoped_structured_and_capped(kind, output):
    (issue,) = parse_issues(kind, output, {"a.py"}, "/tmp/src")
    assert (issue["path"], issue["line"], issue["column"], issue["severity"]) == (
        "a.py",
        3,
        2,
        "error",
    )
    assert not parse_issues(kind, output, {"b.py"}, "/tmp/src")
    assert (
        len(parse_issues("mypy", "\n".join(["a.py:1:1: error: bad"] * 40), {"a.py"}, "/tmp/src"))
        == 30
    )


def test_missing_checker_returns_unavailable(tmp_path, monkeypatch):
    import tempfile

    from coding_harness.runtime.static_diagnostics import diagnose

    real = tempfile.TemporaryDirectory
    monkeypatch.setattr(tempfile, "TemporaryDirectory", lambda **kw: real(dir=tmp_path))
    monkeypatch.setattr("shutil.which", lambda _: None)

    class Fixture:
        def read_bytes(self, path):
            return b"x = 1", 5

    data = diagnose(Fixture(), ["a.py"])
    assert data["status"] == "unavailable" and data["issues"] == []
    assert data["detected"] == ["pyright", "mypy", "ruff"]
