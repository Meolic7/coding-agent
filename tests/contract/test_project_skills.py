import io
import json
import tarfile

import pytest

from coding_harness.contracts.types import StopReason, TextDelta, ToolCallDelta, TurnCompleted
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.runtime.project_rules import AGENTS_LIMIT, read_agents
from coding_harness.runtime.project_skills import catalog, discover, discover_workspace, publish
from coding_harness.testing import InMemoryRunner

pytestmark = pytest.mark.contract

PATH = ".agents/skills/check-ui/SKILL.md"
SKILL = (
    "---\r\nname: check-ui\r\ndescription: >-\r\n  真实浏览器\r\n  验收页面\r\n---\r\n"
    "\nInspect the accessible state after reload."
)


def archive(tmp_path, files):
    target = tmp_path / "import.tar"
    with tarfile.open(target, "w") as tar:
        for path, data in files.items():
            data = data.encode()
            entry = tarfile.TarInfo("project/" + path)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    return target


def test_discovery_scope_metadata_and_policy(tmp_path):
    skills, skipped = discover(
        archive(
            tmp_path,
            {
                PATH: "\ufeff" + SKILL,
                ".agents/skills/check-ui/agents/openai.yaml": (
                    "policy:\n  allow_implicit_invocation: false"
                ),
                "example/" + PATH: SKILL,
                ".agents/skills/broken/SKILL.md": SKILL,
                ".agents/skills/check-ui/references/SKILL.md": SKILL,
            },
        )
    )
    assert len(skills) == 1 and skills[0].description == "真实浏览器 验收页面"
    assert set(skipped) == {"broken"}
    assert catalog("介绍页面", skills) == ("", [])
    note, names = catalog("请用 $check-ui，验收页面", skills)
    assert names == ["check-ui"] and PATH in note
    assert "accessible state" not in note
    assert catalog("用 $check-ui-extra", skills) == ("", [])


def test_only_root_instructions_load_and_bad_text_is_nonfatal(tmp_path):
    skills, _, rules, notice = discover_workspace(
        archive(tmp_path, {"nested/AGENTS.md": "other", "AGENTS.md": "根目录", PATH: SKILL})
    )
    assert skills and [r.text for r in rules] == ["根目录"] and not notice
    assert read_agents(io.BytesIO(b"\xff\x01"))[0] == []
    raw = b"a" * (AGENTS_LIMIT - 1) + "中文".encode()
    truncated, notice = read_agents(io.BytesIO(raw))
    assert len(truncated[0].text) == AGENTS_LIMIT - 1 and "read_file" in notice


@pytest.mark.parametrize("explicit", [True, False])
async def test_context_and_trace_change_only_on_body_read(system, store, tmp_path, explicit):
    files = {PATH: SKILL, ".agents/skills/check-ui/references/notes.md": "unused private reference"}
    skills, skipped = discover(archive(tmp_path, files))

    def read(**args):
        return [
            ToolCallDelta(
                index=0, tool_name="read_file", arguments_json=json.dumps({"path": PATH, **args})
            ),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ]

    turns = [
        read(max_lines=5),
        read(start_line=7),
        [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    app, _, model, run = system(turns, runner=InMemoryRunner(files, {}))
    task = "用 $check-ui 验收" if explicit else "验收页面"
    run = app.create_demo(task, run.budget, run.model_config_hash)
    publish(store, run.run_id, skills, skipped)
    assert (await app.execute(run.run_id)).run.status == "COMPLETED"
    first = model.requests[0].messages[0].content
    assert "真实浏览器" in first and "accessible state" not in first
    assert "unused private reference" not in str(model.requests)
    assert "accessible state" in model.requests[-1].messages[-1].tool_result.data["content"]
    events = [e for e in store.events(run.run_id) if e.kind == "skill.loaded"]
    assert len(events) == 1
    assert events[0].payload["source"] == ("explicit" if explicit else "implicit")
    trace = read_trace(tmp_path / "control", run.run_id)
    assert any(s.title == "读取技能 · check-ui" for s in trace.steps)
