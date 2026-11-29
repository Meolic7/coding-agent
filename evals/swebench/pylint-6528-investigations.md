# Optional investigators on SWE-bench Verified Pylint #6528

This paired run used the public instance `pylint-dev__pylint-6528`, "Pylint does not respect ignores in `--recursive=y` mode". The single-agent and investigator-enabled arms each received one fresh attempt. The model chose whether to delegate.

## Results

| Metric | Single agent | Investigators enabled |
| --- | ---: | ---: |
| Official result | Empty patch (0/1 resolved) | Resolved (1/1) |
| Issue / regression tests passed | Grader skipped empty patch | 4/4 and 171/171 |
| Investigators dispatched | 0 | 0 |
| Model requests / tool calls | 31 / 45 | 30 / 59 |
| First successful edit | None | Main turn 13, 94.5 s |
| Input tokens (including cached input) | 844,810 | 853,747 |
| Output tokens | 8,435 | 14,123 |
| Total / unused tokens | 853,245 / 146,755 | 867,870 / 132,130 |
| Solver wall time | 161.74 s | 207.73 s |
| Exported patch size | 0 bytes | 4,086 bytes |

Both runs ended with `MODEL_TOKEN_BUDGET` when the conservative input reservation for the next request exceeded the remaining balance. The harness exported the changes already made. The successful patch modified only `pylint/lint/expand_modules.py` and `pylint/lint/pylinter.py`. The full per-test grader report recorded zero failures. Solver wall time includes workspace preparation and export, and excludes official grading. The first edit is measured from the persisted `run.started` event.

The investigator-enabled model made all 30 requests itself. With one run per arm and zero dispatches, the effect of multiple investigators on accuracy, latency and token use remains unmeasured.

## Run conditions

- Both arms used `deepseek-flash` with high reasoning effort, system prompt v5, `evidence_summary`, `provider_usage` input estimation and `conservative_balance_guard = true`.
- Each arm had 1,000,000 cumulative tokens, 45 model turns, 90 tool calls and 900 active seconds. The per-request limits were 32,000 input tokens and 16,384 output tokens. All investigator requests and reads count against the same limits as the main agent.
- Each arm had its own session, state directory and network-isolated Linux workspace. The task text was the prefix `请在仓库中修复以下 issue，并提交可供测试的代码改动。`, two LF characters and the unmodified Verified problem statement. The task SHA-256 was `ba8a96b6c38213f72c0718f89a86afea9a14531134b80f4b55b01281d55d9730`. Reference fixes and grader tests were available only to the grader.
- The **solver** used base commit `273a8b25620467c1e5686aa8d2a1dbb8c02c78d0`, Docker image ID `sha256:7262188097cef32cb3bcd4767e6046cb5eb9277ee83dd5eb535213bec3a63c69` and the same 2,582-file snapshot in both arms (manifest `c4ecb7cda9258d5e490a755fc1ae82d265d8cc70364ff4ab3575f215b01b3835`). Windows ZIP extraction represented two functional-test symlinks under `tests/functional/s/symlink/_binding` as files containing their link targets.
- The **grader** used SWE-bench 5.0.2, the Windows [grader launcher](grade.py), and the official Pylint instance image `sha256:47e14a7e2b6d5f6d24ab4632ac11bd1493ab57030a8c6becdc3083c7574d0604`. Previously verified controls on this image passed 0/4 issue tests and 171/171 regressions for the original code, and 4/4 and 171/171 respectively for the reference fix.

To repeat the comparison, import the base snapshot twice and run the same public task with the settings above, using `parallel_investigation = false` and then `true` at the top level of the harness configuration. Export each complete patch as one SWE-bench prediction, including empty patches. Use the same instance and a different grader run ID for each prediction file.

The local artifact directory is `swebench-results/parallel-pylint-13`. It contains each arm's effective configuration, run ledger, exported prediction and grader result. The complete nonempty patch has SHA-256 `4d103e257d71d24f1fa8fac47d7cbb2e07ed292eee4415c335cdc9afcd822876`.
