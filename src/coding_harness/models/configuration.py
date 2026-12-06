"""Resolve only explicitly named, trusted environment settings; never persist credentials."""

import ipaddress
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from pydantic import SecretStr

from coding_harness.config import OpenAIModelConfig
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.types import ErrorInfo, content_hash


def public_model_descriptor(
    config: OpenAIModelConfig, model: str, endpoint_hash: str
) -> dict[str, object]:
    """The public identity can be checked without resolving credentials or endpoint plaintext."""
    return {
        "provider": config.provider,
        "model": model,
        "endpoint_hash": endpoint_hash,
        "configuration": config.model_dump(mode="json"),
    }


def invalid(code: str) -> HarnessError:
    return HarnessError(
        ErrorInfo(
            code=code,
            layer="environment",
            message="Explicit model configuration is missing or invalid",
        )
    )


@dataclass(frozen=True)
class ResolvedModel:
    config: OpenAIModelConfig
    base_url: str = field(repr=False)
    model: str
    api_key: SecretStr | None = field(repr=False)

    @property
    def endpoint(self) -> str:
        base = self.base_url.rstrip("/")
        if self.config.provider == "anthropic":
            return base + ("/messages" if base.endswith("/v1") else "/v1/messages")
        return base + "/chat/completions"

    @property
    def descriptor(self) -> dict[str, object]:
        return public_model_descriptor(self.config, self.model, content_hash(self.base_url))

    @property
    def identity_hash(self) -> str:
        return content_hash(json.dumps(self.descriptor, sort_keys=True, ensure_ascii=True))


def resolve_model(
    config: OpenAIModelConfig, environment: Mapping[str, str] | None = None
) -> ResolvedModel:
    values = os.environ if environment is None else environment
    base_url = values.get(config.base_url_env, "")
    model = values.get(config.model_env, "")
    if not base_url:
        raise invalid("MODEL_BASE_URL_MISSING")
    if not model:
        raise invalid("MODEL_ID_MISSING")
    if (
        len(model) > 256
        or any(not 33 <= ord(char) <= 126 for char in model)
        or model in {"YOUR_MODEL_ID", "REQUIRED_MODEL_ID", "..."}
    ):
        raise invalid("MODEL_ID_INVALID")
    key_value = values.get(config.api_key_env, "") if config.api_key_env is not None else None
    validate_endpoint(base_url, key_value)
    return ResolvedModel(
        config=config,
        base_url=base_url.rstrip("/"),
        model=model,
        api_key=SecretStr(key_value) if key_value is not None else None,
    )


def validate_endpoint(base_url: str, key_value: str | None) -> None:
    if len(base_url) > 2048 or any(char.isspace() or ord(char) < 32 for char in base_url):
        raise invalid("MODEL_BASE_URL_INVALID")
    try:
        parsed = urlsplit(base_url)
        host = parsed.hostname
        port = parsed.port
        if (
            not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise ValueError("Invalid endpoint")
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host.lower() == "localhost"
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            raise ValueError("HTTPS or explicit loopback HTTP required")
        if key_value is not None and not key_value:
            raise invalid("MODEL_API_KEY_MISSING")
        if key_value is not None and (
            len(key_value) > 8192 or any(not 33 <= ord(char) <= 126 for char in key_value)
        ):
            raise invalid("MODEL_API_KEY_INVALID")
        if key_value is None and not loopback:
            raise invalid("MODEL_AUTH_REQUIRED")
    except ValueError:
        raise invalid("MODEL_BASE_URL_INVALID") from None
