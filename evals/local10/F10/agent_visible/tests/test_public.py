from normalizers import clean_user, clean_group

def test_public_behavior():
    assert clean_user(" ADA ") == "ada"
    assert clean_group(" Team ") == "team"
