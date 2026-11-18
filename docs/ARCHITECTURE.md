# M0 与 M1 执行接口

实际调用链：CLI → bootstrap → Application → AgentLoop → ModelProvider / ContextManager /
ToolExecutor → PolicyEngine → Runner。SQLiteStore 通过 StateStore 协议注入；核心层不依赖
Docker、供应商 SDK、Rich、Typer 或文件锁实现。

| 模块 | 当前实现 |
| --- | --- |
| contracts | Pydantic strict + extra=forbid 数据契约、Protocol、类型化错误 |
| models | ScriptedModel；OpenAI 兼容流、显式环境引用、凭据封装、模型容量/价格预算规划 |
| core | 顺序循环、流组装、预算、Application、取消监测、Cancellation/RecoveryCoordinator |
| context | 完整/近期完整轮次视图、全历史配对检查、输入估算与预算事件；模型摘要/记忆待实现 |
| tools | 五种工具 schema、路径规范化、统一 Gateway |
| policy | workspace / readonly ALLOW/DENY、显式 ask_writes；ASK 的参数/候选/基线/revision/有效期与一次性绑定 |
| state | SQLite schema 7：会话、run、消息、usage、模型预算账本、attempt/执行身份、审批、项目记忆、试验登记/绑定、独立回写/回滚方案及审计、事件、锁和有界 artifacts |
| testing | InMemoryRunner；仅测试与显式 simulated 演示使用 |
| evaluation | 独立基线/候选校验、local10、DockerGrader、JUnit 与原始/参考/空候选验证；真实执行待验证 |
| runtime | DockerRunner、worker、任务卷、有界传输、快照/归档、监测、finalizer、DockerReconciler |
| cli | help/version/doctor/demo/status/trace/run/resume/cancel/approvals/approve/continue/eval inspect-candidate |

模型流完整结束后才解析工具参数，不执行残缺调用。每轮最多 64 KiB 可见文本/参数和
10,000 个事件；JSON 重复字段、非有限数、缺少终止事件、截断/未知终止原因均拒绝。
本地调用 ID 与 attempt ID 独立生成，不依赖供应商 ID。

工具链：schema → POSIX 路径规范化 → 最终参数 hash → 策略 → PREPARED 意图 → 创建容器 →
保存容器身份与 STARTED → 启动执行 → 结果/消息/事件同一事务 → 删除已停止容器。
拒绝也有结构化结果；预算截断批次时，
未调度调用逐个记为 NOT_EXECUTED，下一模型请求不会越过未决调用。

SQLite 是事实来源，JSONL 只是事件视图。每次状态变更与关键事件在同一事务提交，等待模型和
Runner 时不占用写事务。数据库失败后停止调度，保留已记录意图。测试用内存故障注入验证
“副作用已发生但结果尚未提交”的基本行为；这不替代 M2 的真实容器恢复验收。

## 本地追踪导出

```sh
harness --state-dir PATH trace RUN_ID --format otlp-json > trace.json
```

OTLP JSON 使用 SQLite 的同一个只读快照生成。一次运行对应根 span，模型请求、工具尝试、
工作区准备和压缩各有 span。工具通过 link 指向提出它的模型轮次，初次策略判定附在
对应工具下。span 的事件保留原事件 ID 和序号，待协调区间标记为 incomplete，
可用文本或 JSONL 时间线继续调查。

导出包含模型用量、账本占用、工具退出码、参数哈希和有限的诊断属性。任务与消息正文、
参数内容、工具输出、端点和异常正文留在本地证据。模型标识与未识别的错误码以哈希表示。
命令将结果写到 stdout。部署环境可按自己的配置收集这个文件。

AgentLoop 的 RunFinalizer 在 phase=finalizing、状态仍为 RUNNING 时执行；导出成功且保存
报告后才提交 COMPLETED。导出失败保留执行事实并记录 FAILED。模拟与 Docker 模式的 summary
分别标记 SIMULATED_NOT_GRADED / NOT_GRADED，不将 Agent 停止等同于任务评分通过。

工具 ASK 已接入显式配置和 CLI continue；未知执行的明确恢复决策仍待实现。
M3 实时组装/预算已接入，真实服务与 grader 待验收。
当前没有项目插件自动加载机制。

Application 在 run 锁内执行 RunPreparer，成功后才进入模型循环。CLI 在创建控制状态前校验
严格预检、脚本与状态/项目路径隔离。Docker Runner 必须绑定 WorkspaceGuard，不能省略命令
前后监测；长命令执行期间另由 Runner 轮询。后置监测发生在实际结果提交之后。
RunStopHandler 为已确认停止的失败/预算 run 保存变更；RECOVERY_REQUIRED 保留执行证据，
不在不确定执行仍可能修改工作区时导出快照。

RecoveryCoordinator 只依赖 RecoveryBackend / StateStore / LockFactory，持同一 run 锁调用
DockerReconciler 查询已有实体并停止已核对归属的活动容器。观察与 UNKNOWN 更新在同一
事务提交，不合成工具结果。恢复不启动新工具/模型、不修改已有结果、不覆盖终态。

ApprovalService 只提供通用操作契约，不调用 Runner 或宿主文件系统。请求先验证最终动作/
策略绑定，决定与一次性消费由 SQLite 事务绑定事件。消费通过 run/operation 查受控记录，
不根据模型声称的 approval ID 放行。真实 apply 的文件状态重验、消费与应用意图日志由 M5 联调。

取消请求可独立写 DB。Application 在持锁期间启动独立异步监测，模型等待可中止，工具与
准备阶段的 RPC 先协调；RunCanceller 只在所有已知启动请求与执行实体停止后确认。SQLite
对模型/工具开始意图和完成提交再次检查取消，已结束 run 不改写终态。跨进程接管的旧 RPC
保守记为不确定；cleanup 独立于 CANCELLED。新 JSON 字段有默认值，SQL schema 为 3。

供应商字段、HTTPX、SSE 与鉴权只存在 models 适配层。完整 [DONE] 前不交付工具调用，内部
call ID 与供应商 ID 独立。核心收集器在失败/取消/超时中保留已观察 Usage，并主动关闭可关闭
的流；保留 CancelledError 原类型以维持 asyncio.timeout 语义。缺失用量保留 unknown。
实时组装通过 ModelBudget 协议提供预留；start_model 同一事务占用 token/费用并写开始意图，
有效响应结算与消息/usage/审计同一事务提交。未知用量和中断保留预留，工具前复查总额。
价格按模型与 UTC 有效日期绑定、精确 Decimal 计价，不采用永久硬编码价格。
schema 1/2/3 事务升级到 4，保留旧 JSON。没有模型/服务自动 fallback。

评测准备从明确选择的原始快照、冻结候选导出和独立可信策略读取字节。校验基线与 ChangeSet
身份/完整性、每个原始/新 blob、操作语义、文件范围与体积，生成不可变评分输入。
不执行 Agent 的 diff 或复用其工作目录；read-only inspect-candidate 始终标记 VALIDATED_NOT_GRADED。
local10 开发集从显式可信目录读取，通过 AST/文件清单/引用/hash/patch 一致性检查后，
分别重建原始与参考输入。数据文件不导入、测试不在宿主机执行，全部标记 DEVELOPMENT_REVIEWED。
DockerGrader 不使用模型：在新 run/任务卷导入冻结输入和可信测试，经同一 Gateway 执行固定
pytest，再只读导出有界 JUnit。核对真实退出、逐测试结果和评分文件完整性，准备 artifact 后
提交 SQL 终态；未知执行不重放，取消先核对停止。Run.purpose 默认 agent，评分设为 grader，
兼容旧 JSON，无新 SQL 迁移。FixtureValidation 将三次独立证据合并，不将静态成功当作运行成绩。

CandidateSource 将冻结候选与来源 run 的状态/用途、模型类型、配置/budget/task、镜像及
唯一 workspace 准备/导出事件绑定；来源只读，评分另建 run。来源为 ScriptedModel 或未知时
明确标记，不把适配器或 Docker 模式当作真实模型证据。grade-candidate 的编辑策略来自 fixture，
不允许候选自选范围。预算停止/失败但完整冻结的候选可评分，未知执行不评分。

ContextConfig 显式启用 none/recent_only，默认保持旧完整历史路径。消息按完整工具批次分组，
选择前校验全历史，所有用户约束与最近轮次保护；估算包含可信 prompt/工具和所选数据，
实时窗口另留输出/工具余量。只追加视图事件，不覆盖原始事实；异常配对恢复、最小视图超限预算停止。
model 阶段在 context.build 前设置，取消可中止构建等待，不为未发出请求记账。
