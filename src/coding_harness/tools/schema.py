from __future__ import annotations

from pathlib import PurePosixPath
from typing import Literal

from pydantic import Field, JsonValue

from coding_harness.contracts.types import Contract, ProposedAction, ToolDefinition, action_hash


class ListFiles(Contract):
    path: str = "."
    glob: str = "*"
    limit: int = Field(default=200, ge=1, le=1000)


class ReadFile(Contract):
    path: str
    start_line: int = Field(default=1, ge=1)
    max_bytes: int = Field(default=32768, ge=1, le=32768)


class Search(Contract):
    query: str = Field(min_length=1, max_length=1024)
    path: str = "."
    limit: int = Field(default=100, ge=1, le=100)


class EditFile(Contract):
    path: str
    operation: Literal["create", "update", "delete"]
    expected_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    content: str = Field(default="", max_length=65536)


class RunCommand(Contract):
    argv: list[str] = Field(min_length=1, max_length=100)
    cwd: str = "."
    timeout_seconds: int = Field(default=60, ge=1, le=60)


SCHEMAS: dict[str, type[Contract]] = {
    "list_files": ListFiles,
    "read_file": ReadFile,
    "search": Search,
    "edit_file": EditFile,
    "run_command": RunCommand,
}
_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def relative_path(value: str, *, directory: bool = False) -> str:
    if (
        not value
        or len(value) > 1024
        or "\\" in value
        or ":" in value
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError("Invalid project-relative POSIX path")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("Path outside task workspace")
    for part in path.parts:
        if part.endswith((".", " ")) or part.split(".")[0].upper() in _RESERVED:
            raise ValueError("Unsupported platform-specific path")
        if part.casefold() in {".git", ".harness"}:
            raise ValueError("Control directory is not a model tool target")
    if str(path) == "." and not directory:
        raise ValueError("Expected a file path")
    return str(path)


def normalize(tool_name: str, arguments: dict[str, JsonValue]) -> ProposedAction:
    schema = SCHEMAS.get(tool_name)
    if schema is None:
        raise LookupError("Unknown tool")
    params = schema.model_validate(arguments)
    normalized = params.model_dump(mode="json")
    if isinstance(params, (ListFiles, ReadFile, Search, EditFile)):
        normalized["path"] = relative_path(
            params.path, directory=isinstance(params, (ListFiles, Search))
        )
    if isinstance(params, RunCommand):
        normalized["cwd"] = relative_path(params.cwd, directory=True)
        if any(not part or "\x00" in part or len(part) > 8192 for part in params.argv):
            raise ValueError("Invalid command argv")
    if isinstance(params, ListFiles) and (
        "/" in params.glob or "\\" in params.glob or len(params.glob) > 200
    ):
        raise ValueError("Glob must match file names only")
    if isinstance(params, EditFile):
        if params.operation != "create" and params.expected_hash is None:
            raise ValueError("An expected hash is required for update/delete")
        if params.operation == "create" and params.expected_hash is not None:
            raise ValueError("Create must not have an expected hash")
        if params.operation == "delete" and params.content:
            raise ValueError("Delete must not supply new content")
    return ProposedAction(
        tool_name=tool_name, arguments=normalized, arguments_hash=action_hash(tool_name, normalized)
    )


def definitions() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name=name,
            description=f"Task workspace tool: {name}",
            parameters=schema.model_json_schema(),
        )
        for name, schema in SCHEMAS.items()
    ]
