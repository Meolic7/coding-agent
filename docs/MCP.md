# Trusted MCP services

**Windows desktop:** open **模型设置 → Harness 执行设置 → 高级配置**. You can enter a public URL directly. For a first test, click **填入 Microsoft Learn 示例** in an empty configuration, then save. Existing settings can instead be extended with this table:

```toml
[mcp_servers.learn]
transport = "streamable_http"
url = "https://learn.microsoft.com/api/mcp"
read_only = true
```

Start a task and ask it to call `mcp__learn__microsoft_docs_search`. The desktop saves the URL with your settings and supplies it only to the task launcher. No Windows environment setup is required for this public service. Use either `url` or `url_env`, never both. Keep credentials out of URL literals; authenticated HTTP servers can use `bearer_token_env`.

**CLI or existing desktop profiles:** the controller reads the URL and optional credential from named environment variables:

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
