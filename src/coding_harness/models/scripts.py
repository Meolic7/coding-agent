"""Explicit JSON data for ScriptedModel. Never evaluates source or searches the target project."""

import os
import stat
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from coding_harness.contracts.types import Contract, ModelEvent, content_hash
from coding_harness.evaluation.candidates import CandidateRejected
from coding_harness.evaluation.files import EvaluationDirectory

_MAX_SCRIPT_BYTES = 1024 * 1024


class ScriptDefinition(Contract):
    schema_version: Literal[1] = 1
    turns: list[list[ModelEvent]] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def bounded_events(self) -> "ScriptDefinition":
        if sum(len(turn) for turn in self.turns) > 10000:
            raise ValueError("Script event limit exceeded")
        return self

    @property
    def digest(self) -> str:
        return content_hash(self.model_dump_json())


def load_script(path: Path) -> ScriptDefinition:
    if os.name == "nt":
        try:
            with EvaluationDirectory(path.parent) as directory:
                raw = directory.read_relative(path.name, _MAX_SCRIPT_BYTES)
        except CandidateRejected as exc:
            if str(exc) == "EVALUATION_ARTIFACT_SIZE_LIMIT":
                raise ValueError("Script size limit exceeded") from None
            raise
        return ScriptDefinition.model_validate_json(raw)
    descriptor = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0),
    )
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Script must be a regular JSON file")
        raw = stream.read(_MAX_SCRIPT_BYTES + 1)
    if len(raw) > _MAX_SCRIPT_BYTES:
        raise ValueError("Script size limit exceeded")
    return ScriptDefinition.model_validate_json(raw)
