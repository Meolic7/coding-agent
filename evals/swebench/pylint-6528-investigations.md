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

## Follow-up with two investigators explicitly requested

Reconstructing the optional run's first request with the six advertised tools, including `investigate`, reproduced its recorded SHA-256. The request left tool selection to DeepSeek. Its first six calls were one directory listing, three searches and two file reads. The ledger recorded zero attempted delegations.

For the follow-up, we prepended the following instruction and two LF characters to the original task. The solver received a fresh workspace and session, the same model settings, and the same shared limits. The comparison reuses the preceding single-agent run.

> 本次评测要求：首先调用一次 investigate，在同一个调用的 questions 数组中给出两个不同、可独立调查的问题，让两名只读助手并行调查。请自行决定如何分工。收到两份调查结果后，由主 agent 负责修改代码和验证。

The main agent's first tool call dispatched both questions together. The two investigations overlapped for 39.5 seconds, measured from their first model requests through their completion events. Each investigator made five model requests and eight successful read-only tool calls.

| Investigator's question | Evidence returned to the main agent | Charged tokens |
| --- | --- | ---: |
| How does recursive file discovery apply the ignore settings? | Read `pylint/lint/pylinter.py` and `pylint/lint/expand_modules.py`. The final model request returned `MODEL_STOP_LENGTH` at its 2,048-token output limit. The harness returned excerpts of the collected evidence. | 29,301 |
| Where do the matching utilities live, and how does non-recursive discovery use them? | Searched for candidate helpers and read `pylint/utils/utils.py`. Returned a report distinguishing search results from questions still open. | 17,916 |

| Metric | Earlier single agent | Two investigators requested |
| --- | ---: | ---: |
| Official SWE-bench result | Empty patch, 0/1 resolved | Resolved, 1/1 |
| Issue tests / regression tests | Grader skipped empty patch | 4/4 and 171/171 |
| Main / investigator model requests | 31 / 0 | 19 / 10 |
| Main / investigator tool calls | 45 / 0 | 21 / 16 |
| First successful edit | None | Main turn 13, 285.6 s from run start |
| Provider-confirmed tokens | 853,245 | 216,571 across 23 requests |
| Requests without usage / tokens held for them | 0 / 0 | 6 / 599,034 |
| Ledger occupancy / unused budget | 853,245 / 146,755 | 815,605 / 184,395 |
| Solver wall time, including workspace preparation | 161.74 s | 382.31 s |
| Exported patch size | 0 bytes | 4,114 bytes |

The main agent received both investigation results and made the two successful edits to `pylint/lint/expand_modules.py` and `pylint/lint/pylinter.py`. Six main-agent requests timed out, including the last three. The harness stopped with `MODEL_REQUEST_TIMEOUT` and exported the patch. Accounting retained the reservations for all six requests because the provider returned no usage. The actual total token use and the corresponding cost difference remain unknown. The measured time from run start to the first model request was 35.7 s for the baseline and 102.2 s for this run.

The official grader evaluated the exact exported patch and recorded four passing issue tests and 171 passing regressions. The earlier optional run also solved this instance with zero investigators. These three runs demonstrate that the delegated workflow can produce a passing patch, while leaving its average effect on success rate open.

The run ID is `run_096da926d49447c5911fd17b988a8d53`. The local artifacts are in `swebench-results/pylint-two-investigators-14`. The task SHA-256 is `6d8bbe16bdf696dcd2332e674fba53d9d0f4254280a0a824a35bee782210a43a` and the patch SHA-256 is `b25055f57ca81e6ef508553c28bb010f8e72815ffb01b296696137588850e903`. The workspace manifest and saved effective configuration matched the earlier optional run.

## Repeat with configurable transport timeouts

One fresh DeepSeek run used the same explicit two-investigator instruction, source manifest, solver and grader images, and shared 1,000,000-token limit. The connection timeout was 30 seconds, the read inactivity timeout was 90 seconds, and the overall request deadline was 180 seconds. The benchmark runner also checked the authorized ceiling against potential exposure from missing receipts. All requests returned complete usage, so that check added no charge.

| Metric | Result |
| --- | ---: |
| Official result | Resolved, 4/4 issue tests and 171/171 regressions |
| Main / investigator model requests | 28 / 10 |
| Main / investigator tool calls | 63 / 16 |
| Confirmed input / output tokens | 852,970 / 22,161 |
| Confirmed total / remaining budget | 875,131 / 124,869 |
| HTTP timeouts / missing usage receipts | 0 / 0 |
| Final in-flight reservations / unconfirmed token occupancy | 0 / 0 |
| First edit / solver wall time | Main turn 19 at 334.5 s / 495.87 s |

The first delegation launched both investigators. One returned a report and one hit its output limit during synthesis. The main agent edited `pylint/lint/expand_modules.py` and `pylint/lint/pylinter.py`. The desktop trace contained six transport milestones for each of the 38 requests, including all ten investigator requests. Controlled timeout tests separately exercised connection, response headers, first stream data and subsequent stream data, plus settlement across repeated failures with no receipts.

The solver stopped with `MODEL_TOKEN_BUDGET` before sending its next request. The estimated input was 31,395 tokens and the conservative wire-size reservation was 153,164, above the remaining 124,869. The grader applied the exported 4,052-byte patch and passed all 175 tests. The preceding two-investigator run also passed, with six timeouts and 599,034 tokens held on missing receipts. Comparing these two runs cannot establish what caused those historical timeouts.

Run `run_7a1cecef2a1545efadd86cf4492dea46` is stored in `swebench-results/pylint-timeouts-15`. The exported patch, prediction, and grader's copy all have SHA-256 `6a456119d1d738baf4f71cf1a5d34b333cb27ae3931f7ae575212c9df7cee235`.

## Workspace context in the main and investigator prompts

One fresh run at harness commit `ea710c7` used prompt v6. The preceding v5 run
is the historical comparator. Both used the same task bytes, forced two-investigator
instruction, source manifest, solver and official grader images, model ID, high reasoning
effort, transport settings, and one-million-token shared budget. Both dispatched two helpers.
The only change to the benchmark TOML was the prompt version.

| Metric | v5 | v6 |
| --- | ---: | ---: |
| Official result | Resolved | Unresolved |
| Issue tests / regression tests passed | 4/4 and 171/171 | 2/4 and 167/171 |
| Main-agent tool attempts before its first successful edit | 44 | 30 |
| Confirmed tokens through that edit, including helpers | 544,696 | 472,510 |
| First edit, main model turn / seconds since run start | 19 / 334.5 | 22 / 163.2 |
| Model requests, main / helpers | 28 / 10 | 33 / 7 |
| Tool calls, main / helpers | 63 / 16 | 44 / 16 |
| Confirmed tokens / missing usage receipts | 875,131 / 0 | 861,380 / 0 |
| Solver wall seconds, excluding grading | 495.87 | 255.50 |

The first-edit metric counts earlier main-agent attempts including failed and denied ones.
The token subtotal includes receipts settled by the time the first successful `edit_file`
finished. Both edits first touched `pylint/lint/expand_modules.py`. The v5 trace includes
a failed `git status --short`. The v6 trace has no Git status probe, but it still inspected
Python installations and dependencies, including via `python -m pip list`.

The v6 candidate changed two source files. It added three required parameters to
`_discover_files()` and updated the call inside `PyLinter.check()`. Six scored cases
called the method with the original single argument and raised the same `TypeError`.
The official grader applied the exact exported patch and recorded no infrastructure failure.
The solver stopped before another model request because its conservative input reservation
of 141,016 tokens exceeded the remaining 138,620. These two attempts show lower tool use
and elapsed time in the v6 run alongside a worse grading result. More independent tasks
and repetitions would be needed to estimate the effect of the environment text.

Run `run_ff0db3776d4049c288061cf5b26f22b8` is stored in `swebench-results/pylint-workspace-16`.
The 4,731-byte export, submitted prediction, and grader patch share SHA-256
`a86fe724ec0370c22dab2dd791943a6e4c937a12de0ce0512b92cbe9cb198994`.

## Repeat with Bash pipefail enabled

One fresh run at `f7d4358` used the preceding v6 run's exact task and model
configuration, public source manifest, solver and grader images, and shared
1,000,000-token ceiling. Both investigators ran. Each reached its output limit
during synthesis and returned partial evidence to the main agent.

| Metric | Previous v6 run | With pipefail |
| --- | ---: | ---: |
| Official SWE-bench result | Unresolved | Resolved |
| Issue tests passed | 2/4 | 4/4 |
| Regression tests passed | 167/171 | 171/171 |
| Model requests, main / helpers | 33 / 7 | 30 / 10 |
| Confirmed tokens, including helpers | 861,380 | 856,103 |
| Solver wall seconds, excluding grading | 255.50 | 175.26 |

Main turns 22 and 23 edited the two source files. This patch made
`_discover_files` an instance method that reads the ignore settings from
`self.config`, preserving the single-argument call on a linter instance.
On turn 24, 13 visible tests passed. On turn 25, a targeted pytest command
exited with code 4 during collection because `py._path` could not be imported.
The reconstructed turn-26 request matched its recorded hash and included both
the exit code and the import error. The agent inspected the Python environment,
retried the CLI reproduction, then searched and read configuration code through
turn 30. It made no further edits. The next request needed an input reservation
of 146,292 tokens against 143,897 remaining.

The previous run piped pytest into `tail` and recorded exit 0 on a collection
error. This run invoked pytest directly both times. The passing patch already
existed when pytest failed, so this comparison does not isolate the effect of
pipefail on the solve. The official grader applied the exported patch and passed
all 175 scored tests. Two TOML configuration tests outside the scoring lists
failed in both grader logs.

Run `run_413952b9315849efb538073872f96a93` is under
`swebench-results/pylint-pipefail-17`. The 4,714-byte export, prediction and
grader patch share SHA-256
`2340e775ba5514b3343c55fc8391527a952e7c1914b7093988878dd48025680a`.
