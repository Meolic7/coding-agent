import re
from pathlib import Path

from filelock import FileLock


def run_lock(directory: Path, run_id: str) -> FileLock:
    if re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None:
        raise ValueError("Invalid run ID")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return FileLock(directory / f"{run_id}.lock", timeout=0)
