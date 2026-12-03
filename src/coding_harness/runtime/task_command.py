"""Trusted Linux command supervisor, sent inline to support existing worker images."""

# A subreaper adopts descendants even if they detach or start another session.
# Reap one generation at a time so inherited output descriptors close before
# docker exec returns. The controller stops the namespace on timeout or cancel.
SUPERVISOR = """
import ctypes
import os
from contextlib import ExitStack
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:
    raise RuntimeError("cannot supervise command descendants")
project_bin = os.environ.get("HARNESS_PROJECT_BIN")
with ExitStack() as cleanup:
    if project_bin:
        os.environ["PATH"] = project_bin + os.pathsep + os.environ.get("PATH", os.defpath)
        # Noninteractive Bash reads BASH_ENV after /etc/profile, even in nested login shells.
        # Keep this per-command hook outside the project and preserve the image's startup file.
        directory = cleanup.enter_context(TemporaryDirectory(dir="/tmp"))
        hook = Path(directory) / "bash-env"
        os.environ["HARNESS_IMAGE_BASH_ENV"] = os.path.expandvars(os.environ.get("BASH_ENV", ""))
        hook.write_text('''if [[ -f "${HARNESS_IMAGE_BASH_ENV-}" ]]; then
    source "$HARNESS_IMAGE_BASH_ENV"
fi
if shopt -q login_shell &&
    [[ -n "${HARNESS_PROJECT_BIN-}" && "${PATH-}:" != "$HARNESS_PROJECT_BIN:"* ]]; then
    export PATH="$HARNESS_PROJECT_BIN${PATH:+:$PATH}"
fi
''')
        os.environ["BASH_ENV"] = str(hook)
    try:
        code = subprocess.call(sys.argv[1:])
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        code = 127
    except PermissionError as exc:
        print(exc, file=sys.stderr)
        code = 126
children = Path(f"/proc/self/task/{os.getpid()}/children")
while True:
    for child in children.read_text().split():
        try:
            os.kill(int(child), signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        os.wait()
    except ChildProcessError:
        break
sys.exit(code if code >= 0 else 128 - code)
"""
