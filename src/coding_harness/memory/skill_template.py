"""Project workflows rendered from a restricted command and fixed diagnostic hints."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, model_validator

from coding_harness.contracts.types import Contract, content_hash
from coding_harness.memory.experience_extract import _CHECKS, _safe
from coding_harness.memory.sources import _command_kind, _path

# A marker is a substring in historical output, never proof of the cause.
_HINTS = {
    "ModuleNotFoundError": "核对当前解释器、模块路径和依赖清单。",
    "ERR_MODULE_NOT_FOUND": "核对模块路径、扩展名和包的导出配置。",
    "Cannot find module": "检查模块名、依赖清单和解析起点。",
    "ImportError": "对照导入名和实际导出，检查循环导入。",
    "SyntaxError": "检查报错行及其前一行的语法。",
    "AssertionError": "对照输入、预期值与实际值，缩小复现范围。",
    "TypeError": "对照调用参数、函数签名和实际类型。",
    "ReferenceError": "核对变量作用域和初始化顺序。",
    "FileNotFoundError": "从当前工作目录核对相对路径和所需文件。",
    "PermissionError": "核对目标路径与任务允许的读写范围。",
    "TimeoutError": "确认哪个步骤在等待，尝试更小的复现用例。",
    "no tests ran": "核对测试发现规则、目标路径和实际收集数量。",
}

_LESSONS = {
    "test": "先确认测试覆盖本次改动，修改后重新运行并核对用例数。",
    "build": "核对当前构建配置和依赖，重新构建后检查预期产物。",
    "failure": "重新复现，区分环境问题、命令用法和代码问题。",
    "recovery": "对比失败与复验时的差异，在当前版本验证修复是否仍有效。",
    "change": "先核对这些路径与本次问题的关系，再确定修改范围。",
    "structure": "用当前目录清单核对路径是否仍有效。",
}


def reflection(kind: str, marker: str) -> str:
    """Never include free text from a previous task or its tool output."""
    lesson = _LESSONS.get(kind, "")
    if kind in {"failure", "recovery"} and marker in _HINTS:
        lesson += _HINTS[marker]
    return lesson


class Workflow(Contract):
    """Identity spans code versions within one project, image, policy and environment."""

    kind: Literal["test", "build"]
    argv: tuple[str, ...] = Field(min_length=1, max_length=100)
    cwd: str
    image_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    environment: str = Field(min_length=1)
    policy_revision: str = Field(min_length=1)

    @model_validator(mode="after")
    def check_command(self) -> Self:
        if self.cwd != ".":
            _path(self.cwd)
        if not _safe(self.cwd) or len(" ".join(self.argv)) > 150:
            raise ValueError("工作目录或命令超出技能范围。")
        kind = _CHECKS.get(self.argv)
        if not kind:
            command = _command_kind(list(self.argv))
            kind = "test" if command == "observed_test_command" else "build"
            if kind == "test":
                start = 1 if self.argv[0] == "pytest" else 3
                for arg in self.argv[start:]:
                    if not arg.startswith("-") and not _safe(arg):
                        raise ValueError("测试路径超出技能范围。")
        if kind != self.kind:
            raise ValueError("命令与技能类型不匹配。")
        return self

    @property
    def id(self) -> str:
        return content_hash(self.model_dump_json())

    @property
    def name(self) -> str:
        tool = self.argv[2] if self.argv[0] == "python" and self.kind == "test" else self.argv[0]
        return f"learned-{tool}-{self.kind}-{self.id[:12]}"

    def render(self, *, recovery: bool, markers: tuple[str, ...]) -> str:
        label = "测试" if self.kind == "test" else "构建"
        check = "确认目标用例已执行" if self.kind == "test" else "核对预期产物"
        directory = "项目根目录" if self.cwd == "." else f"`{self.cwd}`"
        lines = [
            "---",
            f"name: {self.name}",
            f"description: 使用 {self.argv[0]} 在当前项目复现{label}问题并验证修改。",
            "---",
            "",
            f"1. 仅在本次任务需要{label}且允许执行命令时使用。核对当前配置、依赖和路径。",
            f"2. 在{directory}运行 `{' '.join(self.argv)}`，记录修改前的结果。",
            "3. 若失败，区分命令用法、环境问题和代码问题。核实原因后再修改。",
            f"4. 修改后在同一目录复跑原命令，{check}。报告退出码、差异和未验证项。",
        ]
        if recovery:
            lines.extend(["", "历史上曾失败后复验通过。若再次失败，对比前后两次的输入和改动。"])
        for marker, hint in _HINTS.items():
            if marker in markers:
                lines.append(f"- 若出现 `{marker}`，{hint}")
        return "\n".join(lines) + "\n"
