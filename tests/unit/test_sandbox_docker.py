"""Exercise the desktop's Docker boundary entirely through an in-memory CLI."""

import importlib
import json
from copy import deepcopy
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock

import pytest

from coding_harness.runtime.docker_client import DockerOutput

pytestmark = pytest.mark.unit

PIPE = "npipe:////./pipe/dockerDesktopLinuxEngine"
CID = "a" * 64
RUN = "run_" + "b" * 32
ATTEMPT = "attempt_" + "c" * 32
NAME = f"harness-{RUN}"
BASE = {"com.coding-harness.managed": "true", "com.coding-harness.run": RUN}


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    module = importlib.import_module("sandbox_docker")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(module, "DockerCLI", AsyncMock)
    return module


@pytest.fixture
def volume() -> dict[str, Any]:
    labels = {
        **BASE,
        "com.coding-harness.volume-attempt": ATTEMPT,
        "com.coding-harness.workspace-layout": "project",
    }
    return dict(
        Name=NAME, Labels=labels, Driver="local", Scope="local", Options=None, CreatedAt="t"
    )


@pytest.fixture
def container() -> dict[str, Any]:
    labels = {
        **BASE,
        "com.coding-harness.attempt": ATTEMPT,
        "com.coding-harness.worker-protocol": "1",
    }
    return dict(
        Id=CID,
        Name=f"/harness-{ATTEMPT}",
        Created="t",
        Image="image",
        Config=dict(Image="image", Labels=labels),
        Mounts=[dict(Type="volume", Name=NAME, Destination="/workspace")],
        HostConfig=dict(NetworkMode="none", RestartPolicy={"Name": "no"}),
        State=dict(
            Status="exited",
            Running=False,
            Paused=False,
            Restarting=False,
            StartedAt="t1",
            FinishedAt="t2",
        ),
    )


def output(text: str) -> DockerOutput:
    return DockerOutput(0, text.encode(), b"")


async def test_inventory_pins_local_engine_and_parses_disk_usage(docker: ModuleType) -> None:
    client = docker.LocalDocker()
    stats = {
        "Volumes": [{"Name": NAME, "Size": "1.25MB"}],
        "Containers": [{"Names": "task", "Size": "123kB (virtual 90MB)"}],
        "Images": [{"Repository": "swebench/test"}, {"Repository": "other"}],
    }
    client.cli.call.side_effect = [
        output(PIPE),
        output("linux test-engine"),
        output(""),
        output(""),
        output(""),
        output('{"Type":"Local Volumes","TotalCount":"1","Size":"1.25MB"}'),
        output(json.dumps(stats)),
    ]
    inv = await client.inventory(True)
    assert inv.engine == (PIPE, "linux test-engine")
    assert all(c.args[0][:2] == ["--host", PIPE] for c in client.cli.call.await_args_list[1:])
    assert inv.totals == [dict(kind="volume", count=1, size=1_250_000)]
    assert inv.sizes == {NAME: 1_250_000, "task": 123_000}
    assert inv.images == [{"Repository": "swebench/test"}]
    assert docker.byte_size("N/A") is None


async def test_no_remote_or_overridden_engine(
    docker: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = docker.LocalDocker()
    client.cli.call.return_value = output("ssh://remote")
    with pytest.raises(docker.Unavailable):
        await client.connect()
    monkeypatch.setenv("DOCKER_HOST", "tcp://remote")
    with pytest.raises(docker.Unavailable):
        await client.connect()
    client.cli.call.assert_awaited_once()


def test_names_alone_cannot_establish_ownership(
    docker: ModuleType, volume: dict[str, Any], container: dict[str, Any]
) -> None:
    assert docker.volume_identity(volume) == (RUN, ATTEMPT)
    assert docker.container_owner(container) == RUN
    volume["Labels"]["com.docker.compose.project"] = "neighbour"
    container["Mounts"][0]["Name"] = "neighbour"
    assert docker.volume_identity(volume) is None
    assert docker.container_owner(container) is None
    container["Mounts"][0]["Name"] = NAME
    container["Config"]["Labels"]["com.coding-harness.attempt"] = "attempt_" + "d" * 32
    assert docker.container_owner(container) is None


@pytest.mark.parametrize("case", ["ready", "running", "restarted"])
async def test_reinspect_container_and_remove_only_by_full_id(
    docker: ModuleType, container: dict[str, Any], case: str
) -> None:
    client = docker.LocalDocker()
    if case == "running":
        container["State"].update(Status="running", Running=True)
    current = deepcopy(container)
    if case == "restarted":
        current["State"]["FinishedAt"] = "later"
    client.cli.call.side_effect = [output(json.dumps([current])), output(CID)]
    assert await client.remove_container(container) is (case == "ready")
    calls = [c.args[0] for c in client.cli.call.await_args_list]
    assert calls[0] == ["inspect", "--type=container", CID]
    assert calls[1:] == ([["rm", CID]] if case == "ready" else [])


@pytest.mark.parametrize("case", ["ready", "remounted", "replaced"])
async def test_volume_removal_checks_identity_and_late_mounts(
    docker: ModuleType, volume: dict[str, Any], case: str
) -> None:
    client = docker.LocalDocker()
    current = volume | {"CreatedAt": "later"} if case == "replaced" else volume
    client.cli.call.side_effect = [
        output(json.dumps([current])),
        output(CID if case == "remounted" else ""),
        output(NAME),
    ]
    assert await client.remove_evaluation_volume(volume) is (case == "ready")
    calls = [c.args[0] for c in client.cli.call.await_args_list]
    assert calls[0] == ["volume", "inspect", NAME]
    assert [args for args in calls if "rm" in args] == (
        [["volume", "rm", NAME]] if case == "ready" else []
    )
