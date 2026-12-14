"""Translate desktop preferences to the public harness Config and read one run's evidence."""

import tomllib
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, ValidationError

from coding_harness.config import Config
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.types import Contract, UsdAmount, content_hash
from coding_harness.runtime.desktop_models import CustomModel, SavedConnection
from coding_harness.runtime.run_setup import SetupRejected, load_setup
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.plan import latest_plan


@dataclass(frozen=True)
class DesktopModel(CustomModel):
    protocol: Literal["openai_compatible", "anthropic"] = "openai_compatible"

    def config(self):
        config = super().config()
        if self.protocol == "openai_compatible":
            return config
        if (
            self.protocol != "anthropic"
            or not self.encrypted_key
            or self.output_field != "max_tokens"
        ):
            raise ValueError("Anthropic Messages 需要 API Key 和 max_tokens 输出字段。")
        if self.base_url.lower().endswith("/messages"):
            raise ValueError("Anthropic Base URL 请填 API 前缀，不含 /messages。")
        return type(config).model_validate(config.model_dump() | {"provider": "anthropic"})


def _inline_endpoints(extras: dict) -> dict[str, str]:
    """Translate desktop URL literals in the freshly parsed TOML to child-only bindings."""
    bindings = {}
    servers = extras.get("mcp_servers", {})
    if not isinstance(servers, dict):
        return bindings  # Config supplies the schema error.
    for name, server in servers.items():
        if not isinstance(server, dict) or "url" not in server:
            continue
        if server.get("transport") != "streamable_http" or "url_env" in server:
            raise ValueError("url 仅用于 streamable_http 服务；url 和 url_env 只能填一项。")
        url = server.pop("url")
        try:
            if (
                not isinstance(url, str)
                or not url
                or not url.isprintable()
                or any(ch.isspace() or ch == "\\" for ch in url)
            ):
                raise ValueError
            parts = urlsplit(url)
            local_http = parts.scheme == "http" and parts.hostname in {
                "127.0.0.1",
                "::1",
                "localhost",
            }
            if (
                not parts.hostname
                or not (parts.scheme == "https" or local_http)
                or parts.username is not None
                or parts.password is not None
                or "#" in url
                or parts.port == 0
            ):
                raise ValueError
        except ValueError:
            raise ValueError(
                "MCP URL 须为 HTTPS 或本机回环 HTTP 地址，不能含登录信息或片段。"
            ) from None
        # Include the destination in the persisted config identity without storing it in the run.
        ref = "HARNESS_DESKTOP_MCP_URL_" + content_hash(name + "\0" + url).upper()
        server["url_env"] = ref
        bindings[ref] = url
    return bindings


class DesktopHarness(Contract):
    prompt_version: Literal[6, 7, 8] = 7
    result_format: Literal["balanced", "full", "compact", "lean"] = "balanced"
    code_intelligence: bool = True
    read_only_ptc: bool = False
    plan_mode: Literal["off", "track", "readonly"] = "off"
    investigation: bool = True
    subagents: bool = False
    max_delegations: int = Field(default=4, ge=1, le=16)
    prompt_caching: bool = True
    persistent_shell: bool = False
    background_processes: bool = False
    request_dependency: bool = True
    browser: bool = False
    view_image: bool = False
    vision_mode: Literal["off", "main", "separate"] = "off"
    vision_connection: str = Field(default="", max_length=64)
    vision_model: str = Field(default="", max_length=256)
    vision_protocol: Literal["openai_compatible", "anthropic"] = "openai_compatible"
    max_reviews: int = Field(default=3, ge=1, le=20)
    observation_masking: bool = False
    ruff_diagnostics: bool = False
    unresolved_syntax_stop: bool = False
    max_parallel_reads: int = Field(default=8, ge=1, le=16)
    command_timeout_seconds: int = Field(default=60, ge=1, le=300)
    max_active_seconds: int = Field(default=360, ge=1, le=86400)
    max_cost_usd: UsdAmount | None = None
    extra_toml: str = Field(default="", max_length=32768)

    def visual_model(self, choices: dict[str, SavedConnection]) -> DesktopModel | None:
        if (
            self.vision_mode != "separate"
            or self.plan_mode == "readonly"
            or not (self.browser or self.view_image)
        ):
            return None
        source = choices.get(self.vision_connection)
        if source is None or not self.vision_model.strip():
            raise ValueError("请在视觉分析中选择已保存的连接，填写视觉模型 ID。")
        selected = DesktopModel(
            source.name,
            source.base_url,
            self.vision_model.strip(),
            32768,
            30720,
            2048,
            "max_tokens",
            True,
            source.encrypted_key,
            self.vision_protocol,
        )
        try:
            selected.resolve()
        except HarnessError:
            raise ValueError("视觉模型配置无效，请核对模型 ID 和所选连接。") from None
        return selected

    def profile(self, base, connection, model_id, vision=None):
        config, _ = self.prepare_launch(base, connection, model_id, vision)
        return config

    def prepare_launch(self, base, connection, model_id, vision=None):
        with base.open("rb") as stream:
            profile = tomllib.load(stream)
        if connection:
            timeout = profile["model"]["request_timeout_seconds"]
            profile["model"] = connection.config().model_dump() | {
                "request_timeout_seconds": timeout
            }
            profile.pop("pricing", None)
        extras = tomllib.loads(self.extra_toml)
        vision_price = extras.pop("vision_pricing", None)
        if (self.browser or self.view_image) and self.plan_mode != "readonly":
            visual: dict[str, object] = dict(
                browser=self.browser,
                view_image=self.view_image,
                review=self.vision_mode,
                max_reviews=self.max_reviews,
            )
            if self.vision_mode == "separate":
                if not vision or vision.connection().id != self.vision_connection:
                    raise ValueError("请重新选择视觉模型连接。")
                visual["reviewer"] = vision.config().model_dump() | {
                    "base_url_env": "HARNESS_VISION_BASE_URL",
                    "model_env": "HARNESS_VISION_ID",
                    "api_key_env": "HARNESS_VISION_API_KEY" if vision.encrypted_key else None,
                }
                if vision_price is not None:
                    if (
                        not isinstance(vision_price, dict)
                        or vision_price.get("model") != vision.model_id
                    ):
                        raise ValueError("vision_pricing.model 须与视觉模型 ID 一致。")
                    visual["price"] = vision_price
                elif self.max_cost_usd:
                    raise ValueError("设置金额上限后，请在高级配置中填写 [vision_pricing]。")
            profile["visual"] = visual
        if extras.keys() - {"pricing", "mcp_servers", "mcp_eager_tool_limit"}:
            raise ValueError(
                "高级 TOML 仅支持 pricing、vision_pricing、mcp_servers 和 mcp_eager_tool_limit。"
            )
        endpoints = _inline_endpoints(extras)
        profile.update(extras)
        profile["model"].update(
            system_prompt_version=self.prompt_version,
            tool_result_format=self.result_format,
            prompt_caching=self.prompt_caching,
        )
        profile["run"].update(
            max_parallel_reads=self.max_parallel_reads,
            max_active_seconds=self.max_active_seconds,
            max_cost_usd=self.max_cost_usd,
        )
        profile.setdefault("sandbox", {}).update(
            command_timeout_seconds=self.command_timeout_seconds,
            persistent_shell=self.persistent_shell,
            background_processes=self.background_processes,
        )
        profile.setdefault("context", {})["observation_masking"] = self.observation_masking
        profile.update(
            code_intelligence=self.code_intelligence,
            read_only_ptc=self.read_only_ptc,
            planning=self.plan_mode != "off",
            policy={"profile": "plan_only" if self.plan_mode == "readonly" else "workspace"},
            hooks={
                "ruff_diagnostics": self.ruff_diagnostics,
                "unresolved_syntax_stop": self.unresolved_syntax_stop,
            },
            parallel_investigation=self.investigation,
            subagents={"max_delegations": self.max_delegations} if self.subagents else None,
        )
        try:
            config = Config.model_validate(profile)
        except ValidationError as exc:
            # Show locations, never echo raw configuration or credentials into the console.
            fields = ", ".join(".".join(map(str, e["loc"])) for e in exc.errors())
            raise ValueError("Harness 配置字段无效：" + fields) from None
        if self.max_cost_usd is not None and (
            config.pricing is None or Decimal(self.max_cost_usd) <= 0
        ):
            raise ValueError("金额上限须大于零，并在高级 TOML 中配置对应模型的 pricing。")
        for server in config.mcp_servers.values():
            refs = {*server.env_allowlist, server.bearer_token_env, server.url_env}
            if {"DEEPSEEK_API_KEY", "HARNESS_MODEL_API_KEY", "HARNESS_VISION_API_KEY"} & {
                ref.upper() for ref in refs if ref
            }:
                raise ValueError("MCP 服务请使用独立的环境变量，不能复用模型的 API Key。")
        if config.pricing and config.pricing.model != model_id:
            raise ValueError("pricing.model 必须与所选模型 ID 一致。")
        return config, endpoints


def run_report(state, rid):
    from analyze_trajectories import analyze_run

    db = state / "state.sqlite3"
    metrics = analyze_run(db, rid)
    with closing(SQLiteStore.read_only(db)) as store:
        records = store.model_requests(rid)
        plan = latest_plan(store.events(rid))
        costs = [r.usage.cost_usd for r in records if r.usage and r.usage.cost_usd is not None]
        known_cache = [
            r.usage
            for r in records
            if r.usage
            and r.usage.source == "provider"
            and r.usage.input_tokens is not None
            and r.usage.cached_input_tokens is not None
        ]
        effective = None
        try:
            cfg = load_setup(store, state, rid).config
            if cfg.model:
                effective = dict(
                    version=cfg.model.system_prompt_version,
                    format=cfg.model.tool_result_format,
                    policy=cfg.policy.profile,
                )
        except SetupRejected:
            pass  # Older or simulated runs may not have a verifiable setup receipt.
        return dict(
            metrics=metrics,
            effective=effective,
            cacheReceipts=len(known_cache),
            cacheHit=sum(u.cached_input_tokens for u in known_cache),
            cacheMiss=sum(max(0, u.input_tokens - u.cached_input_tokens) for u in known_cache),
            plan=plan.model_dump() if plan else None,
            costUsd=str(sum(map(Decimal, costs))) if costs else None,
            priced=len(costs),
            requests=len(records),
            limitUsd=store.read_run(rid).budget.max_cost_usd,
        )
