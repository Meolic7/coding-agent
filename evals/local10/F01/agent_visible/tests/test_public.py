from pagination import page_count

def test_partial_page():
    assert page_count([1, 2, 3], 2) == 2
