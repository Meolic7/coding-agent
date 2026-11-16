from members import Member

def test_public_record_shape():
    assert Member(3, "Ada").to_record() == {"id": 3, "name": "Ada"}
