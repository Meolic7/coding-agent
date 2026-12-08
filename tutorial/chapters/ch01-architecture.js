window.TUTORIAL_CHAPTERS.push({
  id: "ch01",
  num: "01",
  title: "全局分层架构与核心控制环",
  shortTitle: "全局架构与 AgentLoop",
  freq: "★★★★★ 必考",
  difficulty: "核心主线",
  summary:
    "从 CLI / 桌面端到 Application、AgentLoop、Gateway、PolicyEngine、DockerRunner 与 SQLite 事实源的整条依赖倒置调用链，以及防重放、活跃时钟、并发只读屏障等核心控制细节。",
  pitch:
    "一句话定调：我设计的 Coding Agent Harness 采用“控制面与执行面强解耦”的六边形分层架构——核心循环不直接依赖 Docker 或供应商 SDK，只通过 Protocol 协议注入；目标代码绝不在宿主机执行，所有副作用先写 SQLite 事务意图再调容器，确保崩溃可协调、预算硬约束、取消可确认。",
  diagram: {
    title: "点击架构节点，查看真实源码职责与面试考点",
    nodes: [
      {
        id: "ui",
        x: 16, y: 54, w: 120, h: 66,
        label: "CLI / Desktop",
        sub: "cli/main.py\ndesktop_webview.py",
        color: "#38bdf8",
        detail: {
          files: "src/coding_harness/cli/main.py · scripts/deepseek_desktop.py",
          role: "参数解析、严格预检（在建库和读密钥之前执行）、退出码映射（0完成/4受阻/5预算/6待协调/7协议失败/130已取消）。",
          interviewPoint: "为什么预检要在创建控制状态和读取 API Key 之前？避免在 Docker 不可用或镜像缺失时产生脏状态记录或泄露凭据。"
        }
      },
      {
        id: "app",
        x: 168, y: 54, w: 132, h: 66,
        label: "Application",
        sub: "core/application.py",
        color: "#818cf8",
        detail: {
          files: "src/coding_harness/core/application.py (L38-L311)",
          role: "持有单 run 文件锁（LockFactory）、编排 RunPreparer、并行拉起 controller 与 _watch_cancel 异步取消监测、收尾导出与容器清理。",
          interviewPoint: "为什么把锁、取消监测、准备阶段放在 Application 而不是 AgentLoop？职责隔离：AgentLoop 专注单次运行的推理-工具状态推进，Application 负责进程级生命周期与容错边界。"
        }
      },
      {
        id: "loop",
        x: 332, y: 54, w: 132, h: 66,
        label: "AgentLoop",
        sub: "core/loop.py",
        color: "#34d399",
        detail: {
          files: "src/coding_harness/core/loop.py (L44-L477)",
          role: "驱动 Model → Context → ToolExecutor 主循环；实现 ActiveClock 剔除审批等待耗时、连续只读并发批处理、StopHook 交卷拦截至多 2 次重试。",
          interviewPoint: "最易被问细节：为什么要在 await 执行工具之前就 `pending.pop(0)`？防止工具抛异常或超时时被错误重放导致二次副作用。"
        }
      },
      {
        id: "gw",
        x: 496, y: 54, w: 132, h: 66,
        label: "Tool Gateway",
        sub: "tools/executor.py",
        color: "#fbbf24",
        detail: {
          files: "src/coding_harness/tools/executor.py (L203-L1158)",
          role: "Schema 校验 → 路径归一化 → action_hash → Policy 评估 → PreToolHook → PREPARED 意图 → Runner 执行 → PostToolHook → 事务提交。",
          interviewPoint: "Gateway 强制检查 `if runner.workspace_guard_required and guard is None: raise ValueError`，从构造期杜绝“裸跑 Docker 漏挂 WorkspaceGuard”。"
        }
      },
      {
        id: "runner",
        x: 660, y: 54, w: 132, h: 66,
        label: "DockerRunner",
        sub: "runtime/docker_runner.py",
        color: "#f87171",
        detail: {
          files: "src/coding_harness/runtime/docker_runner.py · docker_plan.py",
          role: "在 --network=none、--read-only、--cap-drop=ALL、UID 10001 的 Linux 容器内执行工具；复用任务容器、管理持久 Shell 与后台进程。",
          interviewPoint: "所有读写/搜索/诊断/命令都在容器任务卷内执行，宿主机原项目全程只读隔离，直到用户显式审批 apply。"
        }
      },
      {
        id: "store",
        x: 248, y: 162, w: 176, h: 58,
        label: "SQLite Schema 7",
        sub: "Single Source of Truth",
        color: "#38bdf8",
        detail: {
          files: "src/coding_harness/state/sqlite.py (L67-L160)",
          role: "事实来源：sessions / runs / messages / tool_attempts / events / usages / approvals / model_requests / apply & rollback 账本。",
          interviewPoint: "铁律：每次状态迁移与审计事件在同一 SQL 事务提交，且**绝不在 SQLite 写事务内 await 模型或 Docker IO**，彻底避免锁表和长事务死锁。"
        }
      },
      {
        id: "ctx",
        x: 468, y: 162, w: 176, h: 58,
        label: "Context & Models",
        sub: "views.py · budget.py",
        color: "#818cf8",
        detail: {
          files: "src/coding_harness/context/views.py · models/budget.py",
          role: "多策略上下文视图（Pinned Prefix + 65% 水位压缩 + 边界 Masking）与模型预算预留账本（Token + 精确 Decimal 美元上限）。",
          interviewPoint: "通过 Protocol 注入核心层，使得单元测试可以用 ScriptedModel + InMemoryRunner 秒级跑完确定性回归。"
        }
      }
    ],
    edges: [
      ["ui", "app"], ["app", "loop"], ["loop", "gw"], ["gw", "runner"],
      ["app", "store"], ["loop", "store"], ["loop", "ctx"], ["gw", "store"]
    ]
  },
  coreConcepts: [
    {
      title: "依赖倒置与核心纯净性（Hexagonal / Protocol 架构）",
      body: "查看 <code>src/coding_harness/contracts/interfaces.py</code>：<code>AgentLoop</code> 与 <code>Application</code> 只依赖 <code>ModelProvider</code>、<code>ContextManager</code>、<code>ToolExecutor</code>、<code>StateStore</code>、<code>Runner</code> 等 Python <code>Protocol</code>，<strong>零依赖 Docker、httpx、Rich、Typer 或文件锁</strong>。因此全套核心状态机可以用 <code>InMemoryRunner</code> + <code>ScriptedModel</code> 在毫秒级完成故障注入测试（如“容器副作用已发生但 SQLite 提交失败”）。"
    },
    {
      title: "ActiveClock：为什么不能直接用 wall-clock 超时？",
      body: "在 <code>ask_writes</code> 审批模式下，Agent 可能暂停 10 分钟等待人类点击批准。<code>core/active_clock.py</code> 的 <code>active_timeout(remaining)</code> 维护 <code>clock.excluded</code>，把暂停等待的时间从 <code>max_active_seconds</code> 中扣除，避免审批等待误杀任务。"
    },
    {
      title: "防重放铁律：先 pop 再 await，失败宁可 RECOVERY_REQUIRED",
      body: "在 <code>loop.py:259</code>，每次串行执行前先执行 <code>call = pending.pop(0)</code> 再 <code>await self.tools.execute(call, policy)</code>。如果执行工具中途触发 <code>TimeoutError</code> 或 <code>asyncio.CancelledError</code>，<code>active_tool=True</code> 会直接把运行转入 <code>RunStatus.RECOVERY_REQUIRED</code> 而不是 <code>BUDGET_EXCEEDED</code> 或盲目重试，防止非幂等命令（如数据库迁移、文件追加）被执行两次。"
    },
    {
      title: "连续失败熔断与收敛引导（Anti-Loop 机制）",
      body: "两个互补机制防止 Agent 死循环烧钱：① <code>ToolFailureStreak</code> 记录连续同类失败，达 <code>max_repeated_failures</code> 直接熔断 <code>REPEATED_TOOL_FAILURES</code>；② <code>executor.py:118</code> 的 <code>_budget_feedback</code> 在预算过半（>=50% 轮次/Token/费用且 >=6 轮）却尚未 <code>edit_file</code> 时，一次性注入 <code>convergence_guidance</code> 督促收敛，避免“无限只读探索”。"
    }
  ],
  codeWalkthroughs: [
    {
      file: "src/coding_harness/core/loop.py",
      lines: "L216-L279",
      title: "并发只读批次切片、写工具屏障与先 pop 防重放",
      code: `execute_parallel = getattr(self.tools, "execute_parallel", None)
can_parallel = getattr(self.tools, "can_execute_parallel", None)
if (
    not resuming_call
    and execute_parallel is not None
    and can_parallel is not None
    and failures < run.budget.max_repeated_failures - 1
):
    limit = min(run.budget.max_tool_calls - used_calls, run.budget.max_parallel_reads)
    batch: list[ToolCall] = []
    batch_tools = PARALLEL_READ_TOOLS  # {"list_files", "read_file", "search", "repo_map"}
    if pending[0].tool_name == "delegate_task":
        batch_tools = frozenset({"delegate_task"})
        limit = min(2, limit)
    for candidate in pending[:limit]:
        if candidate.tool_name not in batch_tools or candidate.tool_call_id == waiting_call_id:
            break  # 遇到写工具/审批工具立即插入屏障！
        batch.append(candidate)
    if len(batch) >= 2 and can_parallel(batch, policy):
        del pending[: len(batch)]
        active_tool = True
        results = await execute_parallel(batch, policy)
        active_tool = False
        ...
        continue
# Remove the active call before awaiting: failures must never replay it.
call = pending.pop(0)
active_call = call
active_tool = True
result = await self.tools.execute(call, policy)`,
      notes: [
        "<strong>为什么检查 <code>failures &lt; max_repeated_failures - 1</code>？</strong> 如果再错 1 次就会触发熔断，则退化为串行执行，避免并发批次一次性多执行多个多余工具。",
        "<strong>写屏障（Write Barrier）：</strong> 只要扫描 <code>pending</code> 遇到非只读工具（如 <code>edit_file</code>、<code>run_command</code>），立即 <code>break</code>，保证之前的读全部完成并按模型顺序提交后，才执行写操作。",
        "<strong><code>delegate_task</code> 单独成批且上限为 2：</strong> 防止两个并发子代理与只读文件工具混批或挤爆共享预算。"
      ]
    },
    {
      file: "src/coding_harness/core/application.py",
      lines: "L148-L175",
      title: "Application 持锁双协程：主控制器 + 50ms 异步取消监测",
      code: `controller = asyncio.create_task(self._execute_steps(run_id, continuation=continuation))
monitor = asyncio.create_task(self._watch_cancel(run_id, controller))
try:
    await controller
    current = self.store.read_run(run_id)
    if current.cancel_requested and current.status in {
        RunStatus.RUNNING, RunStatus.RECOVERY_REQUIRED,
    }:
        try:
            async with asyncio.timeout(30):
                await asyncio.shield(monitor)
        except TimeoutError:
            self.cancel_monitor_failed = True
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        report = await self._coordinate_cancel(run_id)
        self.store.record_cancel(report)
finally:
    monitor.cancel()
    await asyncio.gather(monitor, return_exceptions=True)`,
      notes: [
        "<strong>为什么仅在 <code>phase == 'model'</code> 时主动 <code>controller.cancel()</code>？</strong> 模型等待是无副作用网络流，可直接 cancel 中止；工具执行涉及容器进程，不能粗暴杀协程，必须通过 <code>canceller.request_cancel</code> 协调容器停止并确认后才能记 <code>CANCELLED</code>。",
        "<strong>防御性检查：</strong> 如果 <code>monitor</code> 自身异常（<code>cancel_monitor_failed=True</code>），协调器会保守返回 <code>stopped=False</code>，拒绝虚报取消成功。"
      ]
    }
  ],
  simulatorId: "sim-ch01",
  qas: [
    {
      id: "ch01-q1",
      level: "核心必问",
      question: "请介绍一下你这个 Coding Agent 的整体架构设计，和市面上普通 ReAct 循环脚本有什么本质区别？",
      answer: [
        "<strong>1. 控制面与执行面物理隔离：</strong> 普通 ReAct 脚本在宿主机直接 <code>subprocess</code> 跑命令和改文件；我们把目标项目导入独立 Docker 任务卷（<code>--network=none</code>、<code>--read-only</code>、非 root UID 10001），宿主机原目录在用户显式审批 apply 之前 0 字节改动。",
        "<strong>2. 事务化状态机 + 崩溃可恢复：</strong> 所有状态、消息、工具尝试（<code>PREPARED → STARTED → SUCCEEDED/FAILED/UNKNOWN</code>）、预算预留和审批都以 SQLite Schema 7 为唯一事实源；工具调用前先落盘意图，绝不在事务内 <code>await</code>。",
        "<strong>3. 工程闭环与可复现评测：</strong> 内置 96.58% KV Cache 命中的 Pinned-Prefix 上下文管理、Token+美元双预算预留、3 阶段 Hook（含交卷语法拦截）、隔离卷 Subagent 合并、以及离线轨迹归因脚本，并用 SWE-bench Lite 28 题做了严格配对评测。"
      ],
      evidence: "core/application.py · core/loop.py · tools/executor.py · state/sqlite.py",
      followups: [
        "<strong>面试官追问 1：为什么不直接用 LangGraph / AutoGen？</strong><br>答：开源编排框架往往把状态藏在内存图里、默认宿主机执行工具、缺乏确定性的工具意图落盘/容器归属核对/一次性审批绑定。Coding Agent 最大的难点不是“调通 LLM”，而是执行面隔离、崩溃协调、预算硬约束和 KV Cache 稳定性，自研 Protocol 分层反而更轻、零黑盒、且 100% 可单测。",
        "<strong>面试官追问 2：如何证明核心层没有耦合 Docker？</strong><br>答：<code>contracts/interfaces.py</code> 定义了 <code>Runner</code> 和 <code>StateStore</code> 协议，仓库的 unit/contract 测试套件完全使用 <code>InMemoryRunner</code> 和 <code>ScriptedModel</code>，不启动 Docker 即可全量验证循环、审批、预算、故障注入。"
      ]
    },
    {
      id: "ch01-q2",
      level: "高频深挖",
      question: "一个模型轮次返回多个工具调用（parallel tool calls）时，你是串行还是并发执行的？怎么保证状态一致性和安全性？",
      answer: [
        "<strong>1. 连续只读真并发 + 写操作自动屏障：</strong> <code>AgentLoop</code> 维护只读白名单 <code>PARALLEL_READ_TOOLS = {'list_files', 'read_file', 'search', 'repo_map'}</code>，按 <code>min(剩余工具预算, max_parallel_reads)</code> 切片，遇到写工具（<code>edit_file</code> / <code>run_command</code>）或需审批调用立即 <code>break</code> 插入屏障。",
        "<strong>2. 并发执行、顺序提交：</strong> 在 <code>Gateway.execute_parallel</code> 中，所有只读调用先逐个校验 Schema、策略评估、写 <code>PREPARED</code> 意图，然后并发启动容器 exec，最后<strong>严格按照模型输出的调用顺序</strong>写入 SQLite 消息表，保证 <code>assistant.tool_calls</code> 与 <code>tool</code> 消息 100% 配对有序。",
        "<strong>3. 安全退化条件：</strong> 若配置了 <code>pre_tool_hooks</code>、存在 <code>ASK</code> 审批、或 <code>failures == max_repeated_failures - 1</code>（临界熔断），自动退化为串行执行。"
      ],
      evidence: "core/loop.py (L216-L257) · tools/executor.py (L507-L650)",
      followups: [
        "<strong>面试官追问：如果并发批次里第 2 个只读工具取消或异常了怎么办？</strong><br>答：未执行的后续工具会被 <code>_stop</code> 统一补记 <code>NOT_EXECUTED</code>，避免历史出现悬挂的 <code>tool_call_id</code>（OpenAI/Anthropic 协议严格禁止 tool_call 缺少对应 tool_result）。"
      ]
    },
    {
      id: "ch01-q3",
      level: "进阶坑点",
      question: "Agent 陷入“反复读取不改代码”或“反复执行同一条失败命令”的死循环怎么办？你在代码里怎么防的？",
      answer: [
        "我们做了<strong>三层渐进防循环机制</strong>，而不是简单靠 <code>max_turns</code> 硬砍：",
        "<strong>1. 预算过半收敛引导（Convergence Nudge）：</strong> 当 <code>model_turns >= 6</code> 且消耗超过 50% 轮次/Token/费用、却从未成功 <code>edit_file</code> 时，<code>_budget_feedback</code> 自动向工具结果注入一次性 <code>convergence_guidance</code>，催促模型锁定最强假设动手修改。",
        "<strong>2. 重复错误诊断提示：</strong> <code>_repeated_command_feedback</code> 对比最近一次成功编辑之后 <code>run_command</code> 的退出码和错误尾行；若相同报错再次出现，注入 <code>repeated_diagnostic</code> 要求先改代码或换假设再重试。",
        "<strong>3. 连续失败硬熔断：</strong> <code>ToolFailureStreak</code> 统计连续失败次数，达 <code>max_repeated_failures</code> 立即抛出 <code>REPEATED_TOOL_FAILURES</code> 停止运行，及时止损。"
      ],
      evidence: "tools/executor.py (L78-L183) · contracts/tool_failures.py · core/loop.py (L271-L279)",
      followups: [
        "<strong>面试官追问：为什么 Convergence Nudge 只注入一次？</strong><br>答：代码中通过 <code>already_nudged</code> 检查历史 <code>attempts</code>，避免每轮都重复塞提示污染上下文，同时尽量减少不必要的上下文膨胀。"
      ]
    },
    {
      id: "ch01-q4",
      level: "架构师压轴",
      question: "Agent 跑在工具执行中途突然超时（TimeoutError），你的系统会把它标成 BUDGET_EXCEEDED 还是其他状态？为什么？",
      answer: [
        "标成 <strong><code>RECOVERY_REQUIRED</code>（错误码 <code>EXECUTION_UNCERTAIN</code>）</strong>，绝不标成 <code>BUDGET_EXCEEDED</code>！",
        "<strong>原因：</strong> 在 <code>loop.py:300-324</code>，循环用布尔标志 <code>active_tool</code> 精确区分超时发生时机：如果在等待模型响应或构建上下文时超时，工作区无副作用，安全记 <code>BUDGET_EXCEEDED</code> 并导出当前冻结补丁；但如果 <code>active_tool == True</code>，容器内命令可能还在后台写文件，此时强行导出工作区会得到撕裂状态，必须转入 <code>RECOVERY_REQUIRED</code>，等 <code>resume</code> 核对并确认容器彻底停止后再做恢复决策。"
      ],
      evidence: "core/loop.py (L300-L324) · core/application.py (L176-L181)",
      followups: [
        "<strong>面试官追问：那为什么 <code>investigate</code> 特殊处理了一下？</strong><br>答：<code>loop.py:305</code> 检查了 <code>investigate</code>（只读调研）是否已落盘结果；若结果已提交则无需降级为不确定执行。"
      ]
    }
  ],
  quiz: [
    {
      q: "以下关于 AgentLoop 执行工具的描述，哪一项是本项目的真实实现？",
      options: [
        "先 await tools.execute(call)，成功后再从 pending 列表移除，方便失败自动重试",
        "在 await 之前先 pending.pop(0)，确保异常或中断时绝不自动重放可能有副作用的工具",
        "所有工具调用（包括 edit_file 和 read_file）全部 asyncio.gather 并发执行以追求最低延迟",
        "在 SQLite BEGIN IMMEDIATE 事务中直接 await Docker 命令执行以保证原子性"
      ],
      answer: 1,
      explain: "见 core/loop.py:259：先 pop 再 await 防止非幂等工具被重放；并发仅限 PARALLEL_READ_TOOLS 且遇写工具自动加屏障；SQLite 严禁在写事务内 await 外部 IO。"
    },
    {
      q: "为什么 Application 在检测到 cancel_requested 时，只对 phase=='model' 立即调用 controller.cancel()？",
      options: [
        "因为 Python asyncio 不支持取消正在执行子进程的任务",
        "因为模型等待是无副作用网络流可直接中止，而工具执行涉及容器状态，必须经 canceller 协调确认容器已停止",
        "因为 phase=='tools' 时没有持有 run 锁",
        "因为工具超时只有 5 秒，不需要取消"
      ],
      answer: 1,
      explain: "见 core/application.py:264-268：直接 cancel 工具协程会导致容器成为孤儿进程且状态不确定，必须走 canceller 协调确认后才记录 CANCELLED。"
    }
  ]
});
