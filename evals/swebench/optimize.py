"""Propose strategies offline, run bounded paired trials, or verify and export a winner."""

import argparse
import json
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path

import history
import optimizer_grader
import paired

from coding_harness.config import load_config
from coding_harness.evolution.optimizer import (
    MAX_CANDIDATES,
    experiments,
    reservation,
    select,
    variant,
)


def profile(path):
    try:
        cfg = load_config(path, path)
    except ValueError:
        raise ValueError("Invalid model profile") from None
    paired.strategy_controls(cfg, paired.STRATEGIES[0])
    return cfg


def write_json(path, data):
    # Every experiment and export is new. Do not replace a user's active config.
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


def budget(cfg, limit):
    suite = paired.read(paired.SUITE)
    return reservation(cfg, len(suite["dev"]), len(suite["holdout"]), limit)


def plan(out, cfg, rows, limit):
    """Serialize only typed settings, aggregate counts and fixed guidance."""
    options = []
    for index, (proposal, changed) in enumerate(experiments(cfg, rows, limit), 1):
        name = f"candidate-{index}"
        _, old = paired.strategy_controls(cfg, proposal.setting)
        options.append(
            {
                "id": name,
                "setting": proposal.setting,
                "baseline": old,
                "value": proposal.value,
                "reason": proposal.reason,
                "signals": list(proposal.signals),
                "config_hash": changed.revision,
            }
        )
        write_json(out / f"{name}.json", changed.model_dump(mode="json"))
    grades = {row["run_id"]: row["grade"] for row in rows}
    result = {
        "baseline_hash": cfg.revision,
        "history": dict(Counter(grades.values())),
        "candidates": options,
        "reservation": budget(cfg, len(options)) if options else None,
        "decision": "evaluate_dev" if options else "keep_baseline",
    }
    write_json(out / "plan.json", result)
    return result


def diagnostics(folder, arm):
    """Only the development baseline is a source of new hypotheses."""
    if arm.metadata["controls"]["split"] != "dev":
        raise ValueError("Holdout trajectories must not be used for optimization")
    rows = []
    for iid, trial in arm.trials.items():
        if trial.outcome not in {"resolved", "unresolved", "empty"}:
            continue
        if not trial.usage or not trial.usage.complete:
            continue
        case = folder / iid
        run_id = paired.read(case / "agent.json")["run"]["run_id"]
        rows.append(history.metrics(case / "state/state.sqlite3", run_id, trial.outcome))
    return rows


def hypotheses(args):
    cfg = profile(args.config)
    rows = []
    for folder in args.history:
        rows.extend(history.load_history(folder, suite=paired.SUITE))
    if args.dev:
        folder, logs = args.dev
        arm = paired.strategy_arm(folder, logs, "dev", set())
        if arm.profile != cfg:
            raise ValueError("The supplied development baseline uses a different configuration")
        rows.extend(diagnostics(folder, arm))
    if not args.history and not args.dev:
        raise ValueError("Specify --history or --dev for offline planning")
    args.out.mkdir(parents=True, exist_ok=False)
    write_json(args.out / "baseline.json", cfg.model_dump(mode="json"))
    return plan(args.out, cfg, rows, args.max_candidates)


def checked_options(out, cfg):
    record = paired.read(out / "plan.json")
    items = record["candidates"]
    if (
        record["baseline_hash"] != cfg.revision
        or not isinstance(items, list)
        or len(items) > MAX_CANDIDATES
    ):
        raise ValueError("Changed baseline or candidate count")
    options = {}
    for index, item in enumerate(items, 1):
        name = f"candidate-{index}"
        setting = item["setting"]
        expected = variant(cfg, setting, item["value"])
        if (
            item["id"] != name
            or item["config_hash"] != expected.revision
            or item["baseline"] != paired.strategy_controls(cfg, setting)[1]
            or profile(out / f"{name}.json") != expected
            or any(other == expected for _, other in options.values())
        ):
            raise ValueError("Changed or duplicate candidate configuration")
        options[name] = setting, expected
    return options


def launch(args, split, name, setting, expected):
    """The only path which invokes the live solver and grader."""
    folder = args.out / split / name
    path = args.out / f"{name}.json"
    if profile(path) != expected:
        raise ValueError("Experiment configuration changed before launch")
    print(f"Running {split}/{name}", file=sys.stderr, flush=True)
    with redirect_stdout(sys.stderr):
        paired.run_arm(
            argparse.Namespace(
                runtime=paired.ROOT,
                config=path,
                split=split,
                vary=setting,
                out=folder,
                dataset=args.dataset,
                resources=args.resources,
            ),
            stop_on_unknown_usage=True,
        )
    # SWE-bench does not create a grading log when every patch is empty.
    ids = paired.read(folder / "arm.json")["controls"]["instances"]
    submitted = any(
        path.is_file() and paired.read(path)["export"] == "submitted"
        for path in (folder / i / "attempt.json" for i in ids)
    )
    logs = folder
    if submitted:
        logs = optimizer_grader.grade(
            folder, python=args.grader_python, timeout=args.grader_timeout
        )
    write_json(
        folder / "grading.json", {"logs": logs.resolve().relative_to(folder.resolve()).as_posix()}
    )


def read_arm(out, split, name, setting, expected, seen):
    folder = out / split / name
    relative = paired.read(folder / "grading.json")["logs"]
    logs = (folder / relative).resolve(strict=True)
    if not logs.is_relative_to(folder.resolve()):
        raise ValueError("Unexpected grading directory")
    arm = paired.strategy_arm(folder, logs, split, seen)
    if arm.profile != expected or arm.metadata["controls"]["vary"] != setting:
        raise ValueError("Solver differs from planned configuration")
    return arm


def check_live(args, cfg):
    if not args.live:
        raise ValueError("Paid optimization requires --live")
    if args.grader_timeout <= 0 or not args.grader_python.is_file():
        raise ValueError("Supply the grading Python executable and a positive timeout")
    if not args.resources.is_file() or not args.dataset.is_file():
        raise ValueError("Missing SWE-bench dataset or resources")
    limit = args.max_candidates
    if args.plan:
        if profile(args.plan / "baseline.json") != cfg:
            raise ValueError("The saved plan requires its original baseline configuration")
        options = checked_options(args.plan, cfg)
        if not options or len(options) > limit:
            raise ValueError("Plan must have 1 to --max-candidates candidates")
        limit = len(options)
    planned = budget(cfg, limit)["planned_tokens"]
    if args.token_limit < planned:
        raise ValueError(f"Token limit is below the worst-case reservation of {planned}")
    # Validate the public task pins, source checkouts and resource maps up front.
    # This never reads holdout solver trajectories or grading results.
    for split in ("dev", "holdout"):
        paired.check_inputs(split, args.dataset, args.resources, args.out)
    optimizer_grader.preflight(args.grader_python)
    args.out.mkdir(parents=True, exist_ok=False)
    write_json(args.out / "baseline.json", cfg.model_dump(mode="json"))
    if args.plan:
        for name, (_, changed) in options.items():
            write_json(args.out / f"{name}.json", changed.model_dump(mode="json"))
        write_json(args.out / "plan.json", paired.read(args.plan / "plan.json"))


def incomplete(arm):
    return [
        iid
        for iid, trial in arm.trials.items()
        if not trial.usage
        or not trial.usage.complete
        or (arm.profile.pricing and trial.usage.cost_usd is None)
        or trial.outcome not in {"resolved", "unresolved", "empty"}
    ]


def optimize(args):
    """Run and replay share evidence checks. Only run can create solver work."""
    live = args.command == "run"
    out = args.out
    cfg = profile(args.config if live else out / "baseline.json")
    if live:
        check_live(args, cfg)
    seen = set()

    def arm(split, name, axis, expected):
        if live:
            launch(args, split, name, axis, expected)
        return read_arm(out, split, name, axis, expected, seen)

    baseline = arm("dev", "baseline", paired.STRATEGIES[0], cfg)
    # Never spend more calls on an unusable reference. Stop reason alone does
    # not disqualify a graded patch, including patches exported at the limit.
    result = {"decision": "keep_baseline", "baseline_hash": cfg.revision}
    if gaps := incomplete(baseline):
        return result | {"reason": "incomplete_baseline", "incomplete": gaps}, None
    if live and not args.plan:
        rows = diagnostics(out / "dev/baseline", baseline)
        plan(out, cfg, rows, args.max_candidates)
    options = checked_options(out, cfg)
    if not options:
        return result | {"reason": "no_hypothesis"}, None
    if live and (
        len(options) > args.max_candidates
        or budget(cfg, len(options))["planned_tokens"] > args.token_limit
    ):
        raise ValueError("Candidate plan exceeds the approved trial budget")
    scores, strategies = {}, {}
    for name, (axis, changed) in options.items():
        candidate = arm("dev", name, axis, changed)
        strategies[name], scores[name] = paired.assess_pair(baseline, candidate)
        if gaps := incomplete(candidate):
            return result | {
                "reason": "incomplete_candidate",
                "incomplete": gaps,
                "dev": scores,
                "strategies": strategies,
            }, None
    winner = select(scores)
    frozen = {"strategies": strategies, "dev": scores, "winner": winner}
    gate = out / "selection.json"
    if live:
        write_json(gate, frozen)
    elif paired.read(gate) != frozen:
        raise ValueError("Development evidence differs from the frozen selection")
    result.update(frozen)
    if winner is None:
        return result | {"reason": "no_dev_winner"}, None

    # The holdout is evaluated once, for the nominated strategy only. Losing on
    # the holdout never initiates another search or a second-place comparison.
    axis, changed = options[winner]
    old = arm("holdout", "baseline", axis, cfg)
    if gaps := incomplete(old):
        return result | {"reason": "incomplete_holdout_baseline", "incomplete": gaps}, None
    new = arm("holdout", winner, axis, changed)
    strategy, acceptance = paired.assess_pair(old, new)
    if strategy != strategies[winner]:
        raise ValueError("Holdout differs from the frozen development strategies")
    result.update(holdout=acceptance, reason=acceptance["reason"])
    if acceptance["passed"]:
        result["decision"] = "review_candidate"
        return result, changed
    return result, None


def run_or_review(args):
    result, chosen = optimize(args)
    report = args.out / "report.json"
    if args.command == "run":
        write_json(report, result)
    elif paired.read(report) != result:
        raise ValueError("Saved report differs from recomputed evidence")
    elif args.export:
        if not chosen or args.export.suffix.lower() != ".json":
            raise ValueError("Export requires a verified winner and a new .json destination")
        write_json(args.export, chosen.model_dump(mode="json"))
        result["exported"] = str(args.export)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    offline = commands.add_parser("plan", help="Generate configurations without running a model")
    offline.add_argument("--dev", nargs=2, type=Path, metavar=("ARM", "LOGS"))
    offline.add_argument("--history", action="append", type=Path, default=[], metavar="ARM")
    run = commands.add_parser("run", allow_abbrev=False, help="Run a billable optimization cycle")
    for cmd in (offline, run):
        cmd.add_argument("--config", type=Path, required=True)
        cmd.add_argument("--out", type=Path, required=True)
        cmd.add_argument(
            "--max-candidates", type=int, choices=range(1, MAX_CANDIDATES + 1), default=2
        )
    run.add_argument(
        "--live", action="store_true", required=True, help="Allow paid solver requests"
    )
    run.add_argument(
        "--plan", type=Path, help="Use a saved plan instead of mining the fresh dev baseline"
    )
    run.add_argument(
        "--token-limit", type=int, required=True, help="Maximum total planned solver tokens"
    )
    run.add_argument("--dataset", type=Path, required=True)
    run.add_argument("--resources", type=Path, required=True)
    run.add_argument("--grader-python", type=Path, required=True)
    run.add_argument("--grader-timeout", type=int, default=3600, help="Seconds per grading arm")
    review = commands.add_parser("review", allow_abbrev=False, help="Recompute results offline")
    review.add_argument("out", type=Path, help="Completed optimization output directory")
    review.add_argument(
        "--export", type=Path, help="Approve the winner by writing a new JSON profile"
    )
    args = parser.parse_args()
    try:
        paired.check_splits()
        result = hypotheses(args) if args.command == "plan" else run_or_review(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OSError,
        sqlite3.Error,
        subprocess.CalledProcessError,
    ) as exc:
        parser.exit(2, f"optimize: {exc}\n")


if __name__ == "__main__":
    main()
