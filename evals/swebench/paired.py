"""Run one fresh attempt per pinned SWE-bench issue, then compare official grading evidence."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path, PurePosixPath
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
SUITE = Path(__file__).with_name("paired-suite.json")


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def digest(value):
    return hashlib.sha256(value).hexdigest()


def fingerprint(data):
    return digest(json.dumps(data, sort_keys=True, ensure_ascii=True).encode())


def git(project, *args):
    return subprocess.check_output(["git", "-C", str(project), *args], encoding="utf-8").strip()


def select_cases(split, dataset):
    if split == "lite":
        from lite_env import BASELINE

        pins = {iid: (row["base_commit"], row["task_sha256"]) for iid, row in BASELINE.items()}
    else:
        pins = {iid: (p["base_commit"], p["issue_sha256"]) for iid, p in read(SUITE)[split].items()}
    selected = {}
    for row in dataset:
        iid = row["instance_id"]
        if iid not in pins:
            continue
        issue = task_text(split, row)
        if iid in selected or pins[iid] != (row["base_commit"], digest(issue.encode())):
            raise ValueError(f"{iid}: duplicate or changed dataset row")
        selected[iid] = row
    if missing := pins.keys() - selected.keys():
        raise ValueError(f"Missing dataset instances: {sorted(missing)}")
    return [selected[iid] for iid in pins]


def task_text(split, row, *, prompt_mode="baseline"):
    if split == "lite":
        from lite_env import PRODUCTION_ONLY_PREFIX, TASK_PREFIX

        prefix = PRODUCTION_ONLY_PREFIX if prompt_mode == "production-only" else TASK_PREFIX
        return prefix + row["problem_statement"]
    if prompt_mode == "production-only":
        from lite_env import PRODUCTION_ONLY_PREFIX

        return PRODUCTION_ONLY_PREFIX + row["problem_statement"].strip()
    return row["problem_statement"].strip()


_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def is_test_path(path):
    parts = PurePosixPath(path).parts
    if not parts:
        return False
    dirs = {part.lower() for part in parts[:-1]}
    if dirs & {"tests", "testing", "test"}:
        return True
    name = parts[-1].lower()
    return name == "conftest.py" or (
        name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))
    )


def _section_path(lines):
    for prefix in ("+++ ", "--- "):
        for line in lines:
            if line.startswith(prefix):
                raw = line[len(prefix) :].split("\t", 1)[0].strip()
                if raw == "/dev/null":
                    continue
                if raw.startswith(("a/", "b/")):
                    return raw[2:]
                return raw
            if line.startswith("@@ "):
                break
    return None


def strip_test_diffs(patch):
    """Remove unified diff sections for test files without altering production hunks."""
    if not patch:
        return "", []
    sections = []
    current = []
    old_rem = new_rem = 0
    lines = patch.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if old_rem > 0 or new_rem > 0:
            current.append(line)
            if line.startswith(" "):
                old_rem = max(0, old_rem - 1)
                new_rem = max(0, new_rem - 1)
            elif line.startswith("-"):
                old_rem = max(0, old_rem - 1)
            elif line.startswith("+"):
                new_rem = max(0, new_rem - 1)
            continue
        is_new_file = line.startswith("diff --git ") or (
            line.startswith("--- ")
            and index + 1 < len(lines)
            and lines[index + 1].startswith("+++ ")
            and not (current and current[-1].startswith("diff --git "))
            and not any(
                hdr.startswith(("diff --git ", "index ", "new file mode", "deleted file mode"))
                for hdr in current[-4:]
            )
        )
        if is_new_file and current:
            sections.append(current)
            current = []
        current.append(line)
        match = _HUNK_HEADER.match(line)
        if match:
            old_rem = 1 if match.group(2) is None else int(match.group(2))
            new_rem = 1 if match.group(4) is None else int(match.group(4))
    if current:
        sections.append(current)
    kept, excluded = [], []
    for section in sections:
        path = _section_path(section)
        if path is not None and is_test_path(path):
            excluded.append(path)
        else:
            kept.append("".join(section))
    return "".join(kept), excluded


def candidate(folder, issue):
    """Inspect a CLI result and its frozen export. Missing evidence stays unknown."""
    info = {
        "solver": "NO_RUN_SUMMARY",
        "known_tokens": 0,
        "complete_usage": False,
        "export": "missing",
    }
    try:
        summary = read(folder / "agent.json")
    except (FileNotFoundError, json.JSONDecodeError):
        return info, ""
    if "run" not in summary:
        info["solver"] = summary.get("error_code", "NO_RUN_SUMMARY")
        return info, ""
    run = summary["run"]
    if (
        run["purpose"] != "agent"
        or run["execution_mode"] != "docker"
        or run["task_text"].strip() != issue.strip()
        or not re.fullmatch(r"run_[0-9a-f]{32}", run["run_id"])
    ):
        raise ValueError(f"{folder.name}: unexpected solver identity or task")
    info["solver"] = (run.get("error") or {}).get("code", run["status"])
    ledger = summary["model_requests"]
    info["complete_usage"] = len(ledger) == run["model_turns"]
    for record in ledger:
        receipt = record.get("usage") or {}
        counts = [receipt.get(key) for key in ("input_tokens", "output_tokens")]
        if receipt.get("source") == "provider":
            info["known_tokens"] += sum(n for n in counts if n is not None)
        if record["status"] == "RESERVED" or receipt.get("source") != "provider" or None in counts:
            info["complete_usage"] = False
    changes = folder / "state" / "runs" / run["run_id"] / "changes"
    if not summary.get("artifacts", {}).get("patch"):
        return info, ""
    manifest = read(changes / "changes.json")
    patch = (changes / "changes.patch").read_bytes().decode("utf-8")
    if (
        not manifest["complete"]
        or manifest["diff_truncated"]
        or (manifest["changes"] and not patch)
    ):
        info["export"] = "incomplete"
        return info, ""
    info["export"] = "submitted" if patch else "empty"
    return info, patch


def run_arm(args):
    from coding_harness.config import load_config

    runtime = args.runtime.resolve()
    if (
        not (runtime / "src/coding_harness/__main__.py").is_file()
        or Path(git(runtime, "rev-parse", "--show-toplevel")).resolve() != runtime
    ):
        raise ValueError("Select a harness source checkout for --runtime")
    rows = select_cases(args.split, read(args.dataset))
    resources = read(args.resources)
    workspaces, images = {}, {}
    environments = {}
    for row in rows:
        iid = row["instance_id"]
        spec = resources[iid]
        project = (args.resources.resolve().parent / spec["project"]).resolve(strict=True)
        if args.out.resolve().is_relative_to(project) or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", spec["image"]
        ):
            raise ValueError(f"{iid}: use an external output directory and an immutable image ID")
        if args.split == "lite":
            from lite_env import preflight

            environments[iid] = preflight(iid, project, spec["image"])
        elif (
            Path(git(project, "rev-parse", "--show-toplevel")).resolve() != project
            or git(project, "rev-parse", "HEAD") != row["base_commit"]
            or git(project, "status", "--porcelain", "--ignored", "--untracked-files=all")
        ):
            raise ValueError(f"{iid}: expected a pristine checkout at {row['base_commit']}")
        workspaces[iid], images[iid] = project, spec["image"]
    # Persist only validated settings (credential variable names, never TOML comments).
    try:
        profile = load_config(args.config, args.config)
    except ValueError:
        raise ValueError("Invalid evaluation model profile") from None
    if profile.model is None or profile.run.max_total_tokens is None:
        raise ValueError("Configure a model and per-issue max_total_tokens in the TOML")
    config = profile.model_dump(mode="json")
    model = config["model"]
    model_id = os.environ[model.get("model_env", "HARNESS_MODEL_ID")]
    url = os.environ[model.get("base_url_env", "HARNESS_MODEL_BASE_URL")]
    if profile.model.api_key_env and not os.environ.get(profile.model.api_key_env):
        raise ValueError(f"Set {profile.model.api_key_env} before starting the live arm")
    revision = git(runtime, "rev-parse", "HEAD")
    if git(runtime, "status", "--porcelain", "--", "src/coding_harness"):
        raise ValueError("Commit the runtime being evaluated first")
    varied = None
    if args.vary == "parallel_investigation":
        varied = config.pop("parallel_investigation", False)
    elif args.vary == "context.strategy":
        if not config.get("context"):
            raise ValueError("Configure an explicit context strategy for this experiment")
        varied = config["context"].pop("strategy")
    elif args.vary == "model.deepseek_thinking":
        varied = config["model"].pop("deepseek_thinking", None)
        config["model"].pop("reasoning_effort", None)
    prompt_mode = getattr(args, "prompt_mode", "baseline")
    exclude_test_patches = bool(getattr(args, "exclude_test_patches", False))
    args.out.mkdir(parents=True, exist_ok=False)
    if environments:
        save(args.out / "solver-environments.json", environments)
    frozen_config = args.out.resolve() / "solver.json"
    save(frozen_config, profile.model_dump(mode="json", exclude_unset=True))
    label = "harness-" + uuid4().hex
    ids = [r["instance_id"] for r in rows]
    controls = {
        "split": args.split,
        "instances": ids,
        "dataset": fingerprint(rows),
        "images": images,
        "config": fingerprint(config),
        "model": model_id,
        "endpoint_hash": digest(url.encode()),
        "vary": args.vary,
    }
    if prompt_mode != "baseline":
        controls["prompt_mode"] = prompt_mode
    if exclude_test_patches:
        controls["exclude_test_patches"] = True
    save(
        args.out / "arm.json",
        {"revision": revision, "label": label, "controls": controls, "varied_value": varied},
    )
    save(args.out / "grader-dataset.json", rows)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(runtime / "src")}
    with (args.out / "predictions.jsonl").open("x", encoding="utf-8", newline="\n") as predictions:
        for row in rows:
            iid, issue = row["instance_id"], task_text(args.split, row, prompt_mode=prompt_mode)
            folder = args.out.resolve() / iid
            folder.mkdir()
            with (folder / "agent.json").open("xb") as output:
                subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "coding_harness",
                        "--config",
                        str(frozen_config),
                        "--state-dir",
                        str(folder / "state"),
                        "run",
                        "--project",
                        str(workspaces[iid]),
                        "--image",
                        images[iid],
                        "--task",
                        issue,
                        "--json",
                    ],
                    cwd=runtime,
                    env=env,
                    stdout=output,
                    check=False,
                )
            info, patch = candidate(folder, issue)
            if exclude_test_patches and patch:
                filtered, excluded_tests = strip_test_diffs(patch)
                if excluded_tests:
                    info["raw_patch_sha256"] = digest(patch.encode())
                    info["excluded_test_paths"] = excluded_tests
                    patch = filtered
                    info["export"] = "submitted" if patch else "empty"
            info["patch_sha256"] = digest(patch.encode())
            save(folder / "attempt.json", info)
            predictions.write(
                json.dumps({"instance_id": iid, "model_name_or_path": label, "model_patch": patch})
                + "\n"
            )
            predictions.flush()
            print(iid, info["solver"], info["export"], flush=True)


def score(arm, logs):
    metadata = read(arm / "arm.json")
    outcomes, stops, known, unknown = {}, {}, 0, 0
    for iid in metadata["controls"]["instances"]:
        attempt = arm / iid / "attempt.json"
        if not attempt.exists():
            outcomes[iid] = "not_recorded"
            unknown += 1
            continue
        entry = read(attempt)
        stops[iid] = entry["solver"]
        known += entry["known_tokens"]
        unknown += not entry["complete_usage"]
        outcome = entry["export"]
        if outcome == "submitted":
            evidence = logs / metadata["label"] / iid
            outcome = "ungraded"
            if (evidence / "report.json").is_file():
                result = read(evidence / "report.json")[iid]
                if digest((evidence / "patch.diff").read_bytes()) != entry["patch_sha256"]:
                    raise ValueError(f"{iid}: grader patch differs from solver export")
                if result.get("infra_failure"):
                    outcome = "infra_failure"
                elif isinstance(result.get("resolved"), bool):
                    outcome = "resolved" if result["resolved"] else "unresolved"
        outcomes[iid] = outcome
    counts = Counter(outcomes.values())
    solved = counts["resolved"]
    return {
        "revision": metadata["revision"],
        "varied_value": metadata["varied_value"],
        "planned": len(outcomes),
        "resolved": solved,
        "empty_patches": counts["empty"],
        "outcomes": outcomes,
        "solver_stops": stops,
        "confirmed_tokens": known,
        "trials_with_unknown_usage": unknown,
        "tokens_per_resolved": known / solved
        if solved and not unknown and not counts["ungraded"]
        else None,
    }


def compare(arms):
    metadata = [read(arm / "arm.json") for arm, _ in arms]
    controls = [data["controls"] for data in metadata]
    if len(arms) == 2 and controls[0] != controls[1]:
        raise ValueError("Non-matching split, dataset, model, configuration, or solver images")
    if len(arms) == 2 and metadata[0]["label"] == metadata[1]["label"]:
        raise ValueError("Both arms reference the same run")
    if (
        len(arms) == 2
        and controls[0]["vary"]
        and metadata[0]["revision"] != metadata[1]["revision"]
    ):
        raise ValueError("Change one declared setting on the same runtime revision")
    scores = [score(arm, logs) for arm, logs in arms]
    result = {"arms": scores}
    if len(scores) == 2:
        before, after = (s["outcomes"] for s in scores)
        result["changed_outcomes"] = {
            iid: [old, after[iid]] for iid, old in before.items() if old != after[iid]
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Start a live, potentially billable arm")
    run.add_argument("--split", required=True, choices=["dev", "holdout", "lite"])
    run.add_argument("--runtime", type=Path, default=ROOT, help="Harness Git checkout to execute")
    run.add_argument(
        "--vary",
        choices=["parallel_investigation", "context.strategy", "model.deepseek_thinking"],
        help="Declare a single configuration setting for same-revision comparisons",
    )
    run.add_argument(
        "--prompt-mode",
        choices=["baseline", "production-only"],
        default="baseline",
        help="Use production-only guidance to avoid test edits that conflict with test_patch",
    )
    run.add_argument(
        "--exclude-test-patches",
        action="store_true",
        help="Strip test-file hunks from submitted patches to avoid official test_patch conflicts",
    )
    for name in ("dataset", "resources", "config", "out"):
        run.add_argument("--" + name, required=True, type=Path)
    report = commands.add_parser("score", help="Read one or two arms without model calls")
    report.add_argument(
        "--arm",
        nargs=2,
        metavar=("ARM_DIR", "GRADER_RUN_LOG_DIR"),
        type=Path,
        action="append",
        required=True,
    )
    args = parser.parse_args()
    try:
        if args.command == "run":
            run_arm(args)
        elif len(args.arm) in (1, 2):
            print(json.dumps(compare(args.arm), indent=2))
        else:
            parser.error("Use one arm or one baseline/candidate pair")
    except (KeyError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(2, f"paired: {exc}\n")


if __name__ == "__main__":
    main()
