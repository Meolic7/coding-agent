"""Linux worker fragments for supervised jobs inside the task container."""

# Executed by the task keeper. The controller never starts project commands on the host.
JOBS = r"""
import collections
import signal
import threading
import time

class Job:
    def __init__(self, argv, cwd, lifetime):
        self.log = bytearray()
        self.lost = False
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.process = subprocess.Popen(
            [sys.executable, "-I", "-c", SUPERVISOR, *argv],
            cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
        self.timer = threading.Timer(lifetime, self.stop)
        self.timer.daemon = True
        self.timer.start()
        threading.Thread(target=self.drain, daemon=True).start()

    def drain(self):
        try:
            while chunk := os.read(self.process.stdout.fileno(), 8192):
                with self.lock:
                    self.log.extend(chunk)
                    if len(self.log) > 65536:
                        del self.log[:-65536]
                        self.lost = True
        finally:
            self.process.stdout.close()
            self.process.wait()
            self.timer.cancel()
            self.done.set()

    def stop(self):
        if self.done.is_set():
            return
        # Leave the subreaper alive to kill/reap detached descendants.
        for sig, delay in ((signal.SIGTERM, 2), (signal.SIGKILL, 2)):
            if self.done.is_set():
                return
            try:
                children = children_of(self.process.pid)
                for child in reversed(children):
                    try:
                        os.kill(child, sig)
                    except ProcessLookupError:
                        pass
            except FileNotFoundError:
                pass
            if self.done.wait(delay):
                return
        if not self.done.is_set():
            raise RuntimeError("Background cleanup unconfirmed")

    def poll(self, size):
        with self.lock:
            chunk = bytes(self.log[:size])
            del self.log[:size]
            lost, self.lost = self.lost, False
        return dict(output=chunk.decode(errors="replace"), truncated=lost,
                    running=not self.done.is_set(), exit_code=self.process.returncode)

def children_of(pid):
    result = []
    pending = [pid]
    while pending:
        parent = pending.pop()
        try:
            with open(f"/proc/{parent}/task/{parent}/children") as f:
                children = [int(n) for n in f.read().split()]
        except FileNotFoundError:
            continue
        result.extend(children)
        pending.extend(children)
    return result

jobs = collections.OrderedDict()

def background(params):
    action = params["action"]
    if action == "start":
        if sum(not j.done.is_set() for j in jobs.values()) >= 2:
            raise ValueError("Two background jobs are already active")
        for key in list(jobs):
            if len(jobs) < 32:
                break
            if jobs[key].done.is_set():
                del jobs[key]
        job_id = "job_" + secrets.token_hex(16)
        job = Job(params["argv"], workspace(params.get("cwd", ".")),
                  params.get("max_lifetime_seconds", 300))
        jobs[job_id] = job
        return dict(job_id=job_id)
    job = jobs.get(params["job_id"])
    if job is None:
        raise ValueError("Unknown job in this task container")
    if action == "stop":
        job.stop()
    return job.poll(params.get("max_bytes", 8192))
"""
