# Coding Agent Harness

面向工程可控性与可复现评测的 Python Coding Agent Harness（CLI + Windows 桌面端）。核心控制面与 Docker 沙箱严格解耦：目标项目代码**绝不在宿主机执行**，所有读写、搜索、诊断、命令、持久 Shell、后台任务及可写 Subagent 均在无外网 Docker 任务卷中运行，通过 SQLite 事务状态机、一次性指纹审批、崩溃协调与冻结补丁回写/回滚保障生产级安全边界。

> 快速导航：[架构概览](#系统架构与核心能力) · [实测数据](#实测与验收基线) · [Windows 快速开始](#windows-快速开始) · [轨迹归因分析](#轨迹遥测与失败归因分析) · [模型与协议](docs/MODELS.md) · [Anthropic](docs/ANTHROPIC.md) · [MCP](docs/MCP.md) · [Subagents](docs/SUBAGENTS.md) · [静态工具](docs/STATIC_TOOLS.md) · [持久进程](docs/TASK_PROCESSES.md) · [回写与回滚](docs/APPLY.md)

## 系统架构与核心能力

```mermaid
flowchart LR
    UI["CLI / Windows Desktop"] --> Boot["bootstrap & Config"]
    Boot --> App["Application (Lock + Cancel + Recovery)"]
    App --> Loop["AgentLoop"]
    Loop --> Model["ModelProvider\nOpenAI-Compatible / Anthropic / Scripted"]
    Loop --> Ctx["ContextManager\nPinned-Prefix Compaction + Masking + Memory"]
    Loop --> GW["Tool Gateway\nParallel Read Batch + 3-Phase Hooks + Plan + MCP"]
    GW --> Pol["PolicyEngine\nworkspace / ask_writes / plan_only"]
    Pol --> Run["DockerRunner (network=none)\nTask Container / Persistent Shell / Subagent Clones"]
    App --> DB["SQLite Schema 7 (Single Source of Truth)\nBudget Ledger / Approvals / Audit / OTLP Trace"]
    Run --> Exp["Frozen ChangeSet Export\nReview -> Approve -> Apply -> Rollback"]
```

### 核心工程能力矩阵

| 能力域 | 实现设计 | 关键保障 / 参考文档 |
| --- | --- | --- |
| **并发工具调度与可观测性** | 同轮连续只读工具（`list_files` / `read_file` / `search` / `repo_map` / `diagnostics`）按 `max_parallel_reads` 真并发执行，遇写工具自动插入屏障并严格按模型调用顺序提交 SQLite；导出本地脱敏 OTLP/JSON 并发批次 Span | [ARCHITECTURE](docs/ARCHITECTURE.md#本地追踪导出) |
| **受控编辑容错与即时反馈** | `edit_file` 支持三层严格唯一匹配（逐字节精确 → 行尾空白归一化 → 公共缩进平移），拒绝模糊猜测；成功即返回 ≤2 KiB 紧凑 `diff_preview`，并自动触发编辑后语法检查 | `tools/replacements.py`、`tools/hooks.py` |
| **显式 Plan Mode 与进度锚定** | 支持 `policy.profile = "plan_only"`（`harness run --plan`）只读调研规划；控制面 `update_plan` 将结构化步骤持久化为 `plan.updated` 事件，可用 `harness plan RUN_ID` 只读查询 | `tools/plan.py` |
| **完整 3 阶段 Hook 生命周期** | 覆盖 `PreToolUseHook`（前置确定性拦截）、`PostToolUseHook`（编辑后 Python 语法 / 可选 Ruff 诊断）、`StopHook`（交卷前未解决语法阻断与有界重试） | `tools/hooks.py` |
| **轻量 MCP Client 与延迟加载** | 仅从可信用户 TOML 加载 `stdio`（隔离容器）或 `streamable_http` MCP 服务，统一 `mcp__<server>__<tool>` 命名空间并纳入 `ask_writes` / `plan_only` 管控；外部工具超过阈值自动切换 `search_tools` 按需激活 | [MCP](docs/MCP.md) |
| **长超时 / 持久 Shell / 后台任务** | `run_command` 超时可配至 300s；可选任务容器内持久化 Bash 会话（延续 `cwd`/环境变量）；支持有界 `background_process`（`start`/`poll`/`stop`）且任务结束/超时强制回收 | [TASK_PROCESSES](docs/TASK_PROCESSES.md) |
| **多语言 Repo Map 与沙箱静态诊断** | 兼容既有 protocol-v1 镜像的内联 `repo_map`（AST/多语言大纲 + 依赖排序 + token 上限）与 `diagnostics`（沙箱内运行 `ruff`/`pyright`/`mypy`/`tsc`）；`search` 支持 `regex`/`glob`/`ignore_case` 与 Python 符号定义/引用追踪 | [STATIC_TOOLS](docs/STATIC_TOOLS.md) |
| **多供应商 Prompt Caching 与上下文治理** | 同时支持 OpenAI 兼容流（含 DeepSeek 思考模式）与原生 Anthropic Messages API（`cache_control` 断点）；`evidence_summary` 与 `structured_summary` 均采用固定前缀 + 滞回水位压缩与压缩边界 Observation Masking；v7 System Prompt 按启用静态工具稳定拼装策略指引 | [ANTHROPIC](docs/ANTHROPIC.md) · [CONTEXT](docs/CONTEXT.md) |
| **隔离卷角色化 Subagent 编排** | `delegate_task` 支持 `researcher`（只读）、`reviewer`（只读命令）、`implementer`（独立克隆 Docker 任务卷写入并导出冻结补丁），共享父运行预算账本并由主代理显式 `apply_subagent_patch` 哈希冲突核验后合并 | [SUBAGENTS](docs/SUBAGENTS.md) |
| **安全边界、恢复与受控回写** | 一次性指纹绑定审批、崩溃协调（`resume` / `abandon` / `restart-checkpoint`）、跨进程取消确认、冻结补丁逐字节冲突检测与可逆回滚 | [SECURITY](docs/SECURITY.md) · [RECOVERY](docs/RECOVERY.md) · [APPLY](docs/APPLY.md) |

## 实测与验收基线

- **Windows Docker Desktop 全量集成验收（`52 passed, 1 POSIX-only skipped, 0 failed`）**：覆盖全部 21 个 `tests/docker/` 文件（含真实容器执行、持久 Shell 与后台进程回收、既有镜像内联 `repo_map`/`diagnostics`、独立克隆卷 Subagent 冲突拦截与取消清理、崩溃恢复、跨进程取消、审批续接及 `local10` 30 容器独立评分验证），验证结束后宿主机残留容器与卷均为 0。
- **SWE-bench Lite 28 题严格同条件配对评测（覆盖 Flask / pytest / SymPy / Pylint / Sphinx 五仓，`deepseek-flash` 关闭思考，100 万总 token / 45 轮 / 900s，官方 SWE-bench 5.0.2 独立评分）**：

| 评测对象（28 题均关闭思考） | 官方通过（Raw / 滤测） | 有效非空补丁 | 总 Token | 缓存未命中输入 | KV Cache 命中率 |
| --- | :---: | :---: | ---: | ---: | :---: |
| `pi 1.5.2`（外部对照） | **12 / 28（42.9%）** | 25 / 28 | 12,420,381 | 465,402 | 96.21% |
| 本 Harness 升级前（`39983e9`/`8585081`/`dbf172e`） | 10 / 28（35.7%） | 27 / 28 | 19,378,712 | 768,085 | 95.99% |
| **本 Harness 升级后（U1–U8 + v7，`lite-28-vs-pi`）** | **10 / 28（35.7%） / 11 / 28（39.3%）** | **27 / 28** | 19,603,700 | **663,498（较旧版 -13.6%）** | **96.58%（三方最高）** |

  - **关键归因洞察**：升级后 28 题零基础设施/导出/语法故障，KV Cache 命中率反超 `pi`（96.58% vs 96.21%），`repo_map`（15/28）、`diagnostics`（13/28）与 127 个并发只读批次真实生效，并独立解出 `pi` 未解出的 `sympy-15678`、`sphinx-10325`、`sympy-23262`（过滤测试冲突后另含 `sphinx-8595`）。
  - **为何关闭思考时 `pi` 总 token 更省**：`pi` 仅暴露极简 `bash + edit`，而非思考模型在 7 个强类型审计工具上产生了 26 次 `INVALID_TOOL_ARGUMENTS`（其中 `search` 占 13 次），且 100 万**总 token** 上限（含 96.6% 廉价缓存命中）使 11/18 未解题停在 `budget_exhausted_after_edit`。

- **SWE-bench Lite 8 题思考模式消融（`lite-pi-26` 子集，展示结构化工具在推理模型下的增益）**：

| 评测对象（8 题子集） | 解决数 | 有效非空补丁 | 准备/导出/命令超时/语法故障 | KV Cache 命中率 | 关键变化 |
| --- | :---: | :---: | :---: | :---: | --- |
| `pi 1.5.2`（关闭思考） | 2 / 8（25.0%） | 7 / 8 | 0 | 96.04% | 外部同题基线 |
| 本 Harness 升级后（关闭思考，`lite-28-vs-pi` 子集） | 3 / 8（37.5%） | 8 / 8 | 0 | 96.38% | 严格同模式超出 `pi` +1 题 |
| 本 Harness（`87cd170` v6 开思考，`lite-upgrade-30`） | 4 / 8（50.0%） | 7 / 8 | 1 次命令超时 | 95.29% | 并发读 42 批；缓存未命中较固定前缀前下降 **51.8%** |
| **本 Harness（`d0a4c61` U1–U8 + v7 开思考，`lite-upgrade-31`）** | **5 / 8（62.5%）** | **8 / 8** | **0** | **96.09%** | 并发读 **58 批（+38.1%）**；`repo_map` 4/8、`diagnostics` 7/8 命中；净新增解出 `pylint-7228`（-23.6% token） |

- **local10 开发集实测**：`deepseek-flash` 首次作答 **10 / 10**（20/20 评分测试通过，约 ¥0.0381），详见下方 [DeepSeek Flash 十题实测](#deepseek-flash-十题实测)。

## 轨迹遥测与失败归因分析

仓库提供离线只读分析脚本 [scripts/analyze_trajectories.py](scripts/analyze_trajectories.py)，直接读取 SQLite 账本与评测汇总，统计 KV Cache 命中率、并发读批次数、编辑成功/容错率与自动失败归因（如 `budget_exhausted_before_edit`、`unverified_edit`、`incorrect_fix_passed_local_checks`）：

```powershell
# 分析单次或整个 state-dir 下的所有运行
.\.venv\Scripts\python.exe scripts/analyze_trajectories.py --state-dir PATH --format table

# 分析 SWE-bench arm 目录并导出 Markdown 或 JSON 报告
.\.venv\Scripts\python.exe scripts/analyze_trajectories.py `
  --arm-dir swebench-results/lite-upgrade-31/runs/u1-u8-v7 `
  --format markdown
```

## Windows 快速开始

在 Windows 上克隆本仓库，双击 **启动 Coding Agent.cmd** 即可打开桌面。首次启动会准备 Python 3.12
和锁定的依赖，需要联网；如果缺少 uv，入口会尝试通过 WinGet 为当前用户安装。桌面使用 Edge WebView2。
运行真实编码任务前，按下方说明配置 DeepSeek 和 Docker Desktop。点「新对话」、
「选择项目…」，在右侧输入任务。Enter 发送，Shift+Enter 换行。点左侧的历史会话后直接发送即可续聊。
右上角可选择某次提交，查看它的执行轨迹、结果和补丁。查看早期提交后发送消息仍会接着最新进度。
「删除会话」会从桌面历史中移除整段对话，本地运行记录和补丁保留。

「学习笔记本」支持 BM25 关键词和本地多语向量混合检索。在项目根目录运行
`.\.venv\Scripts\python.exe scripts/install_study_model.py` 下载并校验约 135 MB 的模型文件。
重新打开桌面后，提问框下方会显示「本地混合检索」。首次提问会为检索范围内的旧资料补建向量，
后续提问复用笔记本中的索引。未安装模型时，桌面使用关键词检索。[论文检索评测](evals/study_rag/README.md)

在学习笔记本的「资料切分」中可为每本笔记本选择策略，默认使用「固定窗口」。问答会在最终选中的每个窗口前后各补最多 200 字符，并合并同一来源、同一页内重叠的引用，按各组最靠前的检索名次展示。选择「页内句段（超长滑窗）」后，系统逐页合并完整段落，长段按句末切分。单句超过 1100 字符时，每窗最多 1100 字符，相邻窗口重叠 150 字符。切换时使用已保存的原文重建该笔记本的索引，已有页码、批注和问答引用继续可用。

左侧每个会话只占一行。新会话的首个任务结束后，桌面会用所选 DeepSeek 模型在后台生成简短标题；
打开还没有摘要的旧会话时也会按需生成。摘要请求只取首条任务和最近两次问答的文字片段，最多输出
64 个 token，单独计费。生成前或失败时显示首条任务，生成成功后会保存在本机，重启即可复用。

任务结束后，点对话中的「查看验收结果」或「执行结果」。文件清单来自本次导出的补丁，点「查看实际差异」可打开逐行变更。
每项检查都列出命令、工作目录、退出码和工具记录。重新执行过的检查及编辑之前的结果会单独标注。
未执行、失败或缺少复验的项目会出现在「未验证项」。模型自行报告的限制另有标注。
同一状态库中已有的独立评分会按运行编号和补丁哈希匹配到这次提交。

左侧「原项目写回」默认选中「手动审批」。打开「变更补丁」，核对原项目路径、文件清单和差异，点
「应用到原项目」并确认即可写回。选择「自动审批」后启动的新任务会在成功结束且补丁完整时自动写回。
两种模式都允许容器内的工具照常运行。打开历史记录只会展示结果。任务失败或预算用尽时，也可以手动
审阅并应用已完整导出的变更。若写回前发现原文件冲突，窗口会列出受影响的路径。

在窗口顶部点「模型设置」可选择 Flash 或 V4 Pro，并把思考设为关闭、低、高或最大。默认使用
Flash 并关闭思考。设置适用于当前窗口之后启动的任务。执行轨迹中的模型请求会显示该轮实际使用的
模型及思考设置。[DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)

桌面 DeepSeek 配置用最近一次可匹配的模型用量，加上对后续工具结果等新增消息的估算，判断上下文大小。
首次请求或历史与该用量不匹配时，按消息内容估算 token。选用摘要策略后，超过有效输入上限才触发压缩。
执行轨迹中每轮请求会显示估算来源和上限。

DeepSeek 每个新任务默认预算为 1,000,000 tokens。打开「模型设置」可填写任务总预算、单轮输入和输出上限，保存后重启仍然生效。思考也占用输出额度。
每次发送前先估算本轮输入，再把任务余额扣除输入后的额度用于输出，最多 192,000 tokens。
正常结束或输出截断时按服务端返回的完整用量结算；缺失完整用量时保留本次请求的预留。
每次提交默认最多调用模型 30 轮、调用工具 60 次。在「模型设置」中可以分别修改这两个上限，重启后仍然生效。桌面会分别显示计数。

在仓库目录打开 PowerShell 或 CMD，运行：

```powershell
.\harness.cmd --help
.\harness.cmd demo --json
```

桌面和命令行入口共用同一套环境。两个入口都会按 `uv.lock` 同步依赖，无需激活虚拟环境。

`demo` 在内存里模拟一次修复。要让 Agent 实际编辑代码并运行测试，请启动 Docker Desktop
的 Linux 容器引擎，按 [Windows 真实任务示例](docs/WINDOWS.md#运行第一个真实任务) 构建镜像并运行。

要用自己的 API Key 让 DeepSeek 阅读、修改和测试项目，请参见
[用 DeepSeek 运行自然语言任务](docs/WINDOWS.md#用-deepseek-运行自然语言任务)。

定位 Python 函数和类时，`search` 支持按定义或跨文件引用查询，也能追踪导入别名。
[搜索用法和同预算对照实测](evals/symbol_search/README.md)

## DeepSeek Flash 十题实测

2026-11-19（UTC+8），`deepseek-flash` 通过真实 API 在 local10 开发集上首次作答 **10/10**。
F01–F10 每题独立运行一次。模型在 Windows Docker Desktop 的 Linux 容器中修改公开工作区，
评分器在独立任务卷中对提交的修改运行测试，**20/20 个评分测试通过**。

| 指标 | 本次结果 |
| --- | --- |
| 模型请求 | 49 次，全部来自作答阶段 |
| 输入 / 输出 token | 91,857 / 5,573，其中 77,568 个输入 token 命中缓存 |
| 按用量估算的费用 | 约 ¥0.0381（按美元价约 $0.00572），按当时的闲时单价分别计算 |

本次使用夹具版本 `local10-dev-1-local-378bdd77ac9c`。它沿用仓库版 `local10-dev-1` 的题面、
源码、参考修复和评分测试，固定到本次验收镜像。评分器另跑了 30 项对照：10 份参考修复全部通过，
10 份原始代码和 10 份空候选均未通过。[评分版本与复验步骤](docs/EVALUATION.md) · [DeepSeek 官方计价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)

Windows Docker Desktop 另已通过审批回写、冲突检测、逐字节回滚和活动任务取消验收。
[各阶段的实现与实测状态](docs/PROGRESS.md)

## 安装与离线演示

需要 Python 3.12 和 [uv](https://docs.astral.sh/uv/)。

```sh
uv sync --locked --group dev
uv run harness --help
uv run harness doctor --json
uv run harness demo --json
# 使用输出中的 run_id 查询：
uv run harness status RUN_ID --json
uv run harness trace RUN_ID --format jsonl
```

用 `harness trace RUN_ID --format otlp-json` 生成用于诊断的分层追踪文件。
[追踪导出说明](docs/ARCHITECTURE.md#本地追踪导出)

`demo` 完全在内存中模拟文件和命令结果，标记为 `simulated`；没有执行项目代码或 pytest。
`--scenario denied`、`budget`、`model-error`、`stream-interrupted` 演示拒绝和失败处理。
演示成功不等于任务评分通过。

## 显式脚本与 Docker 运行

先按 [镜像准备](docker/README.md) 构建镜像，在具备强制资源限制的 Linux Docker 环境执行：

```sh
uv run harness --state-dir /tmp/harness-f01-state run \
  --project evals/fixtures/f01/agent_visible \
  --task "Fix calculator.add and run the public tests" \
  --script examples/f01-script.json \
  --image sha256:ACTUAL_IMAGE_ID \
  --json
```

将占位符换成实际不可变 image ID。脚本是有界的 JSON 事件数据，不执行控制面 Python，
不自动查找仓库配置，不访问真实模型 API。示例依次读取、编辑、在任务容器内运行
`python -m pytest -q`，再导出 changes.json / changes.patch。原项目不会被修改。
脚本完成只表示 Agent 停止请求工具，`NOT_GRADED` 不等于独立 grader 通过。

预检在创建控制状态、读取项目或创建任务卷前完成；能力不足时返回结构化 blockers。
工具次数等预算耗尽时保存已完成的候选变更；工作区超限或无法安全枚举时生成
`complete=false` 的报告，不推断删除。执行状态不确定时保留恢复证据。

状态默认放在操作系统用户数据目录，可用全局选项 `--state-dir PATH` 指定，必须在目标项目外。
`--state-dir`、`--config` 写在子命令之前。配置只读显式或可信用户 TOML，不自动加载项目配置。
退出码：0 完成、2 参数错误、4 环境受阻、5 预算停止、6 待协调/需恢复、
7 模型/协议或任务准备失败、130 已确认取消。

`resume` 提供保守协调入口，`cleanup --run` 可清理已结束运行的 Docker 资源。
用 `harness diff RUN_ID` 查看已提交的变更清单和补丁，`--json` 返回结构化结果。
任务卷清理后仍可审阅原有产物。[变更审阅说明](docs/WORKSPACES.md#审阅已提交的变更)

POSIX 上可显式运行 `review-apply RUN_ID --project /ORIGINAL/PROJECT --json`，只核对冻结改动
与当前文件并报告冲突，不授予写入权限，见 [APPLY](docs/APPLY.md)。
`prepare-apply` 可保存独立方案和待审批请求，`inspect-apply` 查询其记录；批准后仍显示
APPROVED_NOT_APPLIED。Linux 上可显式 `apply APPLY_OPERATION_ID --json` 执行已批准方案，
保留实际旧版本及逐文件日志；冲突/中断保持未完成状态，详见 [APPLY](docs/APPLY.md)。
`cancel-apply APPLY_OPERATION_ID` 可撤销待执行方案或请求活动写入器停止后续文件，保留已完成的变更。
`review-apply-recovery APPLY_OPERATION_ID --project /ORIGINAL/PROJECT` 可只读核对日志、当前文件和保留版本。
`prepare-rollback APPLY_OPERATION_ID --project /ORIGINAL/PROJECT` 可保存独立逆向方案和审批；
`inspect-rollback ROLLBACK_ID` 可查询。批准后为 APPROVED_NOT_ROLLED_BACK，Linux 上可显式
`rollback ROLLBACK_ID` 执行，保留原备份和实际被替换的文件版本。
`cancel-rollback ROLLBACK_ID` 可撤销待执行回滚或请求活动回滚在已确认文件边界停止。
`review-rollback-recovery ROLLBACK_ID --project /ORIGINAL/PROJECT` 可只读核对回滚日志、当前文件和两套保留版本。
`prepare-rollback-continuation PREDECESSOR_ID --project /ORIGINAL/PROJECT` 可为已确认部分回滚
生成剩余动作的新方案/审批；批准后用 `rollback NEW_ID` 执行，首版限制一代且拒绝未决意图。
项目记忆可显式登记测试与构建命令的退出结果、观察到的文件结构和用户确认的文件保留约束。支持查看、文件检查、禁用和删除。 [MEMORY](docs/MEMORY.md)
禁止盲目重放未完成 run。eval 提供只读产物检查与严格 Docker 夹具验证，
见 [EVALUATION](docs/EVALUATION.md)。
十题开发集已提供，`eval inspect-fixtures --fixtures /ABSOLUTE/PATH/evals/local10`
只核对静态结构。要验证评分器能区分原始代码、参考修复和空候选，需要运行容器评分。
在具备强制资源限制且存在 fixture 固定镜像的环境，可运行
`eval validate-fixtures --fixtures /ABSOLUTE/PATH/evals/local10 --suite local10`。
它分别执行原始、参考和空候选；当前云端在预检处退出 4，不执行评分或模型请求。
已完成且基线匹配的 Docker Agent run 可用
`eval grade-candidate RUN_ID --fixtures /ABSOLUTE/PATH/evals/local10 --fixture F01`
独立评分。来源用量和终态保留；检查候选、导出记录和严格预检后才创建新评分卷。

## 显式模型运行

根据已选服务核对能力，在可信用户配置中设置 model、run.max_total_tokens；
需要金额上限时另设 run.max_cost_usd 和匹配模型、带来源/有效期的 pricing。
参考 [model.openai.example.toml](model.openai.example.toml) 和 [预算说明](docs/MODELS.md)。
在可信环境中设置该配置指定的 base URL、模型 ID、API Key 引用，然后执行：

```sh
uv run harness --config /ABSOLUTE/PATH/config.toml --state-dir /tmp/harness-live run \
  --project /ABSOLUTE/PATH/project --task "Describe the required change" \
  --image sha256:ACTUAL_IMAGE_ID --json
```

省略 --script 才选择实时模型；显式 --script 始终保持离线模型，不读取模型凭据。
Docker 预检在凭据解析之前。每次请求先预留完整声明输入窗口与最大输出，用量未知时保留额度，
有效服务用量到达后才释放未使用部分。金额比较使用精确十进制；配置计价不等于供应商账单。
上方十题实测使用真实 API。日常离线协议回归使用合成服务。

## 中断后的协调

```sh
uv run harness --state-dir PATH resume RUN_ID --json
```

若控制器已完整捕获原工具结果，可用 `resume RUN_ID --recover-results --json` 补记结果与审计事件。
脚本运行的工具结果齐全时，可用 `continue-recovered RUN_ID --observation-hash OBSERVED_HASH`
在原任务卷继续处理尚未发出的调用。实时模型续接加上 `--live`，沿用原模型和剩余预算。
最终回复已经入库时，同一命令可开始导出、重新执行中断的只读导出，或从已完整提交的产物完成收尾。
[恢复说明](docs/RECOVERY.md)

仅接受 Docker 模式的 RUNNING / RECOVERY_REQUIRED，并先取得同一 run 锁。核对容器 ID、
名称和持久化归属记录后，停止观察到的遗留执行。缺少可信结果的 attempt 记为 UNKNOWN。
已提交的结果、容器和任务卷保留供检查。归属不匹配的资源不被操作。

该版本协调后保持 RECOVERY_REQUIRED（退出 6），不重放工具、不请求模型、不导出不确定
工作区。查看 resume 返回的 observation_hash 后，可显式记录放弃决定：

```sh
uv run harness --state-dir PATH abandon RUN_ID --observation-hash OBSERVED_HASH --reason "停止此任务" --json
```

abandon 保存决定和停止意图，再次协调遗留执行，保留 UNKNOWN 与恢复状态（退出 6）。
`inspect-checkpoint` 可核验中断运行的原始快照，`restart-checkpoint` 接受新的任务和脚本，
用该快照创建独立运行。也可先用 `capture-recovery-workspace` 保存已停止任务卷的文件，
再用 `restart-checkpoint --current-workspace` 从这份快照重新规划。
工具审批等待可显式 continue。资源能力不足不阻止查询和停止已有容器，
但继续创建任务仍受严格预检约束。行为和限制见 [RECOVERY](docs/RECOVERY.md)。

## 请求取消

```sh
uv run harness --state-dir PATH cancel RUN_ID --json
uv run harness --state-dir PATH status RUN_ID --json
```

取消先落库。控制器活动时，cancel 返回 CANCEL_PENDING（退出 6），控制器通过独立异步
监测停止调度、协调已发出的创建/启动请求，并核对执行停止。只有确认后才记录 CANCELLED，
运行进程退出 130；再次 cancel 已确认的任务也返回 130。任务卷和已有证据保留，cleanup 状态另记。

```sh
uv run harness --state-dir PATH cleanup --run RUN_ID --json
```

清理只处理所选运行已核实归属的停止容器和任务卷。保留原项目、变更产物和 SQLite 审计。
[取消与清理说明](docs/CANCELLATION.md)

新控制器接管旧运行时，无法确认旧 RPC 结果便保留 RECOVERY_REQUIRED；不会仅凭客户端退出
或一次停止观察宣布取消。尚未开始且没有执行记录的任务可直接取消，不启动 Docker。
已结束任务保留原终态。Windows 的活动任务取消与终端 Ctrl+C 均已实测，详见 [CANCELLATION](docs/CANCELLATION.md)。

## 通用审批记录

```sh
uv run harness --state-dir PATH approvals RUN_ID --json
uv run harness --state-dir PATH approve RUN_ID APPROVAL_ID --json
uv run harness --state-dir PATH approve RUN_ID APPROVAL_ID --deny --json
uv run harness --state-dir PATH continue RUN_ID --json
```

查询显示具体动作、参数、候选 hash、基线、策略版本、有效期及消费状态。approve 仅记录
决定，不执行操作；实际消费时重新核对完整绑定与有效期，一次批准只能消费一次。
旧操作不能换参数复用，也不会通过重复请求延长有效期。

默认策略为 ALLOW/DENY。显式配置 `[policy] profile = "ask_writes"` 后，edit_file/run_command
先暂停审批；可使用 [示例配置](examples/ask-writes.toml)，配合 run 的实际 `--image`。
approve 只记录决定，continue 才重验指纹并续接原任务卷、模型配置及预算，不重新导入原项目。
该入口已在 Windows Docker Desktop 上用脚本模型实测审批后续接，真实导出也已通过回写和回滚验收。现有 schema 1 状态会事务升级到
schema 7，包含审批、模型预算账本、项目记忆、试验登记及独立回写/回滚方案。详见 [APPROVALS](docs/APPROVALS.md)。

## 开发验证

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy src/coding_harness
uv run pytest -m "unit or contract"
uv run python scripts/check_docker.py --required --image sha256:ACTUAL_IMAGE_ID
```

默认测试不选择 Docker 或付费模型；预检不自动拉取/构建镜像。显式 Docker 验收命令见
[docker/README](docker/README.md)。离线 fake transport 证据与真实隔离验收分别记录。

进度见 [PROGRESS](docs/PROGRESS.md)，附件原文见 [DEVELOPMENT_SPEC](docs/DEVELOPMENT_SPEC.md)，
边界见 [SECURITY](docs/SECURITY.md)、[WORKSPACES](docs/WORKSPACES.md)，架构见
[ARCHITECTURE](docs/ARCHITECTURE.md)，平台限制见 [WINDOWS](docs/WINDOWS.md)。

长任务可显式选择完整历史、近期完整轮次、确定性证据压缩或结构化模型摘要。受保护的最小视图
超限时停止，原始消息保留。结构化摘要使用实时运行的同一模型和预算。 [CONTEXT](docs/CONTEXT.md)
项目记忆默认关闭。可显式配置，在输入预算内引用历史测试、Python 构建、失败退出、文件结构或用户确认约束的证据。
引用仅作为历史资料，评测保持关闭。 [配置示例](examples/project-memory.toml) [记忆说明](docs/MEMORY.md)
已有试验可按明确计划生成只读汇总，包含缺失项、失败费用和未知用量，见
[REPORTING](docs/REPORTING.md)。该报告入口不启动模型或容器。
新试验可先登记固定计划，再显式分配独立 Agent/grader run；重复项和失败不会被替换，见
[TRIALS](docs/TRIALS.md)。登记、查询和登记报告也不启动模型或容器。
显式脚本批次可用 eval inspect-batch/run-scripted 完成校验、逐项运行及独立评分，见
[BATCHES](docs/BATCHES.md)。它不读取模型凭据或转为实时模型调用，中断和审批等待会停止后续调度。
实时批次输入可先用 `eval inspect-live` 只读核对公开模型身份、逐项预算和完整登记范围；
无需 API Key。显式 `eval run-live` 再进行严格沙箱预检、解析配置并顺序执行/独立评分，
可能产生模型费用，见同一文档；本项目的付费模型验收仍待运行。
