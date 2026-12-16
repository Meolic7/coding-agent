# Coding Agent Harness 文档

[返回项目首页](../README.md) · [从一次修复读懂架构](ARCHITECTURE.md) · [离线交互教程](../tutorial/README.md)

## 运行第一个任务

| 想做什么 | 从哪里开始 |
| --- | --- |
| 无需密钥，观察模型调用和工具轨迹 | [CLI 离线演示](CLI.md#离线演示) · [追踪导出](ARCHITECTURE.md#本地追踪导出) |
| 在容器里修改示例并执行测试 | [Windows PowerShell](WINDOWS.md#运行第一个真实任务) · [镜像构建](../docker/README.md) · [命令行](CLI.md#容器任务) |
| 在桌面查看补丁、审批写回 | [Windows 桌面](DESKTOP.md) · [项目依赖和视觉工具](PROJECT_ENVIRONMENTS.md) · [联网与权限](SECURITY.md) |
| 使用自己的模型 | [模型与预算](MODELS.md) · [DeepSeek](WINDOWS.md#用-deepseek-运行自然语言任务) · [Anthropic](ANTHROPIC.md) · [配置模板](../model.openai.example.toml) |

## 阅读实现

- **上下文与记忆** · [历史压缩](CONTEXT.md) · [项目记忆和反馈](MEMORY.md) · [记忆对照](MEMORY_COMPARISON.md) · [技能导入](SKILLS.md)
- **工具与协作** · [代码地图和静态检查](STATIC_TOOLS.md) · [符号搜索](../evals/symbol_search/README.md) · [持久 Shell 与后台进程](TASK_PROCESSES.md) · [MCP](MCP.md) · [子代理](SUBAGENTS.md)
- **任务生命周期** · [工作区与冻结补丁](WORKSPACES.md) · [工具审批](APPROVALS.md) · [中断恢复](RECOVERY.md) · [取消与清理](CANCELLATION.md) · [写回与回滚](APPLY.md)
- **桌面扩展** · [学习笔记本](STUDY.md) · [论文检索评测](../evals/study_rag/README.md)

## 复核实验

| 问题 | 数据与方法 |
| --- | --- |
| 同一个模型换一套工具，结果差多少？ | [SWE-bench Lite 50 题](../evals/swebench/lite-pair-50.md) · [逐题 CSV](../evals/swebench/lite-pair-50.csv) · [token 开销](TOKEN_EFFICIENCY.md) |
| 缩短工具结果能降低每题成本吗？ | [20 题对照](../evals/swebench/lite-p0-20.md) · [v8 复测](../evals/swebench/lite-v8-balanced-20.md) · [只读 PTC 实验](../evals/swebench/lite-v7-ptc-20.md) |
| 怎样独立验证候选补丁？ | [故障回归与独立评分](EVALUATION.md) · [local10](../evals/local10/README.md) · [SWE-bench 环境](../evals/swebench/README.md) |
| 怎样安排多次试验并比较策略？ | [试验登记](TRIALS.md) · [批次执行](BATCHES.md) · [报告统计](REPORTING.md) · [开发集选优与保留集验收](EVOLUTION_EVAL.md) |

## 设计与开发记录

[原始规格](DEVELOPMENT_SPEC.md) · [升级计划](HARNESS_UPGRADE_SPEC.md) · [设计决策](DECISIONS.md) · [阶段验收](PROGRESS.md) · [早期环境记录](ENVIRONMENT.md)

这些文件保留了各阶段的设计目标、实现状态和当时的环境限制。运行当前版本时请从上方指南进入。
