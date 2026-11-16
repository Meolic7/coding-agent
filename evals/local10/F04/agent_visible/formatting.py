def greeting(member):
    record = member.to_record()
    return "Hello " + record["display_name"]
