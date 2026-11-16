import io
import json
import os
import tarfile

import pytest
from test_docker_runner import FakeDocker, report

from coding_harness.config import SandboxConfig
from coding_harness.contracts.errors import ExecutionUncertain
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.workspaces import WorkspaceError
from coding_harness.state.artifacts import LocalArtifacts

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        os.open not in os.supports_dir_fd,
        reason="M1 snapshot uses Linux/POSIX descriptor APIs",
    ),
]


class VolumeDocker(FakeDocker):
    def __init__(self, run_id):
        super().__init__(run_id)
        self.volume_exists = False
        self.volume = {}

    async def call(self, arguments, **kwargs):
        if arguments[0] == "volume":
            self.calls.append(arguments)
            name = f"harness-{self.run_id}"
            operation = arguments[1]
            if operation == "ls":
                return DockerOutput(0, name.encode() if self.volume_exists else b"", b"")
            if operation == "create":
                self.volume_exists = True
                return DockerOutput(0, name.encode(), b"")
            if operation == "inspect":
                return DockerOutput(
                    0,
                    json.dumps(
                        {
                            "name": name,
                            "labels": {
                                "com.coding-harness.managed": "true",
                                "com.coding-harness.run": self.run_id,
                            },
                        }
                    ).encode(),
                    b"",
                )
            if operation == "rm":
                self.volume_exists = False
                return DockerOutput(0, name.encode(), b"")
        if arguments[0] == "create":
            self.status = "created"
        result = await super().call(arguments, **kwargs)
        if arguments[0] == "start":
            return DockerOutput(
                0,
                json.dumps(
                    {
                        "bytes": sum(len(raw) for raw in self.volume.values()),
                        "entries": len(self.volume),
                    }
                ).encode(),
                b"",
            )
        return result

    async def copy_in(self, arguments, source, **kwargs):
        self.calls.append(arguments)
        with tarfile.open(source) as archive:
            for member in archive:
                if member.isfile():
                    self.volume[member.name] = archive.extractfile(member).read()

    async def copy_out(self, arguments, destination, **kwargs):
        self.calls.append(arguments)
        with tarfile.open(destination, "w") as archive:
            for path, raw in sorted(self.volume.items()):
                member = tarfile.TarInfo(path)
                member.size = len(raw)
                archive.addfile(member, io.BytesIO(raw))


def workspace_for(tmp_path, run, store):
    client = VolumeDocker(run.run_id)
    runner = DockerRunner(
        SandboxConfig(),
        report(),
        run.run_id,
        client,
        LocalArtifacts(tmp_path / "state", run.run_id),
    )
    return DockerWorkspace(runner, tmp_path / "state", store), client


async def test_volume_roundtrip_is_recorded_and_does_not_modify_original(system, store, tmp_path):
    _, _, _, run = system([])
    project = tmp_path / "项目"
    project.mkdir()
    (project / "code.py").write_bytes(b"original\r\n")
    (project / ".env").write_bytes(b"not imported")
    workspace, client = workspace_for(tmp_path, run, store)
    await workspace.prepare(project)
    assert workspace.ready and client.volume == {"code.py": b"original\r\n"}
    client.volume["code.py"] = b"changed\r\n"
    result = await workspace.export()
    assert result["complete"] is True
    changes = json.loads((workspace.root / "changes" / "changes.json").read_text(encoding="utf-8"))
    assert changes["changes"][0]["operation"] == "update"
    assert (project / "code.py").read_bytes() == b"original\r\n"
    assert any("readonly" in value for args in client.calls for value in args)
    await workspace.cleanup()
    assert not client.volume_exists
    kinds = [event.kind for event in store.events(run.run_id)]
    assert kinds.index("workspace.prepare_intent") < kinds.index("workspace.prepared")
    assert kinds.index("workspace.export_intent") < kinds.index("workspace.exported")
    assert kinds[-1] == "workspace.cleaned"


async def test_existing_task_volume_is_never_reinitialized(system, store, tmp_path):
    _, _, _, run = system([])
    workspace, client = workspace_for(tmp_path, run, store)
    client.volume_exists = True
    client.volume = {"keep": b"existing state"}
    project = tmp_path / "project"
    project.mkdir()
    with pytest.raises(ExecutionUncertain, match="existing"):
        await workspace.prepare(project)
    assert client.volume == {"keep": b"existing state"}
    assert not any(args[0] == "create" for args in client.calls)


async def test_export_requires_completed_preparation(system, store, tmp_path):
    _, _, _, run = system([])
    workspace, client = workspace_for(tmp_path, run, store)
    with pytest.raises(WorkspaceError, match="NOT_READY"):
        await workspace.export()
    assert not client.calls
