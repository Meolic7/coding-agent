"""Read the sealed trials and compare actual tool rounds, caller coverage and provider receipts."""

import argparse
import hashlib
import json
import statistics
from collections import Counter
from decimal import Decimal
from pathlib import Path

from cases import CASES

from coding_harness.runtime.run_setup import tool_schema_hash


def records(path):
    return [json.loads(line) for line in path.read_bytes().splitlines() if line.strip()]


def trial(slot, plan):
    case, repeat, arm = slot.parts[-3:]
    grade = json.loads((slot / "grade.json").read_bytes())
    run = next(r for r in records(slot / "result.jsonl") if r.get("run"))
    trace = run["run"]
    assert trace["task_text"] == plan["cases"][case]["task"]
    setup = json.loads((slot / "state" / trace["run_id"] / "run-setup.json").read_bytes())
    assert setup["image_id"] == plan["image"]
    assert setup["tool_schema_hash"] == tool_schema_hash(symbol_search=(arm == "symbols"))
    patch = (run.get("artifacts") or {}).get("patch")
    assert (
        hashlib.sha256(Path(patch).read_bytes() if patch else b"").hexdigest()
        == grade["patch_sha256"]
    )
    turns = {r["model_turn_id"]: i for i, r in enumerate(run["model_requests"], 1)}
    assert len(turns) == trace["model_turns"] <= plan["turns"]
    changes = slot / "changes.jsonl"
    first = (
        next((x["turn"] for x in records(changes) if x["paths"]), None)
        if changes.exists()
        else None
    )
    investigation = set()
    modes = []
    for msg in run["messages"]:
        for call in msg.get("tool_calls") or []:
            index = turns[call["model_turn_id"]]
            if call["tool_name"] in ("search", "list_files", "read_file"):
                investigation.add(index)
            if call["tool_name"] == "search":
                modes.append(call["arguments"].get("mode", "text"))
    receipts = records(slot / "receipts.jsonl")
    hit = sum(r["prompt_cache_hit_tokens"] for r in receipts)
    miss = sum(r["prompt_cache_miss_tokens"] for r in receipts)
    output = sum(r["completion_tokens"] for r in receipts)
    assert len(receipts) == len(turns)
    assert sum(r["total_tokens"] for r in receipts) == hit + miss + output <= plan["budget"]
    return dict(
        case=case,
        arm=arm,
        repeat=int(repeat),
        run_id=trace["run_id"],
        model_rounds=len(turns),
        first_change_round=first,
        investigation_rounds=len(investigation),
        investigation_rounds_before_change=sum(first is None or i < first for i in investigation),
        search_modes=modes,
        total_tokens=hit + miss + output,
        cache_hit=hit,
        cache_miss=miss,
        output=output,
        fee_cny=str((Decimal(".02") * hit + miss + 4 * output) / 1_000_000),
        **grade,
    )


def main(root, target):
    plan = json.loads((root / "plan.json").read_bytes())
    trials = [trial(p.parent, plan) for p in sorted(root.glob("runs/*/*/*/grade.json"))]
    assert len({(r["case"], r["arm"], r["repeat"]) for r in trials}) == 18 == len(trials)
    totals = {}
    for arm in ("text", "symbols"):
        group = [r for r in trials if r["arm"] == arm]
        totals[arm] = dict(
            passed=sum(r["passed"] for r in group),
            missed_callers=sum(len(r["failed_callers"]) for r in group),
            caller_checks=sum(len(CASES[r["case"]].callers) for r in group),
            model_rounds=sum(r["model_rounds"] for r in group),
            median_rounds=statistics.median(r["model_rounds"] for r in group),
            median_first_change=statistics.median(
                r["first_change_round"] for r in group if r["first_change_round"] is not None
            ),
            median_investigation_before_change=statistics.median(
                r["investigation_rounds_before_change"] for r in group
            ),
            search_modes=dict(Counter(m for r in group for m in r["search_modes"])),
            investigation_rounds_before_change=sum(
                r["investigation_rounds_before_change"] for r in group
            ),
            total_tokens=sum(r["total_tokens"] for r in group),
            fee_cny=str(sum(Decimal(r["fee_cny"]) for r in group)),
        )
    result = dict(
        plan=plan,
        totals=totals,
        lookup=json.loads((root / "lookup.json").read_bytes()),
        trials=trials,
    )
    target.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf8")
    print(json.dumps(totals, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    main(args.root.resolve(), args.target)
