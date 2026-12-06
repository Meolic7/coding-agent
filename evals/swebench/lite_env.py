"""Prepare and probe the frozen SWE-bench Lite solver environments without a model key."""

import argparse
import hashlib
import json
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from coding_harness.runtime.task_command import SUPERVISOR
from coding_harness.runtime.workspaces import create_snapshot, write_snapshot_archive

HERE = Path(__file__).resolve().parent
CASES = json.loads((HERE / "lite-environments.json").read_bytes())
BASELINE = {
    r["instance_id"]: r
    for r in json.loads((HERE / "lite-pi-harness-10.json").read_bytes())["cases"]
}
TASK_PREFIX = (
    "Please fix the following issue in the repository and make the changes needed for testing.\n\n"
)
PRODUCTION_ONLY_PREFIX = (
    "Please fix the following issue in the repository. "
    "You may run existing tests or temporary checks to verify your fix, "
    "but do not leave new or modified test files in the final workspace.\n\n"
)
VERSION_FILE = "src/_pytest/_version.py"


def version_file(version):
    # Public build metadata derived from the clean base commit's setuptools-scm tag and distance.
    release, local = version.split("+")
    number, distance = release.split(".dev")
    parts = (*map(int, number.split(".")), "dev" + distance, local)
    return (
        f"__version__ = version = {version!r}\n__version_tuple__ = version_tuple = {parts!r}\n"
    ).encode()


def check_manifest(iid, tree):
    files = [f.model_dump() for f in tree.files]
    version = CASES[iid].get("scm_version")
    if version:
        expected = version_file(version)
        generated = {
            "path": VERSION_FILE,
            "executable": False,
            "size": len(expected),
            "content_hash": hashlib.sha256(expected).hexdigest(),
        }
        if generated not in files:
            raise ValueError(f"{iid}: missing or modified build metadata at {VERSION_FILE}")
        files.remove(generated)
    canonical = json.dumps(files, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    if hashlib.sha256(canonical).hexdigest() != BASELINE[iid]["source_manifest_sha256"]:
        raise ValueError(f"{iid}: solver source differs from the frozen baseline")


# Use the command supervisor and project Python selected by the real Docker runner.
PROBE = """\
import importlib
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

module, node = sys.argv[1:]
path = Path(importlib.import_module(module).__file__).resolve()
if Path("/workspace") not in path.parents:
    raise RuntimeError(f"Expected the source from /workspace, imported {path}")
print(path, flush=True)
pytest = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"]
subprocess.run([*pytest, "--collect-only", node.split("::")[0]], check=True)
subprocess.run([*pytest, "--junitxml=/tmp/smoke.xml", node], check=True)
cases = ET.parse("/tmp/smoke.xml").findall(".//testcase")
if not any(all(c.find(k) is None for k in ("skipped", "failure", "error")) for c in cases):
    raise RuntimeError("No public smoke test passed")
"""


def preflight(iid, project, image, *, archive_path=None):
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / "snapshot"
        tree = create_snapshot(project, snapshot)
        check_manifest(iid, tree)
        with archive_path.open("x+b") if archive_path else tempfile.TemporaryFile() as source:
            write_snapshot_archive(snapshot, source)
            source.seek(0)
            module = iid.split("__")[1].rsplit("-", 1)[0]
            args = [
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "-i",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--user=10001:10001",
                "--pids-limit=256",
                "--memory=1536m",
                "--cpus=2",
                "--tmpfs",
                "/workspace:rw,uid=10001,gid=10001,mode=0700,size=384m",
                "--tmpfs",
                "/tmp:rw,mode=1777,size=256m",
                "--workdir=/workspace",
                "--env",
                "HOME=/tmp",
                "--env",
                "PYTHONDONTWRITEBYTECODE=1",
                "--entrypoint=/usr/local/bin/python",
                image,
                "-I",
                "-c",
                SUPERVISOR,
                "bash",
                "-c",
                'tar --no-same-owner -xf - && exec python -c "$@"',
                "probe",
                PROBE,
                module,
                CASES[iid]["public_smoke_test"],
            ]
            result = subprocess.run(
                args, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180
            )
    output = result.stdout.decode("utf8", "replace")
    if result.returncode:
        raise ValueError(
            f"{iid}: solver environment failed ({result.returncode})\n{output[-3500:]}"
        )
    return {
        "manifest_sha256": tree.manifest_hash,
        "image": image,
        "public_test": CASES[iid]["public_smoke_test"],
        "output": output,
    }


def build_image(base, profile, wheels):
    # BuildKit resolves FROM by name. Bind a content-derived local tag to the verified image ID.
    tag = "lite-solver-base:" + base.removeprefix("sha256:")
    subprocess.run(["docker", "tag", base, tag], check=True)
    with tempfile.TemporaryDirectory() as tmp:
        ctx = Path(tmp)
        lock = HERE / "requirements" / (profile + ".txt")
        shutil.copyfile(lock, ctx / "requirements.txt")
        (ctx / "wheels").mkdir()
        for line in lock.read_text().splitlines():
            req, sha = line.split(" --hash=sha256:")
            name, version = req.split("==")
            matches = [
                p
                for p in wheels.glob("*.whl")
                if p.name.lower().startswith(f"{name}-{version}-".lower())
                and hashlib.sha256(p.read_bytes()).hexdigest() == sha
            ]
            if len(matches) != 1:
                raise ValueError(f"{profile}: missing verified wheel for {req} in {wheels}")
            shutil.copyfile(matches[0], ctx / "wheels" / matches[0].name)
        image_id = ctx / "built.id"
        subprocess.run(
            [
                "docker",
                "build",
                "--network=none",
                "--pull=false",
                "--build-arg",
                f"SOLVER_IMAGE={tag}",
                "--iidfile",
                str(image_id),
                "-f",
                str(HERE / "lite-deps.Dockerfile"),
                str(ctx),
            ],
            check=True,
        )
        return image_id.read_text().strip()


def prepare(inputs, wheels, out):
    out.mkdir(parents=True, exist_ok=False)
    resources = {}
    for iid, spec in CASES.items():
        project = out / "projects" / iid
        project.mkdir(parents=True)
        with (inputs / iid / "source.tar").open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != spec["source_tar_sha256"]:
                raise ValueError(f"{iid}: public source archive hash mismatch")
            source.seek(0)
            with tarfile.open(fileobj=source) as original:
                original.extractall(project, filter="data")
        if "scm_version" in spec:
            with (project / VERSION_FILE).open("xb") as stream:
                stream.write(version_file(spec["scm_version"]))
        image = BASELINE[iid]["solver_image"]
        if "requirements" in spec:
            image = build_image(image, spec["requirements"], wheels)
        archive = out / (iid + ".tar")
        evidence = preflight(iid, project, image, archive_path=archive)
        (out / (iid + ".json")).write_text(json.dumps(evidence, indent=2), encoding="utf8")
        resources[iid] = {
            "project": project.relative_to(out).as_posix(),
            "image": image,
            "archive": archive.name,
        }
        print(iid, "ready", flush=True)
    (out / "resources.json").write_text(json.dumps(resources, indent=2), encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("inputs", "wheels", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    prepare(args.inputs, args.wheels, args.out)
