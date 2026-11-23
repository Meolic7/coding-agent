"""Trusted Linux command supervisor, sent inline to support existing worker images."""

# A subreaper adopts descendants even if they detach or start another session.
# Reap one generation at a time so inherited output descriptors close before
# docker exec returns. The controller stops the namespace on timeout or cancel.
SUPERVISOR = """
import ctypes
import os
from pathlib import Path
import signal
import subprocess
import sys

if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:
    raise RuntimeError("cannot supervise command descendants")
project_bin = os.environ.get("HARNESS_PROJECT_BIN")
if project_bin:
    os.environ["PATH"] = project_bin + os.pathsep + os.environ.get("PATH", os.defpath)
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
