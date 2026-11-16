class Formatter:
    def __init__(self):
        self.cache = {}
        self.calls = 0

    def render(self, value, prefix):
        if value not in self.cache:
            self.calls += 1
            self.cache[value] = prefix + str(value)
        return self.cache[value]
