from contextlib import closing
from types import SimpleNamespace

import pytest
from test_apply_review import source

from coding_harness.contracts.evaluation import GradingResult
from coding_harness.contracts.types import (
    Budget,
    Decision,
    RunStatus,
    ToolAttempt,
    ToolResult,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.evaluation.sources import source_evidence
from coding_harness.runtime.desktop_acceptance import _commands, _reported
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.contract


def attempt(tool, args, code=0, status="succeeded", stdout=""):
    action = normalize(tool, args)
    cid = new_id("call")
    return ToolAttempt(
        attempt_id=new_id("attempt"),
        run_id="run",
        tool_call_id=cid,
        action=action,
        decision=Decision(
            effect="ALLOW",
            reason_code="test",
            policy_revision="p",
            action_hash=action.arguments_hash,
        ),
        status=status.upper(),
        result=ToolResult(tool_call_id=cid, status=status, exit_code=code, stdout_preview=stdout),
    )


def test_checks_follow_command_results_retests_skips_and_later_edits():
    check = {"argv": ["python", "verify.py"], "cwd": "src"}
    attempts = [
        attempt("run_command", {"argv": ["pytest", "--collect-only"]}),
        attempt("run_command", check | {"verification": "解析退款"}, 1, "failed"),
        attempt("run_command", check),
        attempt("edit_file", {"operation": "create", "path": "another", "content": "x"}),
        attempt("run_command", {"argv": ["pytest", "-q"]}, stdout="1 skipped in 0.01s"),
        attempt("run_command", {"argv": ["npm", "test"]}, None, "not_executed"),
    ]
    checks, others, missing = _commands(attempts)
    assert [row.status for row in checks] == ["失败", "通过", "测试已跳过", "未执行"]
    assert [row.superseded for row in checks] == [True, False, False, False]
    assert checks[1].cwd == "src" and checks[1].exit_code == 0 and checks[1].before_edit
    assert [row.command for row in others] == ["pytest --collect-only"]
    assert len(missing) == 3 and not any("失败" in line for line in missing)
    checks, _, missing = _commands(attempts + [attempt("run_command", check)])
    assert not checks[-1].before_edit and len(missing) == 2


def test_frozen_files_empty_missing_and_corrupt_manifests(tmp_path):
    state, run, _, root = source(tmp_path, original={}, proposed={})
    trace = read_trace(state, run.run_id)
    assert trace.acceptance.files_label == "0 个文件变更" and trace.acceptance.files == []
    assert trace.acceptance.unverified and trace.acceptance.requirements == [run.task_text]
    (root / "changes" / "changes.json").write_text("{}", encoding="utf-8")
    assert "数量未知" in read_trace(state, run.run_id).acceptance.files_label


def test_grade_is_bound_to_this_run_and_frozen_patch(tmp_path):
    state, run, _, _ = source(tmp_path)
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        evidence = {e.kind: e.payload for e in store.events(run.run_id)}
        prep, export = evidence["workspace.prepared"], evidence["workspace.exported"]
        binding = source_evidence(
            store,
            run.run_id,
            SimpleNamespace(
                snapshot_id=prep["snapshot_id"],
                baseline_manifest_hash=prep["manifest_hash"],
                changeset_hash=export["changeset_hash"],
            ),
        )
        for correct in (True, False):
            grader = Application.initialize_run(
                store, "grade", Budget(), "a" * 64, "b" * 64, "docker", purpose="grader"
            )
            store.transition(grader.run_id, RunStatus.RUNNING)
            grade = GradingResult(
                run_id=grader.run_id,
                fixture_id="fixture" if correct else "wrong",
                fixture_version="1",
                case="candidate",
                status="PASSED",
                image_id=binding.image_id,
                sandbox_config_hash="c" * 64,
                effective_timeout_seconds=30,
                manifest_hash="d" * 64,
                final_manifest_hash="e" * 64,
                exit_code=0,
                preparation_seconds=0,
                execution_seconds=1,
                total_seconds=1,
                package_version="1",
                source=binding
                if correct
                else binding.model_copy(update={"changeset_hash": "f" * 64}),
            )
            store.transition(
                grader.run_id, RunStatus.COMPLETED, final_output=grade.model_dump_json()
            )
    report = read_trace(state, run.run_id).acceptance
    assert report.grades == ["fixture · 通过 · 退出码 0"]
    assert dict((path, op) for op, path in report.files) == {
        "src/main.py": "update",
        "new.txt": "create",
        "old.txt": "delete",
    }


def test_explicit_unverified_items_are_separate_from_model_prose():
    assert (
        _reported("```md\n## 未验证项\n示例\n```\n## 未验证项\n- 手工拖拽\n## 结论\n好")
        == "- 手工拖拽"
    )
    assert _reported("全部完成") == ""
