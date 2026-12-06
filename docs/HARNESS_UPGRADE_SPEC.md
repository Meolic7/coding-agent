# Coding Agent Harness 能力升级开发文档（U1–U9）

本文档定义面向 `coding-agent-windows`（基线 `87cd170`）的 9 个增量里程碑（**U1–U9**），用于系统补齐现代 Coding Agent 在并发执行、编辑容错、显式规划、Hook/MCP 生态、长时与持久 Shell、仓库级代码理解、多供应商缓存治理及可写 Subagent 编排上的全部短板。

每个里程碑均设计为：**边界清晰、默认关闭或向后兼容、可离线完整单测/契约测试、独立 commit 可回滚**。

---

## 推荐实施顺序与依赖关系

```text
U1 (并发读深化) ──► U2 (编辑容错与diff回包) ──► U3 (Plan Mode + update_plan)
                                                       │
U4 (完整 Hook 生命周期) ──► U5 (轻量 MCP Client + Tool Search)
                                                       │
U6 (长超时/持久Shell/后台任务) ──► U7 (Repo Map + 沙箱静态诊断)
                                                       │
U8 (Anthropic缓存适配 + 压缩/Masking) ──► U9 (角色化可写 Subagent 编排)
```

---

## 里程碑 U1：工具并发调度深化与可观测性

### 1. 目标
在 `292e69f` 已有同轮连续只读工具并发执行的基础上，补齐配置化并发度控制、单槽取消/异常隔离以及 OTLP 追踪并发可视化。

### 2. 涉及文件
- 修改：`src/coding_harness/config.py`
- 修改：`src/coding_harness/core/loop.py`
- 修改：`src/coding_harness/tools/executor.py`
- 修改：`src/coding_harness/runtime/trace_export.py`
- 新增/扩展测试：`tests/contract/test_parallel_read_tools.py`、`tests/contract/test_otlp_trace.py`

### 3. 具体设计
1. **配置项**：
   - 在 `Config`（或 `Budget`）新增可选字段 `max_parallel_reads: int = Field(default=8, ge=1, le=16, exclude_if=lambda v: v == 8)`；设为 `1` 时自动退化为完全串行，方便 A/B 对比评测。
   - `AgentLoop` 接收 `max_parallel_reads`（默认 8），取代硬编码常量。
2. **并发取消与单槽清理强化**：
   - 在 `Gateway.execute_parallel` Phase 2 中，如果某一个只读任务在并发期间观测到 `run.cancel_requested` 或抛出 `ExecutionUncertain`，取消其余未完成任务并**确保全部任务 `gather` 结束且已准备的容器/槽位完成清理或保留恢复证据**，避免遗留 `identities` 卡死后续恢复协调。
   - 写入 `tool.parallel_batch` 审计事件（payload：`batch_id`、`model_turn_id`、`tool_call_ids`、`size`），不记录参数内容。
3. **OTLP Trace 增强**：
   - 在 `runtime/trace_export.py` 中，如果某个工具 attempt 属于 `tool.parallel_batch`，为对应工具 span 附带属性 `harness.tool.parallel_batch_id` 与 `harness.tool.parallel_batch_size`。

### 4. 验收标准
- `max_parallel_reads=1` 时同轮 3 个 `read_file` 峰值并发为 `1`；`max_parallel_reads=2` 时 4 个 `read_file` 分两批执行且峰值不超过 `2`。
- 并发批中一个槽位抛 `ExecutionUncertain` 时，其余槽位被干净取消并 join，`Run` 进入 `RECOVERY_REQUIRED`。
- `trace --format otlp-json` 能导出 `harness.tool.parallel_batch_id`。

---

## 里程碑 U2：编辑容错回退与紧凑局部 Diff 回包

### 1. 目标
降低模型编辑代码时的 `EDIT_TEXT_NOT_FOUND` 摩擦，并在 `edit_file` 成功时直接返回极紧凑的局部上下文（避免模型改完后再多花一轮 `read_file` 复查）。

### 2. 涉及文件
- 修改：`src/coding_harness/tools/replacements.py`
- 修改：`src/coding_harness/runtime/sandbox_worker.py`
- 修改：`src/coding_harness/testing.py`
- 修改：`src/coding_harness/tools/compact.py`（确保编辑回包的紧凑 diff 不被误截断）
- 新增测试：`tests/unit/test_replacements_fuzzy.py`

### 3. 具体设计
1. **受控二级匹配回退（`replacements.py`）**：
   - 第一级：保持现有**逐字节精确唯一匹配**，零行为变化。
   - 第二级（仅在第一级未找到时触发）：
     - **2a 行尾空白归一化匹配**：按行比较时忽略行尾空格/制表符，要求全文件**严格唯一命中**（命中 0 次或 ≥2 次均拒绝并报原 `EDIT_TEXT_NOT_FOUND` / `EDIT_TEXT_AMBIGUOUS`）。
     - **2b 公共缩进偏移匹配**：当 `old_text` 至少 2 行且每行相对缩进一致，仅整体缩进差固定空格数（且该偏移为整行公共偏移）时，按目标行实际缩进等量平移 `new_text` 的每一非空行；同样要求**全文件严格唯一命中**。
   - 若命中二级回退，在 `ToolResult.data` 中记录 `"match_mode": "whitespace_normalized"` 或 `"indent_adjusted"`，保持透明可审计。
   - **绝对禁止**：模糊编辑距离猜测或多处命中静默选第一处。
2. **紧凑局部 Diff 回包**：
   - `edit_file`（`replace` / `update` / `create`）成功后，生成变更处的精简 unified diff 片段（上下文 2–3 行、总大小上限 2 KiB，超出则截断并标 `"diff_truncated": True`），放入 `result.data["diff_preview"]`；无实际变更时省略。
   - 保持 `content_hash` 字段和 `latest_file_hash` 绑定语义不变。

### 4. 验收标准
- 行尾多/少空格且唯一匹配时替换成功；存在两处模糊匹配时必须抛 `EDIT_TEXT_AMBIGUOUS`。
- 整段代码整体缩进差 4 个空格时替换成功且保持目标文件原有缩进，混合 Tab/空格时拒绝回退。
- `edit_file` 成功后 `result.data["diff_preview"]` 包含带行号/变更行的精简 diff，且大小严格有界（≤ 2 KiB）。

---

## 里程碑 U3：显式 Plan Mode 与结构化任务清单（`update_plan`）

### 1. 目标
补齐面试高频的“长任务防漂移（Plan-and-Execute）”能力：提供结构化任务进度工具 `update_plan` 与只读规划模式 `plan_only`。

### 2. 涉及文件
- 新增：`src/coding_harness/tools/plan.py`
- 修改：`src/coding_harness/tools/schema.py`
- 修改：`src/coding_harness/tools/executor.py`
- 修改：`src/coding_harness/policy/workspace.py`
- 修改：`src/coding_harness/config.py`（`PolicyConfig.profile` 扩展 `"plan_only"`）
- 修改：`src/coding_harness/cli/main.py`（新增 `--plan` 开关与 `harness plan RUN_ID` 查询命令）
- 修改：`src/coding_harness/runtime/desktop_trace.py`（在轨迹摘要中暴露当前计划步骤）
- 新增测试：`tests/contract/test_plan_mode.py`

### 3. 具体设计
1. **`update_plan` 工具契约**：
   - 参数：`PlanStep(title: str, status: Literal["pending", "in_progress", "completed", "blocked"])`，`steps: list[PlanStep]`（1–12 项，最多同时 1 项 `in_progress`），可选 `explanation: str`（≤ 500 字符）。
   - 执行路径：**控制面内存工具**（不启动 Docker 容器，类似 `investigate` 直接在 `Gateway` 内处理），写入 `plan.updated` 审计事件到 SQLite，返回当前完整清单摘要。
   - 默认在 `Gateway.definitions()` 中可通过参数 `planning: bool = False` 显式开启（通过 `Config.planning: bool = Field(default=False, exclude_if=lambda v: not v)` 配置），保持既有默认 5 工具定义哈希不变。
2. **`plan_only` 策略模式与审批衔接**：
   - `PolicyConfig.profile: Literal["workspace", "ask_writes", "plan_only"] = "workspace"`。
   - 在 `plan_only` 下：
     - `list_files`、`read_file`、`search`、`update_plan`、`investigate` → `ALLOW`。
     - `edit_file`、`run_command` → `DENY`（reason_code=`PLAN_MODE_READONLY`，并给出明确提示：“当前处于只读规划模式，请完成调研并输出结构化实施计划后结束”）。
   - `CLI` 支持 `harness run --plan ...` 快捷启用 `plan_only` + `planning=True`；后续可通过既有会话续聊（`continue_from`）切换回 `workspace` 或 `ask_writes` 执行已确认计划。

### 4. 验收标准
- `update_plan` 校验至少 1 步、最多 12 步、不允许多个 `in_progress`；更新后持久化在 `plan.updated` 事件中，`harness plan RUN_ID --json` 可只读查询最新状态。
- `plan_only` 模式下 `edit_file` 与 `run_command` 被策略拒绝（不启动容器），只读工具与 `update_plan` 正常执行。
- 默认配置下未开启 `planning` 时，`Config.revision` 与既有工具 schema 哈希 100% 不变。

---

## 里程碑 U4：完整工具生命周期 Hook（`PreToolUse` / `PostToolUse` / `Stop`）

### 1. 目标
把 `72f9178` 的 `PostToolUseHook` 扩展为完整的 **3 阶段生命周期 Hook 系统**，支持确定性拦截、编辑后可选多诊断工具（如 `ruff check`）和交卷前验证拦截（`StopHook`）。

### 2. 涉及文件
- 修改：`src/coding_harness/tools/hooks.py`
- 修改：`src/coding_harness/tools/executor.py`
- 修改：`src/coding_harness/core/loop.py`
- 修改：`src/coding_harness/config.py`（新增可选 `HooksConfig`）
- 修改：`src/coding_harness/bootstrap.py`
- 新增测试：`tests/contract/test_lifecycle_hooks.py`

### 3. 具体设计
1. **三个标准 Protocol（`tools/hooks.py`）**：
   - `PreToolUseHook`：`async def before_tool(self, action: ProposedAction, context: PolicyContext) -> PreToolDecision`
     - `PreToolDecision(effect: Literal["allow", "deny", "warn"], reason: str = "", code: str = "HOOK_DENIED")`
     - **安全不变量**：`PreToolUseHook` 只能**收紧**权限（`allow` 不能覆盖 `PolicyEngine` 的 `DENY`/`ASK`；只能在策略 `ALLOW` 后额外 `deny` 或附带 `warn`）。
   - `PostToolUseHook`：沿用现有 `after_tool(action, result, context) -> ToolResult`，内置增加可选 `RuffDiagnosticHook`（容器内存在 `ruff` 时对已编辑 `.py` 文件执行 `ruff check --output-format=json`，仅上报严重语法/未定义名称 `E9,F63,F7,F82`，fail-open、0 命中时 0 额外 token）。
   - `StopHook`：`async def before_stop(self, run_id: str, final_output: str) -> StopDecision`
     - `StopDecision(allow_stop: bool, feedback: str = "")`
     - 在 `AgentLoop` 收到 `StopReason.END` 准备 `_complete()` 之前执行；若 `allow_stop=False` 且未超预算（且触发次数 `< max_stop_hook_retries`，默认 2 次防死循环），将 `feedback` 作为运行反馈消息追加进历史并继续循环！
     - 内置一个高价值 `StopHook`：`UnresolvedSyntaxStopHook`（检查本 run 最近一次编辑后是否仍残留未修复的 `syntax_check.status == "failed"`，若有则拦住交卷并要求模型修复后再结束）。
2. **审计与可观测性**：
   - 记录 `hook.pre_tool`、`hook.post_tool`、`hook.stop` 事件（只记 hook 名、决定、简短诊断，不泄露源码全文）。

### 4. 验收标准
- `PreToolUseHook` 返回 `deny` 时工具不执行、返回结构化 `denied` 结果，且绝不能把策略 `DENY` 改成 `ALLOW`。
- `UnresolvedSyntaxStopHook` 在模型留着语法错误直接 `StopReason.END` 时拦截并再给模型一轮修复机会；若达到 `max_stop_hook_retries`（默认 2）则放行结束，绝不死循环。
- 所有 Hook 抛异常/超时时对诊断型 Hook fail-open，对安全拦截型 `PreToolUseHook` fail-closed。

---

## 里程碑 U5：轻量 MCP Client 与工具延迟加载（Deferred Tool Loading）

### 1. 目标
补齐面试必考的 **MCP（Model Context Protocol）生态接入** 与 **工具过多时的按需发现机制**。

### 2. 涉及文件
- 新增：`src/coding_harness/mcp/__init__.py`
- 新增：`src/coding_harness/mcp/contracts.py`（JSON-RPC 2.0 请求/响应、MCP `ToolSpec`、`MCPServerConfig`）
- 新增：`src/coding_harness/mcp/client.py`（`StdioMCPClient` 与 `HTTPMCPClient`，基于 `asyncio.subprocess` / `httpx`）
- 新增：`src/coding_harness/mcp/registry.py`（`MCPToolRegistry`，工具命名空间 `mcp__<server>__<tool>` 与按需展开 `search_tools`）
- 修改：`src/coding_harness/config.py`（新增可选 `mcp_servers: dict[str, MCPServerConfig] = Field(default_factory=dict, exclude_if=lambda v: not v)`）
- 修改：`src/coding_harness/tools/executor.py`、`src/coding_harness/policy/workspace.py`、`src/coding_harness/bootstrap.py`
- 新增测试：`tests/contract/test_mcp_client.py`（用本地假 stdio Python MCP server 和 `httpx.MockTransport` 离线完整测通）

### 3. 具体设计
1. **显式可信配置（绝不自动加载目标项目内的 `.mcp.json`）**：
   - `MCPServerConfig` 支持两种传输：
     - `transport = "stdio"`：`command: list[str]`、`env_allowlist: list[str]`、`timeout_seconds: int = 30`、`read_only: bool = False`
     - `transport = "streamable_http"`：`url_env: str`、`bearer_token_env: str | None`、`timeout_seconds: int = 30`、`read_only: bool = False`
   - 与项目安全模型对齐：**MCP Server 必须显式配置在用户可信 TOML 中**；在 `ask_writes` 策略下，未标 `read_only=True` 的 MCP 工具默认判定为 `ASK`；`plan_only` 下非只读 MCP 工具为 `DENY`。
2. **命名空间与参数校验**：
   - 外部工具统一暴露为 `mcp__<server_name>__<tool_name>`（严格正则校验，防止覆盖内置 5 工具）。
   - 工具返回内容严格截断（单次上限 32 KiB，超限落盘为 artifact 并附 `read_ref`），且标记为不可信证据。
3. **Deferred Tool Loading（工具爆炸治理）**：
   - 当发现的 MCP 工具总数超过阈值（默认 `mcp_eager_tool_limit = 8`）时，初始请求**不把全部 JSON Schema 塞进 `tools`**，而只注入一个内置元工具 `search_tools(query: str, limit: int = 5)` 并在系统提示中列出可用 MCP Server 名称摘要。
   - 模型调用 `search_tools` 命中后，将该批命中的 MCP 工具 schema 动态激活并纳入后续轮次的 `tools` 列表（单调只增，**尽量不破坏已建立的前缀缓存**，并在 `mcp.tools_activated` 事件中记录）。
4. **生命周期管理**：
   - 在 `Application` 启动前初始化连接（`initialize` → `tools/list`），运行结束/异常/取消时在 `finally` 中彻底关闭子进程与 HTTP 连接。

### 4. 验收标准
- 使用合成 stdio MCP server 与合成 HTTP MCP server 完成 `initialize` → `tools/list` → `tools/call` → 错误传播 → `close` 完整闭环测试。
- 策略测试：`ask_writes` 下写类 MCP 工具暂停审批，`read_only=True` 放行；项目目录内放 `.mcp.json` 绝不被加载。
- 超过 8 个 MCP 工具时初始仅暴露 `search_tools`，调用 `search_tools` 后目标工具被激活并可成功调用。

---

## 里程碑 U6：长超时命令、受控持久化 Shell 与后台任务管理

### 1. 目标
解除 `run_command` 60 秒硬限制，并补齐交互式/持久化 Shell 状态保持与后台服务（dev server / 数据库 / 测试服务）管理能力。

### 2. 涉及文件
- 修改：`src/coding_harness/tools/schema.py`
- 修改：`src/coding_harness/runtime/docker_runner.py`
- 新增：`src/coding_harness/runtime/shell_session.py`
- 新增：`src/coding_harness/runtime/background_jobs.py`
- 修改：`src/coding_harness/tools/executor.py`、`src/coding_harness/testing.py`
- 新增测试：`tests/contract/test_shell_and_background.py`

### 3. 具体设计
1. **放宽 `run_command` 超时上限**：
   - `RunCommand.timeout_seconds` 从 `le=60` 放宽到 `le=300`（默认仍为 `60`），实际执行继续受 `min(params.timeout_seconds, sandbox.command_timeout_seconds)` 约束，保持安全边界不变。
2. **受控持久化 Shell（可选开关 `persistent_shell: bool = False`）**：
   - 保持 `run_command` 默认语义不变；开启时允许在同一 `task_container` 内复用一个常驻 `bash --norc --noprofile` 进程（通过随机唯一 sentinel 标记捕获每次命令的 stdout/stderr 与精确退出码，隔离命令边界）。
   - 仍然严格执行命令前后的 `WorkspaceGuard.check`，超时或取消时立即终止进程组并重建干净会话；不跳过任何 `PolicyEngine` 校验。
3. **受控后台进程工具（`background_process`）**：
   - 提供统一受控工具（或 3 个显式动作 `action: Literal["start", "poll", "stop"]`）：
     - `start(argv, cwd=".", max_lifetime_seconds=300)`：在任务容器内启动后台子进程，返回 `job_id`（单次 run 最多并发 2 个后台进程）。
     - `poll(job_id, max_bytes=8192)`：读取增量输出与存活状态/退出码。
     - `stop(job_id)`：先 `SIGTERM` 后 2s `SIGKILL` 整进程组，确认退出。
   - **硬性回收红线**：`DockerRunner.release_idle_container()` / `ensure_quiescent()` / 取消与导出前**必须确认所有后台进程已彻底终止并清理**，否则保留 `ExecutionUncertain`，绝不让孤儿进程污染导出快照或宿主机。

### 4. 验收标准
- `run_command` 接受 `timeout_seconds=180` 并被 `sandbox.command_timeout_seconds` 正确裁剪。
- 持久化 Shell 在连续两次命令间保留 `cd` 与 `export VAR=1`，且退出码与 stdout/stderr 精确分隔；超时后能杀掉子进程组并恢复干净会话。
- 后台任务 `start → poll → stop` 完整闭环，且 run 结束/取消时自动回收未显式停止的后台进程。

---

## 里程碑 U7：多语言 Repo Map 与沙箱静态诊断

### 1. 目标
将代码理解能力从纯 Python AST 扩展到多语言仓库骨架（Repo Map）和容器内按需静态诊断（lint / typecheck）。

### 2. 涉及文件
- 新增：`src/coding_harness/tools/repo_map.py`（核心纯解析与重要性排序逻辑，不依赖 Docker）
- 新增：`src/coding_harness/runtime/repo_map_worker.py`（兼容 protocol-v1 镜像的内联 worker）
- 新增：`src/coding_harness/tools/diagnostics.py`（沙箱内诊断命令封装与结构化输出解析）
- 修改：`src/coding_harness/tools/schema.py`、`src/coding_harness/runtime/docker_runner.py`、`src/coding_harness/testing.py`
- 新增测试：`tests/contract/test_repo_map.py`

### 3. 具体设计
1. **`repo_map` 只读工具（同时纳入 `PARALLEL_READ_TOOLS`）**：
   - 参数：`path: DirectoryPath = "."`、`max_tokens: int = Field(default=2048, ge=256, le=8192)`、`glob: str | None = None`。
   - 解析策略：
     - Python 使用标准库 `ast` 提取顶层类、方法、函数签名与 import 关系（零额外依赖、100% 兼容 protocol-v1 镜像）。
     - JS/TS/Go/Rust/Java：优先检测容器内是否安装 `tree-sitter`（或作为可选依赖组 `[project.optional-dependencies] repomap = ["tree-sitter", ...]`），未安装时回退到受控正则骨架提取器（类/接口/导出函数/结构体签名），保证离线断网容器内永不崩溃。
   - 排序与裁剪：按跨文件引用入度（简化 PageRank / 被引用次数）+ 路径深度排序，严格在 `max_tokens` 预算内输出紧凑树状大纲（文件名 + 关键符号与行号），超出标 `truncated=True`。
2. **`diagnostics` 沙箱静态检查工具（只读/无修改）**：
   - 在容器内按项目类型自动探测已安装的检查器（不联网下载）：Python 优先 `pyright` / `mypy` / `ruff check`，TS/JS 优先 `tsc --noEmit`，仅针对指定 `paths` 执行并返回最多 30 条结构化 `{path, line, column, severity, code, message}`；环境未安装任何检查器时返回清晰 `status="unavailable"` 与检测列表，不报错崩溃。

### 4. 验收标准
- 对包含 50+ 文件的多语言（Python + TS + Go）模拟仓库，`repo_map(max_tokens=1024)` 输出严格不超 token 上限，优先展示被高频引用的核心模块签名，且能跳过测试目录（`glob="!tests/**"`）。
- `repo_map` 可在 `AgentLoop` 中与 `read_file`/`search` 并发执行。
- `diagnostics` 正确解析结构化报错并在检查器缺失时优雅降级。

---

## 里程碑 U8：多供应商协议（Anthropic Messages + 原生 Cache Control）与统一上下文治理

### 1. 目标
消除“只支持 OpenAI Chat Completions”的单供应商锁定，显式利用 Anthropic 原生 Prompt Caching，并把前缀固定滞回压缩统一推广到 `structured_summary` 与大历史工具观测。

### 2. 涉及文件
- 新增：`src/coding_harness/models/anthropic.py`（实现 `ModelProvider` Protocol）
- 修改：`src/coding_harness/config.py`（新增 `AnthropicModelConfig` 或扩展 `provider: Literal["openai_compatible", "anthropic"]`）
- 修改：`src/coding_harness/models/configuration.py`、`src/coding_harness/models/budget.py`、`src/coding_harness/bootstrap.py`
- 修改：`src/coding_harness/context/views.py`、`src/coding_harness/context/structured.py`
- 新增测试：`tests/contract/test_anthropic_protocol.py`、`tests/contract/test_structured_pinned_compaction.py`

### 3. 具体设计
1. **`AnthropicMessagesModel` 适配器**：
   - 通过 `httpx` 原生对接 Anthropic `/v1/messages` SSE 流（`x-api-key`、`anthropic-version`），不引入重型第三方 SDK，沿用本仓库相同的严格字节/帧上限、不自动重试/不泄漏凭据原则。
   - 正确映射 `system`、`tools`（`input_schema`）、`tool_use` / `tool_result`、thinking 块与 `usage`（`input_tokens`、`cache_read_input_tokens`、`cache_creation_input_tokens`、`output_tokens` 映射到统一 `Usage`）。
   - **显式 Prompt Caching 断点**：自动在最后一个 `tool` 定义、系统提示以及倒数第二个历史消息块上注入 `cache_control: {"type": "ephemeral"}`（最多 3 个断点），并支持通过配置开关 `prompt_caching: bool = True` 控制。
2. **统一上下文前缀固定与 Observation Masking**：
   - 将 `1eb67e8` 中 `evidence_summary` 的 `_pinned` 前缀固定 + 65% 滞回水位机制同步扩展到 `structured_summary`，避免触发模型摘要后每轮重算。
   - 新增可选的确定性 **Observation Masking**（仅在触发一次整体滞回压缩时对被保留区间内、早于最近 `keep_recent_rounds` 轮且单条 > 4 KiB 的旧工具输出替换为带 `read_ref` 的短占位符，**绝不在非压缩轮次中途改写已发前缀**，从而同时兼顾高 KV Cache 命中率与低上下文膨胀）。

### 4. 验收标准
- 使用 `httpx.MockTransport` 完整测通 Anthropic SSE 文本流、分段 `tool_use` JSON、`thinking` 块、`cache_read_input_tokens` 结算、预算预留和中断回滚。
- `structured_summary` 触发一次摘要后，后续多轮直接复用固定摘要前缀（只发 1 次摘要模型调用）直到视图再次超限。
- 验证 Observation Masking 仅在压缩边界发生，两次压缩之间发给供应商的历史前缀保持逐字节不变。

---

## 里程碑 U9：角色化可写/验证 Subagent 编排

### 1. 目标
突破当前 `core/investigations.py`“只能只读、最多 2 个助手”的限制，建立面试高含金量的 **隔离工作区 Multi-Agent 编排框架**（主代理协调 + 角色化子代理独立上下文 + 克隆任务卷写隔离 + 补丁回传审阅）。

### 2. 涉及文件
- 新增：`src/coding_harness/core/subagents.py`
- 新增：`src/coding_harness/runtime/subagent_workspace.py`
- 修改：`src/coding_harness/tools/schema.py`（新增 `delegate_task` 工具，保留既有 `investigate` 向后兼容）
- 修改：`src/coding_harness/tools/executor.py`、`src/coding_harness/config.py`、`src/coding_harness/bootstrap.py`
- 修改：`src/coding_harness/runtime/trace_export.py`（OTLP 父子 span 关联）
- 新增测试：`tests/contract/test_subagents.py`

### 3. 具体设计
1. **角色模板（显式枚举，不允许模型任意伪造权限）**：
   - `researcher`：只读工具集（`list_files`、`read_file`、`search`、`repo_map`），挂载主任务卷只读视图。
   - `implementer`：读写 + 命令工具集（含 `edit_file`、`run_command`），**强制在从主任务卷克隆出的独立隔离 Docker 任务卷**中运行，绝不直接并发写主任务卷。
   - `reviewer`：只读工具 + `run_command`（只读测试/检查），用于独立复核主代理或 `implementer` 产出的补丁与回归测试。
2. **契约与预算治理**：
   - `delegate_task(role, objective, expected_output, max_turns=10, max_tool_calls=20)`，显式通过配置 `subagents: SubagentConfig | None = None` 开启。
   - 所有子代理共享父 run 的 `StateStore` 预算账本（沿用 `plan_helper_turn` 预留父代理收尾空间 `parent_follow_up_room`），子代理拥有**完全独立的对话上下文**，仅将受限结构化报告（≤ 4,000 字符）和（若是 `implementer`）冻结导出的候选补丁 `patch_ref` / 变更文件清单返回给主代理。
   - **合并边界**：默认不自动覆盖主工作区——由主代理审阅补丁摘要后显式调用 `apply_subagent_patch(subagent_id)`（走同一 `PolicyEngine` 校验与冲突检测，冲突则拒绝并报告受影响文件）。
   - **取消与清理**：父 run 取消或超时时级联取消所有子代理并确认销毁其临时克隆卷与容器；所有子代理步骤在 OTLP Trace 中作为父 tool span 的子 span 展示。

### 4. 验收标准
- `researcher` 尝试调用 `edit_file`/`run_command` 被拒绝；`implementer` 修改隔离副本时主任务卷原字节保持不变。
- `implementer` 产出补丁后，主代理调用 `apply_subagent_patch` 能准确合并到主工作区；若期间主工作区同一文件已修改，冲突检测准确拒绝且不留半写状态。
- 两个子代理并发运行时共享总 token 预算且为父代理保留收尾空间；父 run 取消时子代理及临时资源全部干净回收。

---

## 全局验收清单（全部里程碑完成后）

1. **静态质量**：
   - `.\.venv\Scripts\python.exe -m ruff check src tests evals scripts` → `0 errors`
   - `.\.venv\Scripts\python.exe -m ruff format --check src tests evals scripts` → `all formatted`
   - 所有新增/修改源码通过 `.\.venv\Scripts\python.exe -m mypy <files>` → `0 errors`
2. **回归测试**：
   - `.\.venv\Scripts\python.exe -m pytest -m "unit or contract" -q` → `0 failed`
3. **Git 审计**：
   - 每个里程碑（U1–U9）均为独立、原子、可单独 `git revert` 的 commit；
   - `docs/MODELS.md`、`local10-results/`、`swebench-results/` 未被误修改或误提交。
4. **实测复验（可选，待用户授权付费 API）**：
   - 用 `swebench-results/lite-upgrade-30/` 同口径重跑 8 题 SWE-bench Lite，核对 U1–U9 对通过率、缓存未命中 token、单题耗时与空补丁率的净增益。
