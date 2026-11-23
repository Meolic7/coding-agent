"""Run the installed SWE-bench Docker grader, optionally with local service dependencies."""

import argparse
import json
import os
import runpy
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from docker.models.containers import ContainerCollection


def main():
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--fixture-config", type=Path)
    options, grader_args = parser.parse_known_args()
    with ExitStack() as stack:
        if os.name == "nt":
            write_text = Path.write_text

            def write_linux_input(path, data, *args, **kwargs):
                if path.name in {"eval.sh", "patch.diff"}:
                    kwargs["newline"] = "\n"
                return write_text(path, data, *args, **kwargs)

            stack.enter_context(patch.object(Path, "write_text", write_linux_input))

        if options.fixture_config:
            config = options.fixture_config.resolve()
            fixture = json.loads(config.read_text(encoding="utf-8-sig"))
            mounts = {
                str((config.parent / source).resolve(strict=True)): {"bind": dest, "mode": "ro"}
                for source, dest in fixture.get("mounts", {}).items()
            }
            create = ContainerCollection.create

            def create_with_services(collection, *args, **kwargs):
                if kwargs.get("name", "").startswith("sweb.eval."):
                    kwargs["network"] = fixture["network"]
                    kwargs["environment"] = {
                        **kwargs.get("environment", {}),
                        **fixture.get("env", {}),
                    }
                    kwargs["volumes"] = {**kwargs.get("volumes", {}), **mounts}
                return create(collection, *args, **kwargs)

            stack.enter_context(patch.object(ContainerCollection, "create", create_with_services))
        stack.enter_context(patch.object(sys, "argv", [sys.argv[0], *grader_args]))
        runpy.run_module("swebench.harness.run_evaluation", run_name="__main__")


if __name__ == "__main__":
    main()
