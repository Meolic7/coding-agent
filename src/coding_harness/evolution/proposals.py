"""Propose bounded, single-setting experiments from independently graded runs."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from coding_harness.config import Config

type Setting = Literal["model.system_prompt_version", "model.tool_result_format"]
type Row = Mapping[str, Any]


@dataclass(frozen=True)
class Proposal:
    setting: Setting
    value: str | int
    reason: str
    signals: tuple[str, ...]


_SIZE_LIMITS = {"MODEL_TOKEN_BUDGET", "CONTEXT_BUDGET_EXCEEDED", "MODEL_COST_BUDGET"}
_LIMITS = _SIZE_LIMITS | {"MODEL_TURN_BUDGET", "TOOL_CALL_BUDGET", "ACTIVE_TIME_BUDGET"}
_COUNTS = (
    "edit_succeeded",
    "edit_failed",
    "read_calls",
    "command_calls",
    "post_edit_verifications",
)


def _eligible(row: Row) -> bool:
    # A completed run need not have solved the issue. A budget stop can still
    # produce a passing patch. Only the external outcome establishes failure.
    if (
        row.get("grade") not in ("empty", "unresolved")
        or row.get("complete_usage", True) is not True
    ):
        return False
    stop = row.get("stop_reason")
    if row.get("status") == "COMPLETED":
        if stop != "COMPLETED":
            return False
    elif row.get("status") != "BUDGET_EXCEEDED" or not isinstance(stop, str) or stop not in _LIMITS:
        return False
    if any(type(row.get(key)) is not int or row[key] < 0 for key in _COUNTS):
        return False
    post = row["post_edit_verifications"]
    return bool(post <= row["command_calls"] and (not post or row["edit_succeeded"]))


def propose(profile: Config, rows: Sequence[Row]) -> list[Proposal]:
    """Rank hypotheses by supporting run count, never by tool volume or final score."""
    model = profile.model
    if model is None:
        raise ValueError("A model profile is required to propose strategies")
    # Ignore conflicting copies instead of picking one by input order.
    unique: dict[str, Row | None] = {}
    for row in rows:
        key = row.get("run_id")
        if isinstance(key, str) and key.strip():
            if unique.setdefault(key, row) != row:
                unique[key] = None

    failures = focused = checks = pressure = detail = no_command = 0
    for run in unique.values():
        if run is None or not _eligible(run):
            continue
        failures += 1
        edited = run["edit_succeeded"] > 0
        # This analyzer field counts *any* command after an edit, including ls.
        # Its presence or exit status does not establish that a test ran.
        if edited and not run["post_edit_verifications"]:
            no_command += 1
        if (
            run["status"] == "BUDGET_EXCEEDED"
            or run["grade"] == "empty"
            or not edited
            or run["edit_failed"] >= 2
        ):
            focused += 1
        else:
            checks += 1
        if run["stop_reason"] in _SIZE_LIMITS:
            if run["read_calls"] or run["command_calls"]:
                pressure += 1
        elif edited and (run["read_calls"] or run["post_edit_verifications"]):
            detail += 1

    if not failures:
        return []
    signals = (
        f"graded_failures={failures}",
        f"exploration_or_limits={focused}",
        f"other_completed_after_edit={checks}",
        f"edited_without_later_command={no_command}",
        f"size_pressure_with_tools={pressure}",
        f"edited_with_tools_without_size_stop={detail}",
    )
    ranked: list[tuple[int, Proposal]] = []

    def add(support: int, setting: Setting, value: str | int, reason: str) -> None:
        if support:
            ranked.append((support, Proposal(setting, value, reason, signals)))

    # Shortening and expanding observations are opposing hypotheses. When
    # equally supported, keep the format fixed and test the prompt alone.
    mode = model.tool_result_format
    if pressure > detail and mode in ("full", "balanced"):
        if mode == "full":
            add(
                pressure,
                "model.tool_result_format",
                "balanced",
                "试用 balanced 限制长命令输出，检验能否减少触及上下文、用量或费用上限的情况。",
            )
        else:
            add(
                pressure,
                "model.tool_result_format",
                "lean",
                "试用 lean 缩短搜索、读取和命令预览，检查能否在相同预算内解出更多题。",
            )
    elif detail > pressure and mode in ("compact", "lean"):
        add(
            detail,
            "model.tool_result_format",
            "balanced",
            "已有编辑但未解题，试用 balanced 保留更多读取和命令细节，检查漏掉线索的可能性。",
        )

    # Rank an alternate prompt by its own evidence. If every failure favors
    # the current guidance, keep the alternate as a low-priority control.
    version = model.system_prompt_version
    if version != 8:
        add(
            focused or int(version == 7),
            "model.system_prompt_version",
            8,
            "试用 v8，先按路径或符号缩小搜索范围，复用已有证据，并在编辑前核对目标。",
        )
    if version != 7:
        add(
            checks or int(version == 8),
            "model.system_prompt_version",
            7,
            "试用 v7 的批量读取、编辑差异核对和已有模块测试指引，检查能否减少未解题。",
        )
    ranked.sort(key=lambda item: -item[0])
    return [proposal for _, proposal in ranked]
