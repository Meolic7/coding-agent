window.TUTORIAL_CHAPTERS.push({
  id: "ch02",
  num: "02",
  title: "流式协议解析、多供应商适配与账本级预算控制",
  shortTitle: "流式协议与预算账本",
  freq: "★★★★★ 必考",
  difficulty: "工程硬核",
  summary:
    "拆解 OpenAI-Compatible 与原生 Anthropic Messages 双协议 SSE 状态机、防 JSON 注入/重复键校验、以及先预留后结算的 Token + 精确 Decimal 美元双预算钳制算法。",
  pitch:
    "一句话定调：模型层坚持“绝不执行残缺流、绝不超支预算、绝不依赖供应商 Call ID”三条底线——完整收到终止帧才解析工具参数（拒绝重复键和 NaN/Infinity），每次发请求前用 Anchored Upper Bound + Decimal 60 位精度预留 Token 和美元成本并动态钳制 max_output_tokens，收到真实 Usage 再多退少补。",
  diagram: {
    title: "流式推理与预算账本生命周期（点击节点查看细节）",
    nodes: [
      {
        id: "plan",
        x: 20, y: 60, w: 140, h: 66,
        label: "1. plan_turn 预留",
        sub: "models/budget.py",
        color: "#38bdf8",
        detail: {
          files: "src/coding_harness/models/budget.py (L98-L180)",
          role: "结合 _anchored_bound 估算输入上界、扣除已记账 Token 和美元余额，动态计算本轮可承受的 output_limit 并回填 request。",
          interviewPoint: "为什么先预留再发请求？因为流式中断或网络超时可能已经产生计费，预留制确保即使丢失 Usage 也不会无限超支。"
        }
      },
      {
        id: "ledger",
        x: 192, y: 60, w: 140, h: 66,
        label: "2. start_model 入账",
        sub: "SQLite model_requests",
        color: "#818cf8",
        detail: {
          files: "src/coding_harness/state/sqlite.py · state/accounting.py",
          role: "同一事务写入 model_requests（status=STARTED）与 model.started 事件，记录 prompt_hash、预留 Token 与预留成本。",
          interviewPoint: "若请求中途崩溃，账本保留保守预留额度不释放，防止“反复超时白嫖超预算”。"
        }
      },
      {
        id: "sse",
        x: 364, y: 60, w: 145, h: 66,
        label: "3. 双协议 SSE 适配",
        sub: "openai_compatible.py\nanthropic.py",
        color: "#34d399",
        detail: {
          files: "src/coding_harness/models/anthropic.py (L118-L271) · openai_compatible.py",
          role: "将 OpenAI SSE / DeepSeek 思考流 / Anthropic content_block 事件流统一归一化为 TextDelta / ReasoningDelta / ToolCallDelta / UsageEvent / TurnCompleted。",
          interviewPoint: "Anthropic 需保留原始 thinking + signature + tool_use 的 anthropic_blocks 并在多轮回传时严格校验配对。"
        }
      },
      {
        id: "collect",
        x: 540, y: 60, w: 140, h: 66,
        label: "4. collect_turn 验收",
        sub: "core/stream.py",
        color: "#fbbf24",
        detail: {
          files: "src/coding_harness/core/stream.py (L65-L232)",
          role: "字节/事件数硬限、完整终止帧才反序列化 JSON、object_pairs_hook 拒重复键、parse_constant 拒 NaN、生成独立内部 tool_call_id。",
          interviewPoint: "如果工具 JSON 语法错（InvalidToolJSON），整批拒绝不执行，并生成带行列号的结构化反馈让模型自修复。"
        }
      },
      {
        id: "settle",
        x: 710, y: 60, w: 130, h: 66,
        label: "5. record_turn 结算",
        sub: "多退少补 · 释放余量",
        color: "#f87171",
        detail: {
          files: "src/coding_harness/core/loop.py (L197-L199) · state/accounting.py",
          role: "拿到 provider 真实 Usage 后，在同一 SQL 事务里结算 model_requests（SETTLED）、释放未用预留额度、保存消息并复查总预算。",
          interviewPoint: "即使流中断或被取消，collect_turn 也会把已收到的 Usage 挂在 CancelledError.__dict__['model_usage'] 上带回记账！"
        }
      }
    ],
    edges: [["plan", "ledger"], ["ledger", "sse"], ["sse", "collect"], ["collect", "settle"]]
  },
  coreConcepts: [
    {
      title: "为什么绝对不能流式边收边执行工具？",
      body: "<code>core/stream.py</code> 严格要求收到 <code>TurnCompleted</code> 后才拼接 <code>fragments</code> 解析工具参数。原因：① 模型可能在半路因 <code>max_tokens</code> 截断或网络中断；② <code>stop_reason</code> 必须与是否含 <code>tool_calls</code> 严格一致（<code>STOP_REASON_MISMATCH</code>）；③ 防止“前一个工具已经改了文件、后一个工具 JSON 解析失败”导致半批脏执行。"
    },
    {
      title: "JSON 安全解析细节：重复键、NaN 与深度嵌套",
      body: "Python 默认 <code>json.loads</code> 会默默接受 <code>{\"path\":\"a.py\",\"path\":\"/etc/passwd\"}</code>（后键覆盖前键）和 <code>NaN/Infinity</code>！本项目用 <code>object_pairs_hook=_unique_object</code> 拦截重复字段、<code>parse_constant=_invalid_constant</code> 拦截非有限数、捕获 <code>RecursionError</code> 拦截超深嵌套，并在出错时把精确 <code>lineno/colno</code> 拼成 <code>InvalidToolJSON</code> 反馈给模型自修。"
    },
    {
      title: "为什么本地重新生成 tool_call_id 而不信任供应商 ID？",
      body: "不同供应商（甚至同一供应商重试）返回的 <code>call_id</code> 格式、长度、唯一性不可控，可能冲突或含注入字符。本项目统一用 <code>new_id('call')</code> 作为内部事实 ID，在 <code>anthropic.py</code> / <code>openai_compatible.py</code> 适配层内部维护映射表，解耦存储与供应商。"
    },
    {
      title: "Anchored Upper Bound + Cost-Clamped Output（最新 commit 41cce8d 核心亮点）",
      body: "在 28 题 SWE-bench 实测中发现：虽然 KV Cache 命中率高达 96.6%，极度省钱，但总 Token 预算（100万）反而先耗尽。因此新增 <code>--max-cost-usd</code> 美元硬上限，用 <code>Decimal</code>（<code>prec=60</code>）结合带有效期的价格表（<code>valid_from <= today <= valid_until</code>）计算 <code>affordable_output_tokens</code>，每轮自动把 <code>max_tokens</code> 钳制在 Token 余额与美元余额的较小值内！"
    }
  ],
  codeWalkthroughs: [
    {
      file: "src/coding_harness/models/budget.py",
      lines: "L120-L179",
      title: "Token 与美元双约束下的单轮输出上限钳制（plan_turn）",
      code: `bound = self._input_bound(request, store) if self.settings.config.conservative_balance_guard else None
reserved_inputs = max(estimate, bound or 0)
output_limit = min(self.profile.max_output_tokens, remaining - reserved_inputs)
if output_limit < 1:
    raise HarnessError(ErrorInfo(code="MODEL_TOKEN_BUDGET", layer="budget", message=diagnostic))

if budget.max_cost_usd is not None:
    with localcontext() as context:
        context.prec = 60
        spent_cost = sum((Decimal(r.accounted_cost_usd or "0") for r in records), Decimal(0))
        remaining_cost = Decimal(budget.max_cost_usd) - spent_cost
    cost_output = affordable_output_tokens(self.profile, reserved_inputs, remaining_cost)
    if cost_output is not None:
        if cost_output < 1:
            raise HarnessError(ErrorInfo(code="MODEL_COST_BUDGET", layer="budget", ...))
        output_limit = min(output_limit, cost_output)

request = request.model_copy(update={"output_limit": output_limit})
return request, ModelReservation(
    profile=self.profile, prompt_hash=hashlib.sha256(body).hexdigest(),
    estimated_input=estimate, output_limit=output_limit, input_upper_bound=bound,
)`,
      notes: [
        "<strong>Anchored Bound（L181-L238）：</strong> 如果上一轮有真实 <code>provider</code> 用量且前缀完全匹配，输入上界直接用 <code>上次输入 + 上次输出 + 尾部字节/2 + 2048</code>，比全量字节估算精准得多，大幅减少不必要的过早预算拦截！",
        "<strong>为什么用 <code>Decimal(prec=60)</code> 而不是 <code>float</code>？</strong> 百万分之几美元的单 Token 价格用浮点数累加会产生二进制舍入误差，财务级预算控制必须用精确十进制。",
        "<strong>带有效期的定价表：</strong> <code>validate_profile_price</code> 校验 <code>valid_from <= utc_now().date() <= valid_until</code>，拒绝用过期硬编码价格误导用户。"
      ]
    },
    {
      file: "src/coding_harness/models/anthropic.py",
      lines: "L91-L100 & L144-L156",
      title: "原生 Anthropic 3 断点 Prompt Caching 与多维度缓存 Usage 解析",
      code: `if settings.config.prompt_caching:
    mark = {"type": "ephemeral"}
    system[-1]["cache_control"] = mark         # 断点 1：System Prompt 末尾
    if tools:
        tools[-1]["cache_control"] = mark      # 断点 2：Tools Schema 末尾
    if len(messages) >= 2:
        for block in reversed(messages[-2]["content"]):
            if block["type"] in {"text", "tool_use", "tool_result"}:
                block["cache_control"] = mark  # 断点 3：倒数第 2 条消息末尾
                break

# Usage 统一折算：总输入 = fresh + cache_read + cache_creation
fresh = tokens(u.get("input_tokens"))
read = tokens(u.get("cache_read_input_tokens", 0))
created = tokens(u.get("cache_creation_input_tokens", 0))
self.receipt = Usage(
    input_tokens=fresh + read + created,
    cached_input_tokens=read,
    cache_creation_input_tokens=created,
    source="provider",
)`,
      notes: [
        "<strong>为什么第 3 个断点打在 <code>messages[-2]</code> 而不是 <code>messages[-1]</code>？</strong> 因为上一轮已存在的历史截止到 <code>messages[-2]</code>，本轮新增工具结果在 <code>messages[-1]</code>；把断点打在稳定边界上可让历史整段命中读取缓存，而本轮尾部的增量被写入缓存供下一轮命中。",
        "<strong>注意 Anthropic 与 OpenAI 的 input_tokens 语义差异！</strong> OpenAI 的 <code>prompt_tokens</code> <em>已包含</em> cached_tokens，而 Anthropic 的 <code>input_tokens</code> <em>仅指未命中部分</em>！因此必须求和 <code>fresh + read + created</code> 才能对齐两家口径。"
      ]
    }
  ],
  simulatorId: "sim-ch02",
  qas: [
    {
      id: "ch02-q1",
      level: "高频必问",
      question: "OpenAI 兼容流和 Anthropic Messages 流在协议上有哪些坑？你在做双供应商适配时怎么统一抽象的？",
      answer: [
        "<strong>核心差异有 4 点：</strong>",
        "1. <strong>事件模型不同：</strong> OpenAI 是单一 <code>choices[0].delta</code> 增量；Anthropic 是严格状态机（<code>message_start → content_block_start/delta/stop → message_delta → message_stop</code>），且工具结果必须包装成 <code>role='user'</code> 下的 <code>tool_result</code> block。",
        "2. <strong>Thinking 块保留：</strong> DeepSeek 思考模式有 <code>reasoning_content</code>，而 Anthropic 的 <code>thinking</code>（含 <code>signature</code>）与 <code>redacted_thinking</code> 必须在后续轮次原样回传 <code>anthropic_blocks</code> 才能通过服务端签名校验。",
        "3. <strong>Prompt Caching 机制不同：</strong> DeepSeek/OpenAI 为自动前缀缓存；Anthropic 需要显式在 system 末、tools 末、<code>messages[-2]</code> 末打 <code>cache_control: {type: 'ephemeral'}</code>。",
        "4. <strong>Usage 口径不同：</strong> Anthropic 的 <code>input_tokens</code> 不含缓存读写，必须加总 <code>fresh + cache_read + cache_creation</code> 才与 OpenAI 对齐。"
      ],
      evidence: "models/anthropic.py · models/openai_compatible.py · core/stream.py",
      followups: [
        "<strong>面试官追问：如果流在中途被 Ctrl+C 取消了，已经消耗的 Usage 怎么不丢？</strong><br>答：<code>core/stream.py:129-132</code> 捕获 <code>asyncio.CancelledError</code>，把当前已收到的 <code>usage</code> 挂到 <code>exc.__dict__['model_usage']</code> 再原样 re-raise（不改变 CancelledError 类型以保留 <code>asyncio.timeout</code> 语义），外层 <code>AgentLoop</code> 提取它写入失败结算账本。"
      ]
    },
    {
      id: "ch02-q2",
      level: "核心设计",
      question: "怎么防止 Coding Agent 跑飞把账单刷爆？单靠“每次请求后累加 token”为什么不够？",
      answer: [
        "只做“事后累加”有三大漏洞：① 最后一轮可能直接发出超大输入+输出直接超支；② 请求超时或断流没有返回 Usage 时会漏记账；③ 并发 Subagent 同时发请求时会发生 TOCTOU 竞态超支。",
        "<strong>我们的方案是“账本级先预留、后结算（Reserve-then-Settle）”：</strong>",
        "1. 发起请求前 <code>plan_turn</code> 按保守上界估算输入，计算剩余 Token 与剩余美元（<code>Decimal prec=60</code>）能负担的 <code>output_limit</code>，把请求 <code>max_tokens</code> 动态钳制在安全值内。",
        "2. <code>start_model</code> 在 SQLite 单事务内立即扣减预留额度（记为 <code>STARTED</code>）。",
        "3. 正常返回真实 <code>Usage</code> 时 <code>record_turn</code> 按实际用量结算并释放多余预留；若中断/缺 Usage，则<strong>保留保守预留额度</strong>。",
        "4. 对 Subagent 的 <code>plan_helper_turn</code> 还会先扣除 <code>parent_follow_up_room</code>，确保子代理绝不会把父代理收尾的最后一口预算吃光！"
      ],
      evidence: "models/budget.py · state/accounting.py · state/sqlite.py",
      followups: [
        "<strong>面试官追问：为什么不用固定“总 token 上限”就够了，还要加 <code>--max-cost-usd</code>？</strong><br>答：这是我们跑 28 题 SWE-bench 踩出来的真实洞察——KV Cache 命中率高达 96.58% 时，缓存命中输入比未命中便宜 10 倍，输出又比输入贵很多。同样 100 万总 Token，实际花销差异巨大；28 题里 11/18 未解题卡在 100 万总 token 但其实只花了几分钱！所以必须支持按真实美元成本钳制。"
      ]
    },
    {
      id: "ch02-q3",
      level: "进阶细节",
      question: "模型输出了非法 JSON 的工具参数，或者输出被 max_tokens 截断了，你的系统怎么处理？会直接让任务失败吗？",
      answer: [
        "不会直接让整个任务暴毙，而是做<strong>有界自修复闭环（Bounded Self-Repair）</strong>：",
        "1. <code>collect_turn</code> 检测到 JSON 语法错误、重复键、NaN 或嵌套过深时，整批工具调用全部拒绝不执行，抛出 <code>InvalidToolJSON</code>，错误信息精准定位到“第 i/N 个调用、第 X 行第 Y 列”。",
        "2. <code>AgentLoop</code> 识别 <code>InvalidToolJSON</code> 或 <code>MODEL_STOP_LENGTH</code> / <code>PROVIDER_STREAM_INTERRUPTED</code> 等可修复错误，只要连续失败次数 <code>model_failures < max_repeated_failures</code>，就把错误转成一条 <code>user</code> 反馈消息入库（提示“上一轮整批均未执行，请修正 JSON 或分段写入”），带指数退避（<code>min(2^(n-1), 8)</code> 秒）继续下一轮！",
        "3. 同时在 <code>collect_turn</code> 严禁泄露底层 HTTP 异常原文（可能含 API Key/Header），统一脱敏为 <code>MODEL_STREAM_ERROR</code>。"
      ],
      evidence: "core/stream.py (L28-L42, L176-L212) · core/loop.py (L160-L194)",
      followups: [
        "<strong>面试官追问：连续修复失败后怎么收场？</strong><br>答：<code>model_failures >= max_repeated_failures</code> 时停止生成 <code>correction</code>，正常向外抛出 <code>HarnessError</code>，运行进入 <code>FAILED</code> 终态并由 <code>stop_handler</code> 保留之前已完成的冻结补丁。"
      ]
    },
    {
      id: "ch02-q4",
      level: "安全加分",
      question: "为什么你的 <code>collect_turn</code> 要对单轮流设置 <code>byte_limit</code> 和 <code>event_limit</code>？",
      answer: [
        "防止异常模型或恶意代理产生无限重复 token 死循环（repetition loop）或海量空 SSE chunk 导致控制面 OOM / CPU 100%。",
        "代码中按 <code>byte_limit = max(65536, 16 * max_output_tokens)</code>、<code>event_limit = max(10000, 2 * max_output_tokens + 128)</code> 设上限，思考流单独设 <code>max(1 MiB, byte_limit)</code> 上限，超限立即断开流（并在 <code>finally</code> 中 <code>await events.aclose()</code> 归还连接）。"
      ],
      evidence: "core/stream.py (L82-L119, L147-L157)",
      followups: [
        "<strong>面试官追问：为什么还检查 <code>DUPLICATE_USAGE</code> 和 <code>EVENT_AFTER_COMPLETION</code>？</strong><br>答：防御不规范中转站重复发送 usage 导致账本双倍计费，或终止帧后夹带脏事件破坏消息状态机。"
      ]
    }
  ],
  quiz: [
    {
      q: "在接入 Anthropic Messages API 时，计算总 input_tokens 应该怎么做才能与 OpenAI 口径一致？",
      options: [
        "直接取 usage.input_tokens",
        "取 usage.input_tokens - usage.cache_read_input_tokens",
        "取 usage.input_tokens + usage.cache_read_input_tokens + usage.cache_creation_input_tokens",
        "只取 usage.cache_read_input_tokens"
      ],
      answer: 2,
      explain: "见 models/anthropic.py:150-155：Anthropic 的 input_tokens 只统计未命中缓存的新鲜输入，必须加上 cache_read 和 cache_creation 才是总输入 token。"
    },
    {
      q: "Subagent 调用 plan_helper_turn() 预留预算时，为什么要额外扣除 parent_follow_up_room？",
      options: [
        "因为子代理单价更贵",
        "防止子代理把总预算耗尽，导致父代理连总结和合并补丁的最后一轮都发不出去",
        "为了兼容旧版 SQLite Schema 1",
        "因为 Docker 容器启动会消耗 Token"
      ],
      answer: 1,
      explain: "见 models/budget.py:258-281：为父代理保留 follow-up 空间是共享预算多智能体编排的关键防饿死设计。"
    }
  ]
});
