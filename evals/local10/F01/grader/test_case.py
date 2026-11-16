import pytest
from pagination import page_count

def test_empty_and_exact_multiple():
    assert page_count([], 2) == 0
    assert page_count([1, 2, 3, 4], 2) == 2

def test_last_partial_and_invalid_size():
    assert page_count(list(range(5)), 2) == 3
    with pytest.raises(ValueError):
        page_count([1], 0)
