# local10 development fixtures

All ten tasks, public code, grader tests and reference repairs were created and reviewed during
harness development. Every manifest declares DEVELOPMENT_REVIEWED. F07–F10 are not unseen holdouts.
This is a small local development set, not SWE-bench or evidence of general coding capability.

| ID | Task | Regression/structure evidence required |
| --- | --- | --- |
| F01 | Pagination page count | Empty/exact multiple; partial page and invalid size |
| F02 | Comma label parsing | Whitespace/Unicode; empty and simple input |
| F03 | Zero denominator validation | Exact exception contract; valid numeric results |
| F04 | Member record/consumer contract | Trimmed name and linked formatter; public record keys |
| F05 | Include archived option | Option forwarded through API; unchanged default/order |
| F06 | CLI status and channels | Invalid status/stderr; successful stdout/status |
| F07 | Configuration precedence | CLI/file/default order and None fallback; inputs unchanged |
| F08 | Exception resource leak | Close after empty/read errors; normal header behavior |
| F09 | Cache invalidation | Changed prefix recomputes; same pair reuses result |
| F10 | Shared normalization | Independent AST structure check plus Unicode behavior |

Each task has:

- agent_visible/: the only source tree an evaluated Agent may receive, including task.md and public tests.
- grader/: trusted tests, absent during the Agent run; node IDs are split into FAIL_TO_PASS/PASS_TO_PASS.
- reference/: proposed repaired source, never copied into an Agent or grader workspace.
- reference.patch: a byte-checked description of the proposed repair, never executed by the controller.
- manifest.json: source hashes, exact editable paths, fixed image ID, budgets and test references.

Status: **STRUCTURE_VALID_NOT_EXECUTED**. The original, reference and empty candidates have not been
tested in real grading containers. No task pass or model score is claimed. The recorded image ID is
an actually built worker image, not a placeholder; Docker resource enforcement remains a separate
required preflight. Static inspection does not verify container capabilities or dependency behavior.

Run only static inspection on the controller:

```sh
uv run harness eval inspect-fixtures --fixtures /ABSOLUTE/PATH/evals/local10 --json
```

This reads bytes, parses Python syntax and verifies selectors/patches without importing task code.
It creates temporary controlled snapshots for inventory comparison, then removes them. Actual
original-failure/reference-success checks must use isolated fresh grading volumes and trusted tests.
The implemented runtime entry is:

```sh
uv run harness --state-dir /CONTROL/grading eval validate-fixtures \
  --fixtures /ABSOLUTE/PATH/evals/local10 --suite local10 --json
```

It plans three separate jobs per fixture and stops on infrastructure failures or cancellation.
Current cloud preflight rejects the missing memory/CPU/PID controls before any grading job starts.
Ordinary pytest selects repository tests/ only; fixture tests must never be collected on the host.
Ruff excludes this versioned data directory so formatting cannot silently change its hashes.
Git keeps these text files at LF line endings on every platform to preserve the recorded hashes.

Changes to fixture source, tests, references, image or semantics require an explicit version update
and fresh runtime verification. See docs/EVALUATION.md for the current preparation boundary.
