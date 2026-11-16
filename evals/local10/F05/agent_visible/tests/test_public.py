from api import visible_ids

def test_default_filter():
    assert visible_ids([{"id": 1}, {"id": 2, "archived": True}]) == [1]
