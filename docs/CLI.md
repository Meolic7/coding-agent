# 命令行使用指南

[离线演示](#离线演示) · [容器任务](#容器任务) · [实时模型](#实时模型) · [审查与回写](#审查与回写) · [中断处理](#中断处理) · [评测](#评测)

以下命令从仓库根目录运行，使用 Python 3.12 和 [uv](https://docs.astral.sh/uv/)。Windows 可以用 `.\harness.cmd` 替换 `uv run harness`，也可按 [PowerShell 示例](WINDOWS.md)操作。

## 离线演示

```sh
uv sync --locked --group dev
uv run harness --help
uv run harness doctor --json
uv run harness --state-dir .harness/demo demo --json
uv run python scripts/analyze_trajectories.py --state-dir .harness/demo
```

`doctor` 会报告 Docker 的可用性。即使 Docker 未就绪，也可以运行 `demo`。模型事件、内存文件和测试输出都是预设的。执行记录写入 SQLite，可用输出中的 `run.run_id` 替换下面的 `RUN_ID`。多次运行后，分析器默认列出该目录的所有代理任务。

```sh
uv run harness --state-dir .harness/demo status RUN_ID --json
uv run harness --state-dir .harness/demo trace RUN_ID --format jsonl
uv run harness --state-dir .harness/demo trace RUN_ID --format otlp-json
uv run python scripts/analyze_trajectories.py --state-dir .harness/demo --run-id RUN_ID
```

在 `demo` 后加 `--scenario denied`、`--scenario budget`、`--scenario model-error` 或 `--scenario stream-interrupted` 可观察策略拒绝、预算停止和协议错误。失败场景可能返回非零退出码。[追踪字段与脱敏范围](ARCHITECTURE.md#本地追踪导出)

## 容器任务

先[构建执行镜像](../docker/README.md)，确保 Docker 的 Linux 引擎可执行资源限制。以下多行命令使用 POSIX shell。将 `sha256:ACTUAL_IMAGE_ID` 替换为实际不可变镜像 ID。PowerShell 用户可直接使用[构建、运行和查看补丁的完整示例](WINDOWS.md#运行第一个真实任务)。

```sh
uv run harness --state-dir .harness/f01 run \
  --project evals/fixtures/f01/agent_visible \
  --task "Fix calculator.add and run the public tests" \
  --script examples/f01-script.json \
  --image sha256:ACTUAL_IMAGE_ID --json
uv run harness --state-dir .harness/f01 diff RUN_ID
```

[示例脚本](../examples/f01-script.json)是有界的模型事件数据，不访问模型服务。它让执行器在容器中读取和修改 `calculator.py`、运行 `python -m pytest -q`，随后导出 `changes.json` 和 `changes.patch`。检查命令退出码和补丁。摘要中的 `NOT_GRADED` 表示尚未独立评分。

`--state-dir` 和 `--config` 是全局选项，放在子命令前。状态目录默认位于用户数据目录。**实际任务的状态目录必须在目标项目外**。上例的目标仅为 F01 子目录。若目标是整个仓库，请为状态目录另选路径。后续查询使用相同目录。

## 实时模型

从[模型配置模板](../model.openai.example.toml)开始，在可信配置中指定协议、模型能力和总 token 上限，设置配置中引用的端点、模型 ID 与密钥环境变量。需要费用上限时，还要提供模型 ID 与有效期匹配的价格表。参见[预算规划](MODELS.md)、[Anthropic](ANTHROPIC.md)或 [DeepSeek 的 PowerShell 入口](WINDOWS.md#用-deepseek-运行自然语言任务)。

省略 `--script` 后，控制器会在预检通过后使用配置的模型。以下示例会发送任务和工具返回的项目内容，可能产生费用。替换路径和镜像 ID 后执行。

```sh
uv run harness --config /ABSOLUTE/PATH/config.toml --state-dir /CONTROL/live run \
  --project /ABSOLUTE/PATH/project \
  --task "Identify why the tests fail and propose a repair" \
  --plan --image sha256:ACTUAL_IMAGE_ID --json
```

`--plan` 限制为只读规划。需要编辑和执行命令时移除此选项，并明确描述希望完成的修改和验证。请求前预留额度，收到回执后计算用量。缺少回执时请区分未确认的估算、预留和供应商账单。

## 审查与回写

以下示例的 `PATH` 指向之前使用的状态目录。将 `RUN_ID` 和 `APPROVAL_ID` 换为对应记录中的值。

**审批容器内的工具操作。** 需要逐项确认编辑和命令时，使用 [ask_writes 配置](../examples/ask-writes.toml)及支持工作区指纹的镜像。等待审批期间可查询动作、参数、基线和有效期。

```sh
uv run harness --state-dir PATH approvals RUN_ID --json
uv run harness --state-dir PATH approve RUN_ID APPROVAL_ID --json
uv run harness --state-dir PATH continue RUN_ID --json
```

拒绝时给 `approve` 加 `--deny`。它只记录决定，`continue` 才会用原配置和剩余预算续接，重新核验并消费一次性审批。[审批契约](APPROVALS.md)

**把补丁应用到原项目。** 任务卷内的编辑和原项目写回分别授权。先用 `diff RUN_ID` 查看[冻结变更](WORKSPACES.md#审阅已提交的变更)，再按[回写指南](APPLY.md)核对原项目路径与当前文件。

| 阶段 | 命令 |
| --- | --- |
| 检查冲突和准备方案 | `review-apply`、`prepare-apply`、`inspect-apply` |
| 执行已批准的方案 | `apply`，传入回写操作 ID |
| 取消或核对部分写入 | `cancel-apply`、`review-apply-recovery`、`prepare-apply-resume` |
| 独立审批回滚 | `prepare-rollback`、`inspect-rollback`、`rollback` |
| 处理部分回滚 | `cancel-rollback`、`review-rollback-recovery`、`prepare-rollback-continuation` |

## 中断处理

```sh
uv run harness --state-dir PATH status RUN_ID --json
uv run harness --state-dir PATH resume RUN_ID --json
```

仅当原控制程序已经退出且 Docker 任务需要恢复时才使用 `resume`。控制程序核对遗留容器的身份和执行状态，缺少可信结果的操作标为 `UNKNOWN`。先查看最新观察结果，再选择[恢复方案](RECOVERY.md)。

- 已捕获完整工具结果时，可用 `resume RUN_ID --recover-results` 补记。满足条件后用 `continue-recovered RUN_ID --observation-hash OBSERVED_HASH` 续接。实时模型还需 `--live`，可能继续产生费用。
- 需要重新规划时，用 `inspect-checkpoint` 核对原始快照，再用 `restart-checkpoint` 创建独立任务。也可用 `capture-recovery-workspace` 保存已停稳的卷，随后指定 `--current-workspace`。
- 明确放弃时，使用 `abandon RUN_ID --observation-hash OBSERVED_HASH --reason "停止此任务"` 记录决定。未知执行结果仍会保留。

**取消仍在运行的任务** 用 `cancel RUN_ID`，再用 `status RUN_ID` 核对。`CANCEL_PENDING` 表示等待确认，确认停止后才会记录 `CANCELLED`。确认不再需要现场后，可用 `cleanup --run RUN_ID` 清理已核实归属的资源，已导出的产物与审计记录保留。[取消与清理](CANCELLATION.md)

常见运行退出码包括 `0` 完成、`2` 参数错误、`4` 环境受阻、`5` 预算停止、`6` 待协调、`7` 运行失败、`8` 等待审批、`130` 确认取消。审查、回写和评分子命令有各自的状态定义。

## 评测

用 `uv run harness eval --help` 查看子命令。[独立评分指南](EVALUATION.md)区分以下三步。

1. `eval inspect-fixtures --fixtures /ABSOLUTE/PATH/evals/local10` 只检查[开发集](../evals/local10/README.md)的静态结构。
2. `eval validate-fixtures --fixtures /ABSOLUTE/PATH/evals/local10 --suite local10` 需要夹具指定的镜像。在独立任务卷中分别运行原始、参考和空候选。
3. `eval grade-candidate RUN_ID --fixtures /ABSOLUTE/PATH/evals/local10 --fixture F01` 校验基线和完整导出，用独立任务为匹配的候选评分。

多题实验可先[登记试验](TRIALS.md)，再[分批运行](BATCHES.md)并[汇总结果](REPORTING.md)。`eval inspect-live` 可以离线核对配置和预算，`eval run-live` 会请求真实模型。策略优化的开发集筛选、保留集验收和导出见[策略评测](EVOLUTION_EVAL.md)。

有本地批次记录时，用[轨迹分析脚本](../scripts/analyze_trajectories.py)导出报告。将 `ARM_DIR` 替换为包含各题运行目录的实验组路径。

```sh
uv run python scripts/analyze_trajectories.py --arm-dir ARM_DIR --format markdown
```

分析器以最后一次成功编辑之后的命令结果为线索。退出码为零的命令也可能只是列目录，判断修复是否通过仍需核对具体命令和评分结果。
