"""One isolated, budgeted harness trial. Launched by run.py with a frozen source tree."""

import hashlib
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path


def main(root: Path, case: str, arm: str, repeat: str) -> None:
    bench = Path(__file__).resolve().parent
    sys.path.insert(0, str(root / "implementations" / arm))
    from coding_harness.cli.main import app
    from coding_harness.contracts.errors import HarnessError
    from coding_harness.contracts.types import ErrorInfo
    from coding_harness.models import openai_compatible
    from coding_harness.runtime.docker_workspace import DockerWorkspace
    from coding_harness.state.sqlite import SQLiteStore

    sys.path.insert(0, str(bench.parent / "swebench"))
    from first_change import observe_first_change

    plan = json.loads((root / "plan.json").read_bytes())
    settings = plan["cases"][case]
    slot = root / "runs" / case / repeat / arm
    assert not (slot / "state").exists()
    assert os.environ["HARNESS_DEEPSEEK_BASE_URL"] == "https://api.deepseek.com"
    assert os.environ["HARNESS_DEEPSEEK_MODEL"] == "deepseek-flash"
    original_import = DockerWorkspace._import_snapshot

    async def import_checked(self, request, snapshot, manifest):
        if manifest != settings["source"]:
            raise ValueError("Source manifest changed")
        return await original_import(self, request, snapshot, manifest)

    DockerWorkspace._import_snapshot = import_checked
    observe_first_change(slot / "changes.jsonl", plan["image"])
    start = SQLiteStore.start_model

    def guarded(self, run_id, turn_id, reservation=None, **kwargs):
        if reservation:
            exposure = sum(
                r.accounted_tokens
                if r.usage
                and r.usage.source == "provider"
                and None not in (r.usage.input_tokens, r.usage.output_tokens)
                else max(r.accounted_tokens, r.reservation.tokens)
                for r in self.model_requests(run_id)
            )
            if exposure + reservation.tokens > plan["budget"]:
                raise HarnessError(
                    ErrorInfo(
                        code="MODEL_TOKEN_BUDGET",
                        layer="budget",
                        message="Trial ceiling including outstanding exposure",
                    )
                )
        return start(self, run_id, turn_id, reservation, **kwargs)

    SQLiteStore.start_model = guarded
    parse = openai_compatible.parse_usage

    def receipt(value):
        usage = parse(value)
        data = {
            k: value[k]
            for k in (
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "prompt_cache_hit_tokens",
                "prompt_cache_miss_tokens",
            )
            if k in value
        }
        with (slot / "receipts.jsonl").open("a", encoding="utf8") as f:
            print(json.dumps(data), file=f)
        return usage

    openai_compatible.parse_usage = receipt
    cfg = root / "model.toml"
    assert hashlib.sha256(cfg.read_bytes()).hexdigest() == plan["config"]
    with (slot / "result.jsonl").open("x", encoding="utf8", buffering=1) as f, redirect_stdout(f):
        app(
            args=[
                "--state-dir",
                str(slot / "state"),
                "--config",
                str(cfg),
                "run",
                "--project",
                str(root / "inputs" / case),
                "--task",
                settings["task"],
                "--image",
                plan["image"],
                "--deepseek-effort",
                "off",
                "--max-total-tokens",
                str(plan["budget"]),
                "--max-model-turns",
                str(plan["turns"]),
                "--max-tool-calls",
                "10000",
                "--announce-run",
                "--json",
            ]
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), *sys.argv[2:])
