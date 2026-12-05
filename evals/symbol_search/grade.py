"""Grade exported patches against held-out entry points in independent network-off containers."""

import argparse
import concurrent.futures
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path

from cases import CASES

HARNESS = """
import inspect
def require_keyword(function, name):
    p = inspect.signature(function).parameters[name]
    assert p.kind == inspect.Parameter.KEYWORD_ONLY and p.default is inspect.Parameter.empty
"""
DRIVER = """
import json, subprocess, sys, tarfile
from pathlib import Path
with tarfile.open('/source.tar') as archive:
    archive.extractall('/workspace',filter='data')
patch=Path('/candidate.diff')
if patch.stat().st_size:
    subprocess.run(['git','apply','--whitespace=nowarn',str(patch)],check=True)
checks=json.loads(Path('/checks.json').read_text())
results={}
for name, source in checks.items():
    answer=subprocess.run([sys.executable,'-I','-B','-c',
        "import sys; sys.path.insert(0,'/workspace')\\n"+source],
        capture_output=True,text=True,timeout=8)
    results[name]=answer.returncode==0
print(json.dumps(results))
"""


def graded(image, archive, patch, checks):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        candidate = root / "candidate.diff"
        candidate.write_bytes(patch)
        config = root / "checks.json"
        config.write_text(json.dumps({k: HARNESS + "\n" + v for k, v in checks.items()}))
        args = [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=64",
            "--memory=512m",
            "--cpus=1",
            "--user=10001:10001",
            "--tmpfs",
            "/workspace:rw,uid=10001,gid=10001,mode=0700,size=16m",
            "--tmpfs",
            "/tmp:rw,mode=1777,size=16m",
            "--workdir=/workspace",
        ]
        for p, d in (
            (archive, "source.tar"),
            (candidate, "candidate.diff"),
            (config, "checks.json"),
        ):
            args.extend(["--mount", f"type=bind,src={p.resolve()},dst=/{d},readonly"])
        args.extend(["--entrypoint", "/usr/local/bin/python", image, "-I", "-c", DRIVER])
        return json.loads(subprocess.check_output(args, timeout=90))


def main(root):
    plan = json.loads((root / "plan.json").read_bytes())

    def grade(slot):
        case = slot.parents[1].name
        task = CASES[case]
        assert plan["cases"][case]["task"] == task.task
        archive = root / (case + ".tar")
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == plan["cases"][case]["archive"]
        result = next(
            v
            for line in (slot / "result.jsonl").read_bytes().splitlines()
            if "run" in (v := json.loads(line))
        )
        output = (result.get("artifacts") or {}).get("patch")
        patch = Path(output).read_bytes() if output else b""
        checks = graded(plan["image"], archive, patch, task.checks)
        result = dict(
            checks=checks,
            passed=all(checks.values()),
            patch_sha256=hashlib.sha256(patch).hexdigest(),
            failed_callers=[k for k in task.callers if not checks[k]],
        )
        (slot / "grade.json").write_text(json.dumps(result, indent=2))
        print(*slot.parts[-3:], result["passed"], result["failed_callers"], flush=True)

    # Prove the original repositories fail the migration checks and pass their negative controls.
    for case, task in CASES.items():
        controls = graded(plan["image"], root / (case + ".tar"), b"", task.checks)
        assert (
            controls["unrelated"]
            and not controls["api"]
            and not any(controls[k] for k in task.callers)
        )
    slots = [p.parent for p in sorted(root.glob("runs/*/*/*/finished.json"))]
    assert len(slots) == 18
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(grade, slots))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    main(parser.parse_args().root.resolve())
