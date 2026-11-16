import tomllib
from pathlib import Path
from typing import Literal

from pydantic import Field

from coding_harness.contracts.types import Budget, Contract, content_hash


class SandboxConfig(Contract):
    backend: Literal["docker"] = "docker"
    image: str | None = None
    network: Literal["none"] = "none"
    memory_mb: int = Field(default=1024, ge=64, le=65536)
    cpus: float = Field(default=1.0, ge=0.1, le=32, allow_inf_nan=False)
    pids_limit: int = Field(default=128, ge=16, le=4096)
    command_timeout_seconds: int = Field(default=60, ge=1, le=300)


class Config(Contract):
    run: Budget = Field(default_factory=Budget)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)

    @property
    def revision(self) -> str:
        return content_hash(self.model_dump_json())


def load_config(explicit_path: Path | None, default_path: Path) -> Config:
    """Never search the target project or current directory for configuration."""
    path = explicit_path if explicit_path is not None else default_path
    if not path.exists() and explicit_path is None:
        return Config()
    with path.open("rb") as stream:
        # tomllib gives TOML floats/ints their actual types; no permissive schema coercion.
        return Config.model_validate(tomllib.load(stream))
