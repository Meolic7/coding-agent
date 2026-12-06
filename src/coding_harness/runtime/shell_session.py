"""Private control socket and persistent Bash for the Linux task namespace."""

from coding_harness.runtime.background_jobs import JOBS
from coding_harness.runtime.task_command import SUPERVISOR

SOCKET = "/tmp/.harness-task.sock"

SHELL = r"""
import base64
import json
import os
import secrets
import shlex
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

def workspace(cwd):
    path = (Path("/workspace") / cwd).resolve(strict=True)
    if not path.is_relative_to("/workspace") or not path.is_dir():
        raise ValueError("Invalid workspace directory")
    return str(path)

class Shell:
    process = None

    def run(self, argv, cwd):
        if self.process is None or self.process.poll() is not None:
            self.process = subprocess.Popen(
                ["bash", "--noprofile", "--norc"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, cwd="/workspace", start_new_session=True,
            )
        bash = self.process
        source = (argv[2] if len(argv) == 3 and argv[0] in ("bash", "/bin/bash")
                  and argv[1] in ("-c", "-lc") else shlex.join(argv))
        marker = secrets.token_hex(24)
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            out = Path(tmp, "out")
            err = Path(tmp, "err")
            script = "builtin eval -- " + shlex.quote(source)
            if cwd != ".":
                script = "builtin cd -- " + shlex.quote(workspace(cwd)) + " && " + script
            script = ("{ " + script + "; } </dev/null >" + shlex.quote(str(out))
                      + " 2>" + shlex.quote(str(err)) + "\n"
                      + "builtin printf '" + marker + " %d\\n' \"$?\"\n")
            bash.stdin.write(script.encode())
            bash.stdin.flush()
            frame = bash.stdout.readline(128)
            if frame.startswith(marker.encode() + b" "):
                code = int(frame.split()[1])
            elif not frame:
                code = bash.wait()
            else:
                raise RuntimeError("Shell boundary lost")
            self.clean_children(bash)
            def capture(path):
                if not path.exists():
                    return ""
                with path.open("rb") as stream:
                    return base64.b64encode(stream.read(1024 * 1024)).decode()
            return dict(code=code if code >= 0 else 128-code,
                        stdout=capture(out), stderr=capture(err))

    def clean_children(self, bash):
        # The keeper is PID 1. Adopted orphans from foreground commands also need reaping.
        for _ in range(32):
            with open("/proc/1/task/1/children") as f:
                direct = {int(n) for n in f.read().split()}
            keep = {bash.pid} | {j.process.pid for j in jobs.values()}
            stray = set(children_of(bash.pid)) | (direct - keep)
            if not stray:
                return
            for pid in stray:
                try:
                    os.kill(pid, signal.SIGKILL)
                    try:
                        os.waitpid(pid, os.WNOHANG)
                    except ChildProcessError:
                        pass
                except ProcessLookupError:
                    pass
            time.sleep(0.01)
        raise RuntimeError("Shell descendant cleanup unconfirmed")

shell = Shell()

class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        creds = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        pid, _, _ = struct.unpack("3i", creds)
        # Only an exec process introduced by Docker has a parent outside this PID namespace.
        if pid <= 1 or Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1] != "0":
            return
        request = json.loads(self.rfile.readline(2 * 1024 * 1024))
        action = request["action"]
        try:
            if action["tool_name"] == "audit":
                owned = {1, pid}
                if shell.process and shell.process.poll() is None:
                    owned.add(shell.process.pid)
                for job in jobs.values():
                    if not job.done.is_set():
                        owned.add(job.process.pid)
                        owned.update(children_of(job.process.pid))
                present = {int(p) for p in os.listdir("/proc") if p.isdigit()}
                value = {"clean": not (present - owned)}
            elif action["tool_name"] == "run_command":
                args = action["arguments"]
                value = shell.run(args["argv"], args["cwd"])
            else:
                data = background(action["arguments"])
                value = dict(tool_call_id=request["tool_call_id"], status="succeeded", data=data)
        except (OSError, ValueError, KeyError) as exc:
            value = dict(tool_call_id=request["tool_call_id"], status="failed",
                         error=dict(layer="tool", code="TASK_PROCESS_FAILED",
                                    message=str(exc)[:300]))
        self.wfile.write(json.dumps(value).encode())

if os.environ.get("HARNESS_PROJECT_BIN"):
    os.environ["PATH"] = os.environ["HARNESS_PROJECT_BIN"] + ":" + os.environ["PATH"]
with socketserver.UnixStreamServer(SOCKET, Handler) as server:
    server.serve_forever()
"""

KEEPER = "SUPERVISOR = " + repr(SUPERVISOR) + "\nSOCKET = " + repr(SOCKET) + "\n" + JOBS + SHELL

CLIENT = r"""
import base64, json, socket, struct, sys, time
with socket.socket(socket.AF_UNIX) as peer:
    for attempt in range(100):
        try:
            peer.connect(sys.argv[1])
            break
        except (FileNotFoundError, ConnectionRefusedError):
            if attempt == 99:
                raise
            time.sleep(0.02)
    pid, _, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if pid != 1:
        raise RuntimeError("Unverified task keeper")
    req = sys.stdin.buffer.read(2 * 1024 * 1024)
    peer.sendall(req + b"\n")
    peer.shutdown(socket.SHUT_WR)
    with peer.makefile("rb") as f:
        raw = f.read(4 * 1024 * 1024)
    result = json.loads(raw)
    if json.loads(req)["action"]["tool_name"] == "audit":
        sys.exit(0 if result.get("clean") else 1)
    if json.loads(req)["action"]["tool_name"] == "run_command":
        if "code" not in result:
            sys.stderr.write("Shell request failed")
            sys.exit(1)
        sys.stdout.buffer.write(base64.b64decode(result["stdout"]))
        sys.stderr.buffer.write(base64.b64decode(result["stderr"]))
        sys.exit(result["code"])
    sys.stdout.buffer.write(raw)
"""

CLIENT_COMMAND = ["python", "-I", "-c", CLIENT, SOCKET]
