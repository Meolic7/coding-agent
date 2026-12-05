"""Equal-query lookup control. Locations are scoring labels, never part of a query."""

import argparse
import json
import subprocess
from pathlib import Path

from cases import CASES

from coding_harness.contracts.types import ExecutionRequest, new_id
from coding_harness.runtime.symbol_search_worker import symbol_command
from coding_harness.tools.schema import normalize

# Only executable call sites count. Imports or definitions are useful context, not a hit.
LABELS = {
    "same_name": {
        "parcel/web/view.py": [4],
        "parcel/workers/batch.py": [4],
    },
    "alias": {
        "relay/ingress.py": [4],
        "relay/jobs/retry.py": [4],
        "relay/persistence.py": [4],
    },
    "cross_file": {
        "ledger/services/quote.py": [4],
        "ledger/batch.py": [4],
        "ledger/routes/cart.py": [4],
        "ledger/routes/preview.py": [4],
    },
}
DECOY = {
    "same_name": "parcel/invoices/export.py",
    "alias": "relay/display.py",
    "cross_file": "ledger/metrics.py",
}

DRIVER = """
import json,sys,subprocess,tarfile
with tarfile.open('/source.tar') as archive:
    archive.extractall('/workspace',filter='data')
answers=[]
for command, request in json.load(sys.stdin):
    p=subprocess.run(command,input=request,text=True,capture_output=True,check=True,timeout=30)
    answers.append(json.loads(p.stdout))
print(json.dumps(answers))
"""


def main(root):
    plan = json.loads((root / "plan.json").read_bytes())
    report = {}
    for key, case in CASES.items():
        report[key] = {}
        symbols = [case.target]
        if key == "cross_file":
            symbols.append("ledger.services.quote.quote")
        expected = {(path, n) for path, lines in LABELS[key].items() for n in lines}
        for arm in ("text", "symbols"):
            jobs = []
            for symbol in symbols:
                args = (
                    {"query": symbol, "mode": "references"}
                    if arm == "symbols"
                    else {"query": symbol.rsplit(".", 1)[1]}
                )
                action = normalize("search", args)
                req = ExecutionRequest(
                    run_id=new_id("run"),
                    attempt_id=new_id("attempt"),
                    tool_call_id=new_id("call"),
                    action=action,
                )
                worker = (
                    symbol_command()
                    if arm == "symbols"
                    else ["python", "-I", "-m", "coding_harness.runtime.sandbox_worker"]
                )
                jobs.append((worker, req.model_dump_json()))
            archive = (root / (key + ".tar")).resolve()
            cmd = [
                "docker",
                "run",
                "--rm",
                "-i",
                "--pull=never",
                "--network=none",
                "--read-only",
                "--user=10001:10001",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--tmpfs",
                "/workspace:rw,uid=10001,gid=10001,mode=0700,size=16m",
                "--workdir=/workspace",
                "--mount",
                f"type=bind,src={archive},dst=/source.tar,readonly",
                "--entrypoint",
                "/usr/local/bin/python",
                plan["image"],
                "-I",
                "-c",
                DRIVER,
            ]
            answers = json.loads(
                subprocess.check_output(cmd, input=json.dumps(jobs).encode(), timeout=60)
            )
            assert all(a["status"] == "succeeded" and not a["truncated"] for a in answers)
            hits = {(m["path"], m["line"]) for a in answers for m in a["data"]["matches"]}
            report[key][arm] = dict(
                queries=len(jobs),
                found=len(hits & expected),
                total=len(expected),
                missed=sorted(expected - hits),
                unrelated_file_hit=any(p == DECOY[key] for p, _ in hits),
            )
    (root / "lookup.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    main(parser.parse_args().root.resolve())
