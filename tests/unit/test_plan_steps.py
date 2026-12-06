import pytest
from pydantic import ValidationError

from coding_harness.config import Config, PolicyConfig
from coding_harness.tools.plan import UpdatePlan
from coding_harness.tools.schema import definitions, normalize

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("statuses", [[], ["in_progress", "in_progress"], ["pending"] * 13])
def test_invalid_plan_steps(statuses):
    with pytest.raises(ValidationError):
        UpdatePlan.model_validate({"steps": [{"title": "Analyze", "status": s} for s in statuses]})


def test_planning_opt_in_and_retained_default_hashes():
    assert Config().revision == Config(planning=False).revision
    assert "planning" not in Config().model_dump()
    assert definitions() == definitions(planning=False)
    args = {"steps": [{"title": "Review", "status": "pending"}]}
    with pytest.raises(LookupError):
        normalize("update_plan", args)
    assert normalize("update_plan", args, planning=True).arguments == args
    assert Config(policy=PolicyConfig(profile="plan_only")).planning_enabled
