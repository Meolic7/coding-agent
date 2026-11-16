def greeting(name: str) -> str:
    return f"Hello, {normalize_name(name)}!"  # noqa: F821 -- intentional fixture defect
