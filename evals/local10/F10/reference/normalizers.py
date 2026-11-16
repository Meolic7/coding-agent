def _normalize(text):
    return text.strip().casefold()

def clean_user(text):
    return _normalize(text)

def clean_group(text):
    return _normalize(text)
