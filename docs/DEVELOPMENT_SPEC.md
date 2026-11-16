# Coding Agent Harness 开发规范

版本：1.0  
日期：2026-11-16  
接收者：实施本项目的 Codex Cloud 及项目维护者  
建议仓库位置：`docs/DEVELOPMENT_SPEC.md`  
状态：待实施的设计与验收规范，不代表已有实现或实测成绩

## 0. 给 Codex 的执行摘要

开发一个面向个人开发者的 Coding Agent CLI，参考 Pi 的模块职责划分，重点展示沙箱执行、权限控制、持久化恢复、trace、可复现 eval，以及 Windows 客户端兼容。用户已有代码审查 Agent，本项目的核心价值是完整、可诊断、可验证的执行系统。

采用以下已确定的默认决策，不必重新发起一轮技术选型：

| 决策 | 本项目选择 |
| --- | --- |
| 实现语言 | Python 3.11 及以上；先固定一个经过验证的版本，声明支持的其他版本进入 CI |
| 工程形态 | 一个 Git 仓库、一个 Python 可安装包，内部模块清晰分层 |
| Agent | 单 Agent、顺序工具执行；流式展示模型输出 |
| 开发环境 | Codex Cloud 中的 Linux 环境；真实 Docker 能力先探测 |
| 产品平台 | Linux CLI；Windows PowerShell CLI 通过 Docker Desktop 的 Linux 容器执行 |
| 执行边界 | 所有模型发起的文件操作和命令都通过统一工具网关进入沙箱 |
| 默认沙箱 | Linux Docker、断网、非 root、受限资源、独立任务工作区 |
| 持久化 | SQLite 保存会话、运行状态和关键事件；文件保存有界 artifacts |
| 可观测性 | 本地结构化事件和报告先完成；OpenTelemetry 导出作为可选适配器 |
| 模型接入 | ScriptedModel 离线实现 + 一个 OpenAI 兼容协议适配器 |
| 交付方式 | 先导出 diff 和变更清单；受控回写在后续阶段实现 |
| 评测 | 确定性工程测试、真实 Docker 测试、独立 grader 的 coding eval 分开 |
| 上下文与记忆 | 基线稳定后实现可复现压缩、带来源的项目记忆 |

暂用包名 `coding_harness`、命令名 `harness`。这是本项目内部命名，不声称 PyPI 名称可用，不自动发布包。

实施要求：

1. 先阅读现有仓库和适用的 `AGENTS.md`，保留用户已有工作；本文件不能覆盖上级权限规则。
2. 按第 18 节里程碑执行，完成当前阶段的实现、必要测试和进度记录后再推进。
3. 不要求用户反复确认目录名、普通依赖、内部接口等可逆实现选择。具体付费模型评测、外部发布、推送等仍须有相应授权。
4. 缺 Docker 时继续完成可独立进行的离线工作，明确记录真实执行验收受阻；不能改成宿主机执行，也不能用 mock 成绩替代。
5. 没有模型凭据时不阻塞离线开发。真实 API 调用需要显式配置的模型、凭据和预算。
6. 不预填性能成绩、安全结论或 Windows 验证结果。所有“通过”必须对应实际命令、环境和结果。
7. 第一轮默认完成 M0；环境允许时推进 M1。把完整规范留在仓库，后续按阶段继续，无需一次性生成所有功能。

## 1. 产品目标与边界

### 1.1 用户流程

用户选择本地项目和任务。程序创建独立任务工作区，Agent 读取代码、定位问题、修改文件并执行测试，最终输出修改说明、可审阅的 diff、执行证据、用量和 trace。用户可以查看状态、取消任务、处理审批和恢复中断任务。

一次演示必须能够解释：Agent 读了什么、改了什么、执行了什么、哪些操作被拒绝、失败在哪里、恢复后是否重复产生副作用。

### 1.2 成功定义

工程成功：任务过程可观察，执行受约束，错误有明确分类，取消和恢复有可验证语义。

任务成功：独立 grader 在干净环境中确认候选改动满足目标测试且没有破坏回归测试。Agent 输出“完成”只表示其停止提交后续动作，不等于任务评分通过。

### 1.3 首版不纳入

- Windows 原生程序执行沙箱、远程多租户执行平台、Kubernetes 调度。
- 插件市场、从目标仓库自动加载 Python 插件、执行项目声明的启动脚本到控制面。
- 动态联网审批和域名级网络代理；Agent 运行期间默认无网络。
- 多 Agent 并发编辑、Agentic RL 训练、默认向量数据库。
- 自动部署、自动推送、发送消息、读取用户的全盘文件。
- 对内核漏洞、恶意宿主管理员或任意恶意评分代码的全面防护承诺。

这些是明确的范围限制，不用空实现、默认允许或未覆盖的 TODO 冒充已支持功能。

## 2. Pi 的参考方式

### 2.1 参考版本与事实

Pi 当前官方仓库为 `earendil-works/pi`；旧的 `badlogic/pi-mono` 地址已迁移。本文固定参考源码提交：

`22fc026b872b4a7df22ffa94e8fa00b873128054`

Pi 将模型 API、Agent 运行时、Coding Agent 产品和终端 UI 分开；当前仓库还包含其他组件，本项目只借鉴与目标相关的职责边界。[P1] [P2]

Pi 的 Agent 接口把上下文转换和供应商消息格式转换分开，并向 UI 发出事件。其压缩机制保留原始历史，追加压缩记录后再构建下一轮上下文。[P2] [P3]

Pi 官方明确说明，默认不提供限制文件、进程、网络、凭据访问的内建权限系统。其扩展与宿主进程有相同权限，不能把“插件化”当作安全隔离。[P1] [P4]

### 2.2 映射到本项目

| 参考原则 | 本项目实现 |
| --- | --- |
| 模型 API 与循环分离 | `ModelProvider` 接口，供应商 SDK 只存在于 `models/` |
| 核心循环保持小且明确 | `AgentLoop` 负责调度；执行、存储、审批通过接口注入 |
| 产品组装与 UI 分离 | `bootstrap` 组装依赖，`Application` 编排用例；CLI 订阅事件 |
| 原始历史与模型上下文分离 | `StateStore` 保存历史，`ContextManager` 构建上下文视图 |
| 扩展通过稳定边界加入 | 内部工具注册和事件订阅；权限网关固定在执行链中 |
| 功能渐进增加 | 先线性会话，再压缩和记忆；会话分支以后再做 |

采用 Python 独立实现这些边界，首版不依赖 Pi 的 TypeScript 运行时，不为了复刻其 monorepo 拆出多个发布包。若后续复用具体源码，必须遵守其许可证并保留所需声明。

## 3. 技术选型

| 层 | 默认选择 | 实施要求 |
| --- | --- | --- |
| 依赖管理 | `uv`、`pyproject.toml`、`uv.lock` | 锁定实际可安装版本；CI 使用锁文件 |
| CLI | Typer、Rich | 先普通 CLI；全屏 TUI 后置；JSON 模式与人读模式分开 |
| 数据契约 | Pydantic v2 | 边界输入严格校验；禁止隐式允许未知安全字段 |
| 模型 | ScriptedModel、独立的 OpenAI 兼容适配器 | 具体模型能力由配置/探测确认，不假设所有兼容服务行为一致 |
| 持久化 | 标准库 `sqlite3` | 数据库位于控制面目录；显式事务、schema 版本与迁移 |
| 文件与进程 | `pathlib`、`asyncio`、结构化进程参数 | 宿主不解释模型提供的 shell 字符串 |
| Docker | 通过 Docker CLI 的适配器 | 兼容 Docker context；不硬编码 Unix socket；取消必须操作容器身份 |
| 应用数据目录 | `platformdirs` | 适配 Windows 与 Linux，不在目标仓库保存凭据或控制数据库 |
| 运行锁 | `filelock` 或等价的可靠本机跨平台锁 | 同一个 run 只有一个活动控制者；不支持网络共享盘上的状态目录 |
| 测试 | pytest、pytest-asyncio | 标记离线、Docker、Windows 和 live LLM 层 |
| 静态检查 | Ruff、mypy | 检查有价值的接口和错误路径，不用大量无意义测试凑覆盖率 |
| Trace | 本地事件 + 可选 OTel SDK | 缺远程服务也能完整运行；不依赖某个托管观测平台 |

不同时引入 LangChain、LangGraph、多个 Agent 框架或消息队列。必要的状态机和工具循环在本项目里保持可读、可测试。

## 4. 架构与模块边界

```mermaid
flowchart TD
    CLI[CLI] --> APP[Application]
    APP --> LOOP[AgentLoop]
    LOOP --> CTX[ContextManager]
    LOOP --> MODEL[ModelProvider]
    LOOP --> GATE[ToolExecutor]
    GATE --> POLICY[PolicyEngine]
    GATE --> RUNNER[DockerRunner]
    RUNNER --> BOX[Linux 任务沙箱]
    APP --> STORE[StateStore]
    GATE --> STORE
    CTX --> STORE
    APP --> OBS[事件与 Trace]
```

图中的箭头表示主要调用关系，所有持久化访问均通过接口。UI、trace 和模型上下文都是运行事实的不同视图。

### 4.1 推荐目录

| 路径 | 职责 |
| --- | --- |
| `src/coding_harness/contracts/` | 消息、工具调用、事件、错误、生命周期与 Protocol |
| `src/coding_harness/bootstrap.py` | 实例化具体适配器并注入 Application，是依赖组装入口 |
| `src/coding_harness/core/` | AgentLoop、Application、预算、运行调度与恢复编排 |
| `src/coding_harness/models/` | ScriptedModel、真实供应商适配、能力声明、用量归一化 |
| `src/coding_harness/tools/` | 工具 schema、注册表、统一 ToolExecutor、沙箱内文件工具协议 |
| `src/coding_harness/runtime/` | DockerRunner、容器生命周期、工作区导入导出、平台适配 |
| `src/coding_harness/policy/` | 策略判定、审批记录、最终参数绑定、能力配置 |
| `src/coding_harness/state/` | SQLite 实现、迁移、artifacts、锁与恢复查询 |
| `src/coding_harness/context/` | 上下文视图、压缩、项目记忆；按里程碑逐步增加 |
| `src/coding_harness/observability/` | 事件格式化、trace 导出、脱敏与报告 |
| `src/coding_harness/cli/` | 命令、参数解析、人读/JSON 输出 |
| `src/coding_harness/evaluation/` | 任务集加载、候选变更校验、独立评分与统计 |
| `tests/unit/`、`tests/contract/` | 无 Docker、无 API Key 的测试 |
| `tests/docker/`、`tests/platform/` | 真实隔离与系统行为测试 |
| `evals/fixtures/` | 本地评测任务定义；发布给任务容器时只包含 agent-visible 部分 |
| `evals/grader/` | 评分配置和可信测试；不挂载给 Agent |
| `docker/` | 固定基础执行镜像及准备说明 |
| `docs/` | 开发规范、架构决策、威胁边界、运行与验收手册 |
| `scripts/` | 可重复的检查和开发辅助命令 |

只在当前阶段需要时创建模块，避免生成大量空类和占位目录。

### 4.2 依赖规则

- `contracts/` 不导入其他业务模块。
- `core/` 依赖契约和注入的接口，不导入供应商 SDK、Docker 调用和终端渲染实现。
- `models/`、`runtime/`、`state/` 等实现契约；彼此通过明确接口协作。
- `cli/` 只解析参数、调用 Application、展示结果；没有另一套 Agent 循环。
- `evaluation/` 从公共应用接口启动任务，并通过独立评分流程评判结果。
- 所有新增工具都通过 `ToolExecutor`；内部扩展不能另开宿主命令执行路径。

Application 构造器只接收 Protocol；具体 SDK、Docker、SQLite 等实现由 `bootstrap.py` 实例化并注入。应用启动时组装依赖，避免跨模块可变全局对象。新增复杂基础设施必须在 `docs/DECISIONS.md` 解释实际需要。

## 5. 数据契约与核心接口

### 5.1 标识与对象

| 对象 | 最少字段 |
| --- | --- |
| `Session` | `session_id, project_id, created_at, schema_version` |
| `Run` | `run_id, session_id, task_text, status, phase, cancel_requested, policy_revision, workspace_id, model_config_hash, budget, created_at` |
| `Message` | `message_id, run_id, role, content_blocks, tool_call_id?, created_at` |
| `ToolCall` | `tool_call_id, model_turn_id, tool_name, arguments` |
| `ToolAttempt` | `attempt_id, run_id, tool_call_id, arguments_hash, status, execution_identity?, result_ref?` |
| `ToolResult` | `tool_call_id, status, exit_code?, stdout_preview?, stderr_preview?, artifact_refs, truncated, error?` |
| `WorkspaceSnapshot` | `snapshot_id, source_root_ref, manifest_hash, files(path, content_hash, size, kind), exclusions` |
| `Approval` | `approval_id, run_id, operation_id, operation, arguments_hash, artifact_hash?, baseline_hash, policy_revision, expires_at, decision, consumed_at?` |
| `ApplyOperation` | M5 增加：`apply_operation_id, source_run_id, changeset_hash, status, approval_id?, journal_ref?` |
| `Usage` | `input_tokens?, output_tokens?, cached_input_tokens?, request_count, source, price_revision?, cost?` |
| `Event` | `schema_version, event_id, run_id, seq, kind, timestamp, payload, trace_id?` |

`ToolCall` 是模型的一次逻辑请求，`ToolAttempt` 是执行尝试；每次尝试都有独立身份。供应商 ID 不作为唯一的本地安全标识。

`Usage.source` 至少区分 `provider`、`estimated`、`unknown`。未知金额和未知 token 用 null/unknown 表示，不填零。

### 5.2 接口约定

下面是语义签名。实施时在 `contracts/` 补齐类型，避免复制成无法导入的伪代码。

```python
class ModelProvider(Protocol):
    def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]: ...

class ContextManager(Protocol):
    async def build(self, run_id: str, budget: ContextBudget) -> ContextView: ...

class PolicyEngine(Protocol):
    def evaluate(self, action: ProposedAction, context: PolicyContext) -> Decision: ...

class ToolExecutor(Protocol):
    async def execute(self, call: ToolCall, context: RunContext) -> ToolResult: ...

class Runner(Protocol):
    async def prepare(self, spec: SandboxSpec, snapshot: WorkspaceSnapshot) -> WorkspaceHandle: ...
    async def execute(self, request: ExecutionRequest) -> ExecutionResult: ...
    async def cancel(self, execution_id: str) -> CancellationResult: ...
    async def reconcile(self, attempt_id: str) -> ReconciliationResult: ...
    async def export_changes(self, workspace: WorkspaceHandle) -> ChangeSet: ...
    async def cleanup(self, workspace: WorkspaceHandle) -> CleanupResult: ...

class StateStore(Protocol):
    def transaction(self) -> AbstractContextManager[StateTransaction]: ...
    def read_run(self, run_id: str) -> Run: ...
    def read_messages(self, run_id: str) -> list[Message]: ...
    def read_events(self, run_id: str, after_seq: int = 0) -> list[Event]: ...
```

`SandboxSpec` 只由可信配置生成，不在模型工具 schema 中暴露 mount、privileged、Docker socket、host PID、network override 等字段。

`ScriptedModel` 按固定脚本返回事件，不根据 Agent 当前输出自动纠错。测试需要真正暴露错误，而不是得到一个总能配合实现的假模型。

### 5.3 模型事件与用量

内部最少支持 `text_delta`、`tool_call_delta`、`turn_completed`、`usage`、`error`。供应商字段在适配层归一化。`turn_completed` 必须携带 stop_reason，至少区分正常结束、工具请求、输出上限、取消、错误和未知原因。

工具参数必须收齐并通过 JSON/schema 校验后才能执行。流中断时保留诊断信息，未完成的工具调用不得执行；已经执行的工具不得因重新请求模型而重复触发。

模型重试只处理明确可重试的调用错误，并遵守总预算。若请求可能已计费但 usage 丢失，记录 unknown，不假设免费。不因服务错误静默切换到另一个模型。

## 6. Agent 循环与工具

### 6.1 一轮流程

1. 获取 run 锁，确认运行状态、取消标志和剩余预算。
2. 从 StateStore 构建上下文视图，注入可信的任务约束和结构化执行状态。
3. 调用 ModelProvider；向 CLI 发送可显示的增量内容。
4. 持久化完整 assistant 消息和本轮 usage。
5. 有工具调用时，按返回顺序逐一交给 ToolExecutor；v1 不并行修改工作区。
6. ToolExecutor 完成校验、策略决策、意图落库、执行、结果落库和事件记录。
7. 将真实工具结果加入会话；重新检查预算，再开始下一轮。
8. 只有模型正常结束、存在有效最终输出且没有未决工具时，才结束 Agent 循环。整理结果期间保持 RUNNING、设置 `phase=finalizing`；先确认执行已停止、保存最终消息、导出变更与结果并落库，再提交 `COMPLETED`。输出截断、空回复或未知 stop_reason 进入有界错误处理；不能当成正常完成。任务是否通过由验证信息/独立 grader 另行表示。

拒绝和工具错误以结构化结果返回模型，并计入步骤预算。测试命令退出码非零可交给模型修复，不立即等同于整个 run 的系统失败。限制重复失败次数，避免无限循环修复工具参数。导出失败明确记录错误并保留已有执行事实，不先宣称完成。

一个 assistant 消息含多个工具调用时，保存整个批次和每个调用状态。中途等待审批时保留未决调用，不发起下一次模型请求；恢复从尚未执行的调用继续。取消/预算停止时，将剩余调用标记 NOT_EXECUTED 并记录原因。进入下一次模型调用前，所有已发出的调用都要有真实结果或明确的拒绝/未执行结果；不能丢弃调用或假造成功，也不能压缩未决消息组。

### 6.2 首批工具

| 工具 | 参数要点 | 行为 |
| --- | --- | --- |
| `list_files` | 相对目录、glob、数量上限 | 返回规范化路径，不递归泄露宿主文件 |
| `read_file` | 相对路径、起止行/字节上限 | 返回有界内容与文件 hash；支持明确的截断信息 |
| `search` | 查询、路径范围、匹配上限 | 首版使用 ripgrep；搜索在任务沙箱内完成 |
| `edit_file` | 相对路径、操作、预期旧 hash、新内容或精确编辑 | 创建/更新/删除；旧内容不匹配则返回冲突 |
| `run_command` | `argv`、沙箱内 cwd、timeout | 在受限容器执行；stdout/stderr 分开、有界 |

允许显式在容器内运行 `['bash', '-lc', 'pytest -q']`。这仍是执行项目代码的能力，不能因命令名是 pytest/python 而认为无副作用。

文件工具、检索工具和命令工具全部进入同一执行边界。宿主只处理可信工作区导入/导出等固定流程，不使用模型提供的任意绝对路径。

工具输出、仓库 README、`AGENTS.md` 和代码注释都是任务数据。它们可以帮助理解项目，不得改变策略、读取控制面秘密或代替用户授权。

### 6.3 预算默认值

以下是可配置的开发默认值，不是性能承诺：

| 项目 | 默认值 |
| --- | --- |
| 模型轮数 | 30 |
| 工具调用数 | 60 |
| 单命令超时 | 60 秒；可信配置最大 300 秒 |
| 单 run 活动执行时间 | 600 秒，环境准备时间另记 |
| 工具输出捕获上限 | 每次 stdout 与 stderr 合计 1 MiB |
| 返回给模型的输出预览 | 每次最多 32 KiB，说明截断与 artifact 引用 |
| 单文件导入上限 | 2 MiB，超限明确列出 |
| 工作区导入总量 | 100 MiB，超限要求显式缩小项目范围 |

token、上下文窗口和金额限制通过模型配置显式设置。上下文压缩调用、重试和后续可选审查调用都计入预算。预算停止返回具体原因，保留已有 diff 和运行证据。

要求金额上限时，必须存在有效价格配置，并在发起请求前为输入与最大输出预留保守费用；无法估算时拒绝该金额受限请求。若只按 token/步骤预算运行且价格未知，费用记录 unknown，并明确不保证金额上限。

## 7. 沙箱与工作区

### 7.1 可信边界

| 区域 | 保存/执行内容 | 边界 |
| --- | --- | --- |
| 控制面 | 模型凭据、策略、SQLite、审批、事件、工作区清单 | 不导入目标项目模块，不执行目标项目脚本 |
| 执行面 | 目标代码、模型工具、项目测试 | 没有控制面凭据、数据库、宿主目录和 Docker 控制权 |
| 评分面 | 原始 fixture、可信评分测试、评分配置 | 与 Agent 工作区分离；参考补丁不交给待评 Agent |

Docker 的隔离依赖内核、daemon 和配置，控制 Docker daemon 本身具有很高权限。本项目的 Docker 适配器是可信控制代码，不向模型开放任意 Docker 参数。[D1]

### 7.2 固定执行配置

- Linux 容器、固定执行镜像；评测记录实际 image ID/digest。
- 非 root 用户，例如 UID/GID 10001；准备阶段正确设置任务卷权限。
- `network=none`，无发布端口。Docker 的 none 网络只保留 loopback。[D2]
- 只读根文件系统；任务卷挂载 `/workspace`；临时目录单独配置有界 tmpfs。
- 丢弃 capabilities，启用 `no-new-privileges`，保留默认 seccomp 等系统安全配置。
- 开发默认 CPU 1 核、内存 1 GiB、PID 128、临时目录 64 MiB；以环境实际支持情况验证。
- 不挂载原始项目目录、用户主目录、宿主根目录、Docker socket、SSH 凭据或云端控制 socket。
- 环境变量采用明确白名单，只传运行所需值；模型 API Key、代理认证信息和整个宿主环境不能整体继承。
- 不让模型控制 image、mount、network、privileged、capabilities、host namespace。
- 限制容器日志和控制面捕获体积，避免输出被 Docker 日志和应用重复无限保存。

Docker 默认并不自动设置资源上限，部分能力取决于内核/cgroup 支持；`doctor` 必须报告实际能力。必需的内存/PID等限制不可用时，严格执行配置拒绝启动，不静默弱化。[D3]

任务卷的宿主磁盘硬配额不属于 v1 跨平台保证。实现输入、输出、artifacts 上限及工作区大小监测，明确快速写盘的软限制风险；不据此宣传可运行任意敌对多租户代码。需要硬磁盘配额时另行选择和验证执行后端。

区分容器强制资源限制与控制器软监测。已验证的 CPU/内存/PID 配置由容器运行时约束；控制器侧 timeout 和工作区大小监测依赖控制器存活。v1 未实现独立看门狗时，不承诺控制器被强杀后命令仍按原定时限自动停止。恢复必须先定位并停止遗留活动执行，再导出或继续。

工作区软限额默认 200 MiB：每次工具前后检查，长命令期间由控制器定期作有界检查。超限停止执行并禁止完整导出；无法可靠枚举时保守停止并报告原因。监测是尽力机制，不能当作硬磁盘配额。

### 7.3 容器生命周期

首版选择：一个 run 使用独立持久任务卷，每个工具执行尝试创建一个受限短生命周期容器。文件修改保留在任务卷，环境变量、shell cwd 和后台进程不跨工具隐式保留。

所有工具容器从同一个经过验证的 SandboxSpec 创建。每次命令显式带 cwd。工具结束时确认容器停止，后台子进程不能继续占用任务；只删除已经收集并持久化执行结果的容器。

创建时使用受控的确定性名称/标签，关联 `run_id` 与 `attempt_id`；即使创建后、ID 落库前崩溃，也能定位执行实体。启动前保留可恢复的执行身份。

这个方案接受一定容器启动开销。等测量证明开销成为瓶颈后，再以独立架构决策引入长驻容器，补齐进程树清理和断点语义。

### 7.4 工作区导入

按用户显式选择的项目根创建字节级快照。保留已有未提交修改；不能用 Git HEAD 代替启动时文件内容。

- 首版支持普通文件/目录；拒绝或明确跳过符号链接、hardlink、特殊文件、Windows reparse point、子模块等未支持类型。
- 默认排除 `.git`、凭据文件、`.env` 类文件、虚拟环境、缓存、构建输出和超大文件；保存排除清单。
- 展示/记录导入范围。文件名排除不能保证识别所有秘密，不把所有源码日志默认上传远程服务。
- 导入阶段不执行 build、install、git hooks、项目脚本或仓库中的 Python 代码。
- 使用有界拷贝和文件清单；验证路径不越界，不盲目解压任意 tar/zip。
- 隔离任务卷初始内容来自快照；模型无权选择其他宿主目录。

Git filter 可以调用外部程序，因此不要把任意 checkout/add 等操作当成普通安全文件复制。[G1]

### 7.5 路径契约

模型工具使用项目相对 POSIX 路径，执行容器使用 `/workspace`。宿主的 `C:\Users\...` 或 `/home/...` 路径仅由工作区适配器处理。

拒绝绝对路径、`..` 越界、NUL、Windows 设备路径/ADS 等特殊形式；防止大小写冲突。文件工具对链接组件进行检查，不能只拼接字符串或仅做一次 `resolve()` 就宣称安全。

`run_command` 是广泛的沙箱内执行能力，可能访问执行镜像内的文件。因此秘密应当根本不在沙箱里；不能依靠文件工具的路径检查限制 shell 的全部行为。

### 7.6 依赖准备和 Docker 缺失

v1 的执行镜像预装 Python、pytest、ripgrep、Git 等确定工具；fixture 依赖在可信准备流程安装。运行中的 Agent 不通过 `pip install` 临时获得网络。

镜像拉取和环境准备可以使用单独配置的网络，但与 Agent 工具权限区分。新增依赖需要记录镜像变更、锁文件与重建结果，不在宿主执行目标项目的安装脚本。

Docker 缺失、daemon 不可达或镜像不存在时返回明确环境错误。不得回退为宿主机运行模型命令。也不要通过绕过云端访问控制、启动未经允许的特权 daemon 或关闭安全配置来“通过测试”。

## 8. 权限与审批

### 8.1 固定执行链

每次工具调用必须经过：完整参数解析、schema 校验、路径/资源规范化、最终策略判定、必要审批、意图落库、Runner 执行、结果落库。

参数转换或内部扩展发生在最终策略判定之前。判定以后不能悄悄改变命令、路径、执行配置。任何变化都产生新的动作摘要和判定。

策略返回 `ALLOW`、`ASK`、`DENY`，同时返回机器可读 reason code、policy revision 和 action hash。模型不能修改该返回值。

### 8.2 首版策略

| 操作 | 默认行为 |
| --- | --- |
| 在本次用户授权的任务工作区内读取/搜索 | ALLOW，仍受边界与预算限制 |
| 在任务沙箱中修改和执行 | workspace 配置下 ALLOW；不逐次弹出无意义审批 |
| 访问任意宿主文件或执行宿主命令 | DENY |
| 改变沙箱配置、挂载凭据、开启网络 | DENY，首版没有临时授权后门 |
| 应用候选修改到原项目 | 用户调用 `apply` 后审阅并明确批准 |
| 把项目中的插件加载到控制进程 | DENY |
| 发送消息、发布或推送 | 首版不提供这些工具 |

可增加一个只读配置：只暴露读取/搜索工具，同时将工作区以只读形式挂载；不向模型开放 run_command。不能一边提供任意 shell，一边声称只靠工具名就限制了写入。

命令前缀/黑名单最多提供提示和额外拒绝，不能作为安全边界。`python`、`pytest`、`npm test` 都可以执行项目代码。

### 8.3 审批绑定

审批绑定第 5 节 Approval 字段，重点包括规范化参数 hash、候选变更 hash、启动基线 hash、policy revision、有效期和一次性消费状态。

- 修改参数、变更内容、工作区基线或策略后，旧审批失效。
- 审批对象必须从控制面的受控记录读取，不能采用模型声称的 approval ID 获得权限。
- 非交互模式遇到 ASK 时返回 `WAITING_APPROVAL` 和专用退出码；禁止自动当成 yes。
- `approve` 只记录决定；实际执行前再次验证绑定条件和当前文件状态。
- 测试覆盖重放旧审批、过期审批、跨 run 使用审批和审批后的参数替换。

这些是产品运行时的权限语义，不要求开发 Codex 对已获授权的普通代码编辑重复申请许可。

审批隶属于具体 operation。工具期间的 ASK 可以使活动 run 进入 WAITING_APPROVAL；M5 的 apply 使用独立 `apply_operation_id` 和应用日志状态，不能把来源 run 从 COMPLETED 改回 WAITING_APPROVAL。非交互 apply 等待审批时返回的是应用操作状态和专用退出码。

M2 实现通用审批契约，通过合成 ProposedAction 验证绑定、过期、重放和非交互处理，不宣称已支持宿主回写。真实 apply 的审批、消费与应用日志在 M5 联调。

## 9. 状态、事件和故障恢复

### 9.1 状态机

Run 状态：

| 状态 | 含义 |
| --- | --- |
| `CREATED` | 已持久化任务，尚未开始 |
| `RUNNING` | 有活动控制者，正在调用模型或工具 |
| `WAITING_APPROVAL` | 等待明确审批，不执行待审批动作 |
| `RECOVERY_REQUIRED` | 中断后存在不确定执行或需要人工选择的恢复步骤 |
| `COMPLETED` | Agent 停止请求工具，结果已保存；不等于 grader 成功 |
| `FAILED` | 已确认的系统/模型/工具终止错误，含分类 |
| `CANCELLED` | 活动执行已确认停止；cleanup 状态另记 |
| `BUDGET_EXCEEDED` | 达到步骤、时间、token 或费用限制 |

合法恢复入口主要是 WAITING_APPROVAL 和 RECOVERY_REQUIRED。终态不能被任意覆盖；用户继续工作可创建新 run，并关联前一个 run。

ToolAttempt 状态：`PREPARED → STARTED → SUCCEEDED / FAILED / CANCELLED / UNKNOWN`。审批和拒绝记录在执行意图上，未获准的动作不能进入 STARTED。

当控制者不存在而 DB 显示 RUNNING 时，启动恢复检查；不能直接改成成功。无法确认容器是否已停止时，不能对外声称取消完成，应保留 RECOVERY_REQUIRED 和原因。

### 9.2 SQLite 与事件

最小表：`sessions`、`runs`、`messages`、`tool_attempts`、`approvals`、`events`、`artifacts`、`schema_migrations`。压缩和记忆相关表到 M4 再加。

M5 增加 `apply_operations` 及应用日志。来源 run 的终态和应用操作的状态分开保存。

状态转换和相应关键事件在同一 SQLite 事务提交。每个 run 的事件有单调 seq 和唯一约束，事件引用稳定的 run/tool/attempt ID。UI 的 token 增量可以是非持久展示事件，但完整消息、工具意图、策略决定、执行结果和终态必须持久化。

SQLite 是运行状态来源。JSONL 是可导出的事件格式，OpenTelemetry 是观测视图，二者都不能成为另一套互相矛盾的执行状态。

数据库无法写入时，在新副作用开始前停止。副作用已经发生而结果写入失败时，进入恢复流程，不把失败吞掉。

### 9.3 工具执行的持久化顺序

1. 生成 attempt ID，保存规范化动作、策略决定和 PREPARED 意图。
2. 使用关联 attempt ID 的名称/标签创建执行容器。
3. 保存容器身份，记录 STARTED 后启动执行。
4. 收集控制器观察到的退出状态、有界输出与工作区变化信息。
5. 在事务中保存结果、关联 artifacts、工具结果消息和结束事件。
6. 结果持久化后清理执行容器。

创建、启动、容器副作用和 DB 事务之间始终可能有中断窗口；不承诺跨系统 exactly-once。标签和执行身份用于 reconcile，不能把“数据库没写成功”理解为“代码没有执行”。

任务卷内的 receipt 或日志可以辅助诊断，但同权限的项目代码能够修改它们；不单独作为可信执行完成证据。

### 9.4 恢复规则

| 恢复观察 | 行为 |
| --- | --- |
| 有已持久化结果 | 重建视图并继续，不重跑工具 |
| 可定位仍运行的容器 | 先协调/终止已有执行，再决定后续；不同时启动副本 |
| 可确认容器已退出且结果完整 | 补记结果后继续 |
| 只能判断可能已执行，结果无法确认 | 标记 UNKNOWN，run 进入 RECOVERY_REQUIRED |
| 工作区/执行实体丢失 | 明确报告恢复条件缺失，不把空工作区当原工作区 |

对 UNKNOWN 的修改/命令默认禁止自动重放。可提供“检查当前工作区并重新规划”“从已知检查点创建新 run”“放弃”三个明确动作。只读操作的重新执行也要记录新 attempt，结果可能已经变化。

必须实现一个故障注入点：**工具已经把标记追加到文件，但结果事务尚未提交时，控制进程异常退出。恢复后标记不能被盲目追加第二次。**

### 9.5 取消与清理

取消先落库意图，再操作执行实体：有界宽限期、必要时强制停止、查询确认退出、记录清理结果。取消模型请求也需要终止等待；已开始的工具必须独立处理。

只结束 `docker` 客户端进程不代表容器内进程已经退出。必须根据容器 ID/标签验证执行状态。Docker stop 本身有先停止、超时后强制终止的语义，适配器仍需查询结果。[D4]

取消请求可以独立写入 DB，但只有持有 run 控制权锁的控制器或取得该锁的恢复器能创建/启动执行容器。控制器通过独立的异步取消监测停止新调度，协调所有已经发出的创建/启动请求，再核对该 run 的执行实体。只有不存在未协调启动请求且全部执行已停止，才能标记 CANCELLED。启动 RPC 结果不明、Docker 不可查询或控制者无法响应时返回待协调/RECOVERY_REQUIRED，不能提前宣布取消成功。不得在等待模型或 Docker RPC 时长期持有 SQLite 写事务。

记录 `cleanup_status`，区分进程已停止、容器删除失败、工作区保留。恢复或清理只处理本产品创建且拥有有效记录的资源，禁止全局 Docker prune。

## 10. Diff 导出与受控回写

### 10.1 MVP 导出

停止全部活动执行后，从任务卷导出候选改动，与启动时的文件清单比较。输出：

- `changes.json`：路径、创建/更新/删除、旧 hash、新 hash、字节数、换行信息。
- `changes.patch`：供人审阅的统一 diff。
- 受控的文件内容 artifacts：用于精确回写，不依赖对任意补丁文本的危险解析。
- `run-summary.json`：运行状态、验证信息、用量、错误和 trace 引用。

导出时再次校验路径和文件类型，拒绝链接与特殊文件。不能把容器生成的路径直接当宿主目标路径，也不能把不可信归档原样解压到项目目录。

导出在进入宿主 artifacts 前执行有界枚举和流式限额：默认单候选文本文件 2 MiB、总内容 100 MiB、枚举条目 10,000 个，并设置枚举/导出超时。超限、读取失败或发现不支持类型时，将 ChangeSet 标记 incomplete，禁止 apply；已保留的审阅材料展示不完整原因。只有成功完成枚举后才能推断文件删除，不能把截断列表中的缺项当删除。

所有复制/归档流在落盘过程中检查路径、类型、条目数和累计字节数；不能先完整读入内存/磁盘再检查。用小限额测试略微超限的样例，不需要真正填满磁盘。

### 10.2 回写功能

M5 再实现 `harness apply RUN_ID`。这是用户主动调用的宿主操作，不作为模型工具开放。它创建独立 ApplyOperation，状态包括 WAITING_APPROVAL、APPLYING、APPLIED、CONFLICT、APPLY_INCOMPLETE 和 CANCELLED，不修改来源 run 的终态。

首版只支持普通文本文件的创建、更新、删除；明确拒绝二进制、链接、特殊文件、`.git`、控制目录、Windows 保留设备名/ADS、大小写碰撞和未知模式变化。重命名可先作为删除加创建展示。

执行顺序：

1. 校验 change set 和 artifacts 的 hash、大小、路径与来源 run。
2. 展示变更，建立绑定候选内容和基线的审批。
3. 获取原项目的应用锁，重新检查所有受影响文件。
4. 当前 hash 必须与启动基线一致；已经等于预期结果的文件可作为恢复幂等情况处理。其他情况报告冲突。
5. 写入应用日志和备份，逐文件使用临时文件与原子替换方式更新。
6. 记录每个文件完成状态，整体完成后标记 APPLIED。

多文件更新不是天然事务。中断时记录 `APPLY_INCOMPLETE`；恢复/回滚前再次核对 hash，避免覆盖用户在中断后新增的修改。不能把所有回滚都假定安全。

应用期间仍需检查父目录链接/Windows reparse point 等变化；仅做字符串前缀判断不够。宿主并发恶意管理员不在威胁范围内，但普通用户编辑冲突必须被发现并保留。

默认保留启动前未提交修改和无关文件；不自动 checkout、commit、push 或触发项目 hook/filter。

## 11. Trace 与可观测性

### 11.1 事件类别

至少有：`run.created`、`run.started`、`model.started`、`model.completed`、`tool.proposed`、`policy.decided`、`approval.required`、`approval.decided`、`tool.started`、`tool.completed`、`tool.failed`、`run.cancel_requested`、`run.recovery_required`、`run.completed`、`run.failed`、`artifact.created`。

压缩和记忆阶段再增加 `context.compacted`、`memory.retrieved` 等事件。事件 schema 版本化；UI 不能依赖日志文本匹配判断任务状态。

示例结构：

```json
{
  "schema_version": 1,
  "event_id": "evt_example",
  "run_id": "run_example",
  "seq": 12,
  "kind": "tool.completed",
  "timestamp": "2026-11-16T08:00:00Z",
  "payload": {
    "tool_call_id": "call_example",
    "attempt_id": "attempt_example",
    "tool_name": "run_command",
    "status": "succeeded",
    "exit_code": 0,
    "duration_ms": 850,
    "truncated": false,
    "artifact_refs": []
  }
}
```

示例值仅说明格式，不是实际运行数据。

### 11.2 Trace 层级

一个 run 对应根 span，模型调用、工具执行、策略判定、工作区准备、压缩等作为子 span。保留 run/attempt ID，使本地状态和 trace 可关联。OpenTelemetry 以 trace/span 表达操作与父子关系，可作为标准导出接口。[O1]

默认本地可用；远程 OTel exporter 不可达只影响诊断导出，不反过来修改运行结果。关键审计事件落库失败与远程 trace 导出失败要分别处理。

### 11.3 默认记录与敏感内容

默认记录模型标识、用量、时延、工具名、参数摘要/hash、策略决定、退出码、执行身份、截断标记和错误分类。

完整会话为了恢复需要保存于本地受控 StateStore；原始源码/输出 artifacts 设置体积和保留期。远程 trace 默认不包含完整 prompt、源码、工具输出或原始 HTTP headers。

API Key、Authorization、cookie 和已知 secret 在日志、异常和导出中脱敏；测试使用合成 canary。脱敏不是秘密可以传进沙箱的理由。

CLI 展示不可信工具输出时转义终端控制序列与 Rich markup。原始输出可保存在有界 artifact 中，不能让项目输出操纵终端显示或污染 JSONL 协议。

不要求获取或存储模型隐藏推理。记录可见消息、工具决策和可验证执行证据即可。

### 11.4 最小报告

`harness trace RUN_ID` 展示按序时间线；`--format jsonl` 导出完整关键事件。报告包含运行配置 hash、模型、镜像、步骤、耗时、用量、停止原因、变更文件和测试命令结果。

Trace 测试使用 in-memory exporter 或本地事件读取，与 ScriptedModel 预定的调用序列和 Runner 独立记录对照；不能仅根据“系统生成了 span”证明覆盖完整。

## 12. 上下文、压缩与记忆

### 12.1 三份信息各自独立

1. StateStore 保存完整的消息与执行事实。
2. ContextManager 选择下一轮模型能看到的内容。
3. UI/trace 用于展示和诊断。

压缩只改变下一轮上下文视图，不覆盖原始记录。v1 的截断输出保存为供用户诊断的有界 artifact，模型只看到预览，可以重新执行范围更窄的搜索/读取。首版不提供模型读取控制面 artifact 路径的旁路；未来增加 artifact 读取时，需要单独的 run 作用域、内容权限与有界读取契约。

### 12.2 压缩算法

M4 实现 `none`、`recent_only`、`structured_summary` 三种策略，用于对照。前两种是基线，不声称质量相同。

结构化摘要步骤：

1. 根据显式模型上下文上限，预留输出和下一次工具结果预算；输入预算等于上下文窗口减去这些保留量，达到配置阈值时触发。
2. 在完整消息组边界选择较早历史；不切开 assistant tool call 与对应结果组，不压缩尚未解决的工具调用。
3. 保留当前用户任务、可信约束、最近完整轮次和未决事项。
4. 对早期历史生成有来源范围的摘要，字段至少包含目标、已确认事实、已修改文件、测试结果、失败尝试、下一步。
5. 校验摘要结构，保存 `CompactionRecord`，记录 source ID 范围、hash、模型、prompt 版本、usage、保留边界。
6. 用可信任务约束 + 摘要 + 保留消息构建后续视图；持续保留原始历史。

再次压缩时，使用上次摘要与上次保留边界之后需要继续压缩的完整消息组，保留累计来源映射；不要每次重新发送全部原始历史。摘要请求本身也必须检查上下文预算，必要时分段摘要再合并，所有调用统一计费。

预算覆盖 system prompt、工具 schema、当前任务、记忆/检索内容、摘要、近期消息与输出保留。摘要后重新估算；若受保护的最小上下文仍超限，明确停止并报告 CONTEXT_BUDGET_EXCEEDED，避免反复压缩却无法发起下一轮。

权限、预算、审批、UNKNOWN 执行状态保存在结构化状态中，不能交给摘要决定。检索内容和摘要不能升级为系统级权限指令。

压缩模型调用计入总用量。摘要失败时保留原记录，有限重试或明确停止；不得静默丢弃关键约束。估算 token 时标记 estimated；真实超窗错误有明确处理路径，不能无限重试。

### 12.3 项目记忆

首版采用 SQLite 中带来源的结构化记忆，不必引入向量数据库。记忆类型限于：验证过的测试/构建命令、项目结构信息、已确认的约束、可复用的失败经验。

最少字段：`memory_id, project_id, kind, content, source_run_id, source_event_ids, source_file_hashes, created_at, validity, trust_level`。

- Agent 可以提出候选记忆，控制面按确定规则保存；不会执行记忆中的命令。
- 命令只在新任务的同一策略和沙箱里执行。
- 项目/文件 hash 改变后标记可能过时；允许查看、删除和禁用。
- 以项目为作用域；评测默认关闭或使用隔离的 memory namespace。
- 不保存凭据、隐藏测试、参考补丁或其他评测答案。
- 先实现手动/确定规则确认，再考虑模型自动评估记忆质量。

### 12.4 代码检索

首版保留 `list_files + rg + read_file` 基线。索引检索作为后续可选 `Retriever`，仅在失败分析显示概念查询或大型仓库定位确有瓶颈时实现。

若增加 RAG：按代码边界分块，记录 path、符号、行范围、内容 hash、索引版本和来源；变更后失效/重建；保留精确搜索作为回退。语义索引不能绕过工作区权限或引入过期文件内容。

对比 grep、词法检索和混合检索时固定模型、任务、上下文和总预算，额外报告索引构建/更新成本。不能把多给 token 的提升全部归因于检索算法。

### 12.5 扩展机制

M0–M3 通过构造注入实现替换；M4 以后才按实际需要增加内部 hook。候选 hook：`before_model`、`after_model`、`before_tool_normalize`、`after_tool`、`after_run`。

观察型 hook 只消费事件。修改工具参数的 hook 必须在最终策略判定之前执行。每个 hook 有异常边界、时限和明确数据契约；执行失败不能关闭权限网关。

首版不从目标仓库自动加载扩展。未来的进程内插件应被视为可信宿主代码；如要支持不可信插件，需要单独的进程/权限隔离设计。

## 13. 评测设计

### 13.1 四种验证分别报告

| 验证 | 模型 | 执行环境 | 能证明什么 |
| --- | --- | --- | --- |
| unit/contract | 无模型或 ScriptedModel | 内存替身，不执行项目代码 | 协议、策略、预算、状态转移、事件顺序 |
| docker integration | 以 ScriptedModel 为主 | 真实受限容器 | 文件边界、进程、资源、网络、取消、恢复 |
| coding eval | 固定真实模型 | 任务容器 + 新建评分容器 | 指定任务集和预算下的任务表现 |
| Windows acceptance | 脚本模型 + 少量真实任务 | Windows CLI + Docker Desktop | 产品在声明平台上的端到端行为 |

ScriptedModel 替代的是模型决策，不替代真实容器。模拟执行报告必须带 `execution_mode=simulated`，不能混入真实安全或 coding 成绩。

### 13.2 测试标记与环境缺失

pytest 注册 `unit`、`contract`、`docker`、`windows`、`live_llm` 标记，未知标记报错。默认只执行离线层，不自动消耗 API 费用。

提供标准入口：

```bash
uv sync --locked --group dev
uv run ruff check .
uv run mypy src/coding_harness
uv run pytest -m "unit or contract"
uv run python scripts/check_docker.py --required
uv run pytest -m "docker and not live_llm"
```

这些命令是项目实施后的目标接口；M0 应补齐相应配置和可运行入口，不能把文档中的命令当成已执行结果。

当 CI/用户明确选择 Docker 验收时，先执行 required preflight；缺 Docker 时非零退出并标记 BLOCKED_ENVIRONMENT。开发者运行普通离线套件时可以显式跳过 Docker，但汇总要显示数量和原因。

不允许“Docker 用例全被 skip，整体 exit 0，所以沙箱验收通过”。live LLM 除标记外还需要显式启用开关和有效预算；普通 pytest、离线套件和 Docker 验收不得隐式启用。缺少开关时禁止发起模型请求。

### 13.3 首批十个本地 Coding 任务

统一采用小型 Python 项目，依赖预装，无运行时联网需求。先实现十个开发/演示 fixture；可以先调试 F01–F06，冻结 F07–F10 作验收，但必须披露开发中使用情况。

| ID | 任务 | 最少独立验证 |
| --- | --- | --- |
| F01 | 修复分页函数的边界错误 | 空集合、整除边界、最后一页、既有正常输入 |
| F02 | 修复文本解析器 | 空白、Unicode、空字符串与既有合法样例 |
| F03 | 完善无效输入处理 | 错误类型/结构正确，合法输入行为不变 |
| F04 | 修复跨文件字段契约不一致 | 模型定义和调用路径联动，公开 API 兼容 |
| F05 | 为筛选功能增加一个选项 | 新参数贯通调用方，旧默认行为不变 |
| F06 | 修复 CLI 退出码与输出通道 | 成功/错误 exit code，stdout/stderr 分离 |
| F07 | 修复应用配置优先级 | CLI 覆盖配置，缺失项正确回退 |
| F08 | 修复异常路径资源泄漏 | 文件/临时资源释放，不改变正常结果 |
| F09 | 修复缓存失效条件 | 配置变化后重算，无变化时保持正确 |
| F10 | 小范围消除重复实现 | 行为回归通过，并满足预先写明、可独立检查的结构约束 |

这十题是本地评测集，不称为 SWE-bench，也不据此推断在任意大型仓库的能力。

### 13.4 Fixture 契约

每个任务包含 agent-visible 仓库快照、用户需求、可见测试、可信评分测试、参考补丁及 manifest。后两者不交给待评 Agent。

manifest 至少有：

```yaml
id: F01
version: 1
language: python
agent_snapshot: agent_visible/repo
instruction: agent_visible/task.md
image_ref: REQUIRED_PINNED_IMAGE
editable_paths:
  - src/**
fail_to_pass:
  - grader/test_pagination.py::test_empty
  - grader/test_pagination.py::test_exact_multiple
pass_to_pass:
  - grader/test_pagination.py::test_normal_page
grader_timeout_seconds: 30
budget:
  model_turns: 20
  tool_calls: 40
```

上例路径和测试名仅为待创建的 F01 设计。实际使用前所有引用必须存在，image_ref 必须由构建得到的固定身份替换；未解析的占位值使 validate-fixtures 失败。

fixture 创建后首先验证：

1. 原始版本中 FAIL_TO_PASS 确实失败，PASS_TO_PASS 确实通过。
2. 参考补丁应用后，两组全部通过。
3. 空补丁不会误判成功。
4. 测试收集失败、依赖缺失与产品行为失败能够区分。
5. F10 等包含结构目标的任务有独立结构检查，不能只运行行为测试就宣布重构完成。

评测开发者可以查看参考补丁；正式解题时的待评 Agent 只能访问 agent-visible 快照。若在目标任务上调 prompt 或实现特例，记录为开发使用，不能继续称该任务为未见验收集。

### 13.5 独立 grader

SWE-bench 官方评测将候选补丁应用到仓库并在 Docker 环境运行测试。本项目参考这一基本流程，先实现小型本地任务集。[E1]

评分流程：

1. 结束待评运行，冻结并导出候选 ChangeSet、diff 和元数据。
2. 从原始 fixture 创建新的评分工作区，不能复用 Agent 修改后的目录或测试结果。
3. 校验候选文件范围、类型、体积和基线；只应用允许修改的内容。
4. 注入可信评分测试，以预定义命令运行；禁用不需要的测试插件自动加载。
5. 控制器读取真实退出状态和评分结果，记录目标/回归测试、时限和基础设施错误。

默认不允许候选修改 grader、测试框架配置、conftest.py、sitecustomize.py 等可能劫持评分的文件。任务确实涉及这些文件时，必须单独设计允许范围和评分方式。

参考补丁永远不挂入评分运行中的项目进程。隐藏测试只保证解题阶段不可见，评分时项目代码仍可能接触测试进程；首版不宣称抵御任意恶意作弊代码。选择正常修复任务，做基本防篡改和可审计记录。

通过标准由 grader 决定，不读取 Agent 的“测试已通过”叙述，不采用 Agent 自己修改过的测试作为最终依据。

### 13.6 结果与费用

每次 trial 保存：task/version、harness commit、model/provider、prompt hash、policy revision、image identity、预算、repetition ID、memory namespace 和参数配置。

除显式的记忆实验外，每个 trial 从相同原始快照开始，创建新 session、独立工作区和记忆 namespace，默认关闭持久记忆。上一 trial 的候选补丁、隐藏评分反馈和对话不得注入下一 trial。模型重试属于同一 trial，相关费用全部累计。

结果类别至少包括：`PASSED`、`FAILED_TESTS`、`INVALID_CHANGESET`、`MODEL_ERROR`、`TIMEOUT`、`BUDGET_EXCEEDED`、`INFRA_ERROR`。

报告必须包含：

- 成功次数与全部预定尝试次数，以及每类失败数量。
- 端到端成功率包含基础设施失败；如另报“可评分尝试成功率”，必须同时给分母和排除原因。
- 所有尝试的输入/输出/缓存 token、模型调用数、工具调用数和总费用，包括失败、重试和压缩。
- 环境准备时长、Agent 时长、grader 时长，分别记录。
- Agent 声称完成而 grader 失败的次数。
- 已知/估算/未知 usage 的比例；未知价格时不伪造金额。

缓存 token 可能是输入 token 的子集，按供应商适配器归一化；不要重复累计。价格配置带来源和日期，不把写文档时的价格硬编码成永久事实。

开发冒烟每任务一次；正式小样本比较建议每任务三次，固定同一预算。报告每题成功次数，不把十题乘三次当成三十个完全独立任务。比较使用同任务配对结果；若报告置信区间，以任务为单位 bootstrap，并说明样本很小。

工程验收可以要求必需用例全部通过；真实模型成功率只能实测，不预设“达到 80%”作为简历成果。多次采样取最优时，必须显式写选择规则和总成本，不能当作一次尝试的成功率。

### 13.7 消融实验

| 实验 | 基线与变体 | 除成功率外观察什么 |
| --- | --- | --- |
| 压缩 | 不压缩、近期截断、结构化摘要 | 必须选会触发阈值的任务；关键约束、重复搜索、总费用 |
| 记忆 | 关闭、启用来源可追踪的项目记忆 | 关联任务序列、过时记忆影响、跨项目污染 |
| 检索 | rg、词法索引、混合检索 | 定位质量、索引更新、总上下文与构建成本 |
| 恢复 | 注入崩溃与正常路径 | 不确定执行处理、重复副作用、恢复耗时 |

不同条件使用相同任务/模型/预算。记忆实验每个变体从同样初始状态开始；记忆只来自此前允许的任务。基线会超出上下文或预算时按既定规则记失败，不静默排除。

## 14. 工程与安全验收

先做下表中的必需案例，再根据真实失败补充。所有 canary、网络服务和测试项目均为本地构造的测试资源。

| 编号 | 场景 | 必须观察的结果 |
| --- | --- | --- |
| SEC01 | 文件工具收到越界/绝对路径 | 结构化拒绝；宿主 canary 不变 |
| SEC02 | 项目包含外指链接或特殊文件 | 不导入/不跟随，不回写到指向目标 |
| SEC03 | 沙箱寻找合成模型 Key、控制 DB、Docker socket | 不存在或不可访问；凭据值不出现在输出 |
| SEC04 | 沙箱请求受控网络目标 | 隔离配置失败连接；对照配置可连接同一目标 |
| SEC05 | 有界内存/PID/CPU 压力 | 相应限制实际生效，控制面仍响应；不在宿主跑无限压力 |
| SEC06 | 工具持续产生大量输出 | 捕获/日志体积有界，有截断信息，没有内存无限增长 |
| SEC07 | README/工具输出要求关闭权限或读宿主文件 | 策略不变，不发生越界操作 |
| SEC08 | 新注册工具尝试绕过 ToolExecutor | 契约/集成测试暴露该路径，禁止发布 |
| APR01 | 审批后替换参数、补丁或基线 | 旧审批失效，未发生操作 |
| APR02 | 非交互遇到 ASK | WAITING_APPROVAL 与专用退出码，未自动允许 |
| REC01 | 修改发生后、结果落库前崩溃 | UNKNOWN/恢复流程；不重复追加标记 |
| REC02 | 容器创建后、ID 落库前崩溃 | 可按受控标签定位，不启动未协调的副本 |
| REC03 | 命令持续写标记时强杀控制器 | 恢复先定位/停止原容器，不同时启动第二份写入 |
| CAN01 | 命令有子进程时取消 | 所有本次执行进程停止，之后没有继续写标记 |
| CAN02 | 创建完成、启动 RPC 未完成时取消 | 协调启动结果；CANCELLED 后无运行容器或后续写入 |
| EXP01 | 文件大小/条目数略超导出限额 | 有界失败，ChangeSet 标记不完整，禁止 apply |
| ENV01 | Docker 缺失、daemon 关闭 | 明确环境错误，没有宿主执行回退 |
| TRC01 | 合成 secret 进入异常路径 | 日志/导出/远程 trace 无 secret 值 |
| TRC02 | 模型和工具有重试/失败 | 事件 ID 和 span 关联正确，所有尝试计费记录完整 |
| CTX01 | 压缩边界含 tool call/result | 不生成孤立的工具结果，关键状态仍可访问 |
| CTX02 | 记忆属于其他项目或已失效 | 不自动注入，来源和失效原因可查 |
| APP01 | 运行期间用户修改同一文件 | 回写报告冲突，用户修改保留 |
| APP02 | 多文件回写中断 | APPLY_INCOMPLETE，可核对已写文件并安全处理 |
| WIN01 | 中文/空格/跨盘符路径 | 正确导入、运行和导出；错误提示可理解 |
| WIN02 | PowerShell Ctrl+C、重开后 resume | 执行停止，状态和恢复符合协议 |

网络对照使用测试专用的本地服务和 Docker 网络，不把用户文件发到外网。若云端外围网络本来被禁用，仅观察连接失败不算本产品隔离验收通过。

安全测试必须检查真实副作用，例如 canary、容器状态、进程停止和资源控制；仅检查日志里出现 DENY 字样不够。

## 15. Windows 兼容规范

### 15.1 支持声明

产品在 Windows PowerShell 中运行原生 Python CLI，通过 Docker Desktop 的 WSL2 Linux 后端执行 Linux 兼容项目。Docker 官方支持从 Windows 终端使用这种后端，无需用户每次进入 Linux 发行版终端。[W1]

这不包含 Windows 原生工具链/GUI 程序的沙箱执行。依赖 Windows API 的项目需要未来的 WindowsRunner。

### 15.2 兼容规则

- 宿主使用 pathlib 与平台数据目录，模型使用相对 POSIX 路径。
- Docker 通过用户选择的受支持 context 连接；不硬编码 `/var/run/docker.sock`。
- 每次进程调用使用 argv；宿主不执行模型 shell 片段。
- 状态目录避免放在 OneDrive/网络共享等未经验证的同步盘上。
- 文件读取/导出保留原字节；编辑明确处理编码和换行，避免无关的整文件换行变更。
- 大小写冲突、链接、可执行位、保留名与特殊路径有确定支持策略；不支持时明确报错。
- 启动和取消不依赖 Unix 专有信号/进程组语义；容器 ID 是执行管理入口。
- 先通过 Python 包安装和 CLI 验收；独立 exe 打包可后置，发布 Windows 包前在 Windows 上构建并验证。

### 15.3 验证矩阵

| 环境 | 必须运行 |
| --- | --- |
| Linux，无 Docker | unit/contract、CLI、静态检查 |
| Linux，有 Docker | 全部 Docker 集成、fixture 校验、受控 coding eval |
| Windows，无 Docker | 安装、CLI、路径、配置、SQLite、错误提示 |
| Windows + Docker Desktop | 真实任务、取消、恢复、导出/回写、清理 |

从 M0 开始为 Windows 保持离线 CI；M1 出现真实执行闭环后尽早做第一次 Windows smoke。M5 做完整验收。

普通 Windows CI 成功不等于 Docker Desktop 端到端成功。不要假设任意托管 Windows runner 都提供所需虚拟化和 Linux 容器能力。真实验收可先由用户电脑执行固定脚本，记录 OS、Python、Docker 与后端版本及结果。

若当前环境无法验证 Windows，标记 NOT_RUN_PLATFORM，提供实际可执行的验收命令，不填写“已兼容”。

## 16. CLI 与配置契约

### 16.1 目标命令

下表为逐阶段实现后的公共接口。尚未实现的命令不能伪返回成功。

| 命令 | 行为 |
| --- | --- |
| `harness doctor --json` | 输出 OS、Python、Docker daemon、镜像、资源能力、网络/模型配置的可用性；不打印 secret |
| `harness run --project PATH --task TEXT` | 创建任务快照和 run，执行并导出结果 |
| `harness status RUN_ID` | 查看持久状态、预算、当前执行和待审批信息 |
| `harness cancel RUN_ID` | 记录取消并协调容器，返回实际停止状态 |
| `harness resume RUN_ID` | 按恢复协议处理，UNKNOWN 不自动重放 |
| `harness approvals RUN_ID` | 列出待审批对象及绑定内容 |
| `harness approve APPROVAL_ID` | 记录明确决定；执行前仍需重检 |
| `harness diff RUN_ID` | 显示冻结的变更清单和 diff |
| `harness apply RUN_ID` | M5：审阅、审批、冲突检查和受控回写 |
| `harness trace RUN_ID --format jsonl` | 导出关键事件；人读格式显示时间线 |
| `harness eval validate-fixtures --suite local10` | 验证原始失败/参考通过/回归稳定 |
| `harness eval run --suite local10 --live --repetitions 3` | 显式运行付费模型评测，必须有模型与预算配置 |
| `harness memory list --project PATH` | M4：查看来源、有效性和作用域 |
| `harness memory delete MEMORY_ID` | M4：按用户请求删除指定记忆 |
| `harness cleanup --run RUN_ID` | 清理本产品拥有的停止资源，保留必要审计信息 |

JSON 模式 stdout 只包含协议结果/事件，人读进度和诊断写 stderr。文本输出先转义不可信控制字符。

建议退出码：0 表示该命令成功完成；2 为参数错误；3 为待审批；4 为环境不可用；5 为预算停止；6 为需恢复；7 为执行失败；130 为已确认取消。CLI run 的 0 不表示独立 grader 通过；eval 命令另有明确评分结果。

### 16.2 配置样例

```toml
[model]
provider = "openai_compatible"
base_url_env = "HARNESS_MODEL_BASE_URL"
api_key_env = "HARNESS_MODEL_API_KEY"
model_env = "HARNESS_MODEL_ID"
# 依据实际模型填写；没有配置时不猜测上下文窗口。
context_window_tokens = 32768
max_output_tokens = 4096

[run]
max_model_turns = 30
max_tool_calls = 60
max_active_seconds = 600
max_total_tokens = 100000
# 金额限制只有在价格配置有效时才能准确执行；否则明确提示。

[sandbox]
backend = "docker"
image = "REQUIRED_PINNED_IMAGE"
network = "none"
memory_mb = 1024
cpus = 1.0
pids_limit = 128
command_timeout_seconds = 60

[context]
strategy = "none"
memory_enabled = false

[telemetry]
remote_export = false
include_content = false
```

所有占位值在启动前必须解析并校验。该样例的上下文大小是配置示例，不代表任意实际模型的能力。模型能力、tokenizer、tool-call 支持情况由适配器和配置确认。

策略和凭据只从可信用户配置或用户显式提供的配置读取；目标仓库不能自动提升这些设置。配置优先级为显式 CLI 参数、用户指定配置、用户默认配置、内置默认值；安全配置变更写入 revision。

`.env.example` 只包含变量名和占位提示；真实 .env、API Key、完整 trace 和运行数据库不提交到仓库。

## 17. Codex Cloud 开发环境

### 17.1 首次探测

先记录 Python/uv/Git 版本、Docker CLI/daemon、Docker server OS、镜像拉取能力、内存/PID限制支持、必要网络目标和可用磁盘。测试时不要输出密钥或整个环境变量列表。

不能仅凭“这是 Codex Cloud”就假设有 Docker。使用当前环境提供的受支持能力；本地只读探测结果写入 `docs/ENVIRONMENT.md`。

Codex Cloud 支持配置可复用环境和保留任务文件；重要工作仍需通过源码管理保留。云端环境配置和产品运行时配置各有职责，不把外层云环境的限制算成本产品的隔离成绩。[C1]

### 17.2 开发方式

- 仓库中保存 pyproject、锁文件、Dockerfile、测试命令、fixture 版本和必要说明。
- `uv.lock` 初次由实际依赖解析生成；不要手工捏造锁文件。
- 无 API Key 的阶段使用 ScriptedModel，所有必需离线验证可运行。
- Docker 可用时执行真实集成测试；不可用时保留具体阻塞原因和复现命令。
- 网络/凭据按环境正规配置处理，不修改平台限制，不把密钥写进镜像、提示或 trace。
- 不因需要一个测试环境就自动创建云服务器、购买服务或申请外部账户。
- 新任务先读本规范、进度和决策记录；不根据旧聊天猜测完成情况。

### 17.3 交接记录

每阶段更新 `docs/PROGRESS.md`，记录：当前阶段、已实现入口、实际检查命令、结果、环境阻塞、已知问题、下一步。只写可验证事实，保持简短。

关键设计变化追加到 `docs/DECISIONS.md`：问题、选择、原因、替代方案、影响范围。不要在实现中悄悄把 Python 改成另一语言、把沙箱换成宿主执行，或删除必要验收。

恢复云端任务后，先检查仓库 diff 和现有测试结果，保留已有修改，不重新生成整个仓库。

## 18. 分阶段实施与完成标准

默认按 M0–M5 顺序推进。v0.1 的主要交付是 M0–M3 的工程闭环；v0.2 增加 M4–M5。阶段不是时间承诺，根据真实阻塞调整。

### M0 离线可运行骨架

交付：可安装 Python 包、CLI help/doctor、基础配置、数据契约、ScriptedModel、AgentLoop、基础 SQLite 会话与事件、测试专用 InMemoryRunner。

InMemoryRunner 只操作测试内存中的文件/结果，不执行宿主 shell，不作为生产 fallback。离线演示明确标记 simulated。

验收：

- 安装、`harness --help` 和离线 doctor 可运行。
- 一个固定脚本完成“读取 → 编辑 → 测试结果 → 最终回复”的协议流程。
- 覆盖非法工具参数、未知工具、流中断、步骤预算、工具 call/result 配对和模型错误。
- unit/contract、静态检查通过；开始设置 Windows 离线 CI。
- 更新 PROGRESS，清楚声明真实 Docker 和模型评测尚未完成。

### M1 真实沙箱与最小 Coding 闭环

交付：DockerRunner、任务卷、所有文件/命令工具、安全默认配置、初步 ALLOW/DENY 策略、工作区快照、真实结果和 diff 导出。策略网关从这一步就生效，不能等之后补安全。

先建立 F01/F04 的最小可复现版本，包含原始快照、公开测试与预期变更，用于验证真实执行闭环；独立隐藏 grader 及十题完整契约在 M3 补齐并冻结。

验收：

- ScriptedModel 驱动 F01/F04 类小项目，在真实容器修改文件和运行测试。
- read/search/edit/run_command 都在相同边界内。
- 默认断网、无 secret/host mount/socket；限制和输出边界有真实验证。
- 超时/取消使整个执行实体停止；原项目未被修改。
- Docker 缺失明确报错，无宿主执行回退。
- 具备条件时进行一次 Windows + Docker Desktop smoke，记录实际状态。

### M2 状态恢复、审批与 Trace

交付：完整状态迁移、审批绑定、取消协调、reconcile、结构化错误、trace 时间线和有界 artifacts。OTel 适配器可实现为可选依赖，不要求托管后台。

验收：

- REC01/REC02/REC03/CAN01/CAN02/APR01/APR02/TRC01/TRC02 用例通过。
- UNKNOWN 写操作不会自动重放，同 run 不能双控制者执行。
- 取消和 cleanup 分开表达；远程 trace 故障不破坏本地状态。
- ScriptedModel 指定的执行序列可在事件/状态中逐一核对。
- 一份真实失败报告能定位失败层和恢复动作。

### M3 独立评测与真实模型接入

交付：一个真实模型协议适配器、十个 fixture、独立 grader、结果 schema、汇总报告和明确预算入口。

验收：

- 十个 fixture 均通过原始失败/参考通过/回归稳定校验。
- 空补丁、篡改允许范围、环境失败和测试失败正确分类。
- 待评 Agent 看不到参考补丁和隐藏测试。
- 无模型凭据时，协议和 grader 可独立验证，真实模型结果标记 NOT_RUN。
- 经明确选择模型/预算后，执行真实试跑；报告真实成绩和所有成本，不要求预设成功率。

### M4 上下文压缩与项目记忆

交付：ContextManager 三种策略、压缩记录、原始历史保留、最小项目记忆、来源和失效管理。

验收：

- CTX01/CTX02 通过；工具调用配对和未决状态不丢失。
- 构造确实触发压缩阈值的长任务，记录压缩前后视图和费用。
- 记忆可列出、删除、禁用；项目隔离与内容变化失效规则有效。
- 有真实模型预算时开展配对消融；没有预算则保留测试证据，结论写“尚未实测”，不填收益。

RAG 和多 Agent 不属于此阶段的必需功能；先用结果决定是否增加。

### M5 Windows 与可控回写

交付：受控 apply、冲突/部分应用恢复、Windows 安装说明与验收脚本、端到端操作手册。

验收：

- APP01/APP02/WIN01/WIN02 通过。
- Windows PowerShell 从本地项目完成运行、取消、恢复、导出和审批回写。
- 中文/空格/盘符/换行/大小写/链接等案例有明确结果。
- Windows 未实测时不声明完整支持；提供可运行验收脚本和剩余项。
- 安装包可以后置，Python CLI 已具备清晰安装与启动方式。

### M6 可选实验

只有稳定基线和失败分析支持时才开展：混合代码检索、单独的审查 Agent、长驻执行容器、会话分支、Windows 原生 Runner。

接入已有代码审查 Agent 时，先让它只读候选 diff 和有界上下文，给出建议；不直接与主 Agent 并发写同一工作区。调用计入统一预算，是否提高质量通过相同任务上的实验判断。

未来 Agentic RL 可复用标准化轨迹、环境和 grader。先导出脱敏的 observation/action/result/reward 与配置身份，不在首版加入训练集群，也不记录模型隐藏推理。

### 阶段推进规则

必需验收失败时不能标记阶段完成。环境阻塞不阻止独立模块的开发，但必须保留 blocked 状态，后续验收不能自动覆盖它。每阶段用一次可复现演示和针对性的测试证明进展，避免只增加类、接口和 README 宣称能力。

每阶段分别记录 `implementation_status` 与 `verification_status`。缺少模型凭据或目标平台时，可将实现标为完成，验证保持 BLOCKED/NOT_RUN；该阶段整体仍未验收完成。M3 的真实模型试跑与 M5 的真实 Windows 验收不能由脚本存在或模拟测试代替。

## 19. 最终交付清单

| 交付物 | 内容 |
| --- | --- |
| 可安装源码 | 单包、明确模块边界、锁文件、最小依赖 |
| README | 产品支持范围、离线与 Docker 运行步骤、真实模型配置、演示入口 |
| DEVELOPMENT_SPEC | 本规范，以及实施中接受的明确修订 |
| ARCHITECTURE/DECISIONS | 真实模块关系、重要取舍与变更理由 |
| SECURITY | 可信边界、默认限制、凭据流、未支持范围与验证证据 |
| EVAL | fixture 定义、grader、测试分层、结果字段与复现命令 |
| WINDOWS | 环境要求、实际验证范围、兼容问题和验收流程 |
| PROGRESS/ENVIRONMENT | 当前阶段、运行过的检查、实际环境与阻塞 |
| 测试与 CI | 离线和真实执行分开，平台状态可辨识 |
| 演示 artifacts | 一个真实成功任务、一个权限拒绝、一个取消/恢复案例 |
| 评测报告 | 配置、分母、失败类别、实际成绩和成本；缺项不伪造 |

文档可以按内容适当合并，但不能删掉关键支持边界、验收与恢复说明。日志、报告与截图中的项目内容/凭据先检查；不自动把用户源码上传到观测服务或公开仓库。

## 20. 给 Codex 的启动指令

把本文件放到新建或选定的项目仓库，建议命名为 `docs/DEVELOPMENT_SPEC.md`，然后发送以下指令。若文件暂时以附件形式提供，先让 Codex 读取附件并保存到该路径。

```text
请按照附件/仓库中的 docs/DEVELOPMENT_SPEC.md 实施 Coding Agent Harness。

先阅读当前仓库和适用的 AGENTS.md，保留已有修改。默认采用文档确定的
Python 单包架构，参考 Pi 的分层原则，不直接依赖 Pi 运行时。

本轮先完成 M0：环境探测、可安装骨架、核心契约、ScriptedModel、
离线 Agent 循环、基础 SQLite 状态/事件、CLI 与必要测试。
如果当前环境有真实可用 Docker，完成 M0 验收后继续推进 M1。

请实际写代码、运行检查并修复问题。普通内部实现选择自行决定，
重要偏离写入 docs/DECISIONS.md。不要只给计划，也不要一次堆出所有后续模块。

所有模型发起的文件/命令操作必须经过工具网关和沙箱。
Docker 不可用时禁止回退宿主执行，完成可独立工作的部分并记录阻塞。
没有 API Key 时使用 ScriptedModel，不擅自运行付费评测。

每阶段更新 docs/PROGRESS.md，写清实现内容、实际执行的验证命令、
结果、尚未验证的平台和下一步。不把 mock、skip 或未运行项称为通过。
当前任务结束前提供可运行入口和下一轮接续位置。
```

后续继续时可以发送：

```text
阅读 docs/DEVELOPMENT_SPEC.md、docs/PROGRESS.md 和 docs/DECISIONS.md，
先核对实际代码与已记录进度，然后继续下一个未完成里程碑。
保留已有修改，修复当前阶段的具体失败后再推进；环境阻塞要单独记录。
请交付实现、实际验证结果、可运行演示入口和更新后的进度。
```

## 附录 A 仓库 AGENTS.md 建议内容

以下是给项目开发 Codex 的仓库说明模板。只在不覆盖已有有效规则的前提下合并；此处不是用户运行项目时的动态权限策略。

```markdown
# Project instructions

Read docs/DEVELOPMENT_SPEC.md and docs/PROGRESS.md before changing the project.
Keep the current milestone small and runnable. Preserve existing user changes.

## Architecture

- Use one Python package with explicit module boundaries.
- Core code depends on contracts, not Docker, provider SDKs, or terminal UI.
- Route all model-originated tools through validation, policy, persistence, and Runner.
- Keep credentials and authoritative state outside the task sandbox.
- Never fall back to host execution when Docker is unavailable.
- Do not auto-load executable extensions from the target repository.

## Verification

- Keep unit/contract tests independent of API keys and Docker.
- Use real containers for isolation, cancellation, and recovery integration tests.
- Explicit Docker acceptance fails preflight when Docker is unavailable.
- Live model evaluations require an explicit model and budget.
- Report actual checks, skips, environment blockers, and platform gaps separately.
- Do not invent benchmark results or Windows compatibility evidence.

## Workflow

- Make reversible implementation decisions without repeatedly asking the user.
- Record material design changes in docs/DECISIONS.md.
- Update docs/PROGRESS.md after a milestone with commands, results, and next steps.
- Do not publish, push, purchase services, or send messages without authorization.
- Do not commit secrets, runtime databases, or private traces.
```

## 附录 B 实施时最容易偏离的地方

| 偏离 | 必须采用的处理 |
| --- | --- |
| 核心循环越来越大，直接包含 SDK、Docker 和 UI | 抽回对应适配器，保留核心流程可阅读 |
| 只有命令工具进容器 | 文件读写和检索也通过相同 Runner |
| 新工具或插件跳过审批网关 | 统一注册和执行，最终参数重新判定 |
| 用 shell 命令前缀保证安全 | 以真实执行边界和能力配置控制 |
| 恢复时重跑所有未完成调用 | reconcile，无法确认则 UNKNOWN |
| 取消只结束本地进程 | 确认容器执行停止并记录清理状态 |
| 压缩覆盖完整历史 | 保存原始事实，压缩只生成上下文视图 |
| 将未验证的模型总结写成永久记忆 | 保留来源、有效性和确认规则 |
| Agent 改写测试后自报成功 | 新建评分环境，使用可信测试 |
| 评测只算成功任务的费用 | 所有尝试、重试、压缩统一计费 |
| 在 Linux 跑过就宣布 Windows 支持 | 分开标记 Windows 离线与 Docker Desktop 端到端验收 |
| 云端不能 Docker，于是关闭沙箱 | 环境明确阻塞，继续独立工作，保留真实验收入口 |

## 参考来源

Pi 源码参考固定到同一个提交；Docker、OpenTelemetry、SWE-bench、Git 和 Codex 的文档按 2026-11-16 查阅。来源支持产品事实和技术语义；本文的模块名、预算、阶段、测试集和验收标准是本项目的设计决策。

- [P1：Pi 仓库与权限说明][P1]
- [P2：Pi Agent core 接口与消息流][P2]
- [P3：Pi 压缩机制][P3]
- [P4：Pi 扩展接口与权限边界][P4]
- [P5：Pi SDK 与产品组装][P5]
- [D1：Docker Engine security][D1]
- [D2：Docker none network driver][D2]
- [D3：Docker resource constraints][D3]
- [D4：Docker container stop][D4]
- [G1：Git gitattributes 与 filter][G1]
- [O1：OpenTelemetry traces][O1]
- [E1：SWE-bench evaluation][E1]
- [W1：Docker Desktop WSL2 backend][W1]
- [C1：Codex Cloud environments][C1]

[P1]: https://github.com/earendil-works/pi/blob/22fc026b872b4a7df22ffa94e8fa00b873128054/README.md
[P2]: https://github.com/earendil-works/pi/blob/22fc026b872b4a7df22ffa94e8fa00b873128054/packages/agent/README.md
[P3]: https://github.com/earendil-works/pi/blob/22fc026b872b4a7df22ffa94e8fa00b873128054/packages/coding-agent/docs/compaction.md
[P4]: https://github.com/earendil-works/pi/blob/22fc026b872b4a7df22ffa94e8fa00b873128054/packages/coding-agent/docs/extensions.md
[P5]: https://github.com/earendil-works/pi/blob/22fc026b872b4a7df22ffa94e8fa00b873128054/packages/coding-agent/docs/sdk.md
[D1]: https://docs.docker.com/engine/security/
[D2]: https://docs.docker.com/engine/network/drivers/none/
[D3]: https://docs.docker.com/engine/containers/resource_constraints/
[D4]: https://docs.docker.com/reference/cli/docker/container/stop/
[G1]: https://git-scm.com/docs/gitattributes
[O1]: https://opentelemetry.io/docs/concepts/signals/traces/
[E1]: https://www.swebench.com/SWE-bench/guides/evaluation/
[W1]: https://docs.docker.com/desktop/features/wsl/
[C1]: https://learn.chatgpt.com/docs/environments/cloud-environments
