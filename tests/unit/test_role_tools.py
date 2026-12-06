import pytest
from pydantic import ValidationError

from coding_harness.config import Config, SubagentConfig
from coding_harness.tools.roles import ROLE_TOOLS, DelegateTask
from coding_harness.tools.schema import definitions, normalize

pytestmark = pytest.mark.unit


def test_roles_and_tools_are_explicit():
    assert "subagents" not in Config().model_dump()
    assert "delegate_task" not in {t.name for t in definitions()}
    assert {"delegate_task", "apply_subagent_patch"} <= {
        t.name for t in definitions(subagents=True)
    }
    assert (
        "run_command" not in ROLE_TOOLS["researcher"] and "edit_file" not in ROLE_TOOLS["reviewer"]
    )
    with pytest.raises(ValidationError):
        DelegateTask(role="admin", objective="inspect", expected_output="report")
    with pytest.raises(ValidationError):
        SubagentConfig(max_delegations=0)
    with pytest.raises(LookupError):
        normalize("delegate_task", {})


def test_parent_authorizes_each_role_and_merge_separately():
    from coding_harness.contracts.types import PolicyContext
    from coding_harness.policy.workspace import WorkspacePolicy

    context = PolicyContext(run_id="r", revision="workspace-v1")
    manual = WorkspacePolicy(ask_writes=True)
    plan = WorkspacePolicy(plan_only=True)
    for role in ROLE_TOOLS:
        action = normalize(
            "delegate_task",
            {"role": role, "objective": "inspect", "expected_output": "report"},
            subagents=True,
        )
        assert manual.evaluate(action, context).effect == (
            "ALLOW" if role == "researcher" else "ASK"
        )
        assert plan.evaluate(action, context).effect == (
            "ALLOW" if role == "researcher" else "DENY"
        )
    merge = normalize("apply_subagent_patch", {"subagent_id": "helper_" + "a" * 32}, subagents=True)
    assert manual.evaluate(merge, context).effect == "ASK"
    assert plan.evaluate(merge, context).effect == "DENY"
