# Scoped subagents

Add the following table to the trusted harness TOML to expose `delegate_task` and `apply_subagent_patch` in live Docker runs.

```toml
[subagents]
max_delegations = 4
```

Omit this table to keep the existing tool set. The existing investigate tool keeps its read-only contract.

| Role | Workspace | Tools |
| --- | --- | --- |
| researcher | Read-only parent project | list_files, read_file, search, repo_map |
| reviewer | Read-only parent project | Research tools and run_command for checks |
| implementer | Separate writable clone of the current project | Research tools, edit_file and run_command |

A delegation specifies role, objective and expected_output. Each child has its own transcript. By default it gets at most 10 turns and 20 tool calls. Reservations use the parent's ledger and preserve room for the parent to finish. Two independently allowed delegations can run together. The parent receives a report of up to 4,000 characters and, for an implementer, a candidate reference, changed paths and a short preview. The recorded artifact remains available after the temporary volume is removed.

In the ask_writes profile, approval of an implementer authorizes work in its isolated clone. Applying that candidate is a separate approval. Reviewer commands run on a read-only mount.

The parent explicitly calls apply_subagent_patch with the subagent_id to merge into the sandbox. The merge checks every affected file's hash and mode first. Review or application to the user's source project follows its normal workflow. Candidates are bounded to 200 changed paths and 1 MiB of new contents. Jobs and subordinate delegation are unavailable to child agents.
