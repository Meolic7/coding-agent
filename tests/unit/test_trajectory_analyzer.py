import importlib.util
import json
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest

from coding_harness.contracts.types import (
    Budget,
    Decision,
    ErrorInfo,
    Message,
    ProposedAction,
    Run,
    RunStatus,
    Session,
    ToolAttempt,
    ToolCall,
    ToolResult,
    Usage,
    action_hash,
    content_hash,
    new_id,
)
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "analyze_trajectories.py"
_SPEC = importlib.util.spec_from_file_location("analyze_trajectories", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
analyzer = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(analyzer)


def _allow(action: ProposedAction) -> Decision:
    return Decision(
        effect="ALLOW",
        reason_code="ALLOWED",
        policy_revision="m0-workspace-v1",
        action_hash=action.arguments_hash,
    )


def _seed_run(
    state_dir: Path,
    *,
    status: RunStatus = RunStatus.COMPLETED,
    error: ErrorInfo | None = None,
    edit_ok: bool = True,
    edit_fuzzy: bool = False,
    edit_failures: int = 0,
    verify_exit_code: int | None = 0,
) -> str:
    store = SQLiteStore(state_dir / "state.sqlite3")
    try:
        session = Session(session_id=new_id("session"), project_id=content_hash("proj"))
        store.create_session(session)
        run = Run(
            run_id=new_id("run"),
            session_id=session.session_id,
            task_text="Fix bug",
            execution_mode="docker",
            model_config_hash=content_hash("model"),
            budget=Budget(),
        )
        store.create_run(run)
        store.transition(run.run_id, RunStatus.RUNNING)
        store.append_message(Message(run_id=run.run_id, role="user", content="Fix bug"))

        turn_id = new_id("turn")
        calls = [
            ToolCall(
                tool_call_id=new_id("call"),
                model_turn_id=turn_id,
                tool_name="read_file",
                arguments={"path": "a.py"},
            ),
            ToolCall(
                tool_call_id=new_id("call"),
                model_turn_id=turn_id,
                tool_name="search",
                arguments={"query": "foo"},
            ),
        ]
        store.record_turn(
            Message(
                run_id=run.run_id,
                role="assistant",
                content="",
                model_turn_id=turn_id,
                tool_calls=calls,
            ),
            Usage(
                input_tokens=1000,
                cached_input_tokens=800,
                output_tokens=120,
                request_count=1,
                source="provider",
            ),
        )
        store.event(
            run.run_id,
            "tool.parallel_batch",
            {"batch_id": "b1", "model_turn_id": turn_id, "size": 2},
        )
        for call in calls:
            action = ProposedAction(
                tool_name=call.tool_name,
                arguments=call.arguments,
                arguments_hash=action_hash(call.tool_name, call.arguments),
            )
            attempt = ToolAttempt(
                attempt_id=new_id("attempt"),
                run_id=run.run_id,
                tool_call_id=call.tool_call_id,
                action=action,
                decision=_allow(action),
                status="PREPARED",
            )
            store.prepare_attempt(attempt)
            store.start_attempt(attempt.attempt_id)
            store.finish_attempt(
                attempt.attempt_id,
                ToolResult(tool_call_id=call.tool_call_id, status="succeeded"),
            )

        for _ in range(edit_failures):
            cid = new_id("call")
            args = {"path": "a.py", "operation": "replace"}
            edit_action = ProposedAction(
                tool_name="edit_file",
                arguments=args,
                arguments_hash=action_hash("edit_file", args),
            )
            attempt = ToolAttempt(
                attempt_id=new_id("attempt"),
                run_id=run.run_id,
                tool_call_id=cid,
                action=edit_action,
                decision=_allow(edit_action),
                status="PREPARED",
            )
            store.prepare_attempt(attempt)
            store.start_attempt(attempt.attempt_id)
            store.finish_attempt(
                attempt.attempt_id,
                ToolResult(
                    tool_call_id=cid,
                    status="failed",
                    error=ErrorInfo(code="EDIT_TEXT_NOT_FOUND", layer="tool", message="missing"),
                ),
            )

        if edit_ok:
            cid = new_id("call")
            args = {"path": "a.py", "operation": "replace"}
            edit_action = ProposedAction(
                tool_name="edit_file",
                arguments=args,
                arguments_hash=action_hash("edit_file", args),
            )
            attempt = ToolAttempt(
                attempt_id=new_id("attempt"),
                run_id=run.run_id,
                tool_call_id=cid,
                action=edit_action,
                decision=_allow(edit_action),
                status="PREPARED",
            )
            store.prepare_attempt(attempt)
            store.start_attempt(attempt.attempt_id)
            data = {"match_mode": "indent_adjusted"} if edit_fuzzy else {}
            store.finish_attempt(
                attempt.attempt_id,
                ToolResult(tool_call_id=cid, status="succeeded", data=data),
            )

        if verify_exit_code is not None:
            cid = new_id("call")
            args = {"argv": ["pytest", "-q"]}
            cmd_action = ProposedAction(
                tool_name="run_command",
                arguments=args,
                arguments_hash=action_hash("run_command", args),
            )
            attempt = ToolAttempt(
                attempt_id=new_id("attempt"),
                run_id=run.run_id,
                tool_call_id=cid,
                action=cmd_action,
                decision=_allow(cmd_action),
                status="PREPARED",
            )
            store.prepare_attempt(attempt)
            store.start_attempt(attempt.attempt_id)
            store.finish_attempt(
                attempt.attempt_id,
                ToolResult(
                    tool_call_id=cid,
                    status="succeeded" if verify_exit_code == 0 else "failed",
                    exit_code=verify_exit_code,
                ),
            )

        store.transition(run.run_id, status, error=error)
        return run.run_id
    finally:
        store.close()


def test_analyze_state_dir_orders_agent_runs_and_excludes_grading(tmp_path):
    latest = _seed_run(tmp_path)
    with closing(SQLiteStore(tmp_path / "state.sqlite3")) as store:
        run = store.read_run(latest)
        earlier = run.created_at - timedelta(seconds=1)
        for rid in ("run_z", "run_y"):
            store.create_run(run.model_copy(update={"run_id": rid, "created_at": earlier}))
        store.create_run(run.model_copy(update={"run_id": "run_grader", "purpose": "grader"}))

    rows = analyzer.analyze_state_dir(tmp_path)
    assert [row["run_id"] for row in rows] == ["run_y", "run_z", latest]


def test_analyze_state_dir_and_failure_taxonomy(tmp_path):
    s1 = tmp_path / "resolved_case"
    r1 = _seed_run(s1, edit_ok=True, edit_fuzzy=True, verify_exit_code=0)
    row1 = analyzer.analyze_run(s1 / "state.sqlite3", r1, label="case-1", grade="resolved")
    assert row1["attribution"] == "resolved"
    assert row1["kv_cache_hit_rate_pct"] == 80.0
    assert row1["cache_miss_tokens"] == 200
    assert row1["parallel_read_batches"] == 1
    assert row1["edit_fuzzy_hits"] == 1
    assert row1["last_post_edit_verification_ok"] is True

    s2 = tmp_path / "unverified_case"
    r2 = _seed_run(s2, edit_ok=True, verify_exit_code=None)
    row2 = analyzer.analyze_run(s2 / "state.sqlite3", r2, label="case-2", grade="unresolved")
    assert row2["attribution"] == "unverified_edit"

    s3 = tmp_path / "local_pass_grader_fail"
    r3 = _seed_run(s3, edit_ok=True, verify_exit_code=0)
    row3 = analyzer.analyze_run(s3 / "state.sqlite3", r3, label="case-3", grade="unresolved")
    assert row3["attribution"] == "incorrect_fix_passed_local_checks"

    s4 = tmp_path / "budget_before_edit"
    r4 = _seed_run(
        s4,
        status=RunStatus.BUDGET_EXCEEDED,
        error=ErrorInfo(code="MODEL_TOKEN_BUDGET", layer="budget", message="exhausted"),
        edit_ok=False,
        verify_exit_code=None,
    )
    row4 = analyzer.analyze_run(s4 / "state.sqlite3", r4, label="case-4", grade="unresolved")
    assert row4["attribution"] == "budget_exhausted_before_edit"

    s5 = tmp_path / "edit_friction"
    r5 = _seed_run(s5, edit_ok=True, edit_failures=2, verify_exit_code=0)
    row5 = analyzer.analyze_run(s5 / "state.sqlite3", r5, label="case-5", grade="unresolved")
    assert row5["attribution"] == "edit_friction_unresolved"

    report = analyzer.aggregate_report([row1, row2, row3, row4, row5])
    assert report["summary"]["resolved"] == 1
    assert report["summary"]["graded_runs"] == 5
    assert report["summary"]["total_fuzzy_edits"] == 1
    assert report["summary"]["top_tool_errors"]["EDIT_TEXT_NOT_FOUND"] == 2
    assert "incorrect_fix_passed_local_checks" in analyzer.render_markdown(report)


def test_analyze_arm_dir_cli_json_output(tmp_path):
    arm = tmp_path / "runs" / "exp1"
    case_dir = arm / "sympy__sympy-123"
    rid = _seed_run(case_dir / "state", edit_ok=True, verify_exit_code=1)
    (case_dir / "result.jsonl").write_text(
        json.dumps({"run": {"run_id": rid}}) + "\n", encoding="utf-8"
    )
    (tmp_path / "summary-exp1.json").write_text(
        json.dumps({"sympy__sympy-123": {"raw": {"result": "unresolved"}}}),
        encoding="utf-8",
    )
    out = tmp_path / "report.json"
    exit_code = analyzer.main(["--arm-dir", str(arm), "--format", "json", "--out", str(out)])
    assert exit_code == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["runs"][0]["label"] == "sympy__sympy-123"
    assert data["runs"][0]["attribution"] == "failed_verification"
