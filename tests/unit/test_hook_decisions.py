import pytest
from pydantic import ValidationError

from coding_harness.config import Config
from coding_harness.tools.hooks import PreToolDecision, StopDecision

pytestmark = pytest.mark.unit


def test_validate_hook_decisions_and_legacy_config():
    assert "hooks" not in Config().model_dump()
    with pytest.raises(ValidationError):
        PreToolDecision(effect="escalate")
    with pytest.raises(ValidationError):
        StopDecision(allow_stop="no")
