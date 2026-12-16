# 从模型请求到代码补丁

以修复 `calculator.add` 为例。模型提出读文件、改代码、跑测试的请求。控制器逐项检查权限和预算，记录执行结果，再交给模型决定下一步。一次任务用 `run_id` 串起模型请求、工具调用和最终产物。

## 同一个主循环，三种运行方式

[CLI](../src/coding_harness/cli/main.py) 在 [bootstrap.py](../src/coding_harness/bootstrap.py) 组装模型、工具网关和状态库。[核心层](../src/coding_harness/core/) 通过 [Python Protocol](../src/coding_harness/contracts/interfaces.py) 调用它们，可以分别替换模型和执行环境。

| 入口 | 谁决定下一步 | 执行环境 |
| --- | --- | --- |
| `harness demo` | 预设的模型事件 | 内存文件，`pytest` 响应也是预设的 |
| `harness run --script …` | [JSON 脚本](../examples/f01-script.json) | Docker 任务卷，实际执行编辑和测试 |
| `harness run` 配置实时模型 | [OpenAI 兼容接口](../src/coding_harness/models/openai_compatible.py) 或 [Anthropic Messages](../src/coding_harness/models/anthropic.py) | 同一套 Docker 执行环境，模型请求另行计量 |

[Application](../src/coding_harness/core/application.py) 持有本次运行的独占锁，负责准备工作区、监测取消和收尾。真实任务先[检查镜像和资源限制](../src/coding_harness/runtime/docker_plan.py)，再把项目快照导入独立任务卷。任务容器禁网，原项目目录不挂载进容器。模型和远程 [MCP](MCP.md) 请求由宿主控制器发出。

## 一轮模型请求

1. **选取上下文。** [AgentLoop](../src/coding_harness/core/loop.py) 调用[上下文管理器](../src/coding_harness/context/views.py)，检查整段历史中的工具调用与结果是否配对。可保留完整历史、选取近期轮次、提取证据或生成结构化摘要。压缩时保留用户约束和完整工具组，原始消息仍保存在 SQLite 中。详见[上下文策略](CONTEXT.md)和[项目记忆](MEMORY.md)。
2. **预留预算。** [预算规划器](../src/coding_harness/models/budget.py) 根据输入、输出上限和剩余额度规划实时请求。SQLite 在记录请求开始时预留额度。[结算逻辑](../src/coding_harness/state/accounting.py) 区分服务端用量、未确认估算与预留，按配置价格用 `Decimal` 计算费用。主任务与[子代理](SUBAGENTS.md)共享账本。
3. **收齐模型输出。** [流收集器](../src/coding_harness/core/stream.py) 可以实时显示文字，等整轮结束才解析工具参数。流中断、输出截断、重复 JSON 字段或无效调用序号都会阻止整批调用执行。部分错误可在预算内反馈给模型重试。
4. **处理工具或结束。** 有调用时，控制器先处理完待执行队列，再请求下一轮。收到最终答复时，可选的[停止钩子](../src/coding_harness/tools/hooks.py)会检查尚未解决的语法错误，在重试次数与剩余预算允许时要求模型修正。

## 工具如何执行和留痕

[工具网关](../src/coding_harness/tools/executor.py) 校验[参数与路径](../src/coding_harness/tools/schema.py)，计算规范化参数的哈希，再由[工作区策略](../src/coding_harness/policy/workspace.py)决定放行、拒绝或等待审批。例如，`plan_only` 拒绝编辑和命令，`ask_writes` 会暂停并请求确认。`approve` 记录决定，`continue` 重新核验动作、工作区指纹和有效期后才消费[一次性审批](APPROVALS.md)。

假设同一轮依次提出 `read_file(A)`、`read_file(B)`、`edit_file(A)`、`read_file(A)`。前两次读取可以在 `max_parallel_reads` 限制内并发，结果按请求顺序提交。编辑必须等它们结束，最后一次读取才能看到编辑后的版本。[并发读取测试](../tests/contract/test_parallel_read_tools.py)覆盖了这一顺序。

[SQLiteStore](../src/coding_harness/state/sqlite.py) 用短事务保存状态与审计事件，等待模型或容器期间不持有写事务。执行命令时，控制器先记录执行意图，保存[执行器](../src/coding_harness/runtime/docker_runner.py)返回的容器身份，再启动命令。收到结果后，工具状态、结果消息和事件在同一事务中提交。预算耗尽时，队列中尚未调度的调用会标记为 `NOT_EXECUTED`。

### 如果命令已经启动，控制器却退出了

假设命令已经向文件追加了一行，控制器却没来得及保存结果。直接重跑会重复写入。[恢复协调器](../src/coding_harness/core/recovery.py)取得同一把运行锁，核对容器身份和归属，停止遗留执行。缺少可信结果的调用标为 `UNKNOWN`，运行进入 `RECOVERY_REQUIRED`。若已完整捕获结果，可以用 [`resume RUN_ID --recover-results`](RECOVERY.md) 核验并补记，再显式续接。

[取消](CANCELLATION.md)也需要确认。其他进程可以先写入取消请求，控制器停止调度并核对已发出的启动请求与容器状态。只有确认停止才记录 `CANCELLED`，资源清理结果单独保存。

## 从任务卷到补丁和评分

[DockerWorkspace](../src/coding_harness/runtime/docker_workspace.py) 在工作区停止变化后只读导出文件，与初始快照比较，生成 `changes.json` 和 `changes.patch`。正常结束需要完整导出并保存报告，之后才进入 `COMPLETED`。失败或预算耗尽时也会尝试保留候选变更。执行状态不确定时保留现场，等待恢复。

**[写回原项目](APPLY.md)** 时，控制器核对审批、原项目身份和受影响文件的当前版本。发生冲突就停止，保留逐文件日志和旧版本供审查或回滚。任务卷内的工具审批与宿主写回审批分别管理。

**[独立评分](EVALUATION.md)** 可以直接使用冻结的变更，无需写回原项目。运行摘要中，演示标记为 `SIMULATED_NOT_GRADED`，Docker 作答标记为 `NOT_GRADED`。以 local10 为例，[候选校验](../src/coding_harness/evaluation/sources.py)绑定来源运行、基线、镜像和变更哈希，编辑范围由题目指定。[DockerGrader](../src/coding_harness/evaluation/docker_grader.py) 在新任务卷重建候选，加入可信测试，执行固定的 pytest 命令，核对退出码与 JUnit 逐项结果。评分过程无需模型。

## 本地追踪导出

在仓库根目录运行离线演示，将后两条命令中的 `RUN_ID` 换成返回的 `run.run_id`。若使用自定义状态目录，在三个子命令前都加上同一个 `--state-dir PATH`。

```sh
uv run harness demo --json
uv run harness trace RUN_ID --format jsonl
uv run harness trace RUN_ID --format otlp-json > trace.json
```

JSONL 按序号展示事件。[OTLP JSON 导出器](../src/coding_harness/runtime/trace_export.py) 从同一个只读 SQLite 快照生成追踪。根 span 对应整次运行，子 span 记录模型请求、工具尝试、工作区准备和上下文压缩。工具通过 link 指向发起调用的模型轮次，并发读取带有批次编号和大小。未结束的区间标记为 `harness.observation.incomplete`。

OTLP 文件保留用量、工具退出码和参数哈希，省略消息正文、参数原文、工具输出和请求端点。原始事件和状态库可能含有项目内容，分享前请检查导出范围。参见[追踪脱敏测试](../tests/contract/test_otlp_trace.py)。
