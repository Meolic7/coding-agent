from calculator import add


def test_add_positive_integers():
    assert add(2, 3) == 5


def test_add_zero_and_negatives():
    assert add(3, 0) == 3
    assert add(-2, -3) == -5
