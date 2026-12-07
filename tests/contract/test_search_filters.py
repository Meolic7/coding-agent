"""Contract tests for regex, glob, and case-insensitive search filters."""

import json

import pytest
from pydantic import ValidationError

from coding_harness.contracts.types import (
    ExecutionRequest,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
)
from coding_harness.runtime.docker_runner import _WORKER, _worker_command
from coding_harness.runtime.text_search_worker import (
    text_search_command,
    uses_extended_text_search,
)
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.schema import normalize
from coding_harness.tools.search_context import matches_search_glob

pytestmark = pytest.mark.contract


def test_search_filter_defaults_preserve_action_identity():
    base = normalize("search", {"query": "encode"})
    explicit = normalize(
        "search",
        {
            "query": "encode",
            "mode": "text",
            "regex": False,
            "glob": None,
            "ignore_case": False,
            "context_lines": 0,
        },
    )
    assert base == explicit
    assert set(base.arguments) == {"query", "path", "limit"}


def test_search_rejects_invalid_glob_and_regex_on_symbol_mode():
    for bad_glob in ("/etc/*", "../escape/*.py", "src\\*.py", ""):
        with pytest.raises(ValidationError):
            normalize("search", {"query": "x", "glob": bad_glob})
    with pytest.raises(ValidationError):
        normalize("search", {"query": "foo", "mode": "definition", "regex": True})
    with pytest.raises(ValidationError):
        normalize("search", {"query": "foo", "mode": "references", "ignore_case": True})


def test_matches_search_glob_supports_extensions_recursive_paths_and_negation():
    assert matches_search_glob("src/pkg/app.py", "*.py")
    assert not matches_search_glob("src/pkg/readme.md", "*.py")
    assert matches_search_glob("src/pkg/app.py", "src/**/*.py")
    assert matches_search_glob("src/app.py", "src/**/*.py")
    assert not matches_search_glob("tests/test_app.py", "src/**/*.py")
    assert not matches_search_glob("tests/sub/test_app.py", "!tests/**")
    assert matches_search_glob("src/app.py", "!tests/**")


def test_docker_worker_command_routes_extended_text_search_for_v1_images():
    plain_action = normalize("search", {"query": "hello"})
    plain_req = ExecutionRequest(
        run_id="run_" + "1" * 32,
        attempt_id="attempt_" + "1" * 32,
        tool_call_id="call_1",
        action=plain_action,
    )
    assert not uses_extended_text_search(plain_req)
    assert _worker_command(plain_req) == _WORKER

    regex_action = normalize("search", {"query": "def\\s+foo", "regex": True, "glob": "*.py"})
    regex_req = ExecutionRequest(
        run_id="run_" + "1" * 32,
        attempt_id="attempt_" + "2" * 32,
        tool_call_id="call_2",
        action=regex_action,
    )
    assert uses_extended_text_search(regex_req)
    assert _worker_command(regex_req) == text_search_command()


async def test_search_regex_glob_ignore_case_and_invalid_regex_in_loop(system):
    runner = InMemoryRunner(
        {
            "src/codec.py": "def EncodeValue(x):\n    return x\n",
            "tests/test_codec.py": "def EncodeValue(x):\n    pass\n",
            "docs/notes.md": "def encode_value(x):\n",
        },
        {},
    )
    turns = [
        [
            ToolCallDelta(
                index=0,
                tool_name="search",
                arguments_json=json.dumps(
                    {
                        "query": r"def\s+encode\w+\(",
                        "regex": True,
                        "ignore_case": True,
                        "glob": "!tests/**",
                    }
                ),
            ),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ],
        [
            ToolCallDelta(
                index=0,
                tool_name="search",
                arguments_json=json.dumps({"query": "EncodeValue", "glob": "*.py"}),
            ),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ],
        [
            ToolCallDelta(
                index=0,
                tool_name="search",
                arguments_json=json.dumps({"query": "[unclosed", "regex": True}),
            ),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ],
        [
            ToolCallDelta(
                index=0,
                tool_name="search",
                arguments_json=json.dumps(
                    {"query": "EncodeValue", "mode": "definition", "glob": "!tests/**"}
                ),
            ),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ],
        [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    app, _, model, run = system(turns, runner=runner)
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    results = [m.tool_result for m in model.requests[-1].messages if m.tool_result]

    assert [m["path"] for m in results[0].data["matches"]] == ["docs/notes.md", "src/codec.py"]
    assert [m["path"] for m in results[1].data["matches"]] == [
        "src/codec.py",
        "tests/test_codec.py",
    ]
    assert results[2].status == "failed"
    assert results[2].error.code == "INVALID_REGEX"
    assert results[2].error.retryable is True
    assert [m["path"] for m in results[3].data["matches"]] == ["src/codec.py"]


def test_search_normalizes_common_model_argument_variants_safely():
    # Leading def/class keywords in definition mode map to exact symbol identity.
    assert normalize("search", {"query": "def eval_sum", "mode": "definition"}) == normalize(
        "search", {"query": "eval_sum", "mode": "definition"}
    )
    assert normalize(
        "search", {"query": "class ExceptionInfo:", "mode": "definition"}
    ) == normalize("search", {"query": "ExceptionInfo", "mode": "definition"})
    assert normalize("search", {"query": "async def run_job()", "mode": "definition"}) == normalize(
        "search", {"query": "run_job", "mode": "definition"}
    )

    # `pattern` alias -> `query`, empty `path` -> `.`, upper-bound clamps -> cap.
    assert normalize(
        "search", {"pattern": "DONT_REWRITE", "path": "", "limit": 200, "context_lines": 40}
    ) == normalize(
        "search", {"query": "DONT_REWRITE", "path": ".", "limit": 100, "context_lines": 20}
    )

    # Security and ambiguity boundaries stay strictly enforced.
    for bad in (
        {"query": "a", "pattern": "b"},
        {"pattern": ""},
        {"query": "x", "path": "/etc"},
        {"query": "x", "path": "../escape"},
        {"query": "x", "limit": 0},
        {"query": "x", "limit": True},
        {"query": "x", "context_lines": -1},
        {"query": "def two words", "mode": "definition"},
    ):
        with pytest.raises(ValidationError):
            normalize("search", bad)
