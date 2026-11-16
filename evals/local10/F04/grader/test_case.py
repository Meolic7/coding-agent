from members import Member
from formatting import greeting

def test_normalized_record_and_cross_file_consumer():
    member = Member(3, " Ada ")
    assert member.to_record() == {"id": 3, "name": "Ada"}
    assert greeting(member) == "Hello Ada"

def test_public_record_keys_unchanged():
    assert Member(7, "Lin").to_record() == {"id": 7, "name": "Lin"}
