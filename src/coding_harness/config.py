import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, SerializerFunctionWrapHandler, model_serializer, model_validator

from coding_harness.contracts.memory import MemoryKind
from coding_harness.contracts.types import Budget, Contract, ModelPrice, content_hash
from coding_harness.mcp.contracts import MCPServerConfig, ServerName


class SandboxConfig(Contract):
    persistent_shell: bool = Field(default=False, exclude_if=lambda value: not value)
    background_processes: bool = Field(default=False, exclude_if=lambda value: not value)
    backend: Literal["docker"] = "docker"
    image: str | None = None
    network: Literal["none"] = "none"
    memory_mb: int = Field(default=1024, ge=64, le=65536)
    cpus: float = Field(default=1.0, ge=0.1, le=32, allow_inf_nan=False)
    pids_limit: int = Field(default=128, ge=16, le=4096)
    command_timeout_seconds: int = Field(default=60, ge=1, le=300)


class OpenAIModelConfig(Contract):
    provider: Literal["openai_compatible", "anthropic"]
    prompt_caching: bool = Field(default=True, exclude_if=lambda enabled: enabled)
    base_url_env: str = Field(default="HARNESS_MODEL_BASE_URL", pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    api_key_env: str | None = Field(
        default="HARNESS_MODEL_API_KEY", pattern=r"^[A-Za-z_][A-Za-z0-9_]*$"
    )
    model_env: str = Field(default="HARNESS_MODEL_ID", pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    context_window_tokens: int = Field(ge=128, le=2000000)
    max_input_tokens: int | None = Field(
        default=None, ge=128, le=2000000, exclude_if=lambda v: v is None
    )
    max_output_tokens: int = Field(ge=1, le=384000)
    output_token_field: Literal["max_tokens", "max_completion_tokens"]
    tool_result_format: Literal["full", "compact", "balanced", "lean"] = Field(
        default="full", exclude_if=lambda value: value == "full"
    )
    supports_tools: Literal[True]
    stream_usage: bool = True
    conservative_balance_guard: bool = Field(default=False, exclude_if=lambda enabled: not enabled)
    deepseek_thinking: Literal["disabled", "enabled"] | None = None
    reasoning_effort: Literal["low", "high", "max"] | None = None
    system_prompt_version: Literal[1, 2, 3, 4, 5, 6, 7, 8] = 1
    temperature: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    request_timeout_seconds: int = Field(default=60, ge=1, le=300)
    connect_timeout_seconds: int = Field(default=30, ge=1, le=300, exclude_if=lambda v: v == 30)
    read_timeout_seconds: int = Field(default=90, ge=1, le=300, exclude_if=lambda v: v == 90)
    max_stream_mib: int = Field(default=2, ge=1, le=256)

    @model_serializer(mode="wrap")
    def serialize_profile(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        profile: dict[str, Any] = handler(self)
        if self.system_prompt_version == 1:
            profile.pop("system_prompt_version", None)
        if self.reasoning_effort is None:
            profile.pop("reasoning_effort", None)
        if self.deepseek_thinking is None:
            # Preserve saved configuration hashes for profiles predating this option.
            profile.pop("deepseek_thinking", None)
        if self.max_stream_mib == 2:
            profile.pop("max_stream_mib", None)
        return profile

    @model_validator(mode="after")
    def explicit_limits(self) -> "OpenAIModelConfig":
        if self.provider == "anthropic" and (
            self.deepseek_thinking is not None
            or self.api_key_env is None
            or self.output_token_field != "max_tokens"
        ):
            raise ValueError("Anthropic requires an API key reference and max_tokens")
        if self.reasoning_effort is not None and self.deepseek_thinking != "enabled":
            raise ValueError("Reasoning effort requires DeepSeek thinking mode")
        if (
            self.max_input_tokens
            and self.max_input_tokens + self.max_output_tokens > self.context_window_tokens
        ):
            raise ValueError("Combined token limits exceed the model window")
        if self.max_output_tokens >= self.context_window_tokens:
            raise ValueError("Output limit must leave room for input")
        references = [self.base_url_env, self.model_env]
        if self.api_key_env is not None:
            references.append(self.api_key_env)
        if len(set(references)) != len(references):
            raise ValueError("Model environment references must be distinct")
        return self


class ContextConfig(Contract):
    observation_masking: bool = Field(default=False, exclude_if=lambda enabled: not enabled)
    estimate_mode: Literal["json_bytes", "provider_usage"] = Field(
        default="json_bytes", exclude_if=lambda mode: mode == "json_bytes"
    )
    strategy: Literal["none", "recent_only", "evidence_summary", "structured_summary"]
    max_input_tokens: int = Field(ge=128, le=2000000)
    keep_recent_rounds: int = Field(default=4, ge=1, le=1000)
    reserve_tool_result_tokens: int = Field(default=1024, ge=0, le=65536)
    summary_max_input_tokens: int | None = Field(default=None, ge=128, le=8192)

    @model_validator(mode="after")
    def explicit_summary_budget(self) -> "ContextConfig":
        if self.summary_max_input_tokens is not None and self.strategy not in {
            "evidence_summary",
            "structured_summary",
        }:
            raise ValueError("Summary budget requires a summary strategy")
        return self


class PolicyConfig(Contract):
    profile: Literal["workspace", "ask_writes", "plan_only"] = "workspace"


class MemoryConfig(Contract):
    mode: Literal[
        "observed_test_commands",
        "observed_test_and_build_commands",
        "observed_project_structure",
        "observed_commands_and_structure",
        "observed_command_failures",
        "observed_all",
        "confirmed_constraints",
        "all_project_memories",
    ]
    max_input_tokens: int = Field(default=2048, ge=128, le=8192)
    max_entries: int = Field(default=3, ge=1, le=10)
    max_candidates: int = Field(default=16, ge=1, le=32)

    def allows(self, kind: MemoryKind) -> bool:
        if self.mode == "all_project_memories":
            return True
        if kind == "confirmed_project_constraint" or self.mode == "confirmed_constraints":
            return kind == "confirmed_project_constraint" and self.mode == "confirmed_constraints"
        if self.mode == "observed_all":
            return True
        if kind == "observed_command_failure" or self.mode == "observed_command_failures":
            return kind == "observed_command_failure" and self.mode == "observed_command_failures"
        if self.mode == "observed_commands_and_structure":
            return True
        if kind == "observed_project_structure":
            return self.mode == "observed_project_structure"
        if self.mode == "observed_project_structure":
            return False
        return kind == "observed_test_command" or self.mode == "observed_test_and_build_commands"


class HooksConfig(Contract):
    ruff_diagnostics: bool = False
    unresolved_syntax_stop: bool = False
    max_stop_hook_retries: int = Field(default=2, ge=0, le=8)


class SubagentConfig(Contract):
    max_delegations: int = Field(default=4, ge=1, le=16)


class VisualConfig(Contract):
    browser: bool = False
    view_image: bool = False
    review: Literal["off", "main", "separate"] = "off"
    max_reviews: int = Field(default=3, ge=1, le=20)
    reviewer: OpenAIModelConfig | None = None
    price: ModelPrice | None = None

    @property
    def tools(self) -> tuple[str, ...]:
        return tuple(name for name in ("browser", "view_image") if getattr(self, name))

    @model_validator(mode="after")
    def valid_review(self) -> "VisualConfig":
        if not self.tools:
            raise ValueError("Enable at least one visual tool")
        if (self.review == "separate") != (self.reviewer is not None):
            raise ValueError("Choose exactly one visual model")
        return self


class Config(Contract):
    visual: VisualConfig | None = Field(default=None, exclude_if=lambda v: v is None)
    subagents: SubagentConfig | None = Field(default=None, exclude_if=lambda value: value is None)
    mcp_servers: dict[ServerName, MCPServerConfig] = Field(
        default_factory=dict, max_length=16, exclude_if=lambda v: not v
    )
    mcp_eager_tool_limit: int = Field(default=8, ge=0, le=64, exclude_if=lambda v: v == 8)

    hooks: HooksConfig | None = Field(default=None, exclude_if=lambda v: v is None)

    planning: bool = Field(default=False, exclude_if=lambda v: not v)

    @property
    def planning_enabled(self) -> bool:
        return self.planning or self.policy.profile == "plan_only"

    code_intelligence: bool = Field(default=False, exclude_if=lambda enabled: not enabled)
    read_only_ptc: bool = Field(default=False, exclude_if=lambda enabled: not enabled)

    parallel_investigation: bool = Field(default=False, exclude_if=lambda enabled: not enabled)
    run: Budget = Field(default_factory=Budget)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    model: OpenAIModelConfig | None = None
    pricing: ModelPrice | None = None
    context: ContextConfig | None = None
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    memory: MemoryConfig | None = None

    @model_validator(mode="after")
    def bounded_memory(self) -> "Config":
        if self.visual and (not self.model or self.policy.profile == "plan_only"):
            raise ValueError("Visual tools require a writable live run")
        if self.memory is not None and self.context is None:
            raise ValueError("Project memory requires an explicit bounded context")
        return self

    @property
    def policy_revision(self) -> str:
        if self.policy.profile == "plan_only":
            return "plan-only-v1"
        return "m2-ask-writes-v1" if self.policy.profile == "ask_writes" else "m0-workspace-v1"

    @property
    def revision(self) -> str:
        # Omit newly optional fields when inactive, preserving saved configuration identities.
        excluded: dict[str, Any] = {}
        if self.memory is None:
            excluded["memory"] = True
        if self.context is not None and self.context.summary_max_input_tokens is None:
            excluded["context"] = {"summary_max_input_tokens"}
        return content_hash(self.model_dump_json(exclude=excluded))


def load_config(explicit_path: Path | None, default_path: Path) -> Config:
    """Never search the target project or current directory for configuration."""
    path = explicit_path if explicit_path is not None else default_path
    if not path.exists() and explicit_path is None:
        return Config()
    if explicit_path is not None and path.suffix.lower() == ".json":
        return Config.model_validate_json(path.read_bytes())
    with path.open("rb") as stream:
        # tomllib gives TOML floats/ints their actual types; no permissive schema coercion.
        return Config.model_validate(tomllib.load(stream))
