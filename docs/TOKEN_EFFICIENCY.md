# Coding Agent 的 token 开销与 PTC

建议先减少探索阶段写入历史的内容，再试一个能按搜索结果选取代码片段的只读操作。通用程序化工具调用（PTC）留作可选实验。评测中已有 231 批并行工具调用，下一步要减少模型往返，以及每次往返都要携带的中间结果。

**只读 PTC 实测更新**　[v7 + balanced 的同题对照](../evals/swebench/lite-v7-ptc-20.md)中，20 题只有 4 题成功调用过 `read_ptc`。两组同时排除本轮未导出补丁的 6 题后，各通过 7/14，开启后总 token 降低 14.1%。其中没有调用 PTC 的 11 题也降低了 13.8%。目前保留可选开关，默认关闭。

## 50 题多花在哪里

复核 [SWE-bench Lite 50 题配对实验](../evals/swebench/lite-pair-50.md)。本项目用 `6f596b2`、`balanced`、v7、8 个内置工具，对照为 pi 1.5.2。两边都是 DeepSeek Flash、关闭思考，每题上限 100 万 token、45 次请求、900 秒。以下是历史回执，未重新调用模型。

| 50 题合计，除非标明平均值 | 本项目 | pi |
| --- | ---: | ---: |
| 原始补丁通过 | 21 | 19 |
| 模型请求 | 1,860 | 1,617 |
| 每次平均输入 | 19,538 | 13,529 |
| 每次平均输出 | 179 | 175 |
| 命中缓存的输入 | 35,110,524 | 20,969,216 |
| 未命中缓存的输入 | 1,229,930 | 907,052 |
| 输出 | 332,560 | 283,053 |
| 总 token | 36,673,014 | 22,159,321 |
| 按相同历史单价估算的总费用 | $1.700 | $1.158 |
| 总费用除以通过题数，含失败开销 | $0.081 | $0.061 |

总量多 **65.5%**。请求多 15.0%，每次输入长 44.4%，每次输出仅多约 4 个 token。逐题取双方都跑到的轮次，按序号对齐，累计输入相差 737.6 万。双方额外轮次的输入净差为 708.8 万。两部分各占约一半，轮次相同也可能做了不同的事。双方都通过的 14 题里，有 12 题本项目消耗更高。每题只跑一次，不能据此断言哪边通过率更高。

总差额中，**97.4% 是已命中缓存的输入**。任务预算仍按全部 token 扣减。按评测配置每百万命中输入、未命中输入、输出分别 $0.028、$0.28、$1.12 统一重算，费用差为 46.8%。这是两边同价的估算，不代表实际账单。优化时要区分“能否在预算内完成”和“每通过一题花多少钱”。

举例看 Sphinx #8713。两边都通过，都发了 23 次请求，但总量为 381,784 和 191,038。项目第 2 轮读取和搜索同一个文件，回传合计 10,552 字节。第 3 轮输入已到 6,729，pi 为 3,256。最后一轮分别是 26,925 和 12,777。前几次多拿的内容，后面每轮都要带上。

### 工具结果随历史发送了多少次

按每条工具消息正文的 UTF-8 字节数乘以它在实际请求里出现的次数。2,314 条工具结果从 354 万字节累积到 8,060 万字节。下表分母仅含本项目工具正文，不能直接当作整次请求的 token 占比。

| 工具 | 调用次数 | 累计正文字节占比 |
| --- | ---: | ---: |
| `read_file` | 522 | 49.0% |
| `run_command` | 938 | 19.5% |
| `search` | 330 | 17.0% |
| `edit_file` | 370 | 7.4% |
| `repo_map` | 34 | 4.4% |
| 其余三个工具 | 120 | 2.6% |

- 前五次模型请求产生的工具结果贡献了 **41.7%** 的累计正文。34 次 `repo_map` 全在首轮。v7 [提示词](../src/coding_harness/models/openai_compatible.py#L93-L111)鼓励陌生仓库先看全图，题目已有文件或符号时可以直接定位。
- 102 次成功读取的回包超过 4 KiB，贡献了全部累计正文的 24.4%，其中 80 次显式指定了 `max_lines`。仅改默认页大小覆盖不了大部分长读取。按题、路径、文件哈希、行号和文本找重复，重复行只占累计读取源码字节约 2%。大头是一次读进来的大段代码被反复携带。
- 首轮平均输入为 3,315 和 2,006，相差 1,308（按未取整均值计算），包含系统指令、工具定义和消息格式等差异。即使每次请求都省 1,308，也只占本项目总量的约 6.6%。pi 的 1,702 次工具调用中，1,453 次是 Bash，721 次命令文本含 `head` 或 `tail`。可以借鉴先筛选再回传的方式，保留本项目的读写校验。

## 压缩提前能省多少

检查 1,860 个 `model.started` 前最近一次 `context.view_built`，**全部是完整历史**。虽然出现了 13 次 `context.compacted`，这 13 题随后均以 `MODEL_TOKEN_BUDGET` 停止，压缩视图没发出去。[上下文管理器](../src/coding_harness/context/views.py#L224-L349)只在超过本轮阈值时压缩并执行旧结果遮蔽，[模型预算](../src/coding_harness/models/budget.py#L103-L139)还会独立核算发送预留。只打开 `observation_masking` 不会让短于阈值的历史变小。

用本项目的 `BoundedHistoryContext` 固定原有调用和输出做离线回放。只改 `[context].max_input_tokens`，完整历史基线有效上限为 65,536 − 16,384 − 1,024 = 48,128。下表是**估算的敏感性分析**，没有测量新策略的通过率。

| 输入阈值 | 总 token 变化 | 历史前缀重写次数 | 重写时仍命中首轮输入，费用变化 | 重写时完全未命中，费用变化 |
| ---: | ---: | ---: | ---: | ---: |
| 48,128 | 基线 | 0 | 基线 | 基线 |
| 32,000 | −6.0% | 30 | +4.6% | +6.1% |
| 24,000 | −18.0% | 72 | +3.7% | +7.2% |
| 20,000 | −27.4% | 115 | +1.5% | +7.1% |
| 16,000 | −38.4% | 165 | −5.4% | +3.0% |

24,000 适合作为对照实验的一档。直接调低全局阈值可能损失缓存，也可能让模型补读早期证据。应保持摘要前缀固定，按需取回已有快照，并验证旧摘要超限时不会因估算偏差退回完整历史。24,000 档模拟中有 6 次这种回退。

## 推荐的实验顺序

1. **日常配置先试已有的 `balanced`。** [model.deepseek.toml](../model.deepseek.toml) 使用 v6、允许并行调查，未指定回包格式，[默认是 `full`](../src/coding_harness/config.py#L38-L40)。在其 `[model]` 段加入 `tool_result_format = "balanced"` 即可单独测试。它保留默认 200 行读取上限，过长的 stdout、stderr 各保留 1 KiB 头和 3 KiB 尾，并附续读引用。[实现](../src/coding_harness/tools/compact.py#L16-L62)。把同一批历史回包按 full 重新序列化，累计正文为 10,130 万字节，balanced 少 20.4%。50 题已经用了 balanced，这一步无法消除那次对照的差距。[早期 compact 实验](../evals/swebench/lite-compact-ab.md)也显示，限制到 32 行可能伴随更多请求。
2. **先控制前几轮的返回量。** 有明确线索时直接搜索，先用已有的 [`glob`、`limit`、`context_lines`](../src/coding_harness/tools/schema.py#L142-L176) 缩小结果范围。按同一批读取的总量限制预览，保留路径、行号、版本和续读入口。成功测试返回范围和计数，失败保留首个有效报错、失败用例、退出码及日志引用。对无新改动、无新假设的重复验证给出结束提示，保留必要测试。完整结果留在[执行记录](../src/coding_harness/state/sqlite.py#L1102-L1127)，只改变[模型看到的正文](../src/coding_harness/tools/result_text.py)。
3. **试一个只读组合操作，再评估通用 PTC。** 项目已有[并行读](../src/coding_harness/tools/executor.py#L485-L523)和[同次搜索的相邻上下文合并](../src/coding_harness/tools/search_context.py#L46)。在 43 题中发现 108 对相邻只读轮次，前一轮搜索命中的文件在下一轮被读取。可以给 `search` 加一个可选模式，在执行端选少量候选、按函数边界读取和去重，只向模型返回最终片段。108 对是候选，部分仍需模型判断。若实现通用 PTC，先默认关闭，只暴露只读工具，子调用沿用参数校验、审批、钩子、预算、取消和审计。保留[编辑时的版本校验](../src/coding_harness/tools/executor.py#L293-L307)，内部扫描过但未展示的版本不应自动授权编辑。
4. **单独验证前缀和长任务策略。** 先裁掉模型端多余的 schema 标题和重复描述，运行端校验不变。超过 8 个外部工具时已有 [MCP 延迟发现](MCP.md)，但[激活后会追加定义](../src/coding_harness/mcp/registry.py#L112-L180)，可试固定目录、把查到的定义放在工具结果里。本批没有 MCP，收益另测。用同一组配对题逐项比较原始补丁通过数、空补丁、预算停止、请求数、总量、未命中输入、输出及每通过一题的费用，保留失败题成本。

## pi 1.5.2 的默认做法

pi 默认只声明 `read`、`bash`、`edit`、`write`。没有专用搜索工具时，系统提示让模型通过 Bash 调用 `rg` 等命令。`codemode` 和 `tool_search` 默认关闭，配置 MCP 可按需开启。因此，单凭 pi 消耗较低，无法推断收益来自程序化工具调用（PTC）。[CLI 配置](https://github.com/earendil-works/pi/blob/v1.5.2/packages/coding-agent/docs/cli.md#L113-L158) · [系统提示](https://github.com/earendil-works/pi/blob/v1.5.2/packages/coding-agent/src/core/system-prompt.ts#L95-L115)

pi 的 `read` 可按行分段读取。`bash` 输出超限时只返回末尾，完整输出保存在临时文件。会话接近上下文上限时，pi 将早期记录压缩成摘要，保留近期原文。工具输出和会话历史可以分别控制。[读取](https://github.com/earendil-works/pi/blob/v1.5.2/packages/coding-agent/src/core/tools/read.ts#L221) · [命令输出](https://github.com/earendil-works/pi/blob/v1.5.2/packages/coding-agent/src/core/tools/bash.ts#L266) · [压缩机制](https://github.com/earendil-works/pi/blob/v1.5.2/packages/coding-agent/docs/compaction.md)

## MiniMax 如何减少重复输入

与问题最吻合的是 MiniMax Code 团队在 2026-12-08 提交的 [Harness Engineering for Agent Efficiency](https://arxiv.org/abs/2612.13801)（[官方中文版](https://github.com/MiniMax-AI/minimax-code/blob/main/docs/MiniMax_Code_Technical_Report_ZH.pdf)）。[表 15](https://arxiv.org/html/2612.13801v1#S6.T15) 用同一 M4 模型跑了 230 个跨领域任务。MiniMax Code 相比 Claude Code 平均每题少用 57.1% 的原始 token。同表的 pi 0.80.7 比 MiniMax Code 还少用 16.1%，得分低 3.40 分。版本和任务都与本仓库的对照不同。

- **精简工具声明**。常用工具常驻，扩展工具过多时提供简短目录，按需搜索参数定义。在 162 个 MCP 工具的实验中，平均每次会话输入从 101.6 万降至 54.5 万 token，请求却从 13.3 次增至 16.8 次。工具很少时要先算搜索本身的代价。[表 3](https://arxiv.org/html/2612.13801v1#S3.T3)
- **保持前缀稳定**。两次压缩之间固定工具和技能目录，变更以短消息追加到末尾。这主要减少缓存未命中的输入，原始 token 总量可能不变。[第 3.4 节](https://arxiv.org/html/2612.13801v1#S3.SS4)
- **少传中间状态**。长会话保留摘要和原文检索入口。浏览器只回传相关控件，桌面批量操作后只报告变化。映射到代码任务，可以先回传失败测试名、报错位置及日志引用，再按需读取详情。[第 3.5–3.6 节](https://arxiv.org/html/2612.13801v1#S3.SS5)

## PTC 的收益与边界

PTC 让模型写一段程序，按中间结果继续调用工具。例如，程序先搜索符号，再并行读取命中文件，最后只返回去重后的定义和调用点。单纯并行读取再回传全文，仍会让模型反复读到这些文件。

[Anthropic](https://platform.claude.com/docs/en/agents-and-tools/tool-use/programmatic-tool-calling) 使用代码执行容器和 `allowed_callers`。[pi 的 codemode](https://github.com/earendil-works/pi/blob/v1.5.2/packages/coding-agent/docs/codemode.md) 和 [MiniMax 的 run_code](https://github.com/MiniMax-AI/minimax-code#core-capabilities) 采用 QuickJS 沙箱。MiniMax 的每个子调用仍需经过参数校验和权限审批。

[报告第 3.3 节及表 4](https://arxiv.org/html/2612.13801v1#S3.SS3) 单独测试了 PTC。M4 对 150 个内部编程任务各跑三次，开启后平均请求从 73.4 降至 52.8 次，含缓存读取的 token 从 808 万降至 624 万（下降 23%）。得分从 49.1 升至 51.1，差值的 95% 置信区间包含零。另一组 GDPval 任务少用 44% 的 token，均分却从 81.9 降至 80.2。评估时应同时观察任务通过率和每个通过任务的总开销。

## 数据与回放口径

- 本机原始数据位于未纳入版本控制的 `swebench-results/`。按 `lite-pair-50/compare_50.py` 的题号映射，前 28 题取 `lite-pi-budget-10-balanced`、`lite-pi-budget-18-balanced`，pi 对应 `lite-paired-18`、`lite-new-23`、`lite-pi-26`。余下 22 题两边都取 `lite-pair-50`。逐题核对 `summary.json` 或[历史对照文件](../evals/swebench/)与本项目 SQLite 的 `usages` 和 pi 的 `usage.jsonl` 中已结算的请求。pi 工具取 `events.jsonl` 的 `message_end` 中的 `toolResult`。
- 只统计实际请求的 `retained_message_ids`，使用[适配器发送的正文](../src/coding_harness/models/openai_compatible.py#L215-L236)。以连续请求的 `source_messages` 边界确定工具结果来自哪次请求。相邻只读轮限定两轮工具均来自 `list_files`、`repo_map`、`search`、`read_file`。更早批次的分析见[十题上下文复盘](../evals/swebench/lite-pi-harness-10-context.md)。
- 回放用 `a47df6d` 的上下文实现，核对 1,860 次提示词和工具定义的 `envelope_hash`。固定已发请求，忽略任务余额造成的后续停机。首轮用实收输入，各轮实收输入增量按[消息估算量](../src/coding_harness/context/tokens.py)分配给新增消息。保留原消息沿用分摊值，新摘要与遮蔽引用用同一估算器。未重写前缀时保留原轮未命中量，最多为新输入量。重写时分别模拟仅命中首轮和完全未命中。基线逐轮与原始回执一致。
- 这些费用情景不构成上下界。24,000 档有 18 轮重估输入超过阈值，真实请求可能进一步压缩或停止。将新摘要和引用的估算量乘 1.5 后，该档原始 token 降幅从 18.0% 变成 17.0%，两种费用变化变成 +9.4% 和 +13.7%。新模型决策、补读和真实缓存命中都需要线上配对验证。
