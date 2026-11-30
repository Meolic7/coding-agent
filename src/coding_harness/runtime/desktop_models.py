"""Named Chat Completions connections for the desktop. Secrets use Windows user DPAPI."""

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from coding_harness.config import OpenAIModelConfig
from coding_harness.contracts.errors import HarnessError
from coding_harness.models.configuration import ResolvedModel, resolve_model


def _protect(value: str, *, decrypt: bool = False) -> str:
    import clr  # type: ignore[import-untyped]

    clr.AddReference("System.Security")
    from System import Array, Byte  # type: ignore[import-not-found]
    from System.Security.Cryptography import DataProtectionScope, ProtectedData  # type: ignore[import-not-found]

    scope = DataProtectionScope.CurrentUser
    if decrypt:
        raw = ProtectedData.Unprotect(Array[Byte](bytes.fromhex(value)), None, scope)
    else:
        raw = Array[Byte](value.encode("utf-16-le"))
    try:
        if decrypt:
            return bytes(raw).decode("utf-16-le")
        return bytes(ProtectedData.Protect(raw, None, scope)).hex()
    finally:
        Array.Clear(raw, 0, raw.Length)


def unprotect_key(encrypted: str) -> str:
    return _protect(encrypted, decrypt=True)


@dataclass(frozen=True)
class CustomModel:
    name: str
    base_url: str
    model_id: str
    window: int
    input: int
    output: int
    output_field: Literal["max_tokens", "max_completion_tokens"]
    stream_usage: bool
    encrypted_key: str = field(default="", repr=False)

    def public(self) -> dict[str, Any]:
        data = asdict(self)
        data["has_key"] = bool(data.pop("encrypted_key"))
        return data

    def config(self) -> OpenAIModelConfig:
        return OpenAIModelConfig(
            provider="openai_compatible",
            api_key_env="HARNESS_MODEL_API_KEY" if self.encrypted_key else None,
            context_window_tokens=self.window,
            max_input_tokens=self.input,
            max_output_tokens=self.output,
            output_token_field=self.output_field,
            stream_usage=self.stream_usage,
            supports_tools=True,
            system_prompt_version=5,
            max_stream_mib=128,
        )

    def environment(self) -> dict[str, str]:
        values = {"HARNESS_MODEL_BASE_URL": self.base_url, "HARNESS_MODEL_ID": self.model_id}
        if self.encrypted_key:
            values["HARNESS_MODEL_API_KEY"] = unprotect_key(self.encrypted_key)
        return values

    def resolve(self) -> ResolvedModel:
        return resolve_model(self.config(), self.environment())

    @classmethod
    def edited(
        cls, data: dict[str, Any], previous: "CustomModel | None", inputs: int, outputs: int
    ) -> "CustomModel":
        name = data["name"].strip()
        base = data["base_url"].strip().rstrip("/")
        if not name or len(name) > 80 or not name.isprintable():
            raise ValueError("请填写 1 至 80 字的配置名称。")
        if base.lower().endswith("/chat/completions"):
            raise ValueError("Base URL 请填到 API 前缀，例如 https://example.com/v1。")
        key = data.get("api_key", "")
        cipher = ""
        if previous and previous.base_url == base and not data.get("clear_key"):
            cipher = previous.encrypted_key
        if key:
            if len(key) > 8192 or not key.isascii() or not key.isprintable() or " " in key:
                raise ValueError("API Key 格式无效。")
            cipher = _protect(key)
        connection = cls(
            name,
            base,
            data["model_id"].strip(),
            data["window"],
            inputs,
            outputs,
            data["output_field"],
            data["stream_usage"],
            cipher,
        )
        try:
            connection.resolve()
        except HarnessError as exc:
            messages = {
                "MODEL_AUTH_REQUIRED": "远程服务需要该地址自己的 API Key。",
                "MODEL_ID_INVALID": "模型 ID 应与服务商提供的标识完全一致。",
                "MODEL_ID_MISSING": "请填写模型 ID。",
            }
            raise ValueError(
                messages.get(exc.error.code, "请填写 HTTPS 地址或本机回环 HTTP 地址。")
            ) from None
        return connection
