"""Run the local official grader in a private directory for one fresh solver arm."""

import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

_GRADER = Path(__file__).resolve().with_name("grade.py")


def _environment(work: Path) -> dict[str, str]:
    # The grader needs a local Docker daemon, not solver credentials, proxies,
    # a user site directory or the caller's Docker configuration.
    profile = work / "profile"
    profile.mkdir(mode=0o700)
    env = dict.fromkeys(
        ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "DOCKER_CONFIG", "XDG_CONFIG_HOME"),
        str(profile),
    )
    env.update(dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(work)))
    if os.name == "nt":
        system = Path(os.environ["SystemRoot"])
        env.update(SystemRoot=str(system), PATH=str(system / "System32"))
    else:
        env["PATH"] = os.defpath
    return env


def _executable(python: Path) -> Path:
    # Resolving the final symlink would bypass a POSIX virtual environment.
    python = python.expanduser().absolute()
    if not python.is_file() or (os.name == "nt" and python.suffix.lower() != ".exe"):
        raise ValueError("Expected the Python executable of the SWE-bench grading environment")
    return python


def preflight(python: Path) -> None:
    """Detect a missing grading environment before spending the first solver token."""
    python = _executable(python)
    with TemporaryDirectory() as directory:
        work = Path(directory)
        try:
            subprocess.run(
                [
                    str(python),
                    "-I",
                    "-X",
                    "utf8",
                    "-c",
                    "from docker.models.containers import ContainerCollection; "
                    "from importlib.util import find_spec; "
                    "raise SystemExit(find_spec('swebench.harness.run_evaluation') is None)",
                ],
                cwd=work,
                env=_environment(work),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=True,
            )
        except subprocess.SubprocessError:
            raise ValueError(
                "Check the isolated grading Python environment for docker and swebench"
            ) from None


def grade(arm: Path, *, python: Path, timeout: int) -> Path:
    """Return the run log root expected by paired.score. The timeout covers the whole arm."""
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("Grader timeout must be a positive number of seconds")
    python = _executable(python)
    arm = arm.absolute()
    dataset = arm / "grader-dataset.json"
    predictions = arm / "predictions.jsonl"
    if any(not path.is_file() or path.is_symlink() for path in (dataset, predictions)):
        raise ValueError("Missing or linked grader inputs")
    # Keep the nested report paths short on Windows. Never append to a previous run.
    run_id = uuid4().hex[:16]
    work = arm / f"grade-{run_id[:8]}"
    work.mkdir(mode=0o700)
    output = work / "grader.log"
    with output.open("xb") as log:
        try:
            subprocess.run(
                [
                    str(python),
                    "-I",
                    "-X",
                    "utf8",
                    str(_GRADER),
                    "--dataset_name",
                    str(dataset),
                    "--predictions_path",
                    str(predictions),
                    "--run_id",
                    run_id,
                    "--max_workers",
                    "1",
                ],
                cwd=work,
                env=_environment(work),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                check=True,
            )
        except subprocess.TimeoutExpired:
            raise ValueError(f"Grader timed out after {timeout}s. See {output}") from None
        except subprocess.CalledProcessError as exc:
            raise ValueError(f"Grader exited with code {exc.returncode}. See {output}") from None
    logs = work / "logs" / "run_evaluation" / run_id
    if not logs.is_dir():
        raise ValueError(f"Grader did not produce run logs. See {output}")
    return logs
