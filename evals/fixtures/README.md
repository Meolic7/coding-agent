# M1 draft fixtures

F01 covers a small arithmetic fix; F04 covers a missing relative import. Each agent-visible directory
has original code and public tests. The reference patch stays outside that directory and must never
be imported into an Agent workspace. These drafts are not the frozen M3 local10 suite or a grader.

Status: **BLOCKED_ENVIRONMENT**. Original-fails/reference-passes validation has not been executed in
a real container because required Docker memory/CPU/PID controls are unavailable. No fixture score
or successful coding execution is claimed. Offline pytest collects only the repository's `tests/`.

When the strict backend is available, snapshot only `agent_visible`, then execute the fixture's argv
in the task container. Validate the original and reference candidates in separate clean volumes;
record the actual immutable image ID and results before changing the status.
