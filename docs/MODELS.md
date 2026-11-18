# 模型接入与预算（M3 部分实现）

CLI 省略 --script 时使用显式配置的 OpenAICompatibleModel；传入 --script 时始终使用
ScriptedModel，不解析实时凭据。严格 Docker 预检、项目/状态路径隔离验证通过后才解析模型。
不自动探测或发起付费试跑。十题 grader 已在 Windows Docker Desktop 的独立夹具版本上验证。
DeepSeek Flash 已完成真实工具调用、用量核对和十题独立评分。[实测结果](../README.md#deepseek-flash-十题实测)
单独调用协议库不包含运行账本；预算由 Application / StateStore / ModelBudgetPlanner 组合提供。

## 显式配置

示例见 [model.openai.example.toml](../model.openai.example.toml)。配置只指定环境引用和能力，
不保存密钥值。base_url 为 API 根（例如以 /v1 结尾），适配器追加 /chat/completions。
模型 ID、上下文大小、最大输出、输出字段与工具能力必须由操作者按实际服务确认；
示例数值不代表任意模型的能力。max_tokens / max_completion_tokens 明确选择，不自动猜测。

resolve_model 只读配置指定的三个引用，不枚举环境、不读取目标仓库配置或 .env。
要求远程 HTTPS，明确 localhost / loopback IP 可用 HTTP；api_key_env=None 只允许本地匿名
服务。禁止 URL userinfo/query/fragment，凭据只进入 Authorization，表示与公开摘要隐藏值。
没有付费能力探测、模型/服务 fallback 或自动重试。

## 单次真实服务验收

在本机可信环境设置上述三个引用，并按供应商资料填写模型能力、请求预算和所需的金额上限。
使用仓库内的合成 F01 项目，仅让模型运行一次读取工具，再据返回内容作答。在 PowerShell
中，`$ExecutionImage` 取自 [Windows 验收](WINDOWS.md)，`$Config` 指向本地模型配置文件。

```powershell
$state = Join-Path $env:TEMP ("harness-live-" + [guid]::NewGuid())
$project = (Resolve-Path '.\evals\fixtures\f01\agent_visible').Path
.\.venv\Scripts\harness.exe --config $Config --state-dir $state run --project $project --task "Use read_file to read calculator.py once, then describe add in one sentence." --image $ExecutionImage --json
```

用返回的 run ID 查询 `harness --state-dir $state status RUN_ID --json` 与
`harness --state-dir $state trace RUN_ID --format jsonl`。核对运行完成、真实请求已记账、
工具结果已返回给模型、回答与源文件一致。保存模型 ID、供应商返回的 token 用量与预留结算结果，
用供应商用量记录复核费用。缺少供应商用量时保留未知值。单次通过后可再登记并执行十题评测。

## 支持的协议

文本与 function-tool Chat Completions，单 choice、stream=True。历史中的 assistant 调用与
tool 结果必须完整配对；请求使用内部 call ID，供应商 ID 不成为授权或持久化主键。
工具定义来自受控注册表，项目文本不能增加工具或改变执行配置。

按原始字节解析 SSE：UTF-8/BOM、LF/CRLF/CR、注释和多行 data；单行/帧 64 KiB、原始响应
2 MiB、10,000 data 帧、可见文本/参数合计 64 KiB。有独立请求总时限和取消调度点。
拒绝压缩响应，避免未受限解压。HTTP/SSE 异常只返回固定分类，不回显 headers/正文。

名称和参数可分段，工具调用在 finish_reason 与 [DONE] 都有效后才交付核心。参数再经核心
完整 JSON/schema/策略校验；缺失结束标记、索引错误、旧 functions、多 choice、多模态、
截断、拒绝或未知结束原因不当作完成。响应重定向不跟随。

usage 缺失字段保留 null；cached_input_tokens 是 input_tokens 的子集，不额外累加。
收到的有效 usage 在流断开、取消、超时或工具参数无效时仍保留。cost 未知为 null，
不把失败或关闭连接算作免费。协议适配器不自行猜测价格。

不支持 Responses API、多模态、旧 function_call 或任意兼容服务的所有扩展；未知能力需要
显式确认。当前没有自动请求另一个模型以掩盖协议差异。

## 请求前预留与结算

实时运行必须显式配置 run.max_total_tokens；max_model_turns、工具、活跃时间预算继续生效。
v1 每次预留 context_window_tokens + max_output_tokens，不用不明 tokenizer 给出乐观估算。
这会使大窗口模型在较小预算下提前停止，属于当前实现的保守取舍。仍使用完整有界历史，
没有自动压缩或重试。能力声明由操作者核对，服务必须遵守其窗口和输出限制；
声明过小不会扩大模型能力，超出声明的服务用量会终止请求并保留已知用量。

SQL schema 3 的 model_requests 保存不可变模型/端点 hash/配置/价格版本、prompt hash、
预留和记账状态。预留与 model.started 在同一事务提交，网络等待不占数据库写事务。
额度不足不写 started、不计作已发出的调用，也不调用服务。两个连接竞争预算只有一个能占用额度。
中断仅留下 RESERVED 时，重开后仍按完整预留扣减；resume 不重放请求或释放未确认额度。

完整成功响应且服务报告完整输入/输出用量，才把 token 预留替换为实际量；
失败、取消、估算或缺失字段保留至少原预留，并计入已知的更大消耗。
工具执行前再次核对总量，超过预算时给该轮未执行的调用写配对结果。
状态 SETTLED 表示响应已提交，未知用量部分仍可保持完整预留，不表示已取得账单。

可选 run.max_cost_usd 是带引号的非负十进制 USD 字符串。启用时必须配置 pricing：

| 字段 | 含义 |
| --- | --- |
| model | 与实际模型 ID 完全匹配 |
| input_per_million / output_per_million | 每百万 token 的 USD 十进制字符串 |
| cached_input_per_million | 可选缓存输入单价；缓存是输入子集 |
| source | 操作者核对的价格来源 |
| valid_from / valid_until | 闭区间有效日期 YYYY-MM-DD，按 UTC 每次请求重验 |

缺价格、过期或模型不匹配会在请求前拒绝。按最大输入单价（普通/缓存两者取大）预留费用，
完整有效用量后按普通输入、缓存输入、输出分别计价。配置缓存单价但没有缓存用量时，
金额保持 unknown 并保留费用预留；未配置缓存价则明确对所有输入使用普通单价。
部分已知用量更大时扩大记账，不把空字段当作 0 释放额度。

所有预算比较和结算使用 Decimal；cost_usd 是精确字符串，cost 浮点仅保留兼容展示，
cost_source=configured_price、price_revision 标明依据。没有价格时金额保持 null，
仍可使用 token 上限。此计价只覆盖配置的 token 单价，依赖服务容量与价格声明准确，
不代表供应商真实账单，也不覆盖另行收取的工具/请求等费用。

每个实时 run 保存公开 model-profile.json（不含 API Key 或端点明文），并通过 status 和
summary 区分服务用量与 accounted_tokens / accounted_cost_usd 的保守预算占用。

## 验证与依据

离线用合成 HTTPX 传输和实际 loopback HTTP 服务验证流与历史，不请求真实服务。
覆盖分段 UTF-8/工具名/参数、用量、丢失 [DONE]、中断关闭、超时、错误脱敏、限额、
重定向拒绝、预算并发/中断持久化/原子回滚、CLI 合成模型与 fake Docker 串联；
这些不是真实模型任务成绩或真实容器验收。

协议参考：[OpenAI 流事件](https://developers.openai.com/api/reference/resources/chat/subresources/completions/streaming-events)、
[创建 Chat Completion](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)、
[HTTPX 异步流](https://www.python-httpx.org/async/)（2026-11-16 核对）。
兼容服务仍需实际验收，不能由标准文档或本地模拟通过代替。
