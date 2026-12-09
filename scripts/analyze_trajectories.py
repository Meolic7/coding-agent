"""Offline trajectory telemetry and automatic failure-attribution analyzer.

Reads durable SQLite run histories (read-only) from either a standalone harness
``--state-dir`` or a SWE-bench arm directory ``--arm-dir``, summarizes token/KV-cache
efficiency and U1-U9 feature utilization, and classifies unresolved runs into a
deterministic failure taxonomy.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

from coding_harness.state.sqlite import SQLiteStore

READ_TOOLS = frozenset(
    {"list_files", "read_file", "search", "repo_map", "diagnostics", "workspace_diff"}
)
EDIT_TOOLS = frozenset({"edit_file", "apply_subagent_patch"})
INFRA_ERRORS = frozenset(
    {
        "EXPORT_FAILED",
        "WORKSPACE_PREPARATION_FAILED",
        "CHECKPOINT_WORKSPACE_PREPARATION_FAILED",
        "EXECUTION_UNCERTAIN",
        "MODEL_REQUEST_TIMEOUT",
        "MODEL_TRANSPORT_ERROR",
        "PROVIDER_STREAM_INTERRUPTED",
        "WORKSPACE_SIZE_LIMIT",
    }
)


def classify_trajectory(metrics: dict[str, Any]) -> tuple[str, list[str]]:
    """Assign a primary failure-taxonomy label and supporting diagnostic signals."""
    signals: list[str] = []
    grade = metrics.get("grade")
    status = str(metrics["status"])
    stop_reason = str(metrics["stop_reason"])
    edit_succeeded = int(metrics["edit_succeeded"])
    edit_failed = int(metrics["edit_failed"])
    edit_calls = int(metrics["edit_calls"])
    post_edit_verifications = int(metrics["post_edit_verifications"])
    last_verify_ok = metrics.get("last_post_edit_verification_ok")

    if metrics["compactions"] > 0:
        signals.append(f"compacted:{metrics['compactions']}")
    if metrics["convergence_nudges"] > 0:
        signals.append(f"convergence_nudge:{metrics['convergence_nudges']}")
    if metrics["stop_hook_retries"] > 0:
        signals.append(f"stop_hook_retries:{metrics['stop_hook_retries']}")
    if edit_failed > 0:
        signals.append(f"edit_failures:{edit_failed}/{edit_calls}")
    if metrics["edit_fuzzy_hits"] > 0:
        signals.append(f"fuzzy_edits:{metrics['edit_fuzzy_hits']}")
    if metrics["kv_cache_hit_rate_pct"] is not None and metrics["kv_cache_hit_rate_pct"] < 50.0:
        signals.append(f"low_kv_cache:{metrics['kv_cache_hit_rate_pct']:.1f}%")

    if grade == "resolved":
        return "resolved", signals
    if grade == "infra_failure" or status == "RECOVERY_REQUIRED" or stop_reason in INFRA_ERRORS:
        signals.append(f"stop:{stop_reason}")
        return "infra_or_export_failure", signals
    if status == "BUDGET_EXCEEDED":
        signals.append(f"stop:{stop_reason}")
        if edit_succeeded == 0:
            return "budget_exhausted_before_edit", signals
        return "budget_exhausted_after_edit", signals
    if status == "FAILED":
        signals.append(f"stop:{stop_reason}")
        return "runtime_failure", signals
    if status == "CANCELLED":
        return "cancelled", signals
    if edit_succeeded == 0:
        signals.append("zero_edits")
        return "no_patch_submitted", signals
    if post_edit_verifications == 0:
        signals.append("no_post_edit_command")
        return "unverified_edit", signals
    if last_verify_ok is False:
        signals.append("last_verification_failed")
        return "failed_verification", signals
    if grade == "unresolved":
        if edit_failed >= 2 or (edit_calls > 0 and edit_failed / edit_calls >= 0.4):
            return "edit_friction_unresolved", signals
        if last_verify_ok is True:
            signals.append("local_check_passed_grader_failed")
            return "incorrect_fix_passed_local_checks", signals
        return "unresolved_other", signals
    return "completed_ungraded", signals


def analyze_run(
    db_path: Path,
    run_id: str,
    *,
    label: str | None = None,
    grade: str | None = None,
) -> dict[str, Any]:
    """Read one run's durable SQLite history and compute telemetry + failure attribution."""
    with closing(SQLiteStore.read_only(db_path)) as store:
        run = store.read_run(run_id)
        events = store.events(run_id)
        attempts = store.attempts(run_id)
        messages = store.messages(run_id)
        usages = store.usages(run_id)

    provider_usages = [u for u in usages if u.source == "provider"]
    in_tokens = sum(u.input_tokens or 0 for u in provider_usages)
    cached_tokens = sum(u.cached_input_tokens or 0 for u in provider_usages)
    out_tokens = sum(u.output_tokens or 0 for u in provider_usages)
    cache_miss_tokens = max(0, in_tokens - cached_tokens)
    hit_rate = round(100.0 * cached_tokens / in_tokens, 2) if in_tokens > 0 else None

    tool_counts: Counter[str] = Counter()
    edit_error_codes: Counter[str] = Counter()
    tool_error_codes: Counter[str] = Counter()
    edit_succeeded = 0
    edit_failed = 0
    edit_fuzzy_hits = 0
    convergence_nudges = 0
    last_edit_index = -1

    for idx, attempt in enumerate(attempts):
        name = attempt.action.tool_name
        tool_counts[name] += 1
        result = attempt.result
        if result is not None:
            rb = result.data.get("run_budget")
            if isinstance(rb, dict) and "convergence_guidance" in rb:
                convergence_nudges += 1
            if result.error is not None:
                tool_error_codes[result.error.code] += 1
                if name in EDIT_TOOLS:
                    edit_error_codes[result.error.code] += 1
            match_mode = result.data.get("match_mode")
            if name == "edit_file" and match_mode in {"whitespace_normalized", "indent_adjusted"}:
                edit_fuzzy_hits += 1
        if name in EDIT_TOOLS:
            if attempt.status == "SUCCEEDED":
                edit_succeeded += 1
                last_edit_index = idx
            elif attempt.status in {"FAILED", "DENIED"}:
                edit_failed += 1

    post_edit_commands = (
        [
            a
            for a in attempts[last_edit_index + 1 :]
            if a.action.tool_name == "run_command" and a.status in {"SUCCEEDED", "FAILED"}
        ]
        if last_edit_index >= 0
        else []
    )
    last_verify_ok: bool | None = None
    if post_edit_commands:
        last_cmd = post_edit_commands[-1]
        last_verify_ok = last_cmd.status == "SUCCEEDED" and (
            last_cmd.result is None or last_cmd.result.exit_code in (None, 0)
        )

    event_counts = Counter(e.kind for e in events)
    explicit_parallel = event_counts.get("tool.parallel_batch", 0)
    inferred_parallel = sum(
        1
        for m in messages
        if m.role == "assistant" and sum(1 for c in m.tool_calls if c.tool_name in READ_TOOLS) >= 2
    )
    pre_tool_blocks = sum(
        1
        for e in events
        if e.kind == "hook.pre_tool"
        and e.payload.get("decision") in {"block", "deny", "blocked", "denied"}
    )
    read_calls = sum(count for name, count in tool_counts.items() if name in READ_TOOLS)
    edit_calls = sum(count for name, count in tool_counts.items() if name in EDIT_TOOLS)
    command_calls = tool_counts.get("run_command", 0)
    total_attempts = len(attempts)
    read_ratio = round(100.0 * read_calls / total_attempts, 1) if total_attempts > 0 else 0.0
    stop_reason = run.error.code if run.error is not None else run.status.value

    row: dict[str, Any] = {
        "label": label or run_id,
        "run_id": run_id,
        "status": run.status.value,
        "stop_reason": stop_reason,
        "grade": grade,
        "model_turns": run.model_turns,
        "tool_calls": run.tool_calls,
        "active_seconds": round(run.active_seconds_elapsed, 2),
        "input_tokens": in_tokens,
        "cached_input_tokens": cached_tokens,
        "cache_miss_tokens": cache_miss_tokens,
        "output_tokens": out_tokens,
        "total_tokens": in_tokens + out_tokens,
        "kv_cache_hit_rate_pct": hit_rate,
        "compactions": event_counts.get("context.compacted", 0),
        "observation_masks": event_counts.get("context.observation_masked", 0),
        "convergence_nudges": convergence_nudges,
        "parallel_read_batches": explicit_parallel or inferred_parallel,
        "read_calls": read_calls,
        "read_ratio_pct": read_ratio,
        "edit_calls": edit_calls,
        "edit_succeeded": edit_succeeded,
        "edit_failed": edit_failed,
        "edit_fuzzy_hits": edit_fuzzy_hits,
        "command_calls": command_calls,
        "post_edit_verifications": len(post_edit_commands),
        "last_post_edit_verification_ok": last_verify_ok,
        "post_tool_hooks": event_counts.get("hook.post_tool", 0),
        "pre_tool_blocks": pre_tool_blocks,
        "stop_hook_retries": event_counts.get("hook.stop", 0),
        "plan_updates": event_counts.get("plan.updated", 0),
        "repo_map_calls": tool_counts.get("repo_map", 0),
        "diagnostics_calls": tool_counts.get("diagnostics", 0),
        "subagent_delegations": tool_counts.get("delegate_task", 0)
        + tool_counts.get("investigate", 0),
        "mcp_calls": sum(c for n, c in tool_counts.items() if n.startswith("mcp__")),
        "tool_counts": dict(sorted(tool_counts.items())),
        "edit_error_codes": dict(sorted(edit_error_codes.items())),
        "tool_error_codes": dict(sorted(tool_error_codes.items())),
    }
    attribution, signals = classify_trajectory(row)
    row["attribution"] = attribution
    row["signals"] = signals
    return row


def _list_agent_runs(db_path: Path) -> list[str]:
    with closing(SQLiteStore.read_only(db_path)) as store:
        rows = store.db.execute(
            "SELECT run_id FROM runs ORDER BY created_at ASC, run_id ASC"
        ).fetchall()
        run_ids: list[str] = []
        for (rid,) in rows:
            run = store.read_run(rid)
            if run.purpose == "agent":
                run_ids.append(rid)
        return run_ids


def analyze_state_dir(state_dir: Path, *, run_id: str | None = None) -> list[dict[str, Any]]:
    """Analyze one or all agent runs stored in a harness state directory."""
    db_path = state_dir / "state.sqlite3"
    if not db_path.is_file():
        raise FileNotFoundError(f"State database not found: {db_path}")
    ids = [run_id] if run_id is not None else _list_agent_runs(db_path)
    return [analyze_run(db_path, rid) for rid in ids]


def _load_grade_map(arm_dir: Path, *, summary_path: Path | None, grade_key: str) -> dict[str, str]:
    candidates: list[Path] = []
    if summary_path is not None:
        candidates.append(summary_path)
    else:
        # Auto-discover summary-<arm_name>.json next to runs/<arm_name>
        parent = arm_dir.parent
        if parent.name == "runs":
            candidates.append(parent.parent / f"summary-{arm_dir.name}.json")
        candidates.append(arm_dir / "summary.json")
    for path in candidates:
        if not path.is_file():
            continue
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            continue
        grades: dict[str, str] = {}
        for iid, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            bucket = entry.get(grade_key)
            if isinstance(bucket, dict) and isinstance(bucket.get("result"), str):
                grades[iid] = bucket["result"]
            elif isinstance(entry.get("result"), str):
                grades[iid] = entry["result"]
        if grades:
            return grades
    return {}


def _detect_run_id(case_dir: Path, db_path: Path) -> str | None:
    jsonl = case_dir / "result.jsonl"
    if jsonl.is_file():
        for line in reversed(jsonl.read_bytes().splitlines()):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and isinstance(obj.get("run"), dict):
                rid = obj["run"].get("run_id")
                if isinstance(rid, str):
                    return rid
    attempt = case_dir / "attempt.json"
    if attempt.is_file():
        data = json.loads(attempt.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            rid = data.get("run_id")
            if isinstance(rid, str):
                return rid
    run_ids = _list_agent_runs(db_path)
    return run_ids[-1] if run_ids else None


def analyze_arm_dir(
    arm_dir: Path,
    *,
    summary_path: Path | None = None,
    grade_key: str = "raw",
) -> list[dict[str, Any]]:
    """Analyze every instance subdirectory inside a SWE-bench arm directory."""
    if not arm_dir.is_dir():
        raise FileNotFoundError(f"Arm directory not found: {arm_dir}")
    grades = _load_grade_map(arm_dir, summary_path=summary_path, grade_key=grade_key)
    rows: list[dict[str, Any]] = []
    for case_dir in sorted(arm_dir.iterdir()):
        if not case_dir.is_dir():
            continue
        db_path = case_dir / "state" / "state.sqlite3"
        if not db_path.is_file():
            continue
        rid = _detect_run_id(case_dir, db_path)
        if rid is None:
            continue
        rows.append(analyze_run(db_path, rid, label=case_dir.name, grade=grades.get(case_dir.name)))
    return rows


def aggregate_report(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute cross-run summary statistics and failure taxonomy counts."""
    total_in = sum(r["input_tokens"] for r in rows)
    total_cached = sum(r["cached_input_tokens"] for r in rows)
    total_miss = sum(r["cache_miss_tokens"] for r in rows)
    total_out = sum(r["output_tokens"] for r in rows)
    total_edits = sum(r["edit_calls"] for r in rows)
    total_edit_fails = sum(r["edit_failed"] for r in rows)
    taxonomy = Counter(r["attribution"] for r in rows)
    error_codes: Counter[str] = Counter()
    for r in rows:
        error_codes.update(r["tool_error_codes"])
    graded = [r for r in rows if r["grade"] is not None]
    resolved = sum(1 for r in graded if r["grade"] == "resolved")
    count = len(rows)
    return {
        "summary": {
            "runs": count,
            "graded_runs": len(graded),
            "resolved": resolved,
            "resolve_rate_pct": round(100.0 * resolved / len(graded), 1) if graded else None,
            "avg_model_turns": round(sum(r["model_turns"] for r in rows) / count, 2)
            if count
            else 0.0,
            "avg_tool_calls": round(sum(r["tool_calls"] for r in rows) / count, 2)
            if count
            else 0.0,
            "total_input_tokens": total_in,
            "total_cached_input_tokens": total_cached,
            "total_cache_miss_tokens": total_miss,
            "total_output_tokens": total_out,
            "total_tokens": total_in + total_out,
            "kv_cache_hit_rate_pct": round(100.0 * total_cached / total_in, 2)
            if total_in > 0
            else None,
            "total_compactions": sum(r["compactions"] for r in rows),
            "total_parallel_read_batches": sum(r["parallel_read_batches"] for r in rows),
            "total_edit_calls": total_edits,
            "total_edit_failures": total_edit_fails,
            "edit_failure_rate_pct": round(100.0 * total_edit_fails / total_edits, 1)
            if total_edits > 0
            else 0.0,
            "total_fuzzy_edits": sum(r["edit_fuzzy_hits"] for r in rows),
            "taxonomy": dict(sorted(taxonomy.items(), key=lambda kv: (-kv[1], kv[0]))),
            "top_tool_errors": dict(error_codes.most_common(10)),
        },
        "runs": rows,
    }


def render_table(report: dict[str, Any]) -> str:
    """Render a compact ASCII/UTF-8 terminal table + failure taxonomy summary."""
    rows = report["runs"]
    summary = report["summary"]
    header = (
        f"{'label':28s} {'stop':16s} {'req':>3s} {'tools':>5s} {'tok':>8s} "
        f"{'hit%':>5s} {'par':>3s} {'ed_ok/all':>9s} {'ver':>3s} {'grade':>10s}  attribution"
    )
    lines = [header, "-" * len(header)]
    for r in rows:
        pct = r["kv_cache_hit_rate_pct"]
        hit = f"{pct:5.1f}" if pct is not None else "    -"
        edits = f"{r['edit_succeeded']}/{r['edit_calls']}"
        grade = r["grade"] or "-"
        ver = (
            "ok"
            if r["last_post_edit_verification_ok"] is True
            else "err"
            if r["last_post_edit_verification_ok"] is False
            else "-"
        )
        lines.append(
            f"{r['label'][:28]:28s} {r['stop_reason'][:16]:16s} {r['model_turns']:3d} "
            f"{r['tool_calls']:5d} {r['total_tokens']:8d} {hit} "
            f"{r['parallel_read_batches']:3d} {edits:>9s} {ver:>3s} {grade:>10s}  "
            f"{r['attribution']}"
        )
    lines.append("-" * len(header))
    hit_all = (
        f"{summary['kv_cache_hit_rate_pct']:.2f}%"
        if summary["kv_cache_hit_rate_pct"] is not None
        else "n/a"
    )
    resolved_str = f"{summary['resolved']}/{summary['graded_runs']}"
    lines.append(
        f"Summary: runs={summary['runs']}, resolved={resolved_str}, "
        f"tokens={summary['total_tokens']} (cache_miss={summary['total_cache_miss_tokens']}, "
        f"kv_hit={hit_all}), parallel_batches={summary['total_parallel_read_batches']}, "
        f"edit_fail_rate={summary['edit_failure_rate_pct']}%"
    )
    lines.append("Failure taxonomy: " + json.dumps(summary["taxonomy"], ensure_ascii=False))
    if summary["top_tool_errors"]:
        top_err = json.dumps(summary["top_tool_errors"], ensure_ascii=False)
        lines.append(f"Top tool errors: {top_err}")
    return "\n".join(lines)


def render_markdown(report: dict[str, Any]) -> str:
    """Render a GitHub-flavored Markdown report suitable for docs or evaluation notes."""
    rows = report["runs"]
    summary = report["summary"]
    lines = [
        "| Run | Stop | Turns | Tools | Tokens | KV Hit % | Parallel "
        "| Edits (OK/All) | Post-Edit Check | Grade | Attribution |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |",
    ]
    for r in rows:
        pct = r["kv_cache_hit_rate_pct"]
        hit = f"{pct:.1f}%" if pct is not None else "-"
        ver = (
            "PASS"
            if r["last_post_edit_verification_ok"] is True
            else "FAIL"
            if r["last_post_edit_verification_ok"] is False
            else "-"
        )
        lines.append(
            f"| `{r['label']}` | `{r['stop_reason']}` | {r['model_turns']} | {r['tool_calls']} | "
            f"{r['total_tokens']:,} | {hit} | {r['parallel_read_batches']} | "
            f"{r['edit_succeeded']}/{r['edit_calls']} | {ver} | `{r['grade'] or '-'}` | "
            f"`{r['attribution']}` |"
        )
    lines.append("")
    lines.append("### Aggregate Metrics & Failure Taxonomy")
    lines.append("")
    hit_all = (
        f"{summary['kv_cache_hit_rate_pct']:.2f}%"
        if summary["kv_cache_hit_rate_pct"] is not None
        else "n/a"
    )
    resolved_str = f"{summary['resolved']}/{summary['graded_runs']}"
    lines.append(f"- **Runs**: {summary['runs']} (Resolved: **{resolved_str}**)")
    lines.append(
        f"- **Tokens**: {summary['total_tokens']:,} total · "
        f"{summary['total_cache_miss_tokens']:,} cache-miss · **{hit_all}** KV cache hit rate"
    )
    lines.append(
        f"- **Execution**: avg {summary['avg_model_turns']} turns · "
        f"{summary['total_parallel_read_batches']} parallel read batches · "
        f"edit failure rate {summary['edit_failure_rate_pct']}% "
        f"(fuzzy hits: {summary['total_fuzzy_edits']})"
    )
    lines.append(
        "- **Taxonomy**: " + ", ".join(f"`{k}`: {v}" for k, v in summary["taxonomy"].items())
    )
    if summary["top_tool_errors"]:
        lines.append(
            "- **Top Tool Errors**: "
            + ", ".join(f"`{k}`: {v}" for k, v in summary["top_tool_errors"].items())
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--state-dir", type=Path, help="Standalone harness state directory")
    target.add_argument("--arm-dir", type=Path, help="SWE-bench arm runs directory")
    parser.add_argument("--run-id", help="Optional single run_id inside --state-dir")
    parser.add_argument(
        "--summary-json", type=Path, help="Optional grade summary JSON for --arm-dir"
    )
    parser.add_argument(
        "--grade-key",
        choices=("raw", "filtered"),
        default="raw",
        help="Grade bucket inside summary JSON (default: raw)",
    )
    parser.add_argument(
        "--format",
        choices=("table", "markdown", "json"),
        default="table",
        help="Output format (default: table)",
    )
    parser.add_argument("--out", type=Path, help="Optional file path to write the report")
    args = parser.parse_args(argv)

    rows = (
        analyze_state_dir(args.state_dir, run_id=args.run_id)
        if args.state_dir is not None
        else analyze_arm_dir(args.arm_dir, summary_path=args.summary_json, grade_key=args.grade_key)
    )
    report = aggregate_report(rows)
    if args.format == "json":
        rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    elif args.format == "markdown":
        rendered = render_markdown(report) + "\n"
    else:
        rendered = render_table(report) + "\n"

    if args.out is not None:
        args.out.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
