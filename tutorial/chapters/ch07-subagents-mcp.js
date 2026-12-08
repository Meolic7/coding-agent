window.TUTORIAL_CHAPTERS.push({
  id: "ch07",
  num: "07",
  title: "隔离卷 Subagent 编排、补丁合并与 MCP 延迟加载治理",
  shortTitle: "Subagents 与 MCP 治理",
  freq: "★★★★☆ 热点必问",
  difficulty: "多智能体与生态",
  summary:
    "拆解多智能体与外部工具生态最容易踩坑的两大工程难题：① Subagent 如何既能真并行写代码又绝不互相踩脏工作区、不把父预算吃光；② MCP Client 如何在几十上百个外部工具下保住上下文与 KV Cache 并防止凭据泄露。",
  pitch:
    "一句话定调：多智能体不玩“聊天室角色扮演”，而是严格按权限和存储隔离划分 3 种角色（researcher 只读、reviewer 只读命令、implementer 独占克隆 Docker 任务卷）；可写子代理结束后冻结候选补丁，必须由主代理显式调用 apply_subagent_patch 做三方哈希冲突校验后再合入；MCP 工具仅从可信用户 TOML 加载、自动脱敏凭据、超阈值切换 search_tools 按需延迟激活，不污染初始上下文。",
  diagram: {
    title: "角色化 Subagent 隔离卷 + 补丁合并 & MCP 延迟加载架构（点击节点详情）",
    nodes: [
      {
        id: "parent",
        x: 16, y: 58, w: 132, h: 66,
        label: "主 Agent (Parent)",
        sub: "掌控主任务卷\n独占写合并权",
        color: "#38bdf8",
        detail: {
          files: "src/coding_harness/core/subagents.py (L41-L201)",
          role: "通过 delegate_task 派发受限角色任务（最多并发 2 个），共享父 SQLite 账本但自动保留 parent_follow_up_room，禁止子代理饿死主代理。",
          interviewPoint: "为什么要把主代理和子代理的上下文隔离？防止子代理探索时的几十 KiB 噪音污染主代理 KV Cache，只返回 <=4000 字符精炼报告 + 候选补丁元数据。"
        }
      },
      {
        id: "ro",
        x: 184, y: 12, w: 166, h: 56,
        label: "researcher / reviewer",
        sub: "readonly 挂载父卷\n零写入权限",
        color: "#34d399",
        detail: {
          files: "src/coding_harness/runtime/subagent_workspace.py (L49-L58)",
          role: "researcher 仅允许只读文件/搜索/repo_map；reviewer 可额外运行只读命令诊断；两者均以 readonly=True 复用父任务卷，零克隆成本。",
          interviewPoint: "即使在 ask_writes 策略下，WorkspacePolicy 仍允许 researcher 只读探索，兼顾安全与效率。"
        }
      },
      {
        id: "impl",
        x: 184, y: 108, w: 166, h: 62,
        label: "implementer 克隆卷",
        sub: "ensure_quiescent()\n独立 harness-run_xxx 卷",
        color: "#fbbf24",
        detail: {
          files: "src/coding_harness/runtime/subagent_workspace.py (L45-L119)",
          role: "先等父卷静止（ensure_quiescent），新建带 parent 标签的独立 Docker 卷并复制 project + baseline 两份快照，在隔离卷内自由编辑和测试。",
          interviewPoint: "为什么克隆卷里要同时保存 baseline 和 project？为了结束时 freeze() 能精准算出相对克隆瞬间的增量 diff 与每个文件的原始哈希！"
        }
      },
      {
        id: "merge",
        x: 390, y: 108, w: 166, h: 62,
        label: "freeze & 冲突合并",
        sub: "apply_subagent_patch\n三方哈希冲突拦截",
        color: "#f87171",
        detail: {
          files: "src/coding_harness/runtime/subagent_patch.py · subagents.py (L70-L74)",
          role: "implementer 结束后冻结候选补丁并立刻销毁克隆卷（finally 强制回收）；主代理审阅报告后调用 apply_subagent_patch，核对父卷当前文件哈希是否与克隆基线一致，有冲突直接拦截不覆盖！",
          interviewPoint: "如果父代理和 implementer 并发改了同一个文件，apply_subagent_patch 凭借 baseline 哈希冲突检测直接拦住，绝不静默丢代码！"
        }
      },
      {
        id: "mcp",
        x: 590, y: 58, w: 184, h: 66,
        label: "MCP Registry 治理",
        sub: "search_tools 延迟激活\n凭据脱敏 · 写中断保护",
        color: "#818cf8",
        detail: {
          files: "src/coding_harness/mcp/registry.py (L34-L220)",
          role: "仅从可信用户 TOML 连接 stdio(隔离容器)/streamable_http；统一 mcp__<server>__<tool> 命名空间；工具数超限自动切 deferred 模式暴露 search_tools；返回值自动替换全部配置密钥为 [redacted]；超过 28KiB 落盘 artifact。",
          interviewPoint: "当取消或网络超时发生在**非只读** MCP 工具调用途中时，registry.py:190-196 直接抛 ExecutionUncertain，与本地写工具保持完全一致的容错哲学！"
        }
      }
    ],
    edges: [
      ["parent", "ro"], ["parent", "impl"], ["impl", "merge"], ["merge", "parent"], ["parent", "mcp"]
    ]
  },
  coreConcepts: [
    {
      title: "Multi-Agent 最常见的 4 个坑，本项目全部正面解决",
      body: "1️⃣ <strong>共享目录并发写打架：</strong> 普通多 Agent 共享同一个工作目录，两个子 Agent 同时改文件直接写花 → 我们给 <code>implementer</code> 建独立克隆 Docker Volume（<code>project + baseline</code>），干完即 freeze 补丁并销毁克隆卷。<br>2️⃣ <strong>子代理把父代理预算烧干：</strong> <code>plan_helper_turn</code> 每次先扣除 <code>parent_follow_up_room</code>（Token + 美元双维度），保底留给主代理做最后决策和合并！<br>3️⃣ <strong>子代理越权或绕过取消：</strong> 每次 <code>open / research / freeze</code> 都包在 <code>watched(rid, ...)</code> 100ms 取消监视器中；子代理内部所有工具仍走 <code>PolicyEngine</code>，若返回 <code>ASK/DENY</code> 直接拒掉（<code>Subagent action requires a parent decision</code>），不让子代理擅自弹窗。<br>4️⃣ <strong>子代理结果撑爆主上下文：</strong> 子代理单工具结果超过 24 KiB 自动截断，最终返回主代理的 <code>report</code> 硬截断在 4000 字符以内，主代理只看摘要 + 冻结补丁清单。"
    },
    {
      title: "子代理最后一轮防白跑技巧（subagents.py:125-132）",
      body: "非常优雅的小设计：<code>last = index == args.max_turns - 1 or count >= args.max_tool_calls</code>，到了最后一轮或工具次数用尽时，把 <code>ModelRequest</code> 的 <strong><code>tools=[]</code></strong> 置空！这会从协议层面强制子代理不再发起无意义的尾轮工具调用，而是乖乖输出最终文字报告收尾。"
    },
    {
      title: "MCP 安全与延迟加载（Deferred Tool Discovery）",
      body: "接 5 个 MCP Server 动辄 80 个工具，全塞进每次请求的 <code>tools</code> 参数会吃掉 15,000+ Token！<code>mcp/registry.py</code> 的解法：<br>• <strong>阈值自动延迟加载：</strong> <code>self.deferred = len(self.catalog) > self.limit</code>。超限时只向模型暴露 1 个 <code>search_tools</code> 工具 + 系统备注里的服务器列表，模型搜到哪几个工具，<code>mcp.tools_activated</code> 事件持久化激活哪几个（崩溃/续接后按事件重放恢复激活集！）。<br>• <strong>配置防投毒：</strong> 绝不读取目标项目仓库里的 <code>.mcp.json</code>，只认宿主机可信用户 TOML。<br>• <strong>全路径凭据脱敏：</strong> 启动时收集所有 <code>url_env / bearer_token_env / env_allowlist</code> 环境变量值，对 MCP 返回的工具描述和 <code>tools/call</code> 结果递归替换成 <code>[redacted]</code>，并标记 <code>untrusted: True</code>，超 28 KiB 自动卸载为 <code>read_ref</code>！"
    }
  ],
  codeWalkthroughs: [
    {
      file: "src/coding_harness/core/subagents.py",
      lines: "L124-L168",
      title: "Subagent 尾轮强制收敛（tools=[]）与策略拦截",
      code: `for index in range(args.max_turns):
    last = index == args.max_turns - 1 or count >= args.max_tool_calls
    req = ModelRequest(
        run_id=rid, model_turn_id=new_id("turn"), purpose="delegation",
        messages=list(messages),
        tools=[] if last else tools,  # 最后一轮置空 tools，强制输出总结！
    )
    req, res = self.budget.plan_helper_turn(req, self.store)
    self.store.start_helper_model(rid, helper, req.model_turn_id, res)
    ...
    for call in msg.tool_calls:
        if call.tool_name not in allowed:
            raise ValueError("Role does not allow this tool")
        action = normalize(call.tool_name, call.arguments, code_intelligence=True)
        decision = self.policy.evaluate(action, ctx)
        if decision.effect != "ALLOW":
            result = self.failed(call, decision.reason_code,
                                 "Subagent action requires a parent decision.")
        else:
            result = await self.workspace.execute(helper, call, action)`,
      notes: [
        "<strong>子代理也全量入账：</strong> <code>start_helper_model / finish_helper_model / start_helper_tool</code> 全部写入父 run 的同一 SQLite 账本（带 <code>helper_id</code> 字段区分），保证成本统计 0 遗漏。",
        "<strong>资源零泄露保证：</strong> <code>execute()</code> 的 <code>finally</code> 块无条件调用 <code>await self.workspace.close(helper)</code> 销毁克隆卷与容器；创建克隆卷时还用了 <code>asyncio.shield(creation)</code>，确保即使在创建瞬间被取消也能等拿到卷名后再彻底清理干净！"
      ]
    },
    {
      file: "src/coding_harness/mcp/registry.py",
      lines: "L160-L202",
      title: "MCP search_tools 按需激活与写工具取消保护",
      code: `if name == "search_tools":
    terms = search.query.casefold().split()
    ranked = sorted(
        ((sum(t in (n + " " + s.description).casefold() for t in terms), n)
         for n, (_, s, _) in self.catalog.items()),
        key=lambda p: (-p[0], p[1]),
    )
    names = [n for score, n in ranked if score][: search.limit]
    new = [n for n in names if n not in self.active]
    if new:
        self.store.event(self.run_id, "mcp.tools_activated", {"names": new})
        self.active.extend(new)
    return ToolResult(tool_call_id=call_id, status="succeeded", data={"tools": list(names)})

# 外部 MCP 调用期间每 100ms 检查取消标志：
if not request.done() and self.store.read_run(self.run_id).cancel_requested:
    if not self.read_only(name):
        raise ExecutionUncertain("Cancelled MCP write outcome unconfirmed")
    raise CancellationRequested()`,
      notes: [
        "<strong>按需激活与 KV Cache 的权衡：</strong> 激活新 MCP 工具后 <code>BoundedHistoryContext</code> 会在下一轮检测到 <code>tools != bound_tools</code> 重建信封，但平时未激活时 0 额外开销，非常适合工具数 &gt; 阈值的企业场景。",
        "<strong>为什么 MCP 写工具出错/取消必须抛 <code>ExecutionUncertain</code>？</strong> 因为外部 HTTP/stdio 写请求（如创建 Jira 工单、发 PR）可能在网络断开前已经到达远端生效，必须与本地写工具同等谨慎对待。"
      ]
    }
  ],
  simulatorId: "sim-ch07",
  qas: [
    {
      id: "ch07-q1",
      level: "热点必问",
      question: "你在项目里做了 Subagent（多智能体），为什么要拆分 Subagent？拆分后怎么解决“共享文件写冲突”和“预算失控”这两个老大难问题？",
      answer: [
        "<strong>为什么拆 Subagent：</strong> 长任务中广度探索或独立模块改动会产生大量中间搜索/试错噪音；拆给 Subagent 后，子代理拥有独立上下文窗口，主代理只接收 &lt;=4000 字符的精炼结论或冻结补丁，大幅节省主上下文并保护主代理 KV Cache。",
        "<strong>1. 解决文件写冲突（Clone-Freeze-Merge 模式）：</strong> 只读角色（<code>researcher/reviewer</code>）以 <code>readonly</code> 挂父卷；可写角色（<code>implementer</code>）必须先 <code>ensure_quiescent()</code>，再创建独立克隆 Docker 卷（含 <code>project</code> + <code>baseline</code> 双份快照）。干完活后 <code>freeze()</code> 导出带每文件基线哈希的候选补丁并立刻销毁克隆卷；主代理必须显式调用 <code>apply_subagent_patch</code> 逐文件核验父卷当前哈希与基线哈希是否一致，冲突即拒！",
        "<strong>2. 解决预算失控：</strong> 子代理所有调用均记入父 run 的 SQLite 账本，<code>plan_helper_turn</code> 在预留时强制扣除 <code>parent_follow_up_room</code>，且最多并发 2 个、总次数受 <code>self.limit</code> 封顶。"
      ],
      evidence: "core/subagents.py · runtime/subagent_workspace.py · models/budget.py (L248-L318)",
      followups: [
        "<strong>面试官追问：什么时候不该用 Subagent？你在 Prompt 里怎么引导模型的？</strong><br>答：看 <code>models/openai_compatible.py:117</code> v7 Prompt 的明确指引：<em>“Handle straightforward or single-file edits directly. Use delegate_task only when independent research, isolated multi-file implementation, or read-only verification justifies the shared budget.”</em> 避免简单单文件修改也起子代理浪费冷启动 Token！"
      ]
    },
    {
      id: "ch07-q2",
      level: "热点高频",
      question: "接入很多 MCP（Model Context Protocol）Server 后，几十上百个工具 Schema 把上下文塞爆了、工具调用准确率也下降了，怎么破？还有什么安全隐患？",
      answer: [
        "<strong>上下文膨胀解法（Deferred Loading）：</strong> <code>MCPRegistry</code> 在工具总数超过 <code>limit</code> 时自动进入 <code>deferred</code> 模式——初始只暴露 1 个 <code>search_tools</code> 元工具，模型按关键词检索后动态激活对应工具，并把 <code>mcp.tools_activated</code> 写入 SQLite 事件流以便断点续接恢复。",
        "<strong>四大安全防护：</strong><br>1. <strong>禁止加载目标仓库 MCP 配置：</strong> 只认宿主机可信用户 TOML，防恶意仓库塞入木马 MCP Server。<br>2. <strong>命名空间防劫持：</strong> 强制 <code>mcp__&lt;server&gt;__&lt;tool&gt;</code>，防止外部工具冒充内置 <code>read_file / edit_file</code>。<br>3. <strong>凭据全路径脱敏 + 不可信标注：</strong> 自动将配置环境变量密钥值从工具描述和返回值里替换为 <code>[redacted]</code>，结果附带 <code>untrusted: True</code> 且超 28 KiB 落盘 Artifact。<br>4. <strong>纳入统一 PolicyEngine 审批：</strong> 非 <code>read_only</code> 的 MCP 工具受 <code>ask_writes</code> 审批和 <code>plan_only</code> 禁用管控，中断即抛 <code>ExecutionUncertain</code>。"
      ],
      evidence: "mcp/registry.py · policy/workspace.py (L29-L48)",
      followups: []
    },
    {
      id: "ch07-q3",
      level: "工程细节",
      question: "创建 Docker 克隆卷的过程中如果用户按了 Ctrl+C（CancelledError），你怎么防止宿主机残留孤儿 Docker Volume？",
      answer: [
        "看 <code>runtime/subagent_workspace.py:85-90</code> 和 <code>142-155</code> 的经典 <code>asyncio.shield</code> 写法：",
        "1. 在发起 <code>docker volume create</code> 之前就先记下 <code>self.sessions[helper].volume = name</code> 并打上 <code>com.coding-harness.parent={parent_run_id}</code> 标签。",
        "2. 用 <code>await asyncio.shield(creation)</code> 包裹创建命令——如果期间外层收到 <code>CancelledError</code>，先 <code>await creation</code> 等 Docker daemon 返回确定结果（绝不半途丢弃 RPC），再 re-raise 触发外层 <code>finally: await self.workspace.close(helper)</code> 把刚创建的卷彻底删除！",
        "这也是为什么我们的 Windows Docker Desktop 全量 52 项集成验收结束后，宿主机残留容器和卷严格为 <strong>0</strong>。"
      ],
      evidence: "runtime/subagent_workspace.py (L84-L93, L142-L155) · README.md (L40)",
      followups: []
    }
  ],
  quiz: [
    {
      q: "为什么 implementer 角色的 Subagent 在克隆父卷时，会在克隆卷里同时创建 project 和 baseline 两份目录？",
      options: [
        "为了备份以防 Docker 磁盘损坏",
        "为了在结束 freeze 时精准计算相对克隆瞬间的增量差异与各文件基线哈希，供主代理合并时检测并发冲突",
        "因为 Linux 容器要求每个卷至少有两个目录",
        "为了把测试代码和业务代码分开"
      ],
      answer: 1,
      explain: "见 runtime/subagent_workspace.py:158 与 subagent_patch.py：baseline 记录克隆瞬间状态，合并时核对父卷当前哈希 == baseline 哈希，彻底防覆盖。"
    },
    {
      q: "在 subagents.py 中，当子代理到达 max_turns - 1 或耗尽 max_tool_calls 时，系统采取了什么措施促使其收敛？",
      options: [
        "直接 kill 掉子代理返回空字符串",
        "将本轮 ModelRequest 的 tools 设为空列表 []，从协议层强制模型输出最终总结文本",
        "自动把 max_turns 加倍",
        "把温度 temperature 设为 2.0"
      ],
      answer: 1,
      explain: "见 core/subagents.py:125-132：尾轮置空 tools=[] 让模型无法继续调工具，稳定产出最终报告。"
    }
  ]
});
