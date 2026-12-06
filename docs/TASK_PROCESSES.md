# Task shell and background jobs

Set these options in the trusted harness TOML.

```toml
[sandbox]
command_timeout_seconds = 180
persistent_shell = true
background_processes = true
```

The default per-command timeout is 60 seconds. The effective timeout is the smaller of the requested time and the sandbox limit, up to 300 seconds.

With a persistent shell, a Bash `-c` snippet can change directory or export a variable for subsequent commands in the same task container. A separate argv executes with normal argument quoting. A workspace checkpoint, approval fingerprint, cancellation, timeout, or export that releases the task container also resets its shell state.

Use `background_process` with `action="start"` and an argv to start a supervised process. Up to two jobs can run at once. Poll using the returned job ID to consume output, or stop the job explicitly. The default lifetime is five minutes. Jobs and their IDs belong to one task container.
