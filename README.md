# Coding Agent Harness

<img align="right" src="scripts/desktop_web/agent.svg" width="72" height="72" alt="">

**让大模型在 Docker 里改代码、跑测试，把补丁交给你审查。**

Coding Agent Harness 是一个用 Python 3.12 实现的编码代理运行框架，提供命令行和 Windows 桌面端。模型提出操作，框架检查工具权限和剩余预算，用 SQLite 记录执行过程。任务中断后可以核对哪些操作已经生效，写回原项目时会保留旧版本供回滚。

[pytest #7373](evals/swebench/pytest-7373-context.md) 是一次优化实例。加入搜索结果去重和文件分页后，复测时模型请求从 **44 次降到 29 次**。两份补丁都通过了 1 个目标测试和 81 个回归测试。更多样本见 [SWE-bench Lite 50 题对照](#评测结果)。

[离线演示](#快速开始) · [系统架构](#系统架构) · [评测结果](#评测结果) · [桌面指南](docs/DESKTOP.md) · [全部文档](docs/README.md)

## 快速开始

### 无需 API Key 或 Docker 的离线演示

安装 [uv](https://docs.astral.sh/uv/)，在仓库根目录打开 PowerShell。首次同步会准备 Python 3.12 和锁定的依赖。其他终端可用 [CLI 版命令](docs/CLI.md#离线演示)。

```powershell
uv sync --locked --group dev
$demo = uv run harness --state-dir .harness/demo demo --json | ConvertFrom-Json
$demo.attempts[1].result.data.diff_preview
uv run python scripts/analyze_trajectories.py --state-dir .harness/demo --run-id $demo.run.run_id
```

代理依次请求读取 `calculator.py`、修复加法和运行 `pytest -q`。第二次工具调用返回了这段差异。

```diff
 def add(a, b):
-    return a - b
+    return a + b
```

分析器会显示 **4 轮模型交互、3 次工具调用、1 次成功编辑**，归类为 `completed_ungraded`。演示使用内存文件和预设测试结果，没有执行项目代码或独立评分。[查看逐步轨迹和失败场景](docs/CLI.md#离线演示)

### 在容器里执行真实任务

| 运行方式 | 准备工作 | 可以验证什么 |
| --- | --- | --- |
| [脚本驱动的计算器修复](docs/WINDOWS.md#运行第一个真实任务) | Linux 容器引擎和[执行镜像](docker/README.md)，无需模型密钥 | [固定脚本](examples/f01-script.json)在容器里编辑文件并实际运行 pytest，用 `harness diff` 审查补丁 |
| [Windows 桌面](docs/DESKTOP.md) | Docker Desktop、WebView2 和模型服务 | 双击 **启动 Coding Agent.cmd**，选择项目和模型，在执行轨迹中查看检查结果，默认手动确认写回 |
| [实时模型 CLI](docs/CLI.md#实时模型) | 执行镜像、[模型配置](model.openai.example.toml)和调用预算 | 接入 OpenAI 兼容服务、DeepSeek 或 [Anthropic](docs/ANTHROPIC.md)，可用 `--plan` 先做只读调研 |

任务容器禁用外网。宿主控制程序会向选定的模型服务发送任务和工具返回的代码片段，实时调用可能计费。详见[联网、权限与写回边界](docs/SECURITY.md)。

## 系统架构

```mermaid
flowchart LR
    UI["CLI / Windows 桌面"] --> Loop["AgentLoop"]
    Model["模型服务"] <--> Loop
    Loop --> Gate["工具网关与审批"]
    Gate --> Docker["Docker 任务卷"]
    Docker -->|工具结果| Loop
    Loop -.-> DB[("SQLite 运行记录")]
    Docker --> Patch["冻结补丁"]
    Patch --> Review["审查与写回"]
    Patch --> Grade["独立评分"]
```

**如果代理改完代码，下一轮请求却超出预算，已经写好的补丁怎么办？** [故障回归测试](tests/contract/test_incident_replays.py)重现了这个场景。控制器在请求发出前停止，记录 `BUDGET_EXCEEDED`，保留 `result.txt` 的变更供审阅。此时评分状态仍是 `NOT_GRADED`，只有独立测试才能判定修复是否通过。

| 工程问题 | 处理方式 | 代码与验证 |
| --- | --- | --- |
| 并发读写如何保持顺序？ | 同轮连续的只读调用可并行，遇到编辑先等待读取完成。结果按模型调用顺序提交。 | [工具网关](src/coding_harness/tools/executor.py) · [并发测试](tests/contract/test_parallel_read_tools.py) |
| 命令执行后进程崩溃，会重复写入吗？ | 执行前记录意图和容器身份。恢复时核对现场，缺少可信结果的调用标记为 `UNKNOWN`，暂停自动执行。 | [恢复协调器](src/coding_harness/core/recovery.py) · [崩溃测试](tests/contract/test_recovery.py) |
| 多个代理怎样共享预算？ | 请求前预留额度，收到用量后结算。子代理共用账本，为主任务保留处理结果的额度。 | [预算规划](src/coding_harness/models/budget.py) · [子代理设计](docs/SUBAGENTS.md) |
| 如何避免覆盖用户的新修改？ | 写回前重新核对原文件和冻结基线。遇到冲突就停止，逐文件保留旧版本及操作记录。 | [回写实现](src/coding_harness/applying/) · [回滚流程](docs/APPLY.md) |

沿着 [CLI 入口](src/coding_harness/cli/main.py) → [组件装配](src/coding_harness/bootstrap.py) → [任务生命周期](src/coding_harness/core/application.py) → [主循环](src/coding_harness/core/loop.py) 阅读源码，或查看[架构详解](docs/ARCHITECTURE.md)和[离线交互教程](tutorial/README.md)。

## 评测结果

### SWE-bench Lite 50 题配对实验

从 Flask、Pylint、pytest、Sphinx 和 SymPy 选取 50 题。两边使用 `deepseek-flash`，关闭思考，每题最多 100 万 token、45 次请求和 900 秒。下表按 SWE-bench 5.0.2 对**原始补丁**的独立评分统计，每题每组运行一次。

| 历史配置 | 通过题数 | 模型请求 | 总 token | 估算费用 / 通过题数 |
| --- | ---: | ---: | ---: | ---: |
| Harness · `6f596b2` · v7 + balanced | **21/50（42%）** | 1,860 | 36,673,014 | $0.081 |
| pi 1.5.2 | 19/50（38%） | 1,617 | 22,159,321 | $0.061 |

双方都通过 14 题，仅 Harness 通过 7 题，仅 pi 通过 5 题。Harness 在这组题里多解出 2 题，总 token 多用 65.5%。费用按同一历史单价估算，包含失败开销。样本有限，结果只描述这次子集实验。

[逐题 CSV](evals/swebench/lite-pair-50.csv) · [实验条件与复算代码](evals/swebench/lite-pair-50.md) · [用量拆解](docs/TOKEN_EFFICIENCY.md)

**减少 token 是否值得？** 从这 50 题中[分层抽取 20 题复测](evals/swebench/lite-p0-20.md)，更换提示词并精简工具输出后，总 token 减少 14.3%，通过数从 9 题变为 8 题。两组平均每通过一题都约花 $0.0771。桌面端因此保留 v7 + balanced 作为默认配置。

### DeepSeek Flash 十题实测

在自建的 [local10 开发集](evals/local10/README.md)上，DeepSeek Flash 每题首次作答均通过，独立评分共通过 20/20 个测试。评分器另行核对了 10 份参考修复、10 份原始代码和 10 份空补丁，只有参考修复通过。该实验使用本地固定镜像，主要验证从生成补丁到独立评分的流程。[夹具版本与复验步骤](docs/EVALUATION.md#windows-docker-desktop-十题实测)

## 开发验证

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy src/coding_harness
uv run pytest -m "unit or contract"
```

[GitHub Actions](.github/workflows/offline.yml) 在 Windows 和 Ubuntu 上运行离线检查。另可单独运行 [Docker 集成验收](docker/README.md)或[带预算的策略对照实验](docs/EVOLUTION_EVAL.md)。
