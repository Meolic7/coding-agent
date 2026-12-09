import hashlib
import json

import pytest

from coding_harness.contracts.types import (
    ExecutionRequest,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
)
from coding_harness.runtime.file_read import page_frame
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.contract


def read(store, raw=b"", **arguments):
    request = ExecutionRequest(
        run_id=store.run_id,
        attempt_id="attempt",
        tool_call_id="call",
        action=normalize("read_file", {"path": "a", **arguments}),
    )
    return page_frame(request, b"READ/1 call\n" + raw, store)


def test_pages_reconstruct_exact_version_across_reopen_and_reject_wrong_source(tmp_path):
    run = "run_" + "a" * 32
    store = LocalArtifacts(tmp_path, run)
    raw = ("中\r\n" * 210 + "图😀" * 4700 + '\n"\\' * 150 + "\nend").encode()
    first = read(store, raw)
    assert first.data["content"] == "中\r\n" * 200
    ref = first.data["read_ref"]
    assert read(store, raw).data["read_ref"] == ref
    frozen = first.model_dump_json()
    assert read(store, b"new").data["content"] == "new"
    store = LocalArtifacts(tmp_path, run)
    page = first
    parts = [page.data["content"]]
    split_line = False
    while page.truncated:
        split_line |= page.data["next_column"] > 1
        page = read(
            store,
            read_ref=ref,
            start_line=page.data["next_line"],
            start_column=page.data["next_column"],
        )
        assert page.data["content_hash"] == hashlib.sha256(raw).hexdigest()
        parts.append(page.data["content"])
    assert split_line and "".join(parts).encode() == raw
    assert first.model_dump_json() == frozen
    assert read(store, read_ref=ref, path="other").error.code == "READ_REFERENCE_UNAVAILABLE"
    assert (
        read(LocalArtifacts(tmp_path, "run_" + "b" * 32), read_ref=ref).error.code
        == "READ_REFERENCE_UNAVAILABLE"
    )


def test_small_and_escaped_files_keep_valid_page_boundaries(tmp_path):
    store = LocalArtifacts(tmp_path, "run_" + "c" * 32)
    assert read(store, b"small").data.keys() == {"simulated", "content_hash", "content"}
    raw = b"\x01" * 18000
    first = read(store, raw, max_lines=1)
    assert len(first.model_dump_json().encode()) < 30000
    assert first.data["next_column"] == len(first.data["content"]) + 1
    assert read(store, "字".encode(), max_bytes=1).error.code == "READ_BYTE_LIMIT_TOO_SMALL"
    assert read(store, b"abc", start_column=5).error.code == "READ_COLUMN_OUT_OF_RANGE"
    assert read(store, b"\xff").error.code == "UNSUPPORTED_ENCODING"


async def test_sent_tool_message_survives_edit_delete_and_followup(system, monkeypatch):
    text = "\n".join(f"line {i}" for i in range(220))
    ref = "artifact_" + "d" * 32
    monkeypatch.setattr("coding_harness.testing.new_id", lambda kind: ref)
    steps = [
        ("read_file", {"path": "a"}),
        (
            "edit_file",
            {
                "path": "a",
                "operation": "delete",
                "expected_hash": hashlib.sha256(text.encode()).hexdigest(),
            },
        ),
        ("read_file", {"path": "a", "read_ref": ref, "start_line": 201}),
    ]
    turns = [
        [
            ToolCallDelta(index=0, tool_name=name, arguments_json=json.dumps(args)),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ]
        for name, args in steps
    ]
    turns.append([TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)])
    app, runner, model, run = system(turns, runner=InMemoryRunner({"a": text}, {}))
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED" and "a" not in runner.files
    history = [
        next(m for m in req.messages if m.tool_result).model_dump_json()
        for req in model.requests[1:]
    ]
    assert len(set(history)) == 1
    result = model.requests[-1].messages[-1].tool_result
    assert result.data["content"] == "\n".join(text.splitlines()[200:])
