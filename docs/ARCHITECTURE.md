# M0 架构

实际调用链：CLI → bootstrap → Application → AgentLoop → ModelProvider / ContextManager /
ToolExecutor → PolicyEngine → Runner。SQLiteStore 通过 StateStore 协议注入；核心层不依赖
Docker、供应商 SDK、Rich、Typer 或文件锁实现。

| 模块 | 当前实现 |
| --- | --- |
| contracts | Pydantic strict + extra=forbid 数据契约、Protocol、类型化错误 |
| models | ScriptedModel 按轮次回放事件，不访问网络 |
| core | 单 Agent 顺序循环、流组装、步骤/时间/重复失败预算、Application 用例 |
| context | 完整历史视图；发起模型请求前验证 call/result 配对，无压缩 |
| tools | 五种工具 schema、路径规范化、统一 Gateway |
| policy | workspace / readonly 的 ALLOW/DENY 判定、参数 hash 和 revision 绑定 |
| state | SQLite 会话、run、消息、usage、attempt、单调事件，跨进程 run 锁 |
| testing | InMemoryRunner；仅测试与显式 simulated 演示使用 |
| runtime | Docker 能力诊断、固定参数计划、快照/归档导出库；没有生产执行器 |
| cli | help/version/doctor/demo/status/trace；真实 run 明确返回环境错误 |

模型流完整结束后才解析工具参数，不执行残缺调用。每轮最多 64 KiB 可见文本/参数和
10,000 个事件；JSON 重复字段、非有限数、缺少终止事件、截断/未知终止原因均拒绝。
本地调用 ID 与 attempt ID 独立生成，不依赖供应商 ID。

工具链：schema → POSIX 路径规范化 → 最终参数 hash → 策略 → PREPARED 意图 → STARTED →
Runner → 结果、工具消息和事件的同一 SQLite 事务。拒绝也有结构化结果；预算截断批次时，
未调度调用逐个记为 NOT_EXECUTED，下一模型请求不会越过未决调用。

SQLite 是事实来源，JSONL 只是事件视图。每次状态变更与关键事件在同一事务提交，等待模型和
Runner 时不占用写事务。数据库失败后停止调度，保留已记录意图。测试用内存故障注入验证
“副作用已发生但结果尚未提交”的基本行为；这不替代 M2 的真实容器恢复验收。

新增完整 Runner 生命周期、快照/导出和执行身份在 M1；审批与恢复在 M2；真实模型与 grader
在 M3。当前没有装饰性的未实现类或插件加载机制。
