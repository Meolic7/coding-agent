"""Evidence shown after a desktop run, derived from its frozen manifest and execution ledger."""

import re
import shlex
from pathlib import Path, PurePosixPath

from coding_harness.contracts.evaluation import GradingResult
from coding_harness.contracts.types import Contract, DeliveryCheck, Event, Run, ToolAttempt
from coding_harness.contracts.workspace import ChangeSet
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.evaluation.sources import source_evidence
from coding_harness.runtime.dependency_approval import project_check
from coding_harness.state.sqlite import SQLiteStore


class CommandEvidence(Contract):
    tool_call_id: str
    command: str
    cwd: str
    check: str
    status: str
    exit_code: int | None
    reason: str
    before_edit: bool
    superseded: bool


class Acceptance(Contract):
    files_label: str
    files: list[tuple[str, str]]
    checks: list[CommandEvidence]
    other_commands: list[CommandEvidence]
    unverified: list[str]
    reported: str
    requirements: list[str]
    grades: list[str]
    simulated: bool
    delivery_check: DeliveryCheck | None = None


def _files(state: Path, run: Run, events: list[Event]) -> tuple[str, ChangeSet | None]:
    receipts = [e.payload for e in events if e.kind == "workspace.exported"]
    snapshots = [e.payload.get("snapshot_id") for e in events if e.kind == "workspace.prepared"]
    if not receipts:
        return "未导出补丁，文件变更数量未知", None
    try:
        with EvaluationDirectory(state / "runs" / run.run_id / "changes") as directory:
            changes = ChangeSet.model_validate(directory.read_json("changes.json", 8 << 20))
        digest = manifest_hash([c.model_dump(mode="json") for c in changes.changes])
        if not (
            len(receipts) == 1
            and snapshots == [changes.snapshot_id]
            and digest == changes.changeset_hash == receipts[0].get("changeset_hash")
            and changes.complete is receipts[0].get("complete")
            and changes.reasons == receipts[0].get("reasons")
        ):
            raise ValueError()
    except (OSError, ValueError):
        return "补丁清单无法核验，文件变更数量未知", None
    if not changes.complete:
        return f"导出不完整，已记录 {len(changes.changes)} 个文件 · " + "、".join(
            changes.reasons
        ), changes
    return f"{len(changes.changes)} 个文件变更", changes


def _check_name(attempt: ToolAttempt, argv: list[str]) -> str:
    name, *args = argv
    name = PurePosixPath(name).name
    if any(
        a in {"--help", "--version", "--collect-only", "--co", "--list", "--listTests", "--dry-run"}
        for a in args
    ):
        return ""
    if name in {"echo", "printf", "ls", "pwd", "which", "whereis"}:
        return ""
    label = attempt.action.arguments.get("verification")
    if isinstance(label, str) and project_check(attempt.action):
        return label
    # Older runs may have no verification annotation. Recognize conventional test entry points.
    if name in {"pytest", "py.test", "jest", "vitest", "ctest"}:
        return name
    if name.startswith("python") and "-m" in args:
        module = args[args.index("-m") + 1 :][:1]
        if module in (["pytest"], ["unittest"]):
            return module[0]
    if name in {"npm", "pnpm", "yarn", "cargo", "go", "dotnet", "mvn", "gradle", "make"} and (
        args[:1] == ["test"] or args[:2] == ["run", "test"]
    ):
        return f"{name} test"
    return ""


def _commands(
    attempts: list[ToolAttempt],
) -> tuple[list[CommandEvidence], list[CommandEvidence], list[str]]:
    checks: list[CommandEvidence] = []
    others: list[CommandEvidence] = []
    unresolved: list[str] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()
    declared = {}
    for attempt in attempts:
        args = attempt.action.arguments
        raw = args.get("argv")
        if attempt.action.tool_name == "run_command" and isinstance(raw, list) and raw:
            argv = [str(a) for a in raw]
            if isinstance(args.get("verification"), str) and (name := _check_name(attempt, argv)):
                declared[str(args.get("cwd", ".")), tuple(argv)] = name
    later_edit = False
    for attempt in reversed(attempts):
        action, result = attempt.action, attempt.result
        if action.tool_name == "edit_file" and result and result.status == "succeeded":
            later_edit |= result.data.get("changed") is not False
        raw = action.arguments.get("argv")
        if action.tool_name != "run_command" or not isinstance(raw, list) or not raw:
            continue
        argv = [str(arg) for arg in raw]
        cwd = str(action.arguments.get("cwd", "."))
        key = cwd, tuple(argv)
        check = declared.get(key) or _check_name(attempt, argv)
        code = result.exit_code if result else None
        reason = ""
        if result:
            reason = str(
                result.data.get("verification_stop")
                or (result.error.message if result.error else "")
            )
        if result and result.status == "succeeded" and code == 0:
            status = "通过"
            if check and re.search(
                r"(?:^|\n)[= ]*\d+ (?:skipped|deselected)(?:, \d+ warnings?)? in [\d.]+s[= ]*$",
                result.stdout_preview.strip(),
            ):
                status = "测试已跳过"
        elif result and result.status == "failed" and code is not None:
            status = "失败"
        elif result and result.status in {"denied", "not_executed", "cancelled"}:
            status = {"denied": "已拒绝", "not_executed": "未执行", "cancelled": "已停止"}[
                result.status
            ]
        else:
            status = "结果未知"
        row = CommandEvidence(
            tool_call_id=attempt.tool_call_id,
            command=shlex.join(argv),
            cwd=cwd,
            check=check,
            status=status,
            exit_code=code,
            reason=reason,
            before_edit=later_edit,
            superseded=key in seen,
        )
        if check:
            if key not in seen:
                if status != "通过":
                    unresolved.append(f"{check} · {status}（{reason or row.command}）")
                elif later_edit:
                    unresolved.append(f"{check} · 此后还有文件编辑，缺少改动后的复验。")
            seen.add(key)
            checks.append(row)
        else:
            others.append(row)
    return list(reversed(checks)), list(reversed(others)), list(reversed(unresolved))


def _reported(output: str) -> str:
    lines = []
    section = in_code = False
    for line in output.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_code = not in_code
            continue
        if in_code:
            continue
        if re.fullmatch(
            r"\s*(?:#{1,6}\s*)?(?:\*\*)?(?:未验证项|待验证项|Unverified items)(?:\*\*)?[：:]?\s*",
            line,
            re.I,
        ):
            section = True
        elif section and re.match(r"^\s*#{1,6}\s", line):
            break
        elif section:
            lines.append(line)
    return "\n".join(lines).strip()


def _grades(store: SQLiteStore, run: Run, changes: ChangeSet) -> tuple[list[str], list[str]]:
    rows = store.db.execute(
        "SELECT run_id, json_extract(data,'$.final_output') AS output FROM runs "
        "WHERE json_extract(data,'$.purpose')='grader' "
        "AND json_extract(data,'$.status')='COMPLETED' "
        "AND CASE WHEN json_valid(output) THEN json_extract(output,'$.source.run_id') END=? "
        "ORDER BY rowid",
        (run.run_id,),
    )
    labels = {
        "PASSED": "通过",
        "FAILED_TESTS": "测试失败",
        "INVALID_CHANGESET": "补丁无效",
        "TIMEOUT": "超时",
        "INFRA_ERROR": "环境错误",
        "CANCELLED": "已取消",
    }
    grades = []
    outstanding: dict[tuple[str, str], list[str]] = {}
    for rid, output in rows:
        try:
            grade = GradingResult.model_validate_json(output)
        except ValueError:
            continue
        if (
            grade.run_id == rid
            and grade.case == "candidate"
            and grade.source
            and grade.source.snapshot_id == changes.snapshot_id
            and grade.source.changeset_hash == changes.changeset_hash
        ):
            try:
                if source_evidence(store, run.run_id, grade.source) != grade.source:
                    continue
            except ValueError:
                continue
            exit_note = f" · 退出码 {grade.exit_code}" if grade.exit_code is not None else ""
            label = f"{grade.fixture_id} · {labels[grade.status]}{exit_note}"
            grades.append(label)
            remaining = [
                f"{grade.fixture_id} · {t.node_id}（{t.outcome}）"
                for t in grade.tests
                if t.outcome != "PASSED"
            ]
            if grade.status != "PASSED" and not remaining:
                remaining.append(label)
            outstanding[grade.fixture_id, grade.manifest_hash] = remaining
    return grades, [item for items in outstanding.values() for item in items]


def summarize(
    state: Path, store: SQLiteStore, run: Run, events: list[Event], attempts: list[ToolAttempt]
) -> Acceptance:
    label, changes = _files(state, run, events)
    checks, other, unresolved = _commands(attempts)
    delivery = DeliveryCheck.from_events(events) if changes else None
    grades, ungraded = _grades(store, run, changes) if changes and changes.complete else ([], [])
    unresolved.extend(ungraded)
    if not checks and not grades:
        if delivery is None:
            unresolved.append("本次没有记录可核对用户要求的项目检查。")
        elif delivery.status == "passed":
            unresolved.append("已检查最终 Python 语法，功能行为尚无项目检查记录。")
    requirements = [run.task_text] + [
        str(e.payload["text"]) for e in events if e.kind == "user.instruction_queued"
    ]
    return Acceptance(
        files_label=label,
        delivery_check=delivery,
        files=[(c.operation, c.path) for c in changes.changes] if changes else [],
        checks=checks,
        other_commands=other,
        unverified=unresolved,
        reported=_reported(run.final_output or ""),
        requirements=requirements,
        grades=grades,
        simulated=run.execution_mode == "simulated",
    )
