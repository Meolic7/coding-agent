# 上下文视图（M4 部分实现）

当前提供 none / recent_only 两种基线，以及完整历史的工具配对校验。结构化模型摘要、
CompactionRecord 尚未实现，不自动请求额外模型，也不宣称上下文压缩收益。
项目记忆支持显式管理，见 [MEMORY](MEMORY.md)，尚未接入上下文检索。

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
权限、预算、审批、UNKNOWN 和取消状态仍来自结构化控制状态，不由历史文本决定。
项目内容与工具结果不会因为选视图而升级成 system 或 user 指令。

离线测试使用内存文件、预设工具结果和脚本模型验证组边界、原始历史、最小预算与取消。
未执行目标代码或真实模型，不把模拟长历史的缩短当作真实质量/成本改善。
