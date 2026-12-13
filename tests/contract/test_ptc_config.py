from pathlib import Path

import pytest
from pydantic import ValidationError

from coding_harness.config import Config, load_config

pytestmark = pytest.mark.contract


def test_disabled_ptc_preserves_previous_configuration_identity() -> None:
    previous = Config.model_validate_json('{"code_intelligence":true}')
    assert not previous.read_only_ptc
    assert previous.revision == "b0feb26730117c7a9038d9f08133fba7f61686990cb7fe3efc6d8449a7c40e6a"
    disabled = Config(code_intelligence=True, read_only_ptc=False)
    assert "read_only_ptc" not in disabled.model_dump()
    assert disabled.revision == previous.revision


def test_read_only_ptc_round_trips_independently_of_code_intelligence(tmp_path: Path) -> None:
    path = tmp_path / "harness.toml"
    path.write_text("read_only_ptc = true\n", encoding="utf-8")
    enabled = load_config(path, path)
    assert enabled.read_only_ptc and not enabled.code_intelligence
    assert enabled.revision != Config().revision
    assert Config.model_validate_json(enabled.model_dump_json()) == enabled


@pytest.mark.parametrize("invalid", ["true", 1, None])
def test_read_only_ptc_requires_a_boolean(invalid: object) -> None:
    with pytest.raises(ValidationError, match="read_only_ptc"):
        Config.model_validate({"read_only_ptc": invalid})
