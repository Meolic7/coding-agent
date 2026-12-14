"""Run-local verification decisions, derived from durable command attempts."""

import re
import shlex
from pathlib import PurePosixPath

from coding_harness.contracts.types import ProposedAction, ToolAttempt, ToolResult

GUIDANCE = (
    "Use existing project or sandbox tools for verification. If a runtime, dependency or "
    "browser is unavailable, report the affected checks and any independent checks that passed. "
    "Do not implement a substitute interpreter, emulator, translator or runtime just to test. "
    "After a check reaches its retry limit, finish other work and report that check as unresolved."
)


def command_failed(result: ToolResult) -> bool:
    return result.status == "failed" and (
        bool(result.exit_code)
        or (result.error is not None and result.error.code == "COMMAND_TIMEOUT")
    )


def failure_signature(result: ToolResult) -> tuple[int | None, str, str, str]:
    return (
        result.exit_code,
        result.error.code if result.error is not None else "",
        result.stdout_preview.strip(),
        result.stderr_preview.strip(),
    )


def failed_executions(
    action: ProposedAction,
    attempts: list[ToolAttempt],
    *,
    current: ToolResult | None = None,
) -> int:
    """Count consecutive identical command failures; new failure output resets the streak."""
    target = failure_signature(current) if current is not None and command_failed(current) else None
    count = 1 if target is not None else 0
    for attempt in reversed(attempts):
        previous = attempt.action
        # On a different image the same command can now succeed. A cache hit or a
        # declined request did not change the environment and must not reset the cap.
        if (
            previous.tool_name == "request_dependency"
            and attempt.status == "SUCCEEDED"
            and attempt.result
            and attempt.result.data.get("installed")
        ):
            break
        if (
            previous.tool_name != "run_command"
            or previous.arguments.get("cwd") != action.arguments["cwd"]
            or previous.arguments.get("argv") != action.arguments["argv"]
        ):
            continue
        if attempt.status == "SUCCEEDED":
            break
        if attempt.result and command_failed(attempt.result):
            signature = failure_signature(attempt.result)
            if target is None:
                target = signature
                count = 1
            elif signature == target:
                count += 1
            else:
                break
    return count


def command_label(action: ProposedAction) -> str:
    argv = action.arguments["argv"]
    assert isinstance(argv, list)
    return shlex.join(str(arg) for arg in argv)[:240]


def missing_dependency(action: ProposedAction, result: ToolResult) -> str | None:
    if result.status != "failed" or result.error or not result.exit_code:
        return None
    argv = action.arguments["argv"]
    assert isinstance(argv, list)
    executable = str(argv[0])
    diagnostic = result.stderr_preview
    missing = []
    for pattern in (
        r"""(?:Cannot find (?:module|package)|No module named) ['"]([^'"]+)""",
        r"(?:^|: )([\w./@-]+): (?:command )?not found(?:$|\n)",
    ):
        missing.extend(re.findall(pattern, diagnostic, re.MULTILINE))
    if missing:
        return ", ".join(dict.fromkeys(missing))
    if re.fullmatch(r"python(?:[23](?:\.\d+)?)?", PurePosixPath(executable).name):
        match = re.search(r": No module named ([\w.]+)$", diagnostic.strip())
        if match:
            return match[1]
    if result.exit_code == 127 and ("No such file or directory: " + repr(executable) in diagnostic):
        return executable
    if (
        not result.truncated
        and PurePosixPath(executable).name == "which"
        and all(
            isinstance(arg, str) and re.fullmatch(r"[\w.+-]+", arg) and not arg.startswith("-")
            for arg in argv[1:]
        )
    ):
        found = {PurePosixPath(line).name for line in result.stdout_preview.splitlines()}
        return ", ".join(str(arg) for arg in argv[1:] if arg not in found) or None
    return None


def limit_reason(action: ProposedAction, failures: int) -> str:
    return f"同一命令已失败 {failures} 次，已停止重试。尚未通过的检查：{command_label(action)}"
