"""Bounded read of dependency metadata after tool edits. No workspace code is imported."""

from __future__ import annotations

import json
import tempfile
from hashlib import sha256
from pathlib import Path

from coding_harness.contracts.types import new_id
from coding_harness.runtime.docker_client import DockerRPCError
from coding_harness.runtime.docker_plan import create_plan
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.environment_plan import candidate_names
from coding_harness.runtime.environment_source import LIMIT, TOTAL, EnvironmentOptions

# Output is one signed byte count per requested name and the changed bytes.
# -1 is absent, -2 means the control plane already has the same content.
_READER = """
import hashlib, json, os, stat, sys
names, limit, total = json.loads(sys.argv[1])
out = sys.stdout.buffer
for name, previous in names:
    parent = os.open('/workspace', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    raw = b''
    try:
        parts = name.split('/')
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(parts[-1], os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW, dir_fd=parent)
        with os.fdopen(fd,'rb') as src:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                sys.exit(2)
            raw = src.read(limit+1)
            total -= len(raw)
            if (len(raw) != info.st_size or total < 0 or
                    os.fstat(fd).st_mtime_ns != info.st_mtime_ns):
                sys.exit(2)
            n = -2 if hashlib.sha256(raw).hexdigest() == previous else len(raw)
    except FileNotFoundError:
        n = -1
    finally:
        os.close(parent)
    out.write(n.to_bytes(4,'big',signed=True))
    if n > 0:
        out.write(raw)
"""


async def _read(
    runner: DockerRunner, names: tuple[str, ...], previous: dict[str, bytes]
) -> dict[str, bytes]:
    hashes = [(n, sha256(previous[n]).hexdigest() if n in previous else "") for n in names]
    command = ["python", "-I", "-S", "-B", "-c", _READER, json.dumps([hashes, LIMIT, TOTAL])]
    if runner.task_container:
        args = ["exec", runner.task_container.execution_id, *command]
    else:
        # A resumed run may have no live container. Use the verified volume and
        # the normal sandbox plan, with a read-only mount and no persistent shell.
        layout = await runner.verify_volume()
        plan = create_plan(
            runner.config,
            runner.report,
            runner.run_id,
            new_id("attempt"),
            command,
            readonly=True,
            project_subpath=layout == "project",
        )
        args = ["run", "--rm", *plan.argv[2:]]
    result = {}
    try:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "inputs"
            await runner.client.copy_out(args, target, limit=TOTAL + 4 * len(names))
            with target.open("rb") as stream:
                for name in names:
                    head = stream.read(4)
                    length = int.from_bytes(head, "big", signed=True)
                    if len(head) != 4 or length < -2 or length > LIMIT:
                        raise ValueError("依赖文件读取失败。")
                    if length == -1:
                        continue
                    if length == -2:
                        if name not in previous:
                            raise ValueError("依赖文件缓存校验失败。")
                        result[name] = previous[name]
                        continue
                    raw = stream.read(length)
                    if len(raw) != length:
                        raise ValueError("依赖文件读取不完整。")
                    result[name] = raw
                if stream.read(1) or sum(map(len, result.values())) > TOTAL:
                    raise ValueError("依赖文件超过大小上限。")
    except (DockerRPCError, OSError, TimeoutError):
        raise ValueError("无法安全读取任务工作区中的依赖文件。") from None
    return result


async def live_inputs(
    runner: DockerRunner, options: EnvironmentOptions, previous: dict[str, bytes]
) -> dict[str, bytes]:
    names = candidate_names(options.mode, options.dockerfile)
    if not names:
        return {}
    result = await _read(runner, names, previous)
    if options.mode == "devcontainer":
        extra = candidate_names(options.mode, options.dockerfile, result)
        missing = tuple(name for name in extra if name not in names)
        if missing:
            result.update(await _read(runner, missing, previous))
            if sum(map(len, result.values())) > TOTAL:
                raise ValueError("依赖文件超过大小上限。")
    return result
