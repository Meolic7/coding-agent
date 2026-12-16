window.TUTORIAL_CHAPTERS.push({
  id: "ch06",
  num: "06",
  title: "SQLite Schema 7 事务状态机、崩溃恢复与原子回写/回滚",
  shortTitle: "事务状态机与崩溃恢复",
  freq: "★★★★☆ 高频加分",
  difficulty: "分布式/持久化思维",
  summary:
    "拆解“控制面进程随时被 kill -9 或断电”场景下的工程韧性：SQLite Schema 7 事务与事件溯源、PREPARED→STARTED→UNKNOWN 崩溃协调、跨进程取消确认，以及带逐文件意图日志的宿主机 Apply/Rollback 恢复机制。",
  pitch:
    "一句话定调：把 Coding Agent 当成事务型数据库系统来做——SQLite Schema 7 是唯一事实源，每次状态变更与审计事件同事务提交且绝不在事务内 await；进程崩溃或跨进程取消后绝不盲目重放或伪造结果，而是通过持久化容器归属标签 + observation_hash 协调确认；宿主机写回采用“全量前置校验 → 逐文件落意图日志 → 保留原版本备份 → 原子替换 → 可逆回滚”的 WAL 思想，写到一半崩溃也能精确核对并续做回滚。",
  diagram: {
    title: "Run 生命周期状态机与崩溃协调路径（点击状态节点查看转换规则）",
    nodes: [
      {
        id: "created",
        x: 16, y: 66, w: 112, h: 54,
        label: "CREATED",
        sub: "初始化入库",
        color: "#94a3b8",
        detail: {
          files: "src/coding_harness/core/application.py (L71-L131)",
          role: "创建 Session、Run 和首条 user 消息。若尚未启动即被 cancel，无需拉起 Docker，直接转 CANCELLED。",
          interviewPoint: "状态目录必须强制位于目标项目目录之外，防止 Agent 篡改自己的 SQLite 账本和审批记录！"
        }
      },
      {
        id: "running",
        x: 160, y: 66, w: 124, h: 54,
        label: "RUNNING",
        sub: "preparing / model\ntools / finalizing",
        color: "#38bdf8",
        detail: {
          files: "src/coding_harness/core/loop.py · state/sqlite.py",
          role: "持单 run 文件锁推进 4 个子阶段；每个工具尝试必经 PREPARED → STARTED（落容器 ID）→ SUCCEEDED/FAILED；绝不在 SQL 事务内 await。",
          interviewPoint: "为什么先写 PREPARED 再调 docker create，拿到 64 位 container_id 再写 STARTED？万一在 docker create 瞬间崩溃，recovery 可凭确定性容器名 harness-{attempt_id} 找回孤儿容器！"
        }
      },
      {
        id: "wait",
        x: 320, y: 12, w: 152, h: 52,
        label: "WAITING_APPROVAL",
        sub: "暂停等待人工审批",
        color: "#fbbf24",
        detail: {
          files: "src/coding_harness/core/loop.py (L280-L299)",
          role: "ask_writes 暂停点；保存 approval_checkpoint 与已消耗 active_seconds；用户 approve 后显式 continue 重验指纹续接原任务卷。",
          interviewPoint: "进程完全退出释放内存，等几小时后用新进程 continue 仍能无损接续原任务卷与预算账本。"
        }
      },
      {
        id: "rec",
        x: 320, y: 124, w: 166, h: 54,
        label: "RECOVERY_REQUIRED",
        sub: "退出码 6 · 不确定执行",
        color: "#f87171",
        detail: {
          files: "src/coding_harness/core/recovery.py · runtime/docker_recovery.py",
          role: "崩溃/工具超时/跨进程接管旧 RPC 时进入。必须由 resume 核对容器归属、停止活动容器、将无确切结果的 attempt 标 UNKNOWN，计算 observation_hash。",
          interviewPoint: "铁律：不合成假工具结果、不自动重放、不在不确定状态下导出工作区！后续由人类凭 observation_hash 选择 continue-recovered / abandon / restart-checkpoint。"
        }
      },
      {
        id: "done",
        x: 530, y: 20, w: 150, h: 54,
        label: "COMPLETED / BUDGET",
        sub: "冻结导出 changes.patch",
        color: "#34d399",
        detail: {
          files: "src/coding_harness/core/loop.py (L427-L452) · runtime/frozen_export.py",
          role: "phase=finalizing 导出冻结 ChangeSet + blob 哈希后才提交 COMPLETED；预算耗尽但工作区确定时也会保留已完成候选补丁供审阅。",
          interviewPoint: "先导出成功保存报告，再提交 COMPLETED；若导出失败则保留执行事实并记 FAILED。"
        }
      },
      {
        id: "apply",
        x: 530, y: 124, w: 186, h: 54,
        label: "APPLY / ROLLBACK",
        sub: "WAL意图日志 · 逐字节冲突检",
        color: "#818cf8",
        detail: {
          files: "src/coding_harness/applying/execute.py · rollback_execute.py",
          role: "独立于 Agent 运转：review-apply → prepare-apply → approve → apply；先全量校验原文件哈希与 dev/ino，再逐文件写 INTENT 日志、备份旧文件到私有 slot、原子重命名，支持完全可逆回滚！",
          interviewPoint: "把 WAL（Write-Ahead Logging）思想用在宿主机补丁写回上，哪怕写到第 5/10 个文件突然断电，review-apply-recovery 也能逐文件比对日志、当前文件和备份 slot，生成精准续做或回滚计划！"
        }
      }
    ],
    edges: [
      ["created", "running"], ["running", "wait"], ["wait", "running"],
      ["running", "rec"], ["rec", "running"], ["running", "done"], ["done", "apply"]
    ]
  },
  coreConcepts: [
    {
      title: "为什么 SQLite 是唯一事实源，而 JSONL / OTLP 只是只读投影视图？",
      body: "很多 Agent 直接往 JSONL 文件 append 日志，一旦进程中途崩掉就会出现半行截断 JSON 或“消息写了但预算/状态没更新”的脑裂。本项目用 <strong>SQLite Schema 7</strong>（支持从 schema 1→7 事务无损平滑迁移），所有关联变更（如更新 <code>runs</code>、插入 <code>messages</code>、结算 <code>model_requests</code>、追加单调递增 <code>events(run_id, seq)</code>）在同一 SQLite 事务内原子提交；<code>harness trace --format otlp-json</code> 通过 <code>SQLiteStore.read_only()</code>（<code>?mode=ro + PRAGMA query_only=ON + BEGIN</code>）在一致性只读快照上投影出脱敏 OTLP Span（自动把任务正文、代码和异常正文留在本地，只导出延迟/用量/参数哈希/并发批次链接）。"
    },
    {
      title: "崩溃协调（Crash Reconciliation）的“三不原则”与 observation_hash",
      body: "如果控制器在 <code>docker start</code> 之后突然 <code>kill -9</code> 崩溃，重启后系统面临经典分布式难题：<strong>工具到底执行完没有？</strong><br>我们的 <code>RecoveryCoordinator</code> 遵守铁律：<br>1. <strong>核对归属才操作：</strong> 查 Docker 标签 <code>com.coding-harness.managed=true / run={run_id} / attempt={attempt_id}</code>，归属不匹配绝不误杀。<br>2. <strong>绝不伪造结果：</strong> 停掉遗留活动容器后，缺少可信完整捕获结果的 attempt 诚实标为 <code>UNKNOWN</code>，绝不猜测成功或失败。<br>3. <strong>防并发盲操作（observation_hash）：</strong> <code>resume</code> 返回基于当前所有 attempt 观测状态计算的 <code>observation_hash</code>；后续无论 <code>abandon</code> 还是 <code>continue-recovered</code> 都必须显式传入这个 hash，防止用户在看到旧状态时误操作已变化的新状态！"
    },
    {
      title: "跨进程取消（Cancellation）为什么不是立刻标 CANCELLED？",
      body: "用户在终端 B 执行 <code>harness cancel RUN_ID</code> 时，终端 A 的控制器还在运行。取消采用<strong>两阶段确认协议</strong>：<br>1. 终端 B 先往 SQLite 写 <code>cancel_requested=1</code>，此时若控制器仍活动，立即返回 <code>CANCEL_PENDING</code>（退出码 6）——绝不撒谎说已取消；<br>2. 终端 A 的 50ms 异步监测协程 <code>_watch_cancel</code> 发现标志后，停止调度新工具、通知 <code>RunCanceller</code> 停止容器并协调在途 RPC；<br>3. <strong>只有在确认所有容器与启动请求彻底停止后</strong>，才提交 <code>CANCELLED</code> 终态（退出码 130）。若旧控制器已死且旧 RPC 结果不明，保守留 <code>RECOVERY_REQUIRED</code>。"
    },
    {
      title: "宿主机受控回写与可逆回滚（applying/execute.py 的 WAL 级工程）",
      body: "普通 Coding Agent 直接改你的代码，改坏了只能靠用户手动 <code>git checkout</code>（如果仓库没 git 或有未提交改动就惨了）。我们的 <code>applying/</code> 子系统实现了工业级事务回写：<br>• <strong>全量前置一致性检验：</strong> 写第 1 个文件之前先遍历检查<em>所有</em>受影响文件的哈希、权限 mode、甚至 POSIX <code>(st_dev, st_ino)</code> 父目录身份（防符号链接目录替换 TOCTOU 攻击！）。<br>• <strong>逐文件写前意图日志（<code>file_intent</code>）+ 私有备份槽：</strong> 每动一个文件前先写 SQLite <code>INTENT</code> 记录并把原文件移入 <code>.harness/{op_id}/{index:04d}.original</code>，再原子重命名落盘。<br>• <strong>支持部分失败续回滚：</strong> 即使回滚中途又被取消或崩溃，<code>prepare-rollback-continuation</code> 仍能基于残留日志与两套保留版本生成精确剩余动作！"
    }
  ],
  codeWalkthroughs: [
    {
      file: "src/coding_harness/applying/execute.py",
      lines: "L111-L150",
      title: "宿主机原子写回：全量前置校验 + 目录 inode 防护 + 逐文件 INTENT 日志",
      code: `# Read all current affected paths before consuming approval or creating private slots.
for index, entry in enumerate(plan.entries):
    with open_parent(root, project, plan.project_identity_hash, entry.path) as parent:
        item = observe(parent.descriptor, parent.leaf)
        if (item.digest, item.mode) != (entry.current_hash, entry.current_mode):
            raise ApplyOperationRejected("APPLY_PRECONDITION_CHANGED")
        metadata = os.fstat(parent.descriptor)
        observed.append(((metadata.st_dev, metadata.st_ino), item))

operations.begin(operation.operation_id)
for index, entry in enumerate(plan.entries):
    if operations.cancel_at_boundary(operation.operation_id):
        return  # 支持在已确认文件边界优雅中止！
    with open_parent(root, project, plan.project_identity_hash, entry.path) as parent:
        metadata = os.fstat(parent.descriptor)
        initial = observe(parent.descriptor, parent.leaf)
        if ((metadata.st_dev, metadata.st_ino), initial) != observed[index]:
            raise ApplyOperationRejected("APPLY_PRECONDITION_CHANGED")
        operations.file_intent(operation.operation_id, ApplyFileProgress(...))`,
      notes: [
        "<strong><code>open_parent</code> 基于文件描述符（<code>dirfd</code>）而非字符串路径：</strong> POSIX 上用 <code>openat</code> + <code>fstat(parent.descriptor)</code> 绑定 <code>(st_dev, st_ino)</code>，从根本上消灭符号链接替换目录的 TOCTOU 竞态漏洞！",
        "<strong>Windows 独立原子实现：</strong> <code>applying/windows_execute.py</code> + <code>runtime/windows_atomic.py</code> 专门处理 Windows 文件锁与原子替换语义差异，通过了 Windows Docker Desktop 全量回写/冲突/逐字节回滚实测。"
      ]
    },
    {
      file: "src/coding_harness/state/sqlite.py",
      lines: "L145-L160",
      title: "一致性只读快照（用于离线归因脚本与 OTLP 导出）",
      code: `@classmethod
def read_only(cls, path: Path) -> SQLiteStore:
    """Consistent SQL snapshot without schema migration or control-state mutations."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("Regular existing state database required")
    store = cls.__new__(cls)
    store.db = sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=5
    )
    store.db.execute("PRAGMA query_only=ON")
    store.db.execute("BEGIN")`,
      notes: [
        "<strong>三保险只读隔离：</strong> 拒绝符号链接 DB → URI <code>?mode=ro</code> 内核只读打开 → <code>PRAGMA query_only=ON</code> + <code>BEGIN</code> 开启一致性读快照，确保分析脚本、OTLP 导出、评测报告绝不会意外触发 schema 迁移或改写线上状态库。"
      ]
    }
  ],
  simulatorId: "sim-ch06",
  qas: [
    {
      id: "ch06-q1",
      level: "高分系统设计",
      question: "如果 Coding Agent 正在执行一个修改文件或跑脚本的工具时，宿主机控制进程突然崩溃（kill -9 / 断电），重启后你的系统怎么恢复？能直接重跑那个工具吗？",
      answer: [
        "<strong>绝不能直接重跑那个工具！</strong> 因为容器里的命令可能已经执行了一半或全部完成了（非幂等副作用），盲目重放会造成数据损坏或重复执行。",
        "<strong>我们的确定性协调流程：</strong>",
        "1. 工具启动前已在 SQLite 持久化 <code>PREPARED</code>（及拿到容器 ID 后的 <code>STARTED</code>）记录，且容器名 <code>harness-{attempt_id}</code> 与 Docker Labels 严格绑定 <code>run_id</code>。",
        "2. 重启后调用 <code>harness resume RUN_ID</code>：先抢同一 run 文件锁，通过 <code>DockerReconciler</code> 核对标签找到遗留容器并确认停止；若控制器此前未完整捕获工具输出，将该 attempt 原子记为 <code>UNKNOWN</code>，运行保持 <code>RECOVERY_REQUIRED</code>（退出码 6）。",
        "3. 返回当前观测快照的 <code>observation_hash</code>：若原工具结果已被控制器完整捕获，可通过 <code>--recover-results</code> + <code>continue-recovered --observation-hash</code> 无损续跑；否则用户可选择 <code>abandon</code> 放弃，或 <code>restart-checkpoint</code> 从原始快照/已捕获的当前工作区另开新 run 重新规划！"
      ],
      evidence: "core/recovery.py · runtime/docker_recovery.py · state/recovered_runs.py",
      followups: [
        "<strong>面试官追问：为什么要设计 <code>observation_hash</code>？直接传 <code>RUN_ID</code> 确认不行吗？</strong><br>答：这是乐观并发控制（CAS / Compare-And-Swap）思想：防止运维人员或 UI 基于 5 分钟前看到的恢复报告点“放弃/续跑”，而这期间状态已经被另一操作改变。"
      ]
    },
    {
      id: "ch06-q2",
      level: "高频追问",
      question: "SQLite 在高并发异步（asyncio）Agent 里会不会出现 database is locked 锁表问题？你是怎么避免的？",
      answer: [
        "我们在架构上用 3 条铁律根治 SQLite 锁竞争：",
        "1. <strong>单 run 独占文件锁：</strong> <code>LockFactory</code> 保证同一 <code>run_id</code> 同一时刻只有一个活跃控制器写入，多进程冲突直接被锁挡在外面。",
        "2. <strong>严禁在 SQLite 事务内 <code>await</code> 任何外部 IO：</strong> <code>state/sqlite.py:143</code> 明确约束——所有 LLM 网络请求和 Docker CLI 调用都在事务外完成，只有拿到确定状态变更时才开启微秒级短事务（同时写表 + 审计事件立即提交）。",
        "3. <strong>只读查询走独立 <code>?mode=ro + PRAGMA query_only=ON</code> 快照：</strong> 桌面端刷轨迹、OTLP 导出和离线分析都不会阻塞主写循环。"
      ],
      evidence: "state/sqlite.py (L142-L160) · state/locks.py · core/application.py",
      followups: []
    },
    {
      id: "ch06-q3",
      level: "架构加分",
      question: "Agent 改完 10 个文件，写回用户原项目时写到第 4 个文件发现冲突或者进程崩了怎么办？怎么保证可回滚？",
      answer: [
        "我们的 <code>applying/</code> 模块把回写做成了类数据库 WAL 事务：",
        "1. <strong>全量前置冲突检查：</strong> 开始写第 1 个文件前，先核验全部 10 个目标文件的当前 SHA-256、权限 mode 和父目录 <code>(st_dev, st_ino)</code>，只要有 1 个文件被用户外部改过，立刻拒绝写回（0 文件被修改）。",
        "2. <strong>写前意图日志 + 私有备份槽：</strong> 每改一个文件前，先在 SQLite 记录 <code>INTENT</code>，把原文件完整保留到私有槽位 <code>.harness/{op_id}/{idx:04d}.original</code>，再执行原子替换并提交该文件进度。",
        "3. <strong>崩溃恢复与可逆回滚：</strong> 若中途崩溃，<code>settle_after_exit</code> 记为 <code>APPLY_INCOMPLETE</code>，可用 <code>review-apply-recovery</code> 核对每个文件的日志/当前状态/保留旧版，然后通过 <code>prepare-rollback → approve → rollback</code> 逐字节还原；且支持 <code>cancel-apply</code> 在已完成的文件边界安全停止！"
      ],
      evidence: "applying/execute.py · applying/rollback_execute.py · applying/recovery.py",
      followups: []
    },
    {
      id: "ch06-q4",
      level: "可观测性",
      question: "生产环境要排查 Coding Agent 某次任务为什么慢、为什么贵，你的追踪（Observability）是怎么设计的？怎么防止泄露用户源码？",
      answer: [
        "通过 <code>harness trace RUN_ID --format otlp-json</code> 从 SQLite 只读快照生成标准分层 OTLP JSON Span：",
        "• <strong>Span 层级清晰：</strong> 根 Run Span → 工作区准备 Span → 每轮模型请求 Span → 上下文压缩 Span → 工具尝试 Span（含并发批次 <code>tool.parallel_batch</code> Span），并且工具 Span 通过 <strong>OTLP Link</strong> 指向触发它的模型轮次 Span。",
        "• <strong>默认脱敏设计（Privacy-by-Design）：</strong> 导出只含耗时、Token/缓存用量、账本占用、退出码、参数哈希与策略判定；<strong>所有任务正文、代码内容、工具输出、Endpoint URL 和异常原文一律留在本地 SQLite</strong>，模型标识与未知错误码哈希化，可直接安全对接企业 OpenTelemetry Collector！"
      ],
      evidence: "runtime/trace_export.py · docs/ARCHITECTURE.md (L34-L48)",
      followups: []
    }
  ],
  quiz: [
    {
      q: "为什么在 applying/execute.py 写回宿主机文件时，每次打开父目录都要校验 (st_dev, st_ino)？",
      options: [
        "为了统计磁盘剩余空间",
        "为了防止在检查前置条件和实际写入之间的时间窗口内，目录被替换成指向敏感位置的符号链接（TOCTOU 攻击）",
        "为了压缩文件内容",
        "因为 Python Path.write_bytes 必须传入 inode"
      ],
      answer: 1,
      explain: "见 applying/execute.py:118-131：基于 dirfd 的 fstat (st_dev, st_ino) 校验是 POSIX 上防范目录符号链接替换 TOCTOU 漏洞的标准系统编程手法。"
    },
    {
      q: "用户对正在运行 Docker 工具的 run 执行 harness cancel RUN_ID 后，系统立刻返回什么状态？",
      options: [
        "立刻返回 CANCELLED（退出码 130），不管容器停没停",
        "先将取消意图落 SQLite，控制器活动时返回 CANCEL_PENDING（退出码 6），待协调确认所有容器停止后才记录 CANCELLED",
        "直接重启 Docker Desktop 服务",
        "忽略取消请求直到整轮模型结束"
      ],
      answer: 1,
      explain: "见 docs/CANCELLATION.md 和 core/application.py。控制器先记录取消请求，再核对相关容器是否已停止。"
    }
  ]
});
