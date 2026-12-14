"""Public inputs to the optional desktop sandbox dependency request."""

from typing import Annotated, Literal, get_args

from pydantic import Field, StringConstraints, field_validator

from coding_harness.contracts.types import Contract

Package = Literal[
    "playwright",
    "chromium",
    "node",
    "jq",
    "pytest",
    "yaml",
    "PIL",
    "requests",
    "nodejs",
    "npm",
    "npx",
    "chromium-browser",
    "pyyaml",
    "pillow",
    "pil",
]
EXPLICIT_PACKAGES: tuple[str, ...] = get_args(Package)


class RequestDependency(Contract):
    packages: list[Package] = Field(
        min_length=1,
        max_length=16,
        description="Sandbox presets. playwright includes Python Playwright and Chromium. "
        "node includes npm and npx. Request only what this task needs.",
    )
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)
    ] = Field(description="Explain the concrete task or check to the user in their language.")

    @field_validator("reason")
    @classmethod
    def readable(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("Provide a single, readable line describing the need.")
        return value
