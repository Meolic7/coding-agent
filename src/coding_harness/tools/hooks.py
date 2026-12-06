"""Extensible PostToolUse hooks and edit-time Python syntax verification."""

from __future__ import annotations

import re
import sys
from pathlib import PurePosixPath
from typing import Protocol

from pydantic import JsonValue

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
