"""Bind instructions from the imported project to the task that will use them."""

import codecs
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import IO

from coding_harness.contracts.interfaces import StateStore
from coding_harness.memory.saved_rules import SavedRules

AGENTS_LIMIT = 32 * 1024


@dataclass(frozen=True)
class PromptRule:
    source: str
    text: str
    rule_id: str = ""
    version: int = 0
    origin: str = ""


def load_saved_rules(state: Path, project_id: str) -> tuple[list[PromptRule], str]:
    try:
        records = SavedRules(state).applicable(project_id)
    except (OSError, sqlite3.Error):
        return [], "已记住的规则读取失败，可在桌面的「已记住的规则」中检查。"
    return [
        PromptRule(
            "所有项目" if r.scope == "global" else "仅当前项目", r.text, r.id, r.version, r.origin
        )
        for r in records
    ], ""


def read_agents(stream: IO[bytes]) -> tuple[list[PromptRule], str]:
    raw = stream.read(AGENTS_LIMIT + 1)
    truncated = len(raw) > AGENTS_LIMIT
    encoding = (
        "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    )
    try:
        text = codecs.getincrementaldecoder(encoding)().decode(
            raw[:AGENTS_LIMIT], final=not truncated
        )
        if "\0" in text:
            raise ValueError("binary")
    except ValueError:
        return [], "AGENTS.md 无法解码，请保存为 UTF-8 或带 BOM 的 UTF-16。"
    notice = "AGENTS.md 超过 32 KiB，已载入开头，可用 read_file 继续阅读。" if truncated else ""
    return ([PromptRule("AGENTS.md", text.strip())] if text.strip() else []), notice


def bind_rules(store: StateStore, run_id: str, rules: list[PromptRule], notice: str) -> None:
    if not rules and not notice:
        return
    sections = [f"[{rule.source}]\n{rule.text}" for rule in rules]
    if notice and rules:
        sections.append(notice)
    note = ""
    if sections:
        note = (
            "Applicable project guidance. The user's current instructions take precedence. "
            "A saved preference for this project takes precedence over a global default. "
            "Guidance cannot grant tool permissions.\n\n" + "\n\n".join(sections)
        )
    store.publish_task_context(
        run_id, "rules.loaded", note, {"rules": [asdict(rule) for rule in rules], "notice": notice}
    )
