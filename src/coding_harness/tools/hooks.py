"""Extensible PostToolUse hooks and edit-time Python syntax verification."""

from __future__ import annotations

import re
import sys
from pathlib import PurePosixPath
from typing import Literal, Protocol

from pydantic import Field, JsonValue

from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import Contract, PolicyContext, ProposedAction, ToolResult

_PYTHON_SUFFIXES = frozenset({".py", ".pyw", ".pyi"})
_PYTHON_SHEBANG = re.compile(
    rb"^#![ \t]*(?:\S*/)?(?:env[ \t]+(?:-S[ \t]+)?)?(?:python|pypy)(?:[0-9.]+)?(?:\s|$)"
)


class SyntaxDiagnostic(Contract):
    line: int | None
    message: str
    python_version: str


class PostToolUseHook(Protocol):
    name: str

    async def after_tool(
        self, action: ProposedAction, result: ToolResult, context: PolicyContext
    ) -> ToolResult: ...


class SyntaxCheckBackend(Protocol):
    async def check_python_syntax(
        self, path: str, expected_hash: str
    ) -> SyntaxDiagnostic | None: ...


def is_python_path(path: str) -> bool:
    return PurePosixPath(path).suffix.lower() in _PYTHON_SUFFIXES


def is_python_candidate_path(path: str) -> bool:
    suffix = PurePosixPath(path).suffix.lower()
    return suffix in _PYTHON_SUFFIXES or suffix == ""


def is_python_shebang(source: bytes) -> bool:
    return bool(_PYTHON_SHEBANG.match(source[:256]))


def compile_python_bytes(path: str, source: bytes) -> SyntaxDiagnostic | None:
    """Compile Python source bytes without importing or executing target code."""
    try:
        compile(source, path, "exec", dont_inherit=True)
    except (SyntaxError, ValueError) as exc:
        message = f"{type(exc).__name__}: {getattr(exc, 'msg', exc)}"[:240]
        return SyntaxDiagnostic(
            line=getattr(exc, "lineno", None),
            message=message,
            python_version=sys.version.split()[0],
        )
    return None


class PythonSyntaxHook:
    """PostToolUse hook that feeds Python syntax errors back right after edit_file."""

    name = "python_syntax"

    def __init__(self, backend: SyntaxCheckBackend) -> None:
        self.backend = backend

    async def after_tool(
        self, action: ProposedAction, result: ToolResult, context: PolicyContext
    ) -> ToolResult:
        del context
        if (
            action.tool_name != "edit_file"
            or result.status != "succeeded"
            or action.arguments.get("operation") not in {"create", "replace", "update"}
        ):
            return result
        path = action.arguments.get("path")
        content_hash = result.data.get("content_hash")
        if (
            not isinstance(path, str)
            or not isinstance(content_hash, str)
            or not is_python_candidate_path(path)
        ):
            return result
        existing = result.data.get("syntax_check")
        if isinstance(existing, dict):
            return result
        try:
            diagnostic = await self.backend.check_python_syntax(path, content_hash)
        except (OSError, ValueError, TimeoutError):
            return result
        if diagnostic is None:
            return result
        syntax_payload: dict[str, JsonValue] = {
            "status": "failed",
            "path": path,
            "line": diagnostic.line,
            "message": diagnostic.message,
            "python_version": diagnostic.python_version,
        }
        return result.model_copy(
            update={
                "data": {
                    **result.data,
                    "syntax_check": syntax_payload,
                    "guidance": (
                        "Syntax check failed after edit_file. "
                        "Fix the syntax error before running tests or finishing."
                    ),
                }
            }
        )


class PreToolDecision(Contract):
    effect: Literal["allow", "deny", "warn"]
    reason: str = Field(default="", max_length=500)
    code: str = Field(default="HOOK_DENIED", pattern=r"^[A-Z_0-9]{1,64}$")


class StopDecision(Contract):
    allow_stop: bool
    feedback: str = Field(default="", max_length=1000)


class PreToolUseHook(Protocol):
    name: str

    async def before_tool(
        self, action: ProposedAction, context: PolicyContext
    ) -> PreToolDecision: ...


class StopHook(Protocol):
    name: str

    async def before_stop(self, run_id: str, final_output: str) -> StopDecision: ...


class UnresolvedSyntaxStopHook:
    name = "unresolved_python_syntax"

    def __init__(self, store: StateStore):
        self.store = store

    async def before_stop(self, run_id: str, final_output: str) -> StopDecision:
        unresolved: set[str] = set()
        for attempt in self.store.attempts(run_id):
            result = attempt.result
            if (
                not result
                or result.status != "succeeded"
                or attempt.action.tool_name != "edit_file"
            ):
                continue
            path = attempt.action.arguments.get("path")
            if not isinstance(path, str):
                continue
            diag = result.data.get("syntax_check")
            if isinstance(diag, dict) and diag.get("status") == "failed":
                unresolved.add(path)
            else:
                unresolved.discard(path)
        if unresolved:
            return StopDecision(
                allow_stop=False,
                feedback="Fix the remaining syntax error in " + ", ".join(sorted(unresolved))[:800],
            )
        return StopDecision(allow_stop=True)


class RuffBackend(Protocol):
    async def ruff_diagnostics(self, path: str, expected_hash: str) -> list[str]: ...


class RuffDiagnosticHook:
    name = "ruff_diagnostics"

    def __init__(self, backend: RuffBackend):
        self.backend = backend

    async def after_tool(
        self, action: ProposedAction, result: ToolResult, context: PolicyContext
    ) -> ToolResult:
        path, digest = action.arguments.get("path"), result.data.get("content_hash")
        if (
            action.tool_name != "edit_file"
            or result.status != "succeeded"
            or not isinstance(path, str)
            or not is_python_path(path)
            or not isinstance(digest, str)
        ):
            return result
        issues = await self.backend.ruff_diagnostics(path, digest)
        return (
            result.model_copy(update={"data": {**result.data, "ruff_diagnostics": issues}})
            if issues
            else result
        )
