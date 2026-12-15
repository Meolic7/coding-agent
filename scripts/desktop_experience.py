"""User controls and bounded post-run collection for desktop project experience."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from coding_harness.contracts.types import utc_now
from coding_harness.memory.experience_rank import expired, importance
from coding_harness.memory.experience_store import ExperienceStore
from coding_harness.state.sqlite import SQLiteStore

_LABELS = {
    "test": "测试通过",
    "build": "构建通过",
    "failure": "失败记录",
    "recovery": "失败后复验",
    "structure": "目录结构",
    "change": "代码变更",
}


def experience_action(state: Path, project: str | None, data: dict[str, Any]) -> dict[str, Any]:
    store = ExperienceStore(state, project)
    op, version = data.get("operation"), data.get("version")
    if op == "configure":
        store.configure(str(version), data["enabled"], data["project_enabled"])
    elif op == "forget":
        entry_id = data.get("id")
        if not isinstance(entry_id, str) or not re.fullmatch("[0-9a-f]{64}", entry_id):
            raise ValueError("请选择要忘记的经验。")
        store.forget(str(version), entry_id)
    elif op == "clear":
        store.forget(str(version), None)
    elif op in {"activate_skill", "reject_skill", "disable_skill"}:
        store.decide_skill(str(version), data.get("id"), data.get("revision"), op)
    elif op != "inspect":
        raise ValueError("未知的项目经验操作。")
    cfg, rows, skills = store.catalog(manage=True)
    now = utc_now()
    items = []
    for row in sorted(rows, key=lambda e: e.created, reverse=True):
        candidate = row.candidate()
        items.append(
            dict(
                id=row.id,
                summary=row.summary,
                kind=_LABELS[row.kind],
                score=round(100 * importance(candidate, now)),
                created=row.created.isoformat(),
                uses=row.uses,
                source=row.source,
                reflection=row.lesson,
                **(row.feedback.counts() if row.check else {}),
                status="已过期"
                if expired(candidate, now)
                else "引用前重新校验"
                if cfg.active
                else "已暂停",
            )
        )
    return dict(
        enabled=cfg.enabled,
        project_enabled=cfg.project_enabled,
        version=cfg.version,
        has_project=cfg.has_project,
        active=cfg.active,
        items=items,
        skills=[track.response() for track in skills],
        notice="已引用的内容会随正常请求发给所选模型。忘记经验会保留原始运行轨迹。"
        if cfg.active or items
        else "",
    )


def collect_experience(state: Path, run_id: str) -> str:
    """Never change task outcome, original project or writeback on a learning failure."""
    try:
        if not (state / "desktop-experience.sqlite3").is_file():
            return ""
        with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
            run = store.read_run(run_id)
            if run.status not in {"COMPLETED", "FAILED"}:
                return ""
            project = store.read_session(run.session_id).project_id
        cfg = ExperienceStore(state, project).settings()
        if not cfg.active:
            return ""
        proc = subprocess.run(
            [
                Path(sys.executable).with_name("python.exe")
                if sys.platform == "win32"
                else sys.executable,
                "-I",
                "-m",
                "coding_harness.memory.experience_worker",
                "learn",
                str(state.absolute()),
                run_id,
                cfg.version,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        count = json.loads(proc.stdout)["recorded"]
        if type(count) is not int or not 0 <= count <= 3:
            raise ValueError
        with closing(SQLiteStore(state / "state.sqlite3")) as store:
            store.event(run_id, "experience.recorded", {"count": count})
    except Exception:
        return "项目经验未能完成提炼，任务结果和补丁不受影响。"
    return ""
