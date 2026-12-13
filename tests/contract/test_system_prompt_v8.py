import json

import pytest

from coding_harness.config import OpenAIModelConfig
from coding_harness.contracts.types import Message, ModelRequest, ToolDefinition, content_hash
from coding_harness.models.configuration import ResolvedModel
from coding_harness.models.openai_compatible import (
    DOCKER_WORKSPACE_CONTEXT,
    WORKSPACE_BOUNDARY,
    request_body,
    system_prompt,
)
from coding_harness.tools.schema import definitions

pytestmark = pytest.mark.contract


def _config(version: int, provider: str = "openai_compatible") -> OpenAIModelConfig:
    return OpenAIModelConfig.model_validate(
        {
            "provider": provider,
            "context_window_tokens": 32768,
            "max_output_tokens": 2048,
            "output_token_field": "max_tokens",
            "supports_tools": True,
            "system_prompt_version": version,
        }
    )


def test_v8_limits_exploration_and_preserves_v7_replay() -> None:
    tools = definitions(code_intelligence=True)
    old = system_prompt(_config(7), tools)
    assert content_hash(old) == "f03786f509b97f99e78077e5de8fea87b1ba2a82720570ab5bd3ae5b53cf2642"
    prompt = system_prompt(_config(8), tools)
    assert len(prompt.encode()) < len(old.encode())
    assert DOCKER_WORKSPACE_CONTEXT in prompt and WORKSPACE_BOUNDARY in prompt
    assert "known path or symbol" in prompt and "only nearby lines" in prompt
    assert "Use repo_map only when" in prompt
    assert "read_ref" in prompt and "diff_preview" in prompt
    assert "existing module tests" in prompt and "workspace_diff" in prompt


def test_v8_static_notes_follow_enabled_tools_in_fixed_order() -> None:
    config = _config(8)
    basic = system_prompt(config, definitions())
    tools = definitions(
        code_intelligence=True, planning=True, subagents=True, background_processes=True
    )
    prompt = system_prompt(config, tools)
    for name in (
        "repo_map",
        "diagnostics",
        "workspace_diff",
        "update_plan",
        "delegate_task",
        "apply_subagent_patch",
        "background_process",
    ):
        assert name in prompt and name not in basic
    external = ToolDefinition(name="mcp__docs__lookup", parameters={}, description="Read docs")
    assert prompt == system_prompt(config, [external, *reversed(tools)])


@pytest.mark.parametrize("provider", ["openai_compatible", "anthropic"])
def test_v8_reaches_agent_requests_only(provider: str) -> None:
    tools = definitions(code_intelligence=True)
    request = ModelRequest(
        run_id="run_test",
        model_turn_id="turn_test",
        messages=[Message(run_id="run_test", role="user", content="Fix the bug")],
        tools=tools,
    )
    settings = ResolvedModel(_config(8, provider), "https://example.invalid/v1", "test", "test")
    body = json.loads(request_body(request, settings))
    prompt = (
        body["system"][0]["text"] if provider == "anthropic" else body["messages"][0]["content"]
    )
    assert prompt == system_prompt(settings.config, tools)
    investigation = request.model_copy(update={"purpose": "investigation"})
    v7 = ResolvedModel(_config(7, provider), "https://example.invalid/v1", "test", "test")
    assert request_body(investigation, settings) == request_body(investigation, v7)
