from typing import Literal

from pydantic import Field

from coding_harness.contracts.types import Contract

Role = Literal["researcher", "implementer", "reviewer"]
_READ = frozenset({"list_files", "read_file", "search", "repo_map", "workspace_diff"})
ROLE_TOOLS: dict[str, frozenset[str]] = {
    "researcher": _READ,
    "implementer": _READ | {"edit_file", "run_command"},
    "reviewer": _READ | {"run_command"},
}


class DelegateTask(Contract):
    role: Role
    objective: str = Field(min_length=1, max_length=3000)
    expected_output: str = Field(min_length=1, max_length=1000)
    max_turns: int = Field(default=10, ge=1, le=30)
    max_tool_calls: int = Field(default=20, ge=1, le=60)


class ApplyCandidate(Contract):
    subagent_id: str = Field(pattern=r"^helper_[a-f0-9]{32}$")
