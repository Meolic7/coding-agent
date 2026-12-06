# Trusted MCP services

Configure services in the harness user TOML. The controller reads the URL and credential from named environment variables.

```toml
[mcp_servers.library]
transport = "streamable_http"
url_env = "LIBRARY_MCP_URL"
bearer_token_env = "LIBRARY_MCP_TOKEN"
timeout_seconds = 30
read_only = true
```

Use HTTPS for remote services. HTTP is supported for loopback. Mark a service read-only only if all its tools are read-only. Under the ask-writes policy, calls to other services require approval. Plan mode denies those calls. The task container keeps its existing network isolation. Project-side MCP configuration is ignored.

For stdio, the configured executable must be present in the selected sandbox image. The service runs in a separate network-isolated container with no project mount.

```toml
[mcp_servers.localdocs]
transport = "stdio"
command = ["python", "-I", "-m", "my_docs_mcp"]
read_only = true
```

With more than eight external tools, the model receives `search_tools` and can activate schemas by name or description. Set `mcp_eager_tool_limit` at the top level to change this threshold. Large results include an artifact reference. The client negotiates protocol revision `2025-11-25`.
