import pytest
from pydantic import ValidationError

from coding_harness.config import SandboxConfig
from coding_harness.tools.schema import RunCommand, definitions, normalize

pytestmark = pytest.mark.unit


def test_command_limit_and_legacy_schema():
    assert RunCommand(argv=["true"], timeout_seconds=180).timeout_seconds == 180
    with pytest.raises(ValidationError):
        RunCommand(argv=["true"], timeout_seconds=301)
    assert "persistent_shell" not in SandboxConfig().model_dump()
    assert "background_processes" not in SandboxConfig().model_dump()
    for cap in (60, 180, 300):
        spec = next(t for t in definitions(command_timeout_limit=cap) if t.name == "run_command")
        assert spec.parameters["properties"]["timeout_seconds"]["maximum"] == cap


def test_background_is_opt_in_and_validates_action():
    assert "background_process" not in {t.name for t in definitions()}
    with pytest.raises(LookupError):
        normalize("background_process", {"action": "start", "argv": ["true"]})
    for params in (
        {"action": "start"},
        {"action": "poll", "job_id": "../x"},
        {"action": "stop", "argv": ["true"]},
    ):
        with pytest.raises(ValidationError):
            normalize("background_process", params, background_processes=True)


def test_setup_binds_process_tools_and_recognizes_historical_timeout_schema():
    from coding_harness.config import Config
    from coding_harness.runtime.run_setup import matches_tool_schema, tool_schema_hash

    legacy = tool_schema_hash()
    longer = Config(sandbox=SandboxConfig(command_timeout_seconds=180))
    managed = Config(sandbox=SandboxConfig(persistent_shell=True))
    assert len({legacy, tool_schema_hash(config=longer), tool_schema_hash(config=managed)}) == 3
    assert matches_tool_schema(legacy, desktop_checks=False, investigations=False, config=longer)
    assert not matches_tool_schema(
        legacy, desktop_checks=False, investigations=False, config=managed
    )
