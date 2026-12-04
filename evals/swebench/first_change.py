"""Observe the first net change to exportable files at a tool boundary during a benchmark."""

import inspect
import json
import subprocess
from pathlib import Path

from coding_harness.runtime.workspaces import excluded
from coding_harness.tools.executor import Gateway


def tree(root):
    import hashlib
    import os
    import stat

    files = {}
    for parent, dirs, names in os.walk(root):
        dirs.sort()
        for name in names:
            path = os.path.join(parent, name)
            mode = os.lstat(path).st_mode
            if stat.S_ISREG(mode):
                with open(path, "rb") as stream:
                    digest = (
                        hashlib.file_digest(stream, "sha256").hexdigest()
                        if hasattr(hashlib, "file_digest")
                        else hashlib.sha256(stream.read()).hexdigest()
                    )
            elif stat.S_ISLNK(mode):
                digest = "link:" + os.readlink(path)
            else:
                digest = "special"
            files[os.path.relpath(path, root).replace(os.sep, "/")] = (bool(mode & 0o111), digest)
    return files


def snapshot(run_id, image):
    mount = f"type=volume,src=harness-{run_id},dst=/workspace,volume-subpath=project,readonly"
    script = inspect.getsource(tree) + "\nimport json; print(json.dumps(tree('/workspace')))"
    output = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=10001:10001",
            "--mount",
            mount,
            "--entrypoint",
            "/usr/local/bin/python",
            image,
            "-I",
            "-S",
            "-c",
            script,
        ],
        timeout=60,
    )
    return {p: entry for p, entry in json.loads(output).items() if not excluded(p)}


def observe_first_change(destination: Path, image: str):
    execute = Gateway._execute_allowed
    previous = None
    finished = False

    async def observed(gateway, attempt_id, action, call, context):
        nonlocal previous, finished
        if finished or action.tool_name not in {"run_command", "edit_file"}:
            return await execute(gateway, attempt_id, action, call, context)
        if previous is None:
            previous = snapshot(context.run_id, image)
        result = await execute(gateway, attempt_id, action, call, context)
        current = snapshot(context.run_id, image)
        paths = sorted(
            p for p in previous.keys() | current.keys() if previous.get(p) != current.get(p)
        )
        entry = {
            "turn": gateway.store.read_run(context.run_id).model_turns,
            "model_turn_id": call.model_turn_id,
            "tool": call.tool_name,
            "tool_call_id": call.tool_call_id,
            "status": result.status,
            "paths": paths,
        }
        with destination.open("a", encoding="utf8") as stream:
            print(json.dumps(entry), file=stream)
        previous, finished = current, bool(paths)
        return result

    Gateway._execute_allowed = observed
