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
| **并发工具调度与可观测性** | 同轮连续只读工具（`list_files` / `read_file` / `search` / `repo_map` / `diagnostics` / `workspace_diff`）按 `max_parallel_reads` 真并发执行，遇写工具自动插入屏障并严格按模型调用顺序提交 SQLite；导出本地脱敏 OTLP/JSON 并发批次 Span | [ARCHITECTURE](docs/ARCHITECTURE.md#本地追踪导出) |
| **受控编辑容错与即时反馈** | `edit_file` 支持三层严格唯一匹配（逐字节精确 → 行尾空白归一化 → 公共缩进平移），拒绝模糊猜测；成功即返回 ≤2 KiB 紧凑 `diff_preview`，并自动触发编辑后语法检查 | `tools/replacements.py`、`tools/hooks.py` |
| **显式 Plan Mode 与进度锚定** | 支持 `policy.profile = "plan_only"`（`harness run --plan`）只读调研规划；控制面 `update_plan` 将结构化步骤持久化为 `plan.updated` 事件，可用 `harness plan RUN_ID` 只读查询 | `tools/plan.py` |
| **完整 3 阶段 Hook 生命周期** | 覆盖 `PreToolUseHook`（前置确定性拦截）、`PostToolUseHook`（编辑后 Python 语法 / 可选 Ruff 诊断）、`StopHook`（交卷前未解决语法阻断与有界重试） | `tools/hooks.py` |
| **轻量 MCP Client 与延迟加载** | 仅从可信用户 TOML 加载 `stdio`（隔离容器）或 `streamable_http` MCP 服务，统一 `mcp__<server>__<tool>` 命名空间并纳入 `ask_writes` / `plan_only` 管控；外部工具超过阈值自动切换 `search_tools` 按需激活 | [MCP](docs/MCP.md) |
| **长超时 / 持久 Shell / 后台任务** | `run_command` 超时可配至 300s；可选任务容器内持久化 Bash 会话（延续 `cwd`/环境变量）；支持有界 `background_process`（`start`/`poll`/`stop`）且任务结束/超时强制回收 | [TASK_PROCESSES](docs/TASK_PROCESSES.md) |
| **多语言 Repo Map、静态诊断与无 `.git` Diff 自检** | 兼容既有 protocol-v1 镜像的内联 `repo_map`、`diagnostics`（`ruff`/`pyright`/`mypy`/`tsc`）与只读 `workspace_diff`（将容器工作区与控制面冻结基线对比，不暴露 `.git` 即可核对改动和残留文件）；`read_file` 默认 200 行 / 16 KiB；`search` 支持 `regex`/`glob`/`ignore_case`、Python 符号定义/引用追踪及参数宽容规范化 | [STATIC_TOOLS](docs/STATIC_TOOLS.md) |
| **多供应商 Prompt Caching、平衡压缩与金额预算** | 同时支持 OpenAI 兼容流（含 DeepSeek 思考模式）与原生 Anthropic Messages API（`cache_control` 断点）；`tool_result_format = "balanced"` 保留 `read_file` 完整默认页、对成功/失败命令输出做 `1 KiB 头 + 3 KiB 尾` 截断并经 `compact_tool_text` 剥离冗余元数据；支持精确十进制 `--max-cost-usd` 金额封顶与 v7 稳定前缀指引 | [ANTHROPIC](docs/ANTHROPIC.md) · [CONTEXT](docs/CONTEXT.md) |
| **隔离卷角色化 Subagent 编排** | `delegate_task` 支持 `researcher`（只读）、`reviewer`（只读命令）、`implementer`（独立克隆 Docker 任务卷写入并导出冻结补丁），共享父运行预算账本并由主代理显式 `apply_subagent_patch` 哈希冲突核验后合并 | [SUBAGENTS](docs/SUBAGENTS.md) |
| **安全边界、恢复与受控回写** | 一次性指纹绑定审批、崩溃协调（`resume` / `abandon` / `restart-checkpoint`）、并发 Docker 瞬时抖动单次只读重试、跨进程取消确认、冻结补丁逐字节冲突检测与可逆回滚 | [SECURITY](docs/SECURITY.md) · [RECOVERY](docs/RECOVERY.md) · [APPLY](docs/APPLY.md) |

## 实测与验收基线

- **Windows Docker Desktop 全量集成验收（`52 passed, 1 POSIX-only skipped, 0 failed`）**：覆盖全部 21 个 `tests/docker/` 文件（含真实容器执行、持久 Shell 与后台进程回收、既有镜像内联 `repo_map`/`diagnostics`/`workspace_diff`、独立克隆卷 Subagent 冲突拦截与取消清理、崩溃恢复、跨进程取消、审批续接及 `local10` 30 容器独立评分验证），验证结束后宿主机残留容器与卷均为 0。

### 1. SWE-bench Lite 50 题严格同条件配对评测（vs `pi 1.5.2`）

覆盖 Flask（3）/ Pylint（6）/ pytest（12）/ Sphinx（14）/ SymPy（15）共 **50 道未见题目**，双边统一使用 `deepseek-flash`（关闭思考）、相同冻结源码快照与共享容器环境、相同硬预算（100 万总 token / 45 轮 / 900s），全部由官方 SWE-bench 5.0.2 独立容器判分：

| 评测对象（50 题均关闭思考） | 官方通过（Raw） | 官方通过（滤测 Filtered） | 非空补丁 | 总 Token | 缓存未命中输入 | KV Cache 命中率 | 总费用 |
| --- | :---: | :---: | :---: | ---: | ---: | :---: | ---: |
| **本 Harness（`6f596b2` `balanced`）** | **21 / 50（42.0%）** | **22 / 50（44.0%）** | **46 / 50** | 36,673,014 | 1,229,930 | **96.62%** | **$1.70**（均 $0.034/题） |
| `pi 1.5.2`（外部对照） | 19 / 50（38.0%） | 20 / 50（40.0%） | 45 / 50 | 22,159,321 | 907,052 | 95.85% | — |

- **分仓库全面 ≥ `pi 1.5.2`**：Flask **1/3**（`pi` 0/3 raw / 1/3 flt）、Pylint **3/6**（`pi` 3/6）、pytest **7/12**（`pi` 7/12）、Sphinx **5/14 raw / 6/14 flt**（`pi` 5/14）、SymPy **5/15**（`pi` 4/15）。
- **胜负矩阵（Raw）**：双方均通过 14 题 · **仅本 Harness 通过 7 题** · 仅 `pi` 通过 5 题 · 均未通过 24 题；全量 50 题（2,314 次工具调用）`search` 参数错误仅 **1 次**（历史 28 题曾达 13 次）。
- **客观工程权衡**：本 Harness 在 50 题通过率（`+4.0 pp`）、KV 缓存命中率（`96.62% vs 95.85%`）与补丁洁净度上领先，但因暴露 8 个结构化工具 schema 及更充分的验证轮次（均 37.2 轮 vs 32.3 轮），总 token 开销高于 `pi`（36.7M vs 22.2M）。

### 2. 轨迹诊断驱动的受控消融演进（28 题全量 + 10 题单变量消融）

基于前 28 题轨迹归因发现的三大瓶颈——（1）`search` 参数校验过严与 `read_file` 默认页过小（32 行/2 KiB 迫使模型绕路 `sed`）、（2）无 `.git` 导致缺少交卷前 diff 自检、（3）`full` 模式下超长命令日志撑爆 1M token 预算——按步实施定向改造并在同条件复测：

| 演进阶段（同条件：关闭思考 / 1M / 45 轮 / 900s） | 28 题总榜（Raw / Flt） | `lite-new-23` 10 题消融（Raw / Flt） | 10 题 Cache Miss | 10 题 KV Hit | 核心改动 |
| --- | :---: | :---: | ---: | :---: | --- |
| `pi 1.5.2`（外部参考） | 12 / 28（42.9%） | 6 / 10 | 190,379 | 96.43% | 外部对照基线 |
| Old Harness（升级前） | 10 / 28（35.7%） | 2 / 10 | — | — | 初始 5 工具基线 |
| Harness `u28`（U1–U8 + `compact`） | 10 / 28 / 11 / 28 | 3 / 10 / 3 / 10 | 244,483 | 96.95% | 并发读、3 阶段 Hook、`repo_map`/`diagnostics`、v7 提示词 |
| Harness `full`（`e65f3fe`） | — | 4 / 10 / 4 / 10 | 337,920 | 95.91% | `read_file` 扩至 200 行/16 KiB + `workspace_diff` + v7 收紧（`run_command` -21.3%） |
| **Harness `balanced`（`6f596b2`）** | **15 / 28（53.6%） / 16 / 28（57.1%）** | **6 / 10 / 6 / 10** | **257,819（-23.7%）** | **96.79%** | 保留 200 行读页 + `compact_tool_text` 精简 + 4 KiB 尾偏命令截断；28 题总费用 **$0.95** |

### 3. 思考模式消融（8 题 `lite-pi-26` 子集）与 local10 开发集

| 评测对象（8 题子集） | 解决数 | 有效非空补丁 | 准备/导出/命令超时/语法故障 | KV Cache 命中率 | 关键变化 |
| --- | :---: | :---: | :---: | :---: | --- |
| `pi 1.5.2`（关闭思考） | 2 / 8（25.0%） | 7 / 8 | 0 | 96.04% | 外部同题基线 |
| 本 Harness `balanced`（关闭思考，`6f596b2`） | 3 / 8（37.5%） | 8 / 8 | 0 | 96.75% | 严格同模式超出 `pi` +1 题 |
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
首次启动后可运行 `powershell -NoProfile -File .\scripts\install_desktop_shortcut.ps1` 创建或更新「Coding Agent」桌面快捷方式。
运行编码任务前，请启动 Docker Desktop，在「模型设置」中选择内置模型或添加兼容的模型服务。点「新对话」、
「选择项目」，在对话框输入任务。Enter 发送，Shift+Enter 换行。输入框下方可以切换模型和写回审批方式。
左侧可直接打开历史会话续聊，按 Ctrl+K 可搜索标题或首条任务。点当前会话右侧的垃圾桶可将整个会话移入 **回收站**。7 天内可以恢复，原对话、执行轨迹和未应用的补丁都能接着用。旧版已隐藏的会话从升级后首次打开桌面端起再保留 7 天。

桌面端启动时及运行期间每 15 分钟检查一次到期会话。也可在回收站中确认「彻底删除」。清理会移除会话的聊天、运行记录、快照、补丁和专属 Docker 资源，未应用的改动将丢失。不会回滚原项目、删除其他会话、共享镜像或已确认的偏好。若其他会话、项目记忆或未完成的写回仍依赖这些记录，会保留并提示原因。清理一旦开始就无法恢复，中断后可点「重试清理」。

选好项目后，点左侧 **项目环境** 查看依赖清单、构建或清理沙箱镜像。首次执行命令时也会按需询问。任务容器保持禁网，写回后可单独确认同步到 Windows 隔离环境。支持的锁文件、限制和自定义镜像示例见[项目环境指南](docs/PROJECT_ENVIRONMENTS.md)。

**模型设置 → 可选工具 → 主动申请依赖** 默认开启。模型可以用 `request_dependency` 一次申请多种预设工具，例如用 Python Playwright 和 Chromium 实测网页。聊天中会显示依赖和用途，点击「安装并继续」才会联网构建沙箱镜像。也可以跳过。关闭此工具后，项目环境识别和原有的验证缺依赖提示仍然可用。

**模型设置 → 可选工具** 也可以分别开启「浏览器」和「查看图片」，默认都关闭。浏览器能在禁网沙箱里操作页面、检查控制台并截取动画的不同帧。「查看图片」可打开项目内的 PNG 或 JPEG。在对话或轨迹中点「查看画面」可回看。只读规划暂停这两项工具。

**模型设置 → 视觉分析** 默认仅在本机预览。要让模型看到画面并据此改代码，选择支持图片输入的主模型或单独配置视觉模型。每次分析会把本次图片和检查问题发给所选服务，消耗当前任务的预算。详见[截图和视觉分析](docs/PROJECT_ENVIRONMENTS.md#截图和视觉分析)。

左侧 **沙箱管理** 显示本机 Docker 的总占用，并单列能识别的任务资源。可按类型、来源和状态筛选，点「核对清单」查看将删除的具体资源和预计释放空间，再确认清理。移除容器不会顺带删除工作卷。镜像和构建缓存只做统计，镜像共享层不能重复相加。

桌面端和命令行的新任务正常完成后，会核验宿主机上的快照、变更文件与补丁，随即释放已脱离容器的工作卷。无需先写回原项目。续聊时会把上一轮未应用的变更叠加到最新项目快照上，遇到同一文件的冲突会停止并提示。应用补丁仍需遵循原有审批设置。

「启动时重试清理历史任务」默认关闭，只控制历史桌面任务的补清理。异常中断、取消、预算耗尽、等待审批、导出不完整或无法核实归属的工作卷会保留。已记录评分及补丁摘要的历史评测卷可手动选择。删除工作卷不会删除历史记录和已导出的补丁，但无法再从该卷重新导出。

在左侧 **技能** 选择「仅当前项目」或「所有项目」，再导入 `SKILL.md` 或整个技能文件夹。全局技能保存在本机，切换项目后仍可使用。同名时当前项目的技能优先。在任务框输入 `$` 选择技能，按 Tab 或 Enter 插入，再输入要求并发送。可以用[只读审查示例](examples/skills/quick-review/SKILL.md)试用。详见[技能导入和点名调用](docs/SKILLS.md)。

左侧 **项目经验** 的「自动记忆总开关」默认关闭。开启后，新对话可以参考同一项目以前的测试、构建和改动记录。展开「经验记录」可查看复盘建议和后续复验结果。可以随时单独暂停某个项目。

同一项目在两个不同任务里成功运行相同的受支持命令后，打开 **项目经验 → 提炼的技能**，检查候选 `SKILL.md` 和来源。确认启用后，相关任务可以跨代码版本参考这套流程。提炼在本机完成，选中的经验和技能会随任务发给所选模型。可停用或恢复旧版本，技能不会写入项目目录。[经验反馈与技能管理](docs/MEMORY.md#复验反馈与技能版本)

用 [V3 自动策略优化器](docs/EVOLUTION_EVAL.md#自动策略优化器) 从失败记录生成提示词或工具回包格式的候选配置。可以先离线查看候选和预算，再显式启动付费评测。优化器在开发集选优、保留集验收，复核通过后可导出配置。默认配置保持不变。

Ctrl+B 收起或展开侧栏，Ctrl+Shift+L 切换右侧执行轨迹。宽窗口的面板开合偏好保存在本机，窄窗口可通过顶部的「会话」「工作区」「执行轨迹」切换视图。
在对话区上方选择某次提交，可以查看当时的结果、补丁和轨迹。查看早期提交后发送消息仍会接着最新进度。

**学习笔记本** 支持从 arXiv 找论文、上传资料和对照原文提问。可以先建一本「长上下文模型」，打开「查找 arXiv 论文」，输入「想读最近三个月大公司出的新论文，优先有实验对比的」，再点「用模型推荐」。[选论文、翻译和引用定位](docs/STUDY.md)

学习笔记本支持 BM25 关键词和本地多语向量混合检索。在项目根目录运行
`.\.venv\Scripts\python.exe scripts/install_study_model.py` 下载并校验约 135 MB 的模型文件。
重新打开桌面后，提问框下方会显示「本地混合检索」。首次提问会为检索范围内的旧资料补建向量，
后续提问复用笔记本中的索引。未安装模型时，桌面使用关键词检索。[论文检索评测](evals/study_rag/README.md)

在学习笔记本的「资料切分」中可为每本笔记本选择策略，默认使用「固定窗口」。问答会在最终选中的每个窗口前后各补最多 200 字符，并合并同一来源、同一页内重叠的引用，按各组最靠前的检索名次展示。选择「页内句段（超长滑窗）」后，系统逐页合并完整段落，长段按句末切分。单句超过 1100 字符时，每窗最多 1100 字符，相邻窗口重叠 150 字符。切换时使用已保存的原文重建该笔记本的索引，已有页码、批注和问答引用继续可用。

左侧每个会话只占一行。新会话的首个任务结束后，桌面会用所选模型在后台生成简短标题；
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

在「模型设置 → Harness 执行设置」调整下一次发送使用的运行配置，新会话与续聊都适用。桌面默认使用 **v7 提示词、balanced 工具回包**，开启代码地图、静态诊断和 `workspace_diff`。可切换只读规划或可执行计划、只读调查和角色助手、持久 Bash、后台进程、并行读取数、命令超时、压缩时的工具结果折叠及可选检查。只读规划不会自动写回已有补丁。设置保存在本机；历史提交保留原配置。自定义模型可选 Chat Completions 或原生 Anthropic Messages。

高级 TOML 接受 [MCP 服务](docs/MCP.md) 和模型价格表。桌面 HTTP MCP 可直接填 `url`，无需设置 Windows 环境变量；配置为空时可点「填入 Microsoft Learn 示例」试用。旧的 `url_env` 仍可用；需要认证的服务用 `bearer_token_env` 引用独立密钥，不要把密钥写进 URL。配置美元上限时，价格、有效期和模型 ID 必须匹配。打开「执行结果 → 查看运行分析」读取所选提交的计划、工具统计、缓存回执和按已配置价格计算的费用，没有回执或价格时显示未知。相邻按钮可查看脱敏 OTLP JSON，或通过保存对话框导出到本机。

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
CLI 项目记忆与桌面自动记忆分开，默认关闭。可显式配置，在输入预算内引用历史测试、Python 构建、失败退出、文件结构或用户确认约束的证据。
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
