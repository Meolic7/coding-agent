class Member:
    def __init__(self, member_id, name):
        self.member_id = member_id
        self.name = name

    def to_record(self):
        return {"id": self.member_id, "name": self.name.strip()}
