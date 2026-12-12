# Coding agent 的记忆机制对照

核对日期为 2026-11-29。当前项目以 `5b4aebc` 的 Windows 桌面入口及本机脚本模型收到的请求为准。其他产品取各自公开文档所述的本地默认行为。

## 当前桌面会记住什么

| 情形 | 下一次请求能拿到什么 |
| --- | --- |
| 在同一对话里继续 | 桌面传入上次运行 ID。系统沿当前分支读取 SQLite 中的用户要求、助手回复、工具调用和已有结果。默认 `evidence_summary` 在输入超限时保留用户要求、近期完整的调用与结果，并尽量给早期工具证据留出摘要空间。原始历史仍在库中。[桌面发送入口](../scripts/coding_agent_desktop.py) · [会话历史](../src/coding_harness/context/history.py) · [上下文构建](../src/coding_harness/context/views.py) |
| 点「新对话」，选回同一项目 | 桌面从新的会话开始。当前 DeepSeek 配置没有启用项目记忆，模型设置也没有记忆管理入口。在一次聊天里说“每次改完先测试，再单独提交”只会作为该会话的用户消息保存。[桌面配置](../model.deepseek.toml) · [运行时装配](../src/coding_harness/bootstrap.py) |
| 显式登记并启用项目记忆 | CLI 可把已有工具证据登记到本机 SQLite。支持指定格式的 pytest 或 Python 构建命令、对应的历史非零退出、已观察到的目录结构，以及用户确认保留的具体文件。可检查、禁用和删除。普通偏好、自由文本项目约定尚无可保存的条目类型。[记忆说明](MEMORY.md) · [登记及管理](../src/coding_harness/memory/service.py) · [配置示例](../examples/project-memory.toml) |

项目按目录绝对路径识别。召回先按项目和记忆 ID 读取候选，再核对本次导入的完整文件清单、镜像、策略与原工具证据，并受数量和输入预算限制。在项目里改动一个可导入的无关文件，也可能让旧的测试命令跳过本次引用。事件 `context.memory_selected` 记录命中的 ID 和跳过原因。科研笔记本则在自己的 SQLite 库查询资料段落，两条检索路径各自独立。[记忆选择](../src/coding_harness/memory/retrieval.py) · [注入与事件](../src/coding_harness/context/memory.py) · [科研资料检索](../scripts/study_library.py)

### Windows 验证

这次运行了现有的 [6 个会话测试](../tests/contract/test_session_context.py)和 [4 个 Docker 记忆测试](../tests/docker/test_memory_context.py)，全部通过。Docker 测试在临时项目中产生工具证据，登记后为同一目录创建独立的新会话，断言第一条模型请求包含对应记忆 ID。四种用例分别是成功的测试命令、目录列表、失败的测试命令和保留文件的约束。测试使用脚本模型，验证范围到请求组装为止。真实模型采纳率需要另测。

## Codex

Codex 启动时会加载用户级和项目范围内的 `AGENTS.md`，适合保存每轮都该遵守的约定。本地自动记忆默认关闭。开启后，后台从符合条件且已空闲的旧会话提炼经验，之后的会话可引用这些经验。`/memories` 可以为当前会话分别控制是否使用已有记忆、是否向未来贡献记忆。提炼是异步的，明确项目规则在下一次启动时就可以读取。[OpenAI 项目指令](https://learn.chatgpt.com/docs/agent-configuration/agents-md) · [OpenAI 本地记忆](https://learn.chatgpt.com/docs/customization/memories?surface=cli)

## Claude Code

- 团队可将约定写入仓库的 `CLAUDE.md`，用户也可在 `~/.claude/CLAUDE.md` 保存个人约定。从 v2.1.277 起，支持这项功能的会话在当前目录及祖先目录缺少项目级 `CLAUDE.md`、`.claude/CLAUDE.md` 和 `CLAUDE.local.md` 时，默认会读取 `AGENTS.md`。[Anthropic 项目指令文档](https://code.claude.com/docs/en/memory#when-claude-code-reads-agents-md)
- 本地 CLI 用 `claude --continue` 继续当前目录最近的会话，用 `claude --resume <ID>` 恢复指定会话。上下文接近上限时会自动压缩，也可用 `/compact` 指定摘要重点。恢复已经压缩的会话时，模型收到上次摘要、当时保留的原文和之后的新消息。[会话恢复](https://code.claude.com/docs/en/sessions#resume-a-session) · [上下文窗口](https://code.claude.com/docs/en/context-window)
- 本机交互会话默认开启 auto memory。Claude 会选择值得保留的偏好、纠正和项目决定，写入 `~/.claude/projects/<project>/memory/`。同一台机器上同一 Git 仓库的工作树共享这个目录。新会话启动时读取索引 `MEMORY.md` 的前 200 行或 25 KB，以先到者为限，详细的主题文件按需读取。用户可通过 `/memory` 查看、编辑或关闭自动记忆。[自动记忆、存储和读取规则](https://code.claude.com/docs/en/memory#auto-memory)

## Pi coding agent v1.7.0

- Pi 从用户的 agent 目录（默认 `~/.pi/agent`）、当前工作目录及其祖先读取 `AGENTS.md` 或 `CLAUDE.md` 等上下文文件。`AGENTS.override.md` 优先于同一目录中的普通文件。这些文件随系统提示进入模型输入。[v1.7.0 配置](https://github.com/earendil-works/pi/blob/v1.7.0/packages/coding-agent/docs/configuration.md#context-files) · [模型请求的构成](https://docs.pi.dev/latest/how-pi-works#context)
- 会话默认保存在 `~/.pi/agent/sessions/`，按工作目录归组。JSONL 中的消息构成一棵树，模型使用当前分支。`pi --continue` 打开当前目录最近的会话，`pi --resume` 可选会话。接近上下文上限时默认自动压缩，也可执行 `/compact`。后续请求使用摘要和近期消息，原始记录仍可从树中查看。[v1.7.0 会话文档](https://github.com/earendil-works/pi/blob/v1.7.0/packages/coding-agent/docs/sessions.md) · [v1.7.0 会话上下文源码](https://github.com/earendil-works/pi/blob/v1.7.0/packages/coding-agent/src/core/session-manager.ts#L541)
- `/new` 开始独立会话。v1.7.0 的默认输入由当前分支和发现的上下文文件等组成，核心文档未列出从其他会话自动提炼并注入经验的步骤。用户可将长期约定写入项目指令，或额外安装 `pi-memory` 一类第三方扩展，在会话间读写笔记。[v1.7.0 会话上下文](https://github.com/earendil-works/pi/blob/v1.7.0/packages/coding-agent/docs/sessions.md#manage-conversation-context) · [pi-memory 作者说明](https://github.com/josephkern/pi-memory)

## OpenCode v2.4.2

- OpenCode 加载全局及工作目录层级中的 `AGENTS.md`。在项目中读取文件或列举子目录时，还会发现沿途的嵌套指令。某个目录缺少 `AGENTS.md` 时可回退到 `CLAUDE.md`，配置项 `instructions` 也能追加团队自己的指令文件。[V2 指令发现与加载顺序](https://opencode.ai/docs/instructions) · [v2.4.2 正式发布](https://github.com/anomalyco/opencode/releases/tag/v2.4.2)
- `/sessions` 返回已有会话，`/new` 建立有独立历史的新会话。接近上下文上限时默认生成当前会话的摘要，并保留最近约 15,000 tokens 的原文，数量可配置。更早的消息仍在存储中。支持的模型还可显式选用供应商原生压缩。[V2 会话](https://opencode.ai/docs/cli/tui/#sessions) · [V2 压缩](https://opencode.ai/docs/compaction)
- V2 核心文档为新会话指定的持久信息来源是适用的项目指令，未描述默认从旧会话提炼偏好的流程。额外安装支持 V2 的第三方插件可以增加这种能力，例如 `opencode-codex-memory` 会从过往会话学习，并向新会话提供相关记忆。[V2 项目指令](https://opencode.ai/docs/instructions) · [V2 插件配置](https://opencode.ai/docs/plugins/) · [插件作者的 V2 说明](https://github.com/moritzfl/opencode-codex-memory)

## 针对这个桌面端的改进顺序

1. 优先自动读取项目的 `AGENTS.md`，并在桌面给用户一项“记住这条要求”的操作，可选“仅当前项目”或“我的所有项目”。例如，本仓库的 [AGENTS.md](../AGENTS.md) 已经要求通过验证后独立提交，目前桌面的正常启动路径没有自动加载这份文件，模型可以用工具主动读取它。新会话的第一条请求应能稳定带上已确认的规则，用户可以查看、纠正或忘记自己保存的条目。
2. 沿用现有工具证据的来源追踪。在轨迹中显示这次用到了哪条规则、引用了哪次运行。把“建议用哪条命令”和“哪个版本跑通过”分别表示，以便代码变化后仍可建议运行命令，同时展示结果对应的版本。
3. 再测是否值得自动提炼。用成对的新会话验证同项目能复用约定、另一项目能隔离、用户更正后旧值能退出、历史测试结果能在文件改变时失效。分别检查模型收到的材料、最终行为及增加的输入 token，区分召回失败与模型未采纳。
