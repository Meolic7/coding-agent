import pytest
from pydantic import ValidationError

from coding_harness.contracts.types import Budget

pytestmark = pytest.mark.unit


def test_default_parallel_limit_preserves_serialization():
    assert Budget().max_parallel_reads == 8
    assert "max_parallel_reads" not in Budget(max_parallel_reads=8).model_dump()
    assert Budget(max_parallel_reads=2).model_dump()["max_parallel_reads"] == 2
    for invalid in (0, 17):
        with pytest.raises(ValidationError):
            Budget(max_parallel_reads=invalid)
