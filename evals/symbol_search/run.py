"""Prepare a frozen experiment, then dispatch exactly one fresh solve per scheduled slot."""

import argparse
import concurrent.futures
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from cases import CASES

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
BASELINE = "7b10fae"
REPEATS = 3


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prepare(root, image):
    from coding_harness.runtime.workspaces import create_snapshot, write_snapshot_archive

    root.mkdir(parents=True, exist_ok=False)
    pinned = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image], text=True
    ).strip()
    config = root / "model.toml"
    shutil.copyfile(HERE / "model.toml", config)
    old = subprocess.check_output(["git", "archive", "--format=zip", BASELINE, "src"], cwd=REPO)
    with zipfile.ZipFile(io.BytesIO(old)) as archive:
        for item in archive.namelist():
            if not item.endswith(".py"):
                continue
            dest = root / "implementations" / "text" / Path(item).relative_to("src")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(archive.read(item))
    new = root / "implementations" / "symbols"
    shutil.copytree(
        REPO / "src" / "coding_harness",
        new / "coding_harness",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    implementations = {}
    for arm in ("text", "symbols"):
        base = root / "implementations" / arm
        rows = [(p.relative_to(base).as_posix(), digest(p)) for p in sorted(base.rglob("*.py"))]
        implementations[arm] = hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    plan = dict(
        budget=100_000,
        turns=20,
        seconds=300,
        image=pinned,
        config=digest(config),
        implementations=implementations,
        baseline=BASELINE,
        cases={},
    )
    for key, case in CASES.items():
        project = root / "inputs" / key
        for name, source in case.files.items():
            p = project / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(source.encode())
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "snapshot"
            manifest = create_snapshot(project, snapshot)
            with (root / (key + ".tar")).open("wb") as out:
                write_snapshot_archive(snapshot, out)
        plan["cases"][key] = dict(
            source=manifest.manifest_hash,
            archive=digest(root / (key + ".tar")),
            task=case.task,
            task_hash=hashlib.sha256(case.task.encode()).hexdigest(),
        )
    (root / "plan.json").write_text(json.dumps(plan, indent=2))


def run(root):
    plan = json.loads((root / "plan.json").read_bytes())
    assert set(plan["cases"]) == set(CASES) and plan["budget"] == 100_000 and plan["turns"] == 20
    jobs = []
    for rep in range(1, REPEATS + 1):
        for idx, case in enumerate(CASES):
            arms = ("symbols", "text") if (idx + rep) % 2 == 0 else ("text", "symbols")
            jobs.extend((case, str(rep), arm) for arm in arms)

    def one(case, repeat, arm):
        slot = root / "runs" / case / repeat / arm
        slot.mkdir(exist_ok=False, parents=True)
        begin = time.monotonic()
        with (slot / "launcher.log").open("xb") as log:
            rc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-X",
                    "utf8",
                    str(HERE / "trial.py"),
                    str(root),
                    case,
                    arm,
                    repeat,
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=650,
            ).returncode
        (slot / "finished.json").write_text(
            json.dumps(dict(exit=rc, seconds=round(time.monotonic() - begin, 2)))
        )
        print("finished", case, repeat, arm, rc, flush=True)

    assert len(jobs) == 18 and not (root / "runs").exists()
    # Each pair sees the same launch schedule and runs each condition once per replicate.
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(one, *job) for job in jobs]
        for future in concurrent.futures.as_completed(futures):
            future.result()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "run"])
    parser.add_argument("root", type=Path)
    parser.add_argument("--image", default="coding-harness-execution:local")
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.root.resolve(), args.image)
    else:
        run(args.root.resolve())
