from collections.abc import Mapping

import pytest

from coding_harness.config import Config, OpenAIModelConfig
from coding_harness.contracts.errors import HarnessError
from coding_harness.models.configuration import resolve_model

pytestmark = pytest.mark.unit
SECRET = "synthetic-api-secret"


def configuration(**changes):
    return OpenAIModelConfig.model_validate(
        {
            "provider": "openai_compatible",
            "context_window_tokens": 2048,
            "max_output_tokens": 64,
            "supports_tools": True,
            "output_token_field": "max_tokens",
            **changes,
        }
    )


def environment(**changes):
    return {
        "HARNESS_MODEL_BASE_URL": "https://model.example/v1",
        "HARNESS_MODEL_ID": "fixture-model",
        "HARNESS_MODEL_API_KEY": SECRET,
        **changes,
    }


def test_only_explicit_environment_references_are_read_and_credentials_are_not_described():
    queried = []

    class Explicit(Mapping):
        def __getitem__(self, key):
            queried.append(key)
            return environment()[key]

        def __len__(self):
            return 3

        def __iter__(self):
            raise AssertionError("Environment must not be enumerated")

    settings = resolve_model(configuration(), Explicit())
    assert set(queried) == set(environment())
    assert settings.api_key.get_secret_value() == SECRET
    assert settings.endpoint == "https://model.example/v1/chat/completions"
    assert SECRET not in repr(settings) and SECRET not in str(settings.descriptor)
    assert "https://model.example" not in str(settings.descriptor)
    assert len(settings.identity_hash) == 64


@pytest.mark.parametrize(
    "field",
    [
        "context_window_tokens",
        "max_output_tokens",
        "supports_tools",
        "output_token_field",
    ],
)
def test_capabilities_must_be_explicit(field):
    values = configuration().model_dump()
    values.pop(field)
    with pytest.raises(ValueError):
        OpenAIModelConfig.model_validate(values)


@pytest.mark.parametrize(
    "changes",
    [
        {"supports_tools": False},
        {"max_output_tokens": 2048},
        {"temperature": float("nan")},
        {"api_key_env": "HARNESS_MODEL_ID"},
        {"base_url_env": "bad env"},
    ],
)
def test_invalid_or_ambiguous_profile_is_rejected(changes):
    with pytest.raises(ValueError):
        configuration(**changes)


@pytest.mark.parametrize(
    "missing,code",
    [
        ("HARNESS_MODEL_ID", "MODEL_ID_MISSING"),
        ("HARNESS_MODEL_BASE_URL", "MODEL_BASE_URL_MISSING"),
        ("HARNESS_MODEL_API_KEY", "MODEL_API_KEY_MISSING"),
    ],
)
def test_missing_setting_is_classified_without_values(missing, code):
    values = environment()
    values.pop(missing)
    with pytest.raises(HarnessError) as failed:
        resolve_model(configuration(), values)
    assert failed.value.error.code == code
    assert SECRET not in str(failed.value)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://remote.example/v1",
        "https://user:secret@model.example/v1",
        "https://model.example/v1?api_key=secret",
        "https://model.example/v1#fragment",
        "file:///tmp/model",
        "https://model.example:99999/v1",
        "https://model.example/\nvalue",
    ],
)
def test_endpoint_credentials_redirect_schemes_and_remote_plaintext_are_rejected(endpoint):
    with pytest.raises(HarnessError):
        resolve_model(configuration(), environment(HARNESS_MODEL_BASE_URL=endpoint))


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:8000/v1",
        "http://localhost:8000/v1",
        "http://[::1]:8000/v1",
    ],
)
def test_explicit_unauthenticated_loopback_service_is_supported(endpoint):
    settings = resolve_model(
        configuration(api_key_env=None), environment(HARNESS_MODEL_BASE_URL=endpoint)
    )
    assert settings.api_key is None


def test_unauthenticated_remote_and_header_injection_are_rejected():
    with pytest.raises(HarnessError, match="MODEL_AUTH_REQUIRED"):
        resolve_model(configuration(api_key_env=None), environment())
    with pytest.raises(HarnessError, match="MODEL_API_KEY_INVALID"):
        resolve_model(configuration(), environment(HARNESS_MODEL_API_KEY="secret\r\nheader"))
    with pytest.raises(HarnessError, match="MODEL_ID_INVALID"):
        resolve_model(configuration(), environment(HARNESS_MODEL_ID="YOUR_MODEL_ID"))


@pytest.mark.parametrize("value", [0.1, "-1", "NaN", "1e-3", "0.0000000000000000001"])
def test_money_budget_requires_nonnegative_exact_decimal_strings(value):
    with pytest.raises(ValueError):
        Config.model_validate({"run": {"max_cost_usd": value}})
