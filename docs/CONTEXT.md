# 上下文视图

当前提供 `none`、`recent_only`、确定性 `evidence_summary` 和可显式启用的 `structured_summary`。
所有策略先校验完整历史的工具配对。真实模型质量与成本影响仍待验收。
项目记忆默认关闭。显式启用后，可在当前上下文剩余预算内加入历史命令、失败退出、文件结构和用户确认约束，
保留当前用户消息和完整工具组。 [MEMORY](MEMORY.md)

## 显式配置

不配置 context 时继续使用完整历史，并检查任务和调用/结果配对。显式示例见
[context.example.toml](../context.example.toml)：

```toml
[context]
strategy = "recent_only"
max_input_tokens = 16000
keep_recent_rounds = 4
reserve_tool_result_tokens = 1024
```

none 保留所有消息并检查估算输入阈值；recent_only 保留全部用户消息、至少最近一个完整轮次，
再从新到旧增加完整轮次，受 keep_recent_rounds 与输入阈值限制。assistant 工具批次和全部对应
结果作为同一组，不拆分；保留消息的角色与顺序不变。近期基线可能丢失早期任务信息，
它不是结构化摘要，不保证与完整历史有相同解题表现。

## 有来源的证据压缩

显式示例见 [evidence-context.toml](../examples/evidence-context.toml)：

```toml
[context]
strategy = "evidence_summary"
max_input_tokens = 30000
keep_recent_rounds = 2
summary_max_input_tokens = 4096
reserve_tool_result_tokens = 1024
```

完整历史未超阈值时保持原样；超限后保留全部用户消息和最新完整工具组，再预留独立摘要预算，
从新到旧保留可容纳的近期完整轮次。较早的完整组按确定性规则提取工具名称、参数 hash、有限路径/
命令元数据、返回状态/退出码、有限输出与 data 摘录；不复制完整 argv、内联代码或编辑内容。
assistant 自述单独标为 claim，不将“测试通过”等陈述当作工具执行或独立评分事实。

压缩只收录可整体容纳的组，较新旧组优先；各组按原始时间顺序呈现。summary_max_input_tokens
限制新增视图的估算字节，默认 2048，上限 8192；预算不足时可没有派生消息，事件仍记录未覆盖数量。
摘录截断、工具原结果截断和未覆盖消息均明确标记，semantic_completeness=NOT_CLAIMED。
压缩不能保证保留全部语义约束；用户消息始终完整保留，原工具输出可再次通过工具读取当前状态。

派生消息以 UNTRUSTED HISTORICAL EVIDENCE DIGEST 标记，使用 assistant 角色；不是当前文件状态、
新用户要求、权限或评分。若同时启用项目记忆，先完成证据视图，再用最终剩余容量装入记忆引用。
两者都受整个模型请求的输入阈值约束，不挤掉用户消息或拆开完整工具组。

context.compacted 保存 CompactionRecord 和内容 hash，绑定来源历史 hash、全部保留/保护 IDs、
边界、原组引用和输出 hash、配置、信封及 renderer hash、预算与遗漏范围。独立 verify_compaction
从相同原始历史重新提取事实，拒绝字段篡改、乱序、拆组或丢弃最新组；后续消息增长时使用
record.source_messages 对应的原历史前缀校验。重建只读取原历史，不对之前的压缩文本反复摘要。
记录明确 model=null、usage=null、additional_model_requests=0，没有摘要模型费用或额外请求。

## 有来源的结构化模型摘要

使用显式模型配置和 token 预算的实时运行可选择此策略。摘要请求与普通模型轮次共享模型、价格、
总 token、费用、轮次和活动时间预算。脚本及 demo 可使用确定性证据压缩。 [模型配置](MODELS.md)

```toml
[context]
strategy = "structured_summary"
max_input_tokens = 30000
keep_recent_rounds = 2
summary_max_input_tokens = 4096
reserve_tool_result_tokens = 1024
```

原历史超限才触发。始终保留用户消息和最新完整轮次，按完整工具组选择早期消息。摘要请求
使用固定提示词与独立字节上限，工具列表为空。历史较长时分批发送，每批携带上次摘要和本批
新增完整组，并可沿用上次摘要的引用 ID。再次压缩时以已核验的来源边界作为起点。

摘要 JSON 包含目标、已确认事实、已修改文件、测试结果、失败尝试、下一步。每项必须附带
来源消息 ID。校验 JSON 字段、来源、输出大小与最终视图。摘要作为标注不可信的历史资料进入
下一轮，当前任务、策略和审批继续由原消息和控制面决定。

`context.compacted` 记录输入摘要、配置、来源范围与 hash、前一条记录 hash、保留边界、模型、
提示词版本和结算用量。摘要先核对本次预算和一次后续正常请求的额度。超窗、无效输出或中断时
明确停止，账本保留已发生请求及可用用量。已经结算的摘要可在运行恢复时核对，OTLP 单独展示
摘要模型轮次。输入阈值是保守的序列化字节估算，实际用量由模型适配器记录。

## 估算与停止

输入估算包含可信 system prompt、受控工具定义、全部所选 Message 数据和固定 framing 余量。
当前以 UTF-8 JSON 字节作保守估算，标记 utf8_json_bytes_estimated；max_input_tokens 是该估算
阈值，不是供应商 tokenizer 或实际用量。实际账单用量继续由模型适配器/预算账本单独记录。

实时模式将该阈值进一步限制在声明窗口减最大输出与后续工具结果预留之内；没有空间则配置拒绝。
任务、可信约束或最近完整轮次仍超限时，CONTEXT_BUDGET_EXCEEDED 停止，拒绝继续收费请求；
不反复压缩、扩大模型窗口或丢掉保护内容。none 模式的完整所选视图超限也停止。
保守估算会较早拒绝部分可容纳的输入，真实服务仍需自行验收。

## 原始事实与视图分开

每次 build 先验证完整历史，再选视图：缺任务、跨 run 消息、重复消息/调用、孤立/乱序结果、
未解决调用或批次归属不一致都会拒绝。旧未决调用不能通过丢弃前缀而隐藏，
控制循环进入 RECOVERY_REQUIRED，不请求模型或自动重放。

SQLite 原始消息不截断或改写；context.view_built 只记录算法版本、配置、来源范围/hash、
保留 message ID、丢弃数量、信封 hash、估算与有效阈值。预算失败也保存配置和估算。
这些是上下文视图事件，不是供应商 token 消耗、模型摘要或已验证的性能收益。

上下文构建处于可取消的 model 阶段，取消等待后不为未发出的模型请求伪造 usage。
本地同步整理返回后再次检查活动时间和取消标志，耗尽预算时不预留下一次模型费用或发出请求。
权限、预算、审批、UNKNOWN 和取消状态仍来自结构化控制状态，不由历史文本决定。
项目内容与工具结果不会因为选视图而升级成 system 或 user 指令。

离线测试使用内存文件、预设工具结果和脚本模型验证组边界、原始历史、最小预算与取消。
未执行目标代码或真实模型，不把模拟长历史的缩短当作真实质量/成本改善。
