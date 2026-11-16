class Formatter:
    def __init__(self):
        self.cache = {}
        self.calls = 0

    def render(self, value, prefix):
        key = (value, prefix)
        if key not in self.cache:
            self.calls += 1
            self.cache[key] = prefix + str(value)
        return self.cache[key]
