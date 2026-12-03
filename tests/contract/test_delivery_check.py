import json

import pytest
from test_apply_review import source

from coding_harness.runtime.delivery_check import check_delivery

pytestmark = pytest.mark.contract


async def test_changed_python_files_only_and_unavailable_check_keeps_patch(tmp_path):
    original = {"gone.py": b"bad: = ???", "same.py": b"existing syntax error!"}
    proposed = {
        "same.py": original["same.py"],
        "notes.md": b"# notes",
        "README": b"plain text",
        "cli": b"#!/usr/bin/env -S python3 -I\npass\n",
        "gui.pyw": b"pass\n",
        "lib.pyi": b"value: int\n",
        "new.py": b"print(1)\n",
    }
    _, _, _, root = source(tmp_path, original=original, proposed=proposed)
    directory = root / "changes"
    digest = json.loads((directory / "changes.json").read_bytes())["changeset_hash"]
    patch = (directory / "changes.patch").read_bytes()

    class Timeout:
        async def call(self, args, *, input_bytes, **kwargs):
            assert args == ["start", "--attach", "--interactive", "container"]
            assert [p for p, _, _ in json.loads(input_bytes)] == [
                "cli",
                "gui.pyw",
                "lib.pyi",
                "new.py",
            ]
            raise TimeoutError()

    check = await check_delivery(directory, digest, Timeout(), "container")
    assert check.status == "unavailable" and check.details == ["检查超时"]
    assert (directory / "changes.patch").read_bytes() == patch


@pytest.mark.parametrize(
    "original,proposed", [({}, {}), ({"old.py": b"pass"}, {"doc.md": b"# doc"})]
)
async def test_no_eligible_python_does_not_start_export_container(tmp_path, original, proposed):
    _, _, _, root = source(tmp_path, original=original, proposed=proposed)
    directory = root / "changes"
    digest = json.loads((directory / "changes.json").read_bytes())["changeset_hash"]

    class NoCommands:
        async def call(self, *args, **kwargs):
            pytest.fail("unexpected check command")

    assert (
        await check_delivery(directory, digest, NoCommands(), "container")
    ).status == "not_applicable"
    assert (
        await check_delivery(directory, "incorrect hash", NoCommands(), "container")
    ).status == "unavailable"
