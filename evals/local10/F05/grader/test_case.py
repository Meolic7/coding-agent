from api import visible_ids
from selection import select_ids

def test_option_reaches_api_and_implementation():
    rows = [{"id": 3, "archived": True}, {"id": 1}]
    assert select_ids(rows, include_archived=True) == [3, 1]
    assert visible_ids(rows, include_archived=True) == [3, 1]

def test_default_and_empty_behavior():
    assert visible_ids([{"id": 1}, {"id": 2, "archived": True}]) == [1]
    assert visible_ids([]) == []
