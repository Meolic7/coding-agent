"""Run installed checkers on scoped scratch copies inside the task image."""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from coding_harness.tools.diagnostics import parse_issues

if TYPE_CHECKING:
    from coding_harness.runtime.sandbox_worker import WorkspaceTools


def diagnose(tools: "WorkspaceTools", paths: list[str]) -> dict[str, object]:
    allowed = set(paths)
    groups = [
        (("pyright", "mypy", "ruff"), [p for p in paths if p.endswith((".py", ".pyi"))]),
        (("tsc",), [p for p in paths if p.endswith((".ts", ".tsx", ".js", ".jsx"))]),
    ]
    issues: list[dict[str, object]] = []
    detected: list[str] = []
    ran = []
    incomplete = False
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp, "source")
        root.mkdir()
        size = 0
        for path in paths:
            raw, _ = tools.read_bytes(path)
            size += len(raw)
            if size > 2 * 1024 * 1024:
                raise ValueError("Diagnostic input exceeds limit")
            dest = root / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        pyconfig = Path(tmp, "pyright.json")
        pyconfig.write_text(
            json.dumps({"include": ["source/" + p for p in paths if p.endswith((".py", ".pyi"))]})
        )
        for names, group in groups:
            if not group:
                continue
            detected.extend(names)
            installed = next(
                ((name, shutil.which(name)) for name in names if shutil.which(name)), None
            )
            if not installed:
                incomplete = True
                continue
            name, exe = installed
            assert exe is not None
            opts = {
                "pyright": ["--outputjson", "--project", str(pyconfig)],
                "mypy": [
                    "--config-file=/dev/null",
                    "--cache-dir=/dev/null",
                    "--no-incremental",
                    "--no-site-packages",
                    "--follow-imports=skip",
                    "--show-column-numbers",
                    "--show-error-codes",
                    "--no-color-output",
                ],
                "ruff": [
                    "check",
                    "--isolated",
                    "--no-cache",
                    "--no-fix",
                    "--output-format=json",
                    "--",
                ],
                "tsc": [
                    "--noEmit",
                    "--pretty",
                    "false",
                    "--skipLibCheck",
                    "--allowJs",
                    "--checkJs",
                ],
            }
            # Absolute argv paths prevent caller-chosen filenames from becoming options.
            files = [] if name == "pyright" else [str(root / p) for p in group]
            argv = [exe, *opts[name], *files]
            with tempfile.TemporaryFile(dir=tmp) as output:
                proc = subprocess.Popen(
                    argv,
                    cwd=root,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
                try:
                    proc.wait(timeout=7)
                except subprocess.TimeoutExpired:
                    incomplete = True
                finally:
                    try:
                        if sys.platform != "win32":
                            os.killpg(proc.pid, signal.SIGKILL)
                        else:
                            proc.kill()
                    except ProcessLookupError:
                        pass
                    proc.wait()
                if output.tell() > 512 * 1024:
                    incomplete = True
                    continue
                output.seek(0)
                text = output.read().decode(errors="replace")
            try:
                parsed = parse_issues(name, text, allowed, str(root))
            except (ValueError, KeyError, TypeError):
                incomplete = True
                continue
            if proc.returncode and not parsed:
                incomplete = True
            ran.append(name)
            issues.extend(parsed)
    return {
        "status": "partial" if incomplete and ran else "ok" if ran else "unavailable",
        "checked": ran,
        "detected": detected,
        "issues": issues[:30],
    }
