# 模型协议库（M3 部分实现）

当前生产 CLI 仍只运行显式 ScriptedModel。OpenAICompatibleModel 库已实现，但实时入口在
token/费用预算保留与结算完成前保持关闭，不自动读取环境密钥或发起付费试跑。
本模块单独使用没有金额上限保证。真实服务、模型能力、十题 grader 与成绩均未验证。

## 显式配置

示例见 [model.openai.example.toml](../model.openai.example.toml)。配置只指定环境引用和能力，
不保存密钥值。base_url 为 API 根（例如以 /v1 结尾），适配器追加 /chat/completions。
模型 ID、上下文大小、最大输出、输出字段与工具能力必须由操作者按实际服务确认；
示例数值不代表任意模型的能力。max_tokens / max_completion_tokens 明确选择，不自动猜测。

resolve_model 只读配置指定的三个引用，不枚举环境、不读取目标仓库配置或 .env。
要求远程 HTTPS，明确 localhost / loopback IP 可用 HTTP；api_key_env=None 只允许本地匿名
服务。禁止 URL userinfo/query/fragment，凭据只进入 Authorization，表示与公开摘要隐藏值。
没有付费能力探测、模型/服务 fallback 或自动重试。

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
不把失败或关闭连接算作免费。当前不含价格表、总 token 保留或费用预算护栏。

不支持 Responses API、多模态、旧 function_call 或任意兼容服务的所有扩展；未知能力需要
显式确认。当前没有自动请求另一个模型以掩盖协议差异。

## 验证与依据

离线用合成 HTTPX 传输和实际 loopback HTTP 服务验证流与历史，不请求真实服务。
覆盖分段 UTF-8/工具名/参数、用量、丢失 [DONE]、中断关闭、超时、错误脱敏、限额、
重定向拒绝与无副作用；这些不是真实模型任务成绩。

协议参考：[OpenAI 流事件](https://developers.openai.com/api/reference/resources/chat/subresources/completions/streaming-events)、
[创建 Chat Completion](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)、
[HTTPX 异步流](https://www.python-httpx.org/async/)（2026-11-16 核对）。
兼容服务仍需实际验收，不能由标准文档或本地模拟通过代替。
