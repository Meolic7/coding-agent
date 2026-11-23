import hashlib
import os
import shutil

import pytest

from coding_harness.contracts.types import ExecutionRequest, new_id
from coding_harness.runtime.sandbox_worker import WorkerError, WorkspaceTools, main
from coding_harness.tools.schema import normalize

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        os.open not in os.supports_dir_fd,
        reason="Image-side POSIX worker; Linux containers remain required",
    ),
]


def request(name, args):
    return ExecutionRequest(
        run_id=new_id("run"),
        attempt_id=new_id("attempt"),
        tool_call_id=new_id("call"),
        action=normalize(name, args),
    )


def test_read_edit_create_delete_preserve_expected_hash_and_bytes(tmp_path):
    tools = WorkspaceTools(tmp_path)
    original = b"first\r\nsecond\r\n"
    (tmp_path / "source.py").write_bytes(original)
    read = tools.execute(request("read_file", {"path": "source.py", "start_line": 2}))
    assert read.data["content"] == "second\r\n"
    assert read.data["content_hash"] == hashlib.sha256(original).hexdigest()
    tools.execute(
        request(
            "edit_file",
            {
                "path": "source.py",
                "operation": "update",
                "expected_hash": read.data["content_hash"],
                "content": "new\r\n",
            },
        )
    )
    assert (tmp_path / "source.py").read_bytes() == b"new\r\n"
    created = tools.execute(
        request(
            "edit_file",
            {
                "path": "中文 空格/new.txt",
                "operation": "create",
                "content": "hello",
            },
        )
    )
    tools.execute(
        request(
            "edit_file",
            {
                "path": "中文 空格/new.txt",
                "operation": "delete",
                "expected_hash": created.data["content_hash"],
            },
        )
    )
    assert not (tmp_path / "中文 空格" / "new.txt").exists()


def test_stale_hash_and_create_conflict_do_not_overwrite_existing_file(tmp_path):
    tools = WorkspaceTools(tmp_path)
    (tmp_path / "file").write_bytes(b"keep")
    with pytest.raises(WorkerError, match="FILE_CONFLICT"):
        tools.execute(
            request(
                "edit_file",
                {
                    "path": "file",
                    "operation": "update",
                    "expected_hash": "0" * 64,
                    "content": "bad",
                },
            )
        )
    with pytest.raises(FileExistsError):
        tools.execute(
            request("edit_file", {"path": "file", "operation": "create", "content": "bad"})
        )
    assert (tmp_path / "file").read_bytes() == b"keep"
    assert [path.name for path in tmp_path.iterdir()] == ["file"]


def test_file_tools_never_follow_links_to_host_canary(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    canary = tmp_path / "host-canary"
    canary.write_bytes(b"private")
    (root / "link").symlink_to(canary)
    with pytest.raises(WorkerError):
        WorkspaceTools(root).execute(request("read_file", {"path": "link"}))
    assert canary.read_bytes() == b"private"


def test_list_and_read_previews_are_bounded(tmp_path):
    tools = WorkspaceTools(tmp_path)
    for name in ["a.py", "b.py", "c.txt"]:
        (tmp_path / name).write_bytes(b"abcde")
    listing = tools.execute(request("list_files", {"glob": "*.py", "limit": 1}))
    assert len(listing.data["paths"]) == 1 and listing.truncated
    read = tools.execute(request("read_file", {"path": "a.py", "max_bytes": 2}))
    assert read.data["content"] == "ab" and read.truncated


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep unavailable for worker unit check")
def test_search_runs_fixed_ripgrep_arguments_and_honors_global_match_limit(tmp_path):
    (tmp_path / "source.txt").write_text("needle\nneedle\nneedle\n", encoding="utf-8")
    result = WorkspaceTools(tmp_path).execute(request("search", {"query": "needle", "limit": 2}))
    assert len(result.data["matches"]) == 2 and result.truncated
    assert result.data["matches"][0]["path"] == "source.txt"


def test_worker_entrypoint_refuses_controller_host_environment(monkeypatch):
    monkeypatch.delenv("HARNESS_EXECUTION_PROTOCOL", raising=False)
    assert main() == 4


def test_json_escaping_cannot_expand_tool_preview_beyond_model_budget(tmp_path):
    raw = b"\x01" * 32768
    (tmp_path / "controls.txt").write_bytes(raw)
    result = WorkspaceTools(tmp_path).execute(request("read_file", {"path": "controls.txt"}))
    assert result.truncated and len(result.model_dump_json().encode()) <= 30000
    assert result.data["content_hash"] == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize(
    ("pairs", "error"),
    [
        ([("first", "A"), ("missing", "B")], "EDIT_TEXT_NOT_FOUND"),
        ([("duplicate", "A")], "EDIT_TEXT_AMBIGUOUS"),
        ([("first", "A"), ("irst", "B")], "EDIT_TEXT_OVERLAP"),
    ],
)
def test_failed_replacements_preserve_original(tmp_path, pairs, error):
    from coding_harness.tools.replacements import ReplacementError

    original = b"first duplicate duplicate"
    target = tmp_path / "file"
    target.write_bytes(original)
    args = {
        "operation": "replace",
        "path": "file",
        "expected_hash": hashlib.sha256(original).hexdigest(),
        "edits": [{"old_text": old, "new_text": new} for old, new in pairs],
    }
    with pytest.raises(ReplacementError) as exc:
        WorkspaceTools(tmp_path).execute(request("edit_file", args))
    assert exc.value.code == error
    assert target.read_bytes() == original


def test_replace_preserves_unread_bytes_and_checks_hash(tmp_path):
    original = b"\xef\xbb\xbffirst\r\nsecond\r\n" + b"x" * 100000 + b"END"
    target = tmp_path / "file"
    target.write_bytes(original)
    tools = WorkspaceTools(tmp_path)
    read = tools.execute(request("read_file", {"path": "file", "max_bytes": 18}))
    assert read.truncated
    args = {
        "operation": "replace",
        "path": "file",
        "expected_hash": read.data["content_hash"],
        "edits": [
            {"old_text": "END", "new_text": ""},
            {"old_text": "first\nsecond", "new_text": "alpha\nbeta"},
        ],
    }
    expected = original.replace(b"first\r\nsecond", b"alpha\r\nbeta")[:-3]
    result = tools.execute(request("edit_file", args))
    assert target.read_bytes() == expected
    assert result.data["content_hash"] == hashlib.sha256(expected).hexdigest()
    with pytest.raises(WorkerError, match="FILE_CONFLICT"):
        tools.execute(request("edit_file", args))
    assert target.read_bytes() == expected


def test_focused_search_and_line_read(tmp_path):
    source = tmp_path / "notes.txt"
    source.write_bytes(b"one\r\nkey A\r\nkey B\r\nfour\r\n")
    tools = WorkspaceTools(tmp_path)
    result = tools.execute(request("search", {"query": "key", "context_lines": 2, "limit": 1}))
    (match,) = result.data["matches"]
    assert result.truncated and match["line"] == 2
    assert [s.rstrip("\r") for s in match["before"]] == ["one"]
    assert [s.rstrip("\r") for s in match["after"]] == ["key B", "four"]
    result = tools.execute(
        request("read_file", {"path": "notes.txt", "start_line": 2, "max_lines": 2})
    )
    assert result.data["content"] == "key A\r\nkey B\r\n"
    assert result.truncated
    assert result.data["content_hash"] == hashlib.sha256(source.read_bytes()).hexdigest()
