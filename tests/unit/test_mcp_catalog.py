import pytest
from pydantic import ValidationError

from coding_harness.config import Config
from coding_harness.contracts.types import PolicyContext, ProposedAction, action_hash
from coding_harness.mcp.contracts import MCPServerConfig, namespace
from coding_harness.policy.workspace import WorkspacePolicy

pytestmark = pytest.mark.unit


def test_mcp_is_explicit_and_namespaced():
    assert "mcp_servers" not in Config().model_dump()
    assert namespace("notes", "search") == "mcp__notes__search"
    with pytest.raises(ValueError):
        namespace("notes__fake", "delete")
    with pytest.raises(ValidationError):
        MCPServerConfig(transport="stdio", url_env="URL")


@pytest.mark.parametrize(
    "readonly,profile,expected",
    [
        (False, "ask", "ASK"),
        (True, "ask", "ALLOW"),
        (False, "plan", "DENY"),
        (True, "plan", "ALLOW"),
    ],
)
def test_external_policy(readonly, profile, expected):
    policy = WorkspacePolicy(
        ask_writes=profile == "ask",
        plan_only=profile == "plan",
        external_read_only=lambda _: readonly,
    )
    name = "mcp__notes__store"
    action = ProposedAction(tool_name=name, arguments={}, arguments_hash=action_hash(name, {}))
    assert policy.evaluate(action, PolicyContext(run_id="test", revision="test")).effect == expected


def test_target_mcp_file_is_ignored(tmp_path, monkeypatch):
    from coding_harness.config import load_config

    (tmp_path / ".mcp.json").write_text("invalid project-controlled config")
    monkeypatch.chdir(tmp_path)
    assert not load_config(None, tmp_path / "absent-user-config.toml").mcp_servers
