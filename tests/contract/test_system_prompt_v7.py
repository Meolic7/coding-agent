import json

from coding_harness.config import Config, OpenAIModelConfig
from coding_harness.contracts.types import Message, ModelRequest, ToolDefinition
from coding_harness.models.configuration import ResolvedModel
from coding_harness.models.openai_compatible import request_body, system_prompt
from coding_harness.tools.schema import definitions


def _settings(*, provider: str = "openai_compatible", version: int = 7) -> ResolvedModel:
    config = OpenAIModelConfig.model_validate(
        {
            "provider": provider,
            "context_window_tokens": 32768,
            "max_output_tokens": 2048,
            "output_token_field": "max_tokens",
            "supports_tools": True,
            "system_prompt_version": version,
        }
    )
    return ResolvedModel(config, "https://api.example.invalid/v1", "test-model", "test-key")


def _request(tools: list[ToolDefinition], *, purpose: str = "agent") -> ModelRequest:
    return ModelRequest(
        run_id="run_test",
        messages=[Message(run_id="run_test", role="user", content="Fix the bug")],
        tools=tools,
        purpose=purpose,  # type: ignore[arg-type]
    )


def test_v7_system_prompt_guides_only_enabled_static_tools():
    base_tools = definitions()
    base_prompt = system_prompt(_settings(version=7).config, base_tools)
    assert "Batch independent read-only tool calls" in base_prompt
    assert "diff_preview" in base_prompt
    assert "existing module tests" in base_prompt
    for opt_in in (
        "repo_map",
        "diagnostics",
        "workspace_diff",
        "update_plan",
        "delegate_task",
        "background_process",
    ):
        assert opt_in not in base_prompt

    full_tools = definitions(
        planning=True,
        code_intelligence=True,
        subagents=True,
        background_processes=True,
    )
    full_prompt = system_prompt(_settings(version=7).config, full_tools)
    for opt_in in (
        "repo_map",
        "diagnostics",
        "workspace_diff",
        "update_plan",
        "delegate_task",
        "apply_subagent_patch",
        "background_process",
    ):
        assert opt_in in full_prompt

    # Canonical order is independent of tool registration order.
    reversed_prompt = system_prompt(_settings(version=7).config, list(reversed(full_tools)))
    assert reversed_prompt == full_prompt


def test_v7_prompt_prefix_stays_stable_when_dynamic_mcp_tools_activate():
    base_tools = definitions(code_intelligence=True)
    search_tool = ToolDefinition(
        name="search_tools",
        description="Search deferred MCP tools",
        parameters={"type": "object", "properties": {}, "x-mcp-servers": ["docs"]},
    )
    mcp_tool = ToolDefinition(
        name="mcp__docs__lookup",
        description="Read docs",
        parameters={"type": "object", "properties": {}},
    )
    before = json.loads(request_body(_request([*base_tools, search_tool]), _settings(version=7)))
    after = json.loads(
        request_body(_request([*base_tools, search_tool, mcp_tool]), _settings(version=7))
    )
    assert before["messages"][0]["content"] == after["messages"][0]["content"]


def test_v7_reaches_anthropic_and_investigation_without_changing_v6():
    tools = definitions(planning=True, code_intelligence=True)
    openai_wire = json.loads(request_body(_request(tools), _settings(version=7)))
    anthropic_wire = json.loads(
        request_body(_request(tools), _settings(provider="anthropic", version=7))
    )
    assert anthropic_wire["system"][0]["text"] == openai_wire["messages"][0]["content"]
    assert "repo_map" in anthropic_wire["system"][0]["text"]
    assert "update_plan" in anthropic_wire["system"][0]["text"]

    inv_wire = json.loads(
        request_body(_request(tools, purpose="investigation"), _settings(version=7))
    )
    assert "Linux Docker" in inv_wire["messages"][0]["content"]
    assert "read-only" in inv_wire["messages"][0]["content"]

    v6_base = system_prompt(_settings(version=6).config)
    v6_with_tools = system_prompt(_settings(version=6).config, tools)
    assert v6_base == v6_with_tools
    assert "repo_map" not in v6_with_tools
    assert Config().revision == Config().revision
