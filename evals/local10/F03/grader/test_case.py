import pytest
from arithmetic import divide

def test_zero_denominator_contract():
    for value in (0, 0.0):
        with pytest.raises(ValueError, match="^denominator must be nonzero$"):
            divide(8, value)

def test_numeric_results_unchanged():
    assert divide(6, 3) == 2
    assert divide(-3, 2) == -1.5
