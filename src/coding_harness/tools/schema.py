from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    Field,
    JsonValue,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from coding_harness.contracts.dependencies import RequestDependency
from coding_harness.contracts.types import Contract, ProposedAction, ToolDefinition, action_hash
from coding_harness.tools.plan import UpdatePlan
from coding_harness.tools.roles import ApplyCandidate, DelegateTask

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
        raise ValueError(
            "Use a project-relative path of 1 to 1024 characters with forward slashes, "
            "without colons or control characters"
        )
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("Use a project-relative path without a leading slash or .. components")
    for part in path.parts:
        if part.endswith((".", " ")) or part.split(".")[0].upper() in _RESERVED:
            raise ValueError(
                "Use portable path components without reserved Windows names "
                "or trailing dots or spaces"
            )
        if part.casefold() in {".git", ".harness"}:
            raise ValueError("Choose a project path outside .git and .harness")
    if str(path) == "." and not directory:
        raise ValueError("Supply a relative file name, for example src/main.py")
    return str(path)


FilePath = Annotated[str, AfterValidator(relative_path)]
DirectoryPath = Annotated[str, AfterValidator(lambda value: relative_path(value, directory=True))]


class ViewImage(Contract):
    path: FilePath = Field(description="Project-relative PNG or JPEG file.")
    question: str = Field(default="", max_length=500)


class BrowserStep(Contract):
    action: Literal["click", "fill", "press", "wait", "evaluate"]
    selector: str = Field(default="", max_length=512)
    value: str = Field(default="", max_length=4096, description="Text, key or JS expression.")
    ms: int = Field(default=200, ge=0, le=2000)


class Browser(Contract):
    url: str = Field(max_length=1024, description="Relative HTML path or http://127.0.0.1:PORT/")
    steps: list[BrowserStep] = Field(default_factory=list, max_length=10)
    width: int = Field(default=1100, ge=240, le=1920)
    height: int = Field(default=760, ge=200, le=1440)
    timestamps_ms: list[Annotated[int, Field(ge=0, le=10000)]] = Field(
        default_factory=list,
        max_length=4,
        description="Up to four increasing animation times in ms after the steps.",
    )
    question: str = Field(default="", max_length=500)

    @field_validator("url")
    @classmethod
    def local(cls, value: str) -> str:
        match = re.fullmatch(r"http://(?:localhost|127\.0\.0\.1):([0-9]{1,5})(?:/[^\s\\]*)?", value)
        if match and 1 <= int(match[1]) <= 65535:
            return value
        path = relative_path(value)
        if not path.lower().endswith((".html", ".htm", ".svg")):
            raise ValueError("Choose project HTML/SVG or a sandbox loopback server")
        return path

    @field_validator("timestamps_ms")
    @classmethod
    def ordered(cls, value: list[int]) -> list[int]:
        if sorted(set(value)) != value:
            raise ValueError("Use distinct ascending timestamps")
        return value


VISUAL_TOOLS: dict[str, type[Contract]] = {"browser": Browser, "view_image": ViewImage}


class ListFiles(Contract):
    path: DirectoryPath = "."
    glob: str = Field(
        default="*",
        max_length=200,
        pattern=r"^[^/\\]*$",
        description="文件名模式，例如 *.js；目录请放在 path 中",
    )
    limit: int = Field(default=200, ge=1, le=1000)


class ReadFile(Contract):
    path: FilePath
    start_line: int = Field(default=1, ge=1)
    start_column: int = Field(
        default=1, ge=1, description="1-based character column on start_line."
    )
    read_ref: str | None = Field(
        default=None,
        pattern=r"^artifact_[a-f0-9]{32}$",
        description="Return the saved version from this run. Omit to read the current file.",
    )
    max_bytes: int = Field(default=32768, ge=1, le=32768)
    max_lines: int | None = Field(
        default=None,
        ge=1,
        le=4096,
        description="Maximum lines starting at start_line. Use a small range around a search hit.",
    )


def search_glob(value: str) -> str:
    if (
        not value
        or len(value) > 200
        or "\\" in value
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError("Use a POSIX glob pattern of 1 to 200 printable characters")
    pattern = value[1:] if value.startswith("!") else value
    if not pattern or pattern.startswith("/") or ".." in PurePosixPath(pattern).parts:
        raise ValueError("Use a relative glob pattern without a leading slash or .. components")
    return value


class RepoMap(Contract):
    path: DirectoryPath = "."
    max_tokens: int = Field(default=2048, ge=256, le=8192)
    glob: Annotated[str, AfterValidator(search_glob)] | None = None


class Diagnostics(Contract):
    paths: list[FilePath] = Field(min_length=1, max_length=32)


class WorkspaceDiff(Contract):
    paths: list[DirectoryPath] | None = Field(
        default=None,
        min_length=1,
        max_length=32,
        description="Optional project-relative files or directories to filter the diff.",
    )
    max_bytes: int = Field(
        default=16384,
        ge=256,
        le=32768,
        description="Maximum UTF-8 bytes of unified diff text to return.",
    )


ROLE_SCHEMAS: dict[str, type[Contract]] = {
    "delegate_task": DelegateTask,
    "apply_subagent_patch": ApplyCandidate,
}


STATIC_TOOLS: dict[str, type[Contract]] = {
    "repo_map": RepoMap,
    "diagnostics": Diagnostics,
    "workspace_diff": WorkspaceDiff,
}


class Search(Contract):
    query: str = Field(min_length=1, max_length=1024)
    path: DirectoryPath = "."
    limit: int = Field(default=100, ge=1, le=100)
    context_lines: int = Field(
        default=0,
        ge=0,
        le=20,
        description="Return up to this many neighboring lines before and after each matching line.",
    )
    regex: bool = Field(
        default=False,
        description="Interpret query as a regular expression (text mode only).",
    )
    glob: Annotated[str, AfterValidator(search_glob)] | None = Field(
        default=None,
        description="Optional POSIX glob filter, for example *.py, src/**/*.py, or !tests/**.",
    )
    ignore_case: bool = Field(
        default=False,
        description="Match case-insensitively (text mode only).",
    )


class SymbolSearch(Search):
    mode: Literal["text", "definition", "references"] = "text"

    @model_validator(mode="after")
    def valid_symbol(self) -> SymbolSearch:
        if self.mode != "text":
            if self.regex or self.ignore_case:
                raise ValueError("regex and ignore_case are only supported when mode=text")
            if not all(part.isidentifier() for part in self.query.split(".")):
                raise ValueError(
                    "Supply a Python identifier or a dotted symbol from definition search"
                )
        return self


class ReadStep(Contract):
    query: str | None = Field(default=None, min_length=1, max_length=1024)
    path: DirectoryPath = "."
    glob: Annotated[str, AfterValidator(search_glob)] | None = None
    regex: bool = False
    line: int | None = Field(default=None, ge=1, le=2147483647)
    take: int = Field(default=2, ge=1, le=4)
    before: int = Field(default=4, ge=0, le=40)
    after: int = Field(default=20, ge=0, le=80)

    @model_validator(mode="after")
    def anchor(self) -> ReadStep:
        if (self.line is None) == (self.query is None):
            raise ValueError("Give either a search query or a file path and line")
        if self.line is not None:
            relative_path(self.path)
            if self.glob is not None or self.regex or "take" in self.model_fields_set:
                raise ValueError("glob, regex and take apply only to a search query")
        return self


class ReadProgram(Contract):
    steps: list[ReadStep] = Field(min_length=1, max_length=3)


class Replacement(Contract):
    old_text: str = Field(min_length=1, max_length=65536)
    new_text: str = Field(max_length=65536)


class EditFile(Contract):
    path: FilePath
    operation: Literal["create", "replace", "update", "delete"]
    expected_hash: str | None = Field(
        default=None, validate_default=True, pattern=r"^[a-f0-9]{64}$"
    )
    content: str = Field(default="", max_length=65536)

    edits: list[Replacement] | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def check_replacements(self) -> EditFile:
        if self.operation == "replace":
            if self.edits is None or self.content:
                raise ValueError(
                    "For replace, supply edits with old_text/new_text and omit content"
                )
        elif self.edits is not None:
            raise ValueError("Use edits only with operation=replace")
        return self

    @field_validator("expected_hash")
    @classmethod
    def check_hash(cls, value: str | None, info: ValidationInfo) -> str | None:
        operation = info.data.get("operation")
        if operation in {"replace", "update", "delete"} and value is None:
            raise ValueError(
                "For replace/update/delete, supply the current file hash (64 lowercase hex digits)"
            )
        if operation == "create" and value is not None:
            raise ValueError("For create, omit expected_hash or set it to null")
        return value

    @field_validator("content")
    @classmethod
    def check_deleted_content(cls, value: str, info: ValidationInfo) -> str:
        if info.data.get("operation") == "delete" and value:
            raise ValueError("For delete, omit content or supply an empty string")
        return value


class RequestedEdit(EditFile):
    # The worker accepts only the fully version-bound EditFile.

    operation: Literal["create", "replace", "update", "delete"] = "replace"

    @field_validator("expected_hash")
    @classmethod
    def check_hash(cls, value: str | None, info: ValidationInfo) -> str | None:
        if info.data.get("operation") == "replace" and value is None:
            return None
        return super().check_hash(value, info)


class RunCommand(Contract):
    argv: list[Annotated[str, Field(min_length=1, max_length=8192, pattern=r"^[^\x00]*$")]] = Field(
        min_length=1, max_length=100
    )
    cwd: DirectoryPath = "."
    timeout_seconds: int = Field(default=60, ge=1, le=300)


class BackgroundProcess(Contract):
    action: Literal["start", "poll", "stop"]
    argv: (
        list[Annotated[str, Field(min_length=1, max_length=8192, pattern=r"^[^\x00]*$")]] | None
    ) = Field(default=None, min_length=1, max_length=100)
    cwd: DirectoryPath = "."
    job_id: str | None = Field(default=None, pattern=r"^job_[a-f0-9]{32}$")
    max_lifetime_seconds: int = Field(default=300, ge=1, le=300)
    max_bytes: int = Field(default=8192, ge=1, le=32768)

    @model_validator(mode="after")
    def required_for_action(self) -> BackgroundProcess:
        allowed = (
            {"action", "argv", "cwd", "max_lifetime_seconds"}
            if self.action == "start"
            else {"action", "job_id", "max_bytes"}
        )
        if self.model_fields_set - allowed or (
            not self.argv if self.action == "start" else not self.job_id
        ):
            raise ValueError("start requires argv; poll and stop require a job_id")
        return self


class DesktopCheckCommand(RunCommand):
    verification: str | None = Field(
        default=None,
        min_length=1,
        max_length=300,
        description="For an actual project test, describe the specific behavior it verifies. "
        "If a dependency blocks the test, repeat the same argv and cwd with this description "
        "to request installation. Omit for discovery, environment probes and version checks.",
    )


class Investigate(Contract):
    questions: list[
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    ] = Field(
        min_length=1,
        max_length=2,
        description="One or two distinct, independently answerable questions about this workspace.",
    )

    @field_validator("questions")
    @classmethod
    def distinct_questions(cls, questions: list[str]) -> list[str]:
        if len(set(questions)) != len(questions):
            raise ValueError("Give each assistant a distinct investigation.")
        return questions


SCHEMAS: dict[str, type[Contract]] = {
    "list_files": ListFiles,
    "read_file": ReadFile,
    "search": SymbolSearch,
    "edit_file": EditFile,
    "run_command": RunCommand,
}


_DEF_QUERY_RE = re.compile(
    r"^\s*(?:async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_.]*)\s*(?:\(\s*\))?\s*:?\s*$"
)


def _normalize_search_arguments(arguments: dict[str, JsonValue]) -> dict[str, JsonValue]:
    cleaned = dict(arguments)
    if "query" not in cleaned and isinstance(cleaned.get("pattern"), str):
        cleaned["query"] = cleaned.pop("pattern")
    if cleaned.get("path") == "":
        cleaned["path"] = "."
    query = cleaned.get("query")
    if cleaned.get("mode") == "definition" and isinstance(query, str):
        match = _DEF_QUERY_RE.match(query)
        if match:
            cleaned["query"] = match.group(1)
    limit = cleaned.get("limit")
    if type(limit) is int and limit > 100:
        cleaned["limit"] = 100
    context_lines = cleaned.get("context_lines")
    if type(context_lines) is int and context_lines > 20:
        cleaned["context_lines"] = 20
    return cleaned


def _normalize_workspace_diff_arguments(arguments: dict[str, JsonValue]) -> dict[str, JsonValue]:
    cleaned = dict(arguments)
    if cleaned.get("paths") == []:
        cleaned.pop("paths", None)
    max_bytes = cleaned.get("max_bytes")
    if type(max_bytes) is int and max_bytes > 32768:
        cleaned["max_bytes"] = 32768
    return cleaned


def normalize(
    tool_name: str,
    arguments: dict[str, JsonValue],
    *,
    request_dependency: bool = False,
    visual_tools: tuple[str, ...] = (),
    investigations: bool = False,
    planning: bool = False,
    background_processes: bool = False,
    code_intelligence: bool = False,
    read_only_ptc: bool = False,
    subagents: bool = False,
) -> ProposedAction:
    schema = (
        Investigate if investigations and tool_name == "investigate" else SCHEMAS.get(tool_name)
    )
    if planning and tool_name == "update_plan":
        schema = UpdatePlan
    if request_dependency and tool_name == "request_dependency":
        schema = RequestDependency
    if tool_name in visual_tools:
        schema = VISUAL_TOOLS[tool_name]
    if subagents and tool_name in ROLE_SCHEMAS:
        schema = ROLE_SCHEMAS[tool_name]
    if code_intelligence and tool_name in STATIC_TOOLS:
        schema = STATIC_TOOLS[tool_name]
    if read_only_ptc and tool_name == "read_ptc":
        schema = ReadProgram
    if background_processes and tool_name == "background_process":
        schema = BackgroundProcess
    if schema is None:
        raise LookupError("Unknown tool")
    if tool_name == "run_command" and "verification" in arguments:
        schema = DesktopCheckCommand
    validated_input = (
        _normalize_search_arguments(arguments)
        if tool_name == "search"
        else _normalize_workspace_diff_arguments(arguments)
        if tool_name == "workspace_diff"
        else arguments
    )
    params = schema.model_validate(validated_input)
    normalized = params.model_dump(
        mode="json",
        exclude_defaults=tool_name in {"background_process", "read_ptc"}
        or tool_name in STATIC_TOOLS
        or tool_name in ROLE_SCHEMAS,
    )
    if tool_name == "run_command" and normalized.get("verification") is None:
        normalized.pop("verification", None)
    if tool_name == "edit_file" and normalized.get("edits") is None:
        normalized.pop("edits", None)  # Preserve persisted legacy action hashes.
    if tool_name == "read_file":
        for key, default in (("max_lines", None), ("start_column", 1), ("read_ref", None)):
            if normalized[key] == default:
                del normalized[key]
    if tool_name == "search":
        search_defaults: tuple[tuple[str, object], ...] = (
            ("mode", "text"),
            ("context_lines", 0),
            ("regex", False),
            ("glob", None),
            ("ignore_case", False),
        )
        for search_key, search_default in search_defaults:
            if normalized.get(search_key) == search_default:
                normalized.pop(search_key, None)
    return ProposedAction(
        tool_name=tool_name, arguments=normalized, arguments_hash=action_hash(tool_name, normalized)
    )


def validation_feedback(tool_name: str, exc: ValidationError) -> str:
    schema = (
        Investigate
        if tool_name == "investigate"
        else ReadProgram
        if tool_name == "read_ptc"
        else DesktopCheckCommand
        if tool_name == "run_command" and exc.title == "DesktopCheckCommand"
        else UpdatePlan
        if tool_name == "update_plan"
        else RequestDependency
        if tool_name == "request_dependency"
        else VISUAL_TOOLS[tool_name]
        if tool_name in VISUAL_TOOLS
        else BackgroundProcess
        if tool_name == "background_process"
        else ROLE_SCHEMAS[tool_name]
        if tool_name in ROLE_SCHEMAS
        else STATIC_TOOLS[tool_name]
        if tool_name in STATIC_TOOLS
        else SCHEMAS[tool_name]
    )
    properties = schema.model_json_schema()["properties"]
    lines = [f"{tool_name} 参数未通过校验。请修正后重新调用。"]
    errors = exc.errors(include_url=False)
    for error in errors[:16]:
        loc = error["loc"]
        field = str(loc[0]) if loc else "arguments"
        location = field + "".join(f"[{index}]" for index in loc[1:])
        rule = properties.get(field, {})
        if len(loc) > 1:
            rule = rule.get("items", {})
        if error["type"] == "extra_forbidden":
            expected = "允许的字段为 " + ", ".join(properties)
        elif rule.get("type") == "integer":
            expected = f"允许整数，最小值 {rule['minimum']}"
            if "maximum" in rule:
                expected += f"，最大值 {rule['maximum']}"
            if "default" in rule:
                expected += f"，省略时使用 {rule['default']}"
            if type(error.get("input")) is int:
                expected += f"，收到 {error['input']}"
        elif "enum" in rule:
            expected = "允许值为 " + ", ".join(rule["enum"])
        else:
            constraints = {k: v for k, v in rule.items() if k != "title"}
            expected = json.dumps(constraints, ensure_ascii=False)
        lines.append(f"{location[:100]}: {error['msg']}. {expected}")
    if len(errors) > 16:
        lines.append(f"{len(errors) - 16} additional errors; fix these fields first.")
    return "\n".join(lines)


def definitions(
    *,
    desktop_checks: bool = False,
    request_dependency: bool = False,
    visual_tools: tuple[str, ...] = (),
    vision: bool = False,
    investigations: bool = False,
    legacy_edit: bool = False,
    include_write_hash: bool = True,
    symbol_search: bool = True,
    planning: bool = False,
    background_processes: bool = False,
    persistent_shell: bool = False,
    code_intelligence: bool = False,
    read_only_ptc: bool = False,
    command_timeout_limit: int = 60,
    subagents: bool = False,
) -> list[ToolDefinition]:
    bound_version = (
        "version from the latest successful read_file or edit_file"
        if include_write_hash
        else "last read version"
    )
    descriptions = {
        "edit_file": (
            "For a targeted change, read the file, then send path and edits containing "
            f"old_text/new_text. The runtime binds the {bound_version}. Each old_text must "
            "uniquely match the current file. Batch non-overlapping edits to one file. "
            "If ambiguous, include surrounding lines. Use update only for a complete rewrite."
        ),
        "investigate": (
            "Delegate independent codebase questions to read-only assistants. For complex work "
            "with separate leads, send both questions together so they investigate in parallel. "
            "Ask for paths, line numbers and evidence. They see the current workspace and cannot "
            "run commands or edit. Their model turns, tools and tokens come from your task budget. "
            "At most two assistants in the entire task. Handle simple work directly; you own "
            "all edits, testing and the final answer."
        ),
        "search": (
            "Search text within the selected project using project-relative paths. "
            "Supports literal text by default, or set regex=true, ignore_case=true, "
            "glob (e.g. '*.py' or '!tests/**'), and context_lines to see neighboring code."
        ),
        "read_file": (
            "Read near a search hit with start_line and max_lines. Default page: up to 200 lines "
            "and 16 KiB. For more, reuse read_ref and the returned next_line/next_column "
            "as start_line/start_column. Omit read_ref for the current version."
        ),
        "run_command": (
            "Run a project command. For a bug, use a small behavioral check to reproduce it, "
            "make the narrowest repair supported by the project's code, and rerun the check. "
            "An installed copy of the project can differ from the selected source; exercise the "
            "workspace version. If verification repeats the same blocker, retry only after "
            "a relevant change or to test a new hypothesis. Otherwise report the changes made, "
            "the blocked check and its cause."
        ),
    }
    schemas = dict(SCHEMAS)
    if symbol_search:
        descriptions["search"] += (
            " For Python functions/classes, use mode=definition with a name, then "
            "mode=references with its dotted symbol to find static imports and uses across files. "
            "Aliases resolve to the original symbol. Use text for dynamic or unresolved uses."
        )
    else:
        schemas["search"] = Search
    if legacy_edit:
        # Reconstruct historical request hashes for the desktop trace.
        descriptions["edit_file"] = (
            "For a targeted change, use replace with expected_hash from read_file and edits "
            "containing old_text and new_text. Each old_text must uniquely match the current "
            "file. Batch non-overlapping edits to one file. If missing, read the target again; "
            "if ambiguous, include surrounding lines. Use update only for a complete rewrite."
        )
    else:
        schemas["edit_file"] = RequestedEdit
    if desktop_checks:
        schemas["run_command"] = DesktopCheckCommand
    for name in visual_tools:
        schemas[name] = VISUAL_TOOLS[name]
        descriptions[name] = (
            "Open project HTML/SVG or a sandbox loopback server in fresh offline Chromium. "
            "Run optional steps in order, capture screenshots, JS results and console errors. "
            "For animation sample timestamps_ms across the motion. "
            if name == "browser"
            else "Inspect a PNG or JPEG from the project workspace. "
        ) + (
            "Images and question go to the configured visual reviewer. Ask about specific "
            "requirements. Act on visible defects and recheck after edits."
            if vision
            else "Local preview only. Pixels are not sent to you. Never claim visual inspection."
        )
    if request_dependency:
        schemas["request_dependency"] = RequestDependency
        descriptions["request_dependency"] = (
            "Ask the desktop user to install missing tools in this sandbox for a concrete "
            "task. Group needed presets in one request. No failed command is required. "
            "The workspace is preserved but switching images stops shell and background jobs. "
            "After approval run the actual check. Respect a skip and report unverified work."
        )
    if planning:
        schemas["update_plan"] = UpdatePlan
        descriptions["update_plan"] = (
            "Save the current task plan, including all steps and their status."
        )
    if subagents:
        schemas.update(ROLE_SCHEMAS)
        descriptions["delegate_task"] = (
            "Delegate a scoped investigation, isolated implementation or read-only review. "
            "Child turns and tools consume this task budget."
        )
        descriptions["apply_subagent_patch"] = (
            "Merge a reviewed candidate after checking all affected paths for conflicts."
        )
    if code_intelligence:
        schemas.update(STATIC_TOOLS)
        descriptions["repo_map"] = (
            "List important files and declaration lines in a bounded static outline."
        )
        descriptions["diagnostics"] = (
            "Check specified source files with installed sandbox analyzers."
        )
        descriptions["workspace_diff"] = (
            "Show modified, added, and deleted workspace files plus a bounded unified diff "
            "against the initial task snapshot."
        )
    if persistent_shell:
        descriptions["run_command"] += (
            " Bash -c snippets share working directory and shell variables."
            " Explicit cwd changes the working directory."
        )
    if background_processes:
        schemas["background_process"] = BackgroundProcess
        descriptions["background_process"] = (
            "Start a bounded project process, poll its incremental output, "
            "or stop it using the returned job_id."
        )
    if investigations:
        schemas["investigate"] = Investigate
    if read_only_ptc:
        schemas["read_ptc"] = ReadProgram
        descriptions["read_ptc"] = (
            "Prefer this for search then read, or several code locations. Each step uses "
            "query (optional path, glob, regex, take first N hits) OR file path + line. "
            "Read before/after lines around each, merge overlaps, return up to 4 snippets "
            "(6 KiB total). Shown snippets count as reads for edit_file replace."
        )
    tools = [
        ToolDefinition(
            name=name,
            description=descriptions.get(name, f"Task workspace tool: {name}"),
            parameters=schema.model_json_schema(),
        )
        for name, schema in schemas.items()
    ]
    for tool in tools:
        if tool.name == "run_command":
            properties = tool.parameters.get("properties")
            if isinstance(properties, dict) and isinstance(
                timeout := properties.get("timeout_seconds"), dict
            ):
                timeout["maximum"] = command_timeout_limit
                timeout["default"] = min(command_timeout_limit, 60)
    return tools


def mcp_system_note(tools: list[ToolDefinition]) -> str:
    for tool in tools:
        if tool.name == "search_tools":
            names = tool.parameters.get("x-mcp-servers")
            if isinstance(names, list) and all(
                isinstance(n, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,23}", n)
                for n in names
            ):
                return (
                    " Discover additional tools on these configured MCP servers with search_tools: "
                    + ", ".join(str(n) for n in names)
                    + "."
                )
    return ""
