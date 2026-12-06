# Codex 交接文档（Coding Agent Harness 能力升级）

> 本文档用于把 `coding-agent-windows` 的后续开发无缝交接给 Codex。配套的逐模块详细设计见 [HARNESS_UPGRADE_SPEC.md](HARNESS_UPGRADE_SPEC.md)。

---

## 1. 当前仓库状态与基线

- **当前分支与基线提交**：`codex/m0-offline-harness` @ `87cd170`
- **Python / 工具链**：Python 3.12（`.venv/Scripts/python.exe`），依赖锁在 `uv.lock`，`ruff`（`line-length = 100`，规则 `E, F, I, UP, B, ASYNC`），`mypy --strict`，`pytest -m "unit or contract"`。
- **当前工作区特殊状态（严禁误暂存/误覆盖）**：
  - `docs/MODELS.md` 存在本地未暂存修改，**不要修改也不要 `git add`**。
  - `local10-results/` 与 `swebench-results/` 是未跟踪的评测产物目录，**不要提交、不要用 `ruff check .` 直接扫它们**（会扫到里面解压的旧 SymPy `pyproject.toml` 告警，请用 `ruff check src tests evals scripts`）。

### 最近 9 笔已验证提交（不要重复实现或破坏）

| Commit | 已落地能力 |
| --- | --- |
| `19009d1` | `models/budget.py`：`conservative_balance_guard` 优先锚定已结算供应商真实 token，消除剩余 10 万+ token 提前早停 |
| `cdcdec7` | `evals/swebench/`：新增 `--prompt-mode production-only`、`--exclude-test-patches` 过滤测试 diff、`--vary model.deepseek_thinking` |
| `72f9178` | `tools/hooks.py` + `tools/executor.py` + `runtime/docker_runner.py`：引入 `PostToolUseHook` 与 `edit_file` 编辑后即时 Python 语法检查 |
| `292e69f` | `core/loop.py` + `tools/executor.py` + `runtime/docker_runner.py`：同轮连续只读工具（`list_files`/`read_file`/`search`）真并发执行 + 读写屏障 + 严格保序提交 |
| `c3c5d59` | `tools/schema.py` + `tools/search_context.py` + `runtime/text_search_worker.py`：`search` 支持 `regex`、`glob`、`ignore_case`，并兼容既有 protocol-v1 Docker 镜像 |
| `266b5dc` | `tools/verification.py` + `tools/executor.py`：`failed_executions` 改为按连续相同失败签名计数，报错变化自动重置 |
| `c65869d` | `runtime/workspace_jobs.py`：`snapshot`/`archive`/`volume-archive`/`export`/`capture` 默认超时放宽到 180s |
| `1eb67e8` | `context/views.py`：`evidence_summary` 前缀固定 + 65% 滞回水位压缩，消除每轮重算击穿 KV Cache |
| `87cd170` | `tools/executor.py`：半程预算（≥50% 且 ≥6 轮）仍无编辑时注入一次性 `convergence_guidance` 收敛提示 |

### 实测基线数据（SWE-bench Lite 8 题，供后续对照回归）

同一组 8 道题（冻结数据在 `swebench-results/lite-pi-26/`，最新结果在 `swebench-results/lite-upgrade-30/`，`deepseek-flash`，100 万 token / 45 轮上限）：
- `pi 1.5.2`（关思考）：**2 / 8**
- 旧版 Harness `dbf172e`（关思考）：**4 / 8**（2 次预算误杀、1 次交付语法失败）
- 新版 `87cd170`（开思考，`lite-upgrade-30`）：**4 / 8**，**0 次准备/导出超时**、**0 次语法失败**、**7/8 有效非空补丁**、KV Cache 命中率 **95.3%**、缓存未命中输入较 `266b5dc` 下降 **51.8%**（`pylint-7228` 单题缓存未命中从 238,553 降至 25,850，下降 89.2%）。

---

## 2. 八大能力全景图：现状 vs 交给 Codex 补齐项

| # | 能力域 | 当前状态（`87cd170`） | 交给 Codex 的开发任务（对应 Spec 里程碑） |
| --- | --- | --- | --- |
| 1 | **工具并发调度** | ✅ 核心已落地（`292e69f`） | **U1**：可配置 `max_parallel_reads`、并发读单槽取消/异常隔离增强、OTLP Trace 并发批次标注 |
| 2 | **编辑容错与实时反馈** | 🟡 语法检查与连续哈希已落地 | **U2**：`replacements.py` 受控容错回退（行尾空白/公共缩进唯一匹配）+ 编辑后返回紧凑 ±3 行带行号 diff 上下文 |
| 3 | **显式 Plan Mode 与 Todo 锚定** | ❌ 未实现 | **U3**：`update_plan` 结构化计划工具（持久化事件/状态）+ `policy.profile = "plan_only"` / `--plan` 只读规划与审批切换写模式 |
| 4 | **完整 Hook 生命周期与轻量 MCP Client** | 🟡 仅有 `PostToolUseHook` | **U4**：补齐 `PreToolUseHook` / `StopHook` 与配置化诊断 Hook；**U5**：轻量 MCP Client（显式配置 stdio/HTTP、`mcp__<server>__<tool>` 命名空间、超阈值时 `search_tools` 延迟加载） |
| 5 | **持久化 Shell / 长命令 / 后台进程** | ❌ 未实现 | **U6**：放宽 `run_command` 超时上限至 `sandbox.command_timeout_seconds`（最高 300s）+ 任务容器内受控持久化 Shell（延续 cwd/env）+ 后台任务生命周期（`start`/`poll`/`stop` 与退出强回收） |
| 6 | **多语言 Repo Map 与沙箱静态诊断** | 🟡 已有 `regex`/`glob` 与 Python AST 符号搜索 | **U7**：多语言轻量 Repo Map（Tree-sitter 或可扩展解析器，低 token 仓库骨架）+ 沙箱内可选静态诊断工具（`ruff`/`pyright`/`tsc` 等，零宿主机执行） |
| 7 | **多供应商 Prompt Caching 与主动上下文治理** | 🟡 已有 `evidence_summary` 前缀固定 | **U8**：`structured_summary` 同步接入前缀固定 + 新增 `AnthropicMessagesModel` 适配器（原生 `cache_control` 断点）+ 超大历史命令输出按需 Observation Masking |
| 8 | **可写/验证 Subagent 编排** | 🟡 仅有只读 `investigate`（限 2 助手） | **U9**：扩展角色化 Subagent（`researcher` / `implementer` / `reviewer`），可写 Subagent 在克隆的独立 Docker 任务卷中执行并导出补丁供主代理审阅合并，共享预算账本、隔离上下文 |

---

## 3. 架构红线与不可违背的不变量

Codex 在开发任何里程碑时，**必须严格遵守以下红线**：

1. **核心层解耦**：
   - 调用链：`CLI → bootstrap → Application → AgentLoop → ModelProvider / ContextManager / ToolExecutor → PolicyEngine → Runner`。
   - `contracts/`、`core/`、`context/`、`policy/`、`tools/` **禁止直接 import Docker、httpx、Typer、Rich 或宿主机文件系统实现**，统一依赖 `contracts/interfaces.py` 中的 `Protocol`。
2. **绝不在宿主机执行目标项目代码**：
   - 所有代码读取、编辑、搜索、静态检查、编译、测试、后台进程、MCP 沙箱工具必须留在受限 Docker 容器内（或测试专用的 `InMemoryRunner`）。
   - 不允许把宿主机路径或环境变量凭据泄漏到工具结果、事件日志或 OTLP Trace 中。
3. **严格契约与哈希向后兼容**：
   - 所有数据模型继承 `Contract`（Pydantic `strict=True, extra="forbid"`）。
   - `config.py` 新增可选字段**必须设置合理默认值并使用 `exclude_if`**（或 `serialize_profile` 剔除默认项），确保未启用新功能时 `Config.revision` 与既有配置哈希完全一致。
   - `tools/schema.py` 的 `normalize()` 对新增可选参数处于默认值时**必须剔除**，保持历史 `action_hash` 不变。
   - SQLite 当前为 **schema 7**；如无必要，新状态优先以既有 `events` 表事件记录派生（避免无谓升 schema）。若确需升到 schema 8，必须提供从 schema 1–7 的事务迁移与失败回滚测试。
4. **兼容既有 protocol-v1 Docker 镜像**：
   - 用户的本机及 SWE-bench 求解镜像多为已构建好的 protocol-v1 镜像，容器内自带旧版 `sandbox_worker.py`。
   - 新增或扩展沙箱内能力时，优先沿用 `runtime/file_read.py`、`runtime/symbol_search_worker.py`、`runtime/text_search_worker.py` 的模式——在 `docker_runner.py` 的 `_worker_command()` 中由控制面注入内联脚本，**做到不重建基础镜像即可生效**，同时同步更新 `sandbox_worker.py`。
5. **预算、取消、恢复与原子提交不变量**：
   - SQLite 是唯一事实来源；等待模型或 Runner 期间不得持有写事务。
   - 所有新增模型调用（如 Subagent、摘要、Tool Search）必须记入同一 `StateStore` 账本，遵守 `max_total_tokens` / `max_model_turns` / `max_active_seconds` 与取消检查点。
   - 不允许跳过 `PolicyEngine` 审批检查或弱化 `ask_writes` 指纹绑定。
6. **Git 提交规范（来自仓库 `AGENTS.md`）**：
   - **每个完成并验证通过的改动必须单独 commit**，以便随时 `git revert`。
   - 只 `git add` 本次改动涉及的文件或 hunk，严禁 `git add -A` 或把 `docs/MODELS.md`、`swebench-results/` 混入提交。

---

## 4. 本地开发与验证命令（Windows）

在仓库根目录执行（使用仓库内置 `.venv`）：

```powershell
# 1. 代码风格与静态检查（不要传 `.`，避开 swebench-results）
.\.venv\Scripts\python.exe -m ruff check src tests evals scripts
.\.venv\Scripts\python.exe -m ruff format --check src tests evals scripts

# 2. 对本次修改的模块做严格类型检查（注意：全仓存在若干既有历史 mypy 报错，新增/修改文件必须 0 error）
.\.venv\Scripts\python.exe -m mypy <modified_files_under_src>

# 3. 定向契约/单元测试
.\.venv\Scripts\python.exe -m pytest tests/contract/test_xxx.py -q

# 4. 全量离线回归（提交里程碑前必跑，基线为 1037+ passed, 0 failed）
.\.venv\Scripts\python.exe -m pytest -m "unit or contract" -q
```

> **Windows 沙箱提示**：调用 `create_snapshot` / `EvaluationDirectory` 的测试会使用 Windows `NtOpenFile` 逐层打开盘符路径，在受限 AppContainer 沙箱内可能报 `WINDOWS_RELATIVE_OPEN_FAILED`；在正常本机开发终端或有权限环境下运行 `pytest` 即可全部通过。

---

## 5. 给 Codex 的推荐启动 Prompt

把下面这段话直接发给 Codex 即可按里程碑稳步推进：

```text
请先完整阅读 docs/CODEX_HANDOFF.md、docs/HARNESS_UPGRADE_SPEC.md 和 AGENTS.md。
严格遵守其中的架构红线、向后兼容规则与“每个已验证里程碑单独 commit、仅暂存相关文件”的 Git 规范（切勿触碰 docs/MODELS.md 及未跟踪的 swebench-results/）。

请从里程碑 U1 开始，按 U1 → U2 → U3 → U4 → U5 → U6 → U7 → U8 → U9 的顺序逐个实现：
1. 每实现一个里程碑，先补齐对应的单元测试和契约测试；
2. 对改动文件运行 ruff check、ruff format --check、mypy 和定向 pytest；
3. 验证通过后为该里程碑创建一次干净的独立 commit，再向我汇报并进入下一个里程碑；
4. 全部完成后运行全量 `pytest -m "unit or contract"` 做最终回归验证。
```
