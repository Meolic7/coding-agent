# 审查、审批与受控回写

当前提供 POSIX 和 Windows 的只读审查及方案准备。经显式审批，Linux 可进行文本回写和独立回滚，
Windows 提供文本新建、原子更新、删除，以及对应的独立回滚。恢复核对、取消和多代续写
保留已确认结果及逐文件日志。保留版本可独立审查、审批与清理。已验证的场景见 [Windows 验收](WINDOWS.md)。

```sh
harness --state-dir /CONTROL review-apply RUN_ID --project /ORIGINAL/PROJECT --json
```

这是本地调用者显式运行的宿主只读命令，不作为模型工具开放。它只执行固定可信 Python
字节读取模块，不导入项目模块、不解析或执行 patch，不请求模型或 Docker，不读取模型配置。
源 run、原项目文件内容和既有审批不被修改，不创建 ApplyOperation 或授予写入权限。

## 来源和当前文件核对

使用一致性只读 SQLite 快照，兼容 schema 3–7，不升级数据库。来源必须为 Docker
agent 的 COMPLETED、FAILED 或 BUDGET_EXCEEDED，不能有取消、未决 attempt 或 incomplete
清理状态。完整冻结快照、全部旧/新 blobs、change set 与 prepared/exported 审计的 ID/hash
必须匹配。默认排除项可保留，其他不完整快照、截断 diff、损坏/缺失字节均拒绝。

明确指定的原项目路径必须同时匹配 session.project_id 与 snapshot.source_root_ref；控制
目录和项目不能重叠。路径不接受父级穿越、控制目录、Windows 设备名/ADS 或大小写碰撞。
创建、更新、删除均只支持普通 UTF-8 文本；旧/新内容含 NUL 或非 UTF-8 时拒绝，更新中的
可执行标志变化拒绝。大小写重命名及文件/目录类型转换需要后续协议，不作为独立操作放行。

只核对受影响的当前路径。POSIX 使用目录描述符与 `O_NOFOLLOW`，Windows 使用本地盘符下的原生
目录句柄。两者检查链接、硬链接和特殊文件，核对目录大小写别名、读取前后文件版本、父目录和根身份。
Windows 检查同卷文件 ID，并拒绝通过短名称访问其他目录条目。
普通用户在读取期间修改或替换文件/父目录时拒绝该次观察，不返回部分有效审查。
POSIX 记录当前文件模式及可执行标志。Windows 当前普通文件沿用导入时的不可执行语义，
`current_mode` 为 null，涉及 POSIX 可执行标志的变更被拒绝。审查保存项目根身份 hash；ACL 匹配尚未核验。

原项目只检查受影响目录的名称和受影响文件字节；控制 artifacts 的全部冻结字节都会核对。
单文件 2 MiB，冻结基线/最终候选各 100 MiB，当前受影响文件累计 100 MiB，枚举 10,000 项；
可信 -I 子进程具有 30 秒墙钟期限和
1 MiB 结构化输出限额。超时、输出超限或取消会回收工作进程；不返回部分有效审查。

## 结果含义

| 条目 status | 含义 |
| --- | --- |
| BASELINE_MATCH_AT_REVIEW | 当前内容 hash/可执行标志匹配冻结基线；新建文件对应当前不存在 |
| ALREADY_RESULT_AT_REVIEW | 当前内容 hash/可执行标志已匹配候选结果；删除对应当前不存在 |
| CONFLICT | 当前内容或可执行标志不同，保留用户编辑 |

整体结果为 REVIEWED_NOT_AUTHORIZED、CONFLICT 或 NO_CHANGES。review_hash 绑定来源证据、
快照/change set、逐文件观察和 observed_at；相同内容的不同时间观察可能具有不同 hash。
apply_authorized=false、files_written=0、verification=NOT_GRADED。

这不是锁定整个项目后得到的一致性文件快照，consistent_project_snapshot_claimed=false；
不证明当前 Docker 资源生命周期、独立测试成绩或文件此后未变化。结果仅供审阅，不能直接
作为写入授权。实际 apply 再次核对候选、审批和当前文件，不据旧审查覆盖编辑。

退出 0 仅表示审查完成（含 NO_CHANGES）；冲突/来源拒绝退出 7，run 参数错误退出 2，
缺安全平台能力退出 4，用户中断退出 130；中断这里只确认读取工作进程结束，没有任务执行。

## 独立方案与审批准备

```sh
harness --state-dir /CONTROL prepare-apply RUN_ID --project /ORIGINAL/PROJECT --json
harness --state-dir /CONTROL approve RUN_ID APPROVAL_ID --json
harness --state-dir /CONTROL inspect-apply APPLY_OPERATION_ID --json
```

prepare-apply 先重新执行可信审查，拒绝冲突和空改动。ApplyPlan 绑定来源 run、审计、完整候选与
基线 hash、原项目路径和根身份，以及受影响文件的当前观察。POSIX 方案拒绝特殊权限位，更新计划保留
普通权限位，新建计划默认为 0600，显式可执行文本为 0700，删除为 null。
Windows 方案绑定规范路径，再次核对原生根身份后才持久化。需要写入已有文件的计划绑定
`windows-text-apply-atomic-v2`，其余继续使用 `windows-text-apply-v1`。
当前和目标 POSIX 权限为空。准备阶段不修改项目文件。

方案和通用 ASK 审批请求在一个 SQL 事务内保存，另有独立 apply_events 审计；请求同时绑定
plan_hash、原文件观察 hash、project_id、host-apply-v1 策略及对应平台的写入契约。
事务内重新核对来源 run/审计，拒绝读取后发生的控制状态变化。失败会同时回滚操作、审批和
审计，来源 run 的终态、消息、attempt 与 usage 保持不变；来源 trace 增加 apply.prepared。

成功准备退出 3，返回 operation_id 与 approval_id。每次显式 prepare 创建独立请求，不覆盖
已有操作或延长其批准期限；默认 900 秒，可用 --ttl-seconds 指定 1–86400 秒。已过期或拒绝
的请求可保留审计，再由用户显式准备新操作。inspect-apply 使用只读数据库，不升级旧 schema。
中断时项目字节仍不变，SQL 事务可能已提交；可通过来源 trace 的 apply.prepared 找回 ID。

approve 只改变审批记录。查询会显示 WAITING_APPROVAL、APPROVED_NOT_APPLIED、
DENIED_NOT_APPLIED、EXPIRED 或 CONSUMED_REQUIRES_ATTENTION；批准记录不会被本阶段消费。
操作执行前的持久状态为 WAITING_APPROVAL，当前审批阶段由 view.status 呈现。Linux 上的 POSIX
方案会显示 `execution_available=true`。Windows 方案的标记表示宿主支持对应写入契约，实际执行另需
核对审批、平台和文件。原子更新还要求支持文件事务的本地卷。能力预检失败返回 4，审批保留。
旧 `windows-text-apply-v1` 更新计划的审批保持原绑定，执行更新需重新准备和审批 v2 计划。

准备阶段会事务升级数据库至当前 schema 7；schema 6 新增 apply_operations/apply_events，
schema 7 新增 rollback_operations/rollback_events。旧 Run JSON
不改写；未知版本与缺失迁移链拒绝。既有试验登记和只读报告兼容 5/6 或 3–6 的相应功能。

## 显式执行

```sh
harness --state-dir /CONTROL apply APPLY_OPERATION_ID --json
```

这里使用独立 apply_ 操作 ID，避免同一来源 run 存在多个方案时隐式选择“最新”审批。
Linux 使用 renameat2 原子 exchange/no-replace，缺原语的环境拒绝执行。每操作最多 100 个变更，
父目录须已存在。Linux 更新/删除文件须归当前 UID/
默认有效 GID，带 ACL/xattr、特殊权限、链接和未知类型时拒绝，不静默丢掉元数据。

Windows 使用按项目文件身份命名的互斥量，并核对受影响路径。新建在目标父目录写入同目录临时文件，
刷盘后发布，已有同名文件会被保留。删除独占打开并复核原文件，通过原句柄把它移到同卷
`.harness/APPLY_OPERATION_ID/NNNN.original`，保留同一文件 ID 和原内容。更新先刷盘暂存候选，
然后用单文件 TxF 事务把原件移入保留槽并发布候选。提交前核对两者的版本、字节、文件属性和
已读取的访问控制，带命名数据流的文件会拒绝更新。持久记录结果前重新核对目标和保留原件。
中断时保留文件日志和已有备份，暂存的候选可能留在本次操作目录。`inspect-apply` 可查看状态，
`review-apply-recovery` 可核对当前文件和保留原件。确认的新建、删除和更新可准备独立回滚审批，
经用户批准后再执行。保留版本清理有独立的审查、审批和执行入口。

控制器取得独立操作锁和项目根目录的 advisory flock，后者可协调不同状态目录指向同一
项目 inode 的本产品写入器。重新验证完整来源、原项目根身份、所有文件内容和普通权限；
不匹配则 CONFLICT，审批不消费、原文件不写入。项目锁不能阻止普通编辑器写入，所以
每个文件和最终整体都会再次核对；这不是全项目原子事务。

审批在开始时检查期限和完整绑定，与 APPLYING/operation.started 在同一 SQL 事务内
消费一次。每文件先提交 file.intent，再创建有界临时内容并 fsync；每步不在 SQL 写事务内
等待文件 I/O。创建使用 no-replace，更新使用原子 exchange，删除移动实际原文件到保留槽。
原内容和目标内容仍是 hash 绑定的字节，不解析 patch、不触发 Git hook、不执行目标代码。

实际被替换的 inode 保留于该文件父目录的 `.harness/APPLY_OPERATION_ID/NNNN.original`，
目录为当前用户所有、0700、同文件系统，已有同名操作目录不复用。此保留目录也用于临时
交换；创建成功后其槽可能已不存在。路径对模型工具和后续项目导入均被 `.harness` 规则
排除；不把备份放入模型上下文，不自动删除。旧 inode 可保留尚未关闭的外部文件句柄所写
入的后续内容，因此不能假定它始终等于原冻结 hash，清理/恢复前须重新核对。

交换后检查实际旧版本；遇到迟到编辑时，仅在当前路径仍为已安装候选时尝试原子恢复原
版本，否则保留双方内容并停止。任何这种竞争均不记为成功。父目录或链接被替换时，固定
descriptor 不跟随新的链接；可能已作用于原目录对象的部分变更和备份保留，进入未完成
状态。日志中的保留路径是历史位置，父目录移动后不能盲目跟随该字符串读取或恢复。

逐文件结果与计数同事务提交，末尾重新核对全部目标及来源后才记录 APPLIED。已完成操作
的重复 apply 只返回原结果，不重新写入后来被用户编辑的文件；APPLIED 是完成时观察，
不保证项目今后不变，也不表示独立测试通过。来源 run 的终态与模型账本保持不变。

file.intent 未有结果或操作中断时 files_written=null，保留 INTENT/已确认文件日志，不把
未知写入数量当零。固定 -I 工作进程具有 60 秒期限和 64 KiB 控制响应上限；退出/被回收后
仅在操作锁空闲时将 APPLYING 标为 APPLY_INCOMPLETE，不继续文件操作。崩溃后再次 apply
同样先标记未完成；CONFLICT/APPLY_INCOMPLETE 都拒绝普通重跑，不自动回滚、重放或清理。
先用 `inspect-apply` 和[恢复核对](#中断后的只读恢复核对)检查保留材料，再决定是否续写或回滚。

apply 退出 0 代表持久 APPLIED，3 待审批，4 平台不支持，6 为控制者活动/中断/未完成，
7 为冲突/拒绝，2 为无效操作 ID，130 为持久 CANCELLED。Ctrl+C 不声明整个多文件应用
已取消或未产生副作用。

## 取消回写

```sh
harness --state-dir /CONTROL cancel-apply APPLY_OPERATION_ID --json
```

Agent run 的 cancel 与宿主回写的 cancel-apply 分别使用各自 ID。回写取消先独立保存
cancel_requested 和审计，再尝试同一操作锁；不等待活动写入器释放锁，不消费新审批，也不
读取项目或初始化原子写入能力。因此原项目已移动或平台缺少写入能力时仍可撤销未执行方案。

尚未开始的方案可立即确认 CANCELLED，files_written=0，审批未消费。已取消操作的重复
cancel/apply 只返回历史结果；之后再批准原请求也不能复活该操作，继续须显式准备新方案。
已完成 APPLIED 不改标取消，返回 ALREADY_FINISHED；已存在的冲突/未完成证据保留。

活动控制者持锁时返回 CANCEL_PENDING、cancellation_confirmed=false，退出 6。控制器在
开始审批消费、提交新文件意图的事务边界检查停止标志；文件意图已经提交后，当前文件可先
完成，其结果确认后才停止后续文件。最多继续当前一个文件，不在文件效果与结果落库之间
伪造安全停点。取消早于最终完成事务时，CANCELLED 优先于 APPLIED。

控制器已退出且锁空闲时，只有没有未决 INTENT 才确认取消，已确认写入计数仍可能大于零。
存在未决意图或“审批已消费但无开始证据”时返回 RECOVERY_REQUIRED，未确定数量保持 null；
不把未知副作用说成已确认取消。CANCELLED 明确表示停止后续派发，不表示恢复原文件；
rollback_performed=false，原文件结果、实际旧版本和日志保留。已确认变更可另行准备回滚，
未决文件需先[核对并登记观察决定](#登记未决回写的观察决定)。

确认取消退出 130；待控制者或需恢复退出 6；已终结操作返回 0，参数错误退出 2。数据库
无法保存停止请求时不确认取消。操作 flag 与唯一请求事件必须一致，损坏/伪造记录拒绝。
取消扩展沿用 schema 6，旧记录缺省 flag=false，身份/方案/批准 hash 保持兼容。

## 中断后的只读恢复核对

```sh
harness --state-dir /CONTROL review-apply-recovery APPLY_OPERATION_ID --project /ORIGINAL/PROJECT --json
```

Linux 和 Windows 均须显式指定原项目，并核对方案的平台和项目根身份。仅接受已终结的
APPLIED、CANCELLED、CONFLICT 或 APPLY_INCOMPLETE；活动/尚待执行操作拒绝，不争抢写入器
的锁，也不代为终止进程。中断控制者须先退出并通过既有协调入口记录未完成状态。

报告展示持久 journal_state、当前文件与结果/基线的关系，以及保留槽的观察。保留槽路径从已核对方案
与序号计算。Linux 通过 O_NOFOLLOW 打开并验证私有目录。Windows 保持原生目录句柄，同卷读取目标和
保留文件，结束前复核版本。Windows 文件观察标记 `platform=windows`，POSIX 权限字段为空。
有父目录身份记录时必须匹配；旧记录缺少父身份时不能把保留内容当作已核实的恢复基础。
链接、硬链接、特殊文件、不支持的所有权/元数据与读取竞争拒绝，不输出文件正文或原始异常。

文件已变为候选且旧版本仍匹配，也不能把未决 INTENT 补记为 APPLIED。报告始终保留原
operation_status、recorded_files_written（未知仍为 null），不改写日志/审批/来源 run。
已确认的写入可显示 RECORDED_RESULT_OBSERVED；未派发、跳过、未决与迟到编辑分别呈现。
实际旧 inode 若仍有编辑器句柄，后续写入会显示为保留版本偏离基线，不被自动清理。

恢复核对不要求冻结来源 blobs 仍在，比较依据为不可变方案、已核对的控制审计和实际文件；
不重新证明原候选的完整来源。操作/审批/事件在同一 SQL 快照读取，文件读取后重新核对
控制证据 hash；控制状态在读取期间改变则拒绝。逐文件检查不是全项目原子快照，报告的
observation_hash 仅标识本次观察，不能用作写入批准，未来恢复仍须重验文件与权限。

固定可信 -I 子进程限时 30 秒、输出上限 1 MiB、最多 100 项；不执行项目代码、初始化
native 写入或访问 Docker。退出 0 为观察完成且未发现上述偏离，6 为未完成/未知/偏离或
核对失败，4 为平台不支持，2 为缺失/无效 ID；中断回收进程并退出 130。所有结果
files_written=0、restore_authorized=false。实际回滚需另行准备并批准。

## 登记未决回写的观察决定

```sh
harness --state-dir /CONTROL review-apply-recovery APPLY_OPERATION_ID --project /ORIGINAL/PROJECT --json
harness --state-dir /CONTROL record-apply-recovery APPLY_OPERATION_ID --project /ORIGINAL/PROJECT \
  --decision-evidence-hash DECISION_EVIDENCE_HASH --choice accept-result --json
harness --state-dir /CONTROL inspect-apply-recovery-decision APPLY_OPERATION_ID --json
```

从恢复报告读取 `decision_evidence_hash`。它绑定完整观察、文件版本与控制证据，时间戳独立于此 hash。
操作须已终结为 `APPLY_INCOMPLETE`，有未决 `INTENT` 并匹配原父目录身份。`accept-result`
用于当前目标匹配计划结果且原件仍按预期保留的情况。新建文件预期原件不存在。
`accept-baseline` 用于目标仍匹配基线，且保留槽为空、未引用或仅含已知候选暂存。暂存件继续保留。

固定可信进程在与回写相同的项目锁下重做观察，SQLite 事务再核对原证据，记录独立的
`apply.recovery_decided` 来源事件。记录绑定用户选择、项目和原生版本。它表达用户接受的观察，
原 `INTENT`、`APPLY_INCOMPLETE`、未知计数和审批照旧保留。项目文件写入数为 0。需要恢复原文件时，
可用决定 ID 请求独立回滚审批。

相同证据和决定重复提交时返回同一记录，另一选择或证据会被拒绝。`inspect-apply-recovery-decision`
直接查询来源审计，未登记时报告 `NO_DECISION_RECORDED`，无需打开项目。工作进程中断时可用此入口核对
事务是否已提交。登记退出 0，参数或缺失操作退出 2，平台不支持退出 4，版本或控制冲突退出 6。

## 续跑中断的回写

```sh
harness --state-dir /CONTROL prepare-apply-resume APPLY_OPERATION_ID --project /ORIGINAL/PROJECT \
  --recovery-decision-id APPLY_RECOVERY_DECISION_ID --json
harness --state-dir /CONTROL approve SOURCE_RUN_ID NEW_APPROVAL_ID --json
harness --state-dir /CONTROL apply NEW_APPLY_OPERATION_ID --json
```

续跑从完整冻结候选重新准备独立 `apply-resume-plan-v1`，要求至少一个文件仍需写入。已记录的结果和
`accept-result` 确认的结果列为跳过。`accept-baseline` 允许重新准备该文件的候选写入，原暂存和保留件
继续保留。报告出现偏离或冻结候选缺失时拒绝准备。

新审批绑定原操作、决定、文件观察、冻结候选和当前基线。持项目锁重做观察并验证版本，消费新审批前
在 SQL 事务内复核原日志和决定。写入前后核对受影响文件及原保留槽，已有结果的文件版本须保持原样。
`files_written` 只统计本次实际写入，原操作的未知数量、未决日志、审批及版本保持独立。

准备成功退出 3。决定不匹配、文件版本变化、无剩余动作或来源核对失败退出 6。实际执行沿用 `apply`
的退出码和平台能力约束。Windows 更新还要求项目所在卷提供文件事务。

## 准备独立回滚方案

```sh
harness --state-dir /CONTROL prepare-rollback APPLY_OPERATION_ID --project /ORIGINAL/PROJECT --json
harness --state-dir /CONTROL inspect-rollback ROLLBACK_ID --json
harness --state-dir /CONTROL approve SOURCE_RUN_ID ROLLBACK_APPROVAL_ID --json
```

准备会运行一次新的恢复核对，选出原日志中 APPLIED 且当前结果/保留版本仍匹配的文件。
逆向动作可以是删除已创建文件、重建已删除文件或恢复更新前内容/普通权限。恢复基线取自
原方案执行前的 current_hash/current_mode，回滚方案引用实际旧版本。Windows 方案支持已确认的
新建、删除和 `windows-text-apply-atomic-v2` 更新，并记录原生文件版本 hash，POSIX 权限留空。
跳过和未派发的文件不加入动作，所有原路径仍绑定观察。存在偏离或未提供决定的未决 INTENT 时拒绝。
没有已确认写入时也拒绝生成空方案。有已确认部分写入的 APPLY_INCOMPLETE 可准备相应
逆向方案，原未知总计数和未完成终态继续保留。

对于已登记的未决观察，显式提供决定 ID 可为同一份观察准备回滚。

```sh
harness --state-dir /CONTROL prepare-rollback APPLY_OPERATION_ID --project /ORIGINAL/PROJECT \
  --recovery-decision-id APPLY_RECOVERY_DECISION_ID --json
```

`accept-result` 将已接受的结果和已记录的写入纳入逆向操作。`accept-baseline` 保留该路径和暂存槽，
只为先前已确认的写入准备回滚。仍须批准返回的新审批，再执行新回滚 ID。计划绑定完整决定及恢复观察，
执行前验证当前文件和保留版本，事务再次核对决定及原审计。决定缺失或文件观察不再匹配时拒绝执行。
原回写的未决状态和记录保持原样；回滚续写也绑定同一决定。

方案包含原操作身份/完整方案、控制证据 hash、此次观察、父身份、当前/保留版本 hash 与
版本证据、逆向动作范围。独立 rollback ID、host_rollback 动作、host.rollback 审批操作及
host-rollback-v1 策略绑定完整方案；原 apply 批准不能授权回滚。方案、通用 ASK、回滚首审计
及来源 rollback.prepared 事件同事务保存，失败全回滚。事务内重读原操作/审批/日志，拒绝
观察后的控制变化；SQL 事务不跨越文件进程。文件可能在观察后改变，未来写入必须再次核对。
Windows 准备在持久化前重新打开项目和控制目录，核对规范项目路径及根文件身份。方案和
审批绑定 `windows-text-rollback-v1`。

prepare-rollback 退出 3 表示待审批。approve 只记录决定，inspect-rollback 分别显示
APPROVED_NOT_ROLLED_BACK、DENIED_NOT_ROLLED_BACK、EXPIRED 或 CONSUMED_REQUIRES_ATTENTION。
准备/批准/查询不消费批准或写原项目，files_written=0。`execution_available=true` 表示
操作的写入契约与当前平台匹配，执行还需核对原子文件能力、审批和文件版本。每次准备创建新请求，
旧批准期限不续期。
元数据查询只读，不要求原项目/旧版本仍存在，不重新验证当前文件，也不自动迁移旧数据库。
跨平台执行返回 `ROLLBACK_WRITER_PLATFORM_UNSUPPORTED`、退出 4，审批未消费，原项目文件无变更。

schema 7 独立保存回滚计划/审计，不复用原回写表。版本 1–6 写入时事务升级，旧 Run/config/
ApplyOperation JSON 保持原样；失败迁移不留下半张表。只读报告/记忆/审查兼容 schema 3–7，
试验登记兼容 5–7；schema 6 查询缺失回滚操作时不会升级。参数/缺失 ID 退出 2，不支持的
读取平台退出 4，恢复条件/控制状态失败退出 6。中断回收读取进程，准备元数据可能已提交，
可通过 approvals 查询独立操作 ID；准备阶段原项目文件没有写入。

## 执行已批准回滚

```sh
harness --state-dir /CONTROL rollback ROLLBACK_ID --json
```

固定可信 -I 工作进程在独立 rollback 锁和项目锁内执行，限时 60 秒、控制响应 64 KiB。Linux
项目锁为根 inode flock，Windows 使用与回写相同的项目根身份互斥量。
执行依赖原子文件能力，拒绝普通覆盖。进程无需运行目标代码、模型或 Docker。
再次核对原控制证据、全原范围恢复观察（含版本 hash）、相关路径大小写及当前授权，再
原子消费批准并记录 ROLLING_BACK。文件观察后改回相同字节，版本证据不同也会使旧方案失效。

Linux 从原 apply 保留槽中有界复制已核对的旧字节，按原普通权限 stage/fsync；不移动或清理
原保留 inode。使用 renameat2 no-replace 重建已删除文件、exchange 恢复更新，或把应删除
的候选移动至独立 .harness/ROLLBACK_ID/序号.original。实际被替换的候选 inode 保留，
编辑器旧句柄之后的写入仍能留在该版本中。原保留 inode 后续的编辑也保留在原位置，
不与复制恢复的新文件保持链接；当前仅支持普通文本/权限和既有父目录的元数据边界。

每个文件先提交 file.intent，效果后核对实际被替换内容、当前结果、原保留版本和私有目录
身份并 fsync，再提交 file.restored 与计数。迟到编辑不匹配时，只在当前路径仍为本次
预期结果时尝试把实际被替换版本换回；否则保留双方版本并停止，均为 ROLLBACK_INCOMPLETE。
最终再次核对全部原路径、原保留版本与回滚版本，并在结束事务内复核控制证据才记录
ROLLED_BACK。多文件非事务，原 apply 的历史终态、计数、来源 run 和模型账本不改写。

Windows 撤销新建时，把重新核对并独占打开的候选文件移到同卷回滚槽。撤销删除时，把已保留的
原文件移回空闲目标，采用原文件句柄保留其文件 ID 和字节。撤销更新在同一个文件事务中把实际候选
移入回滚槽，并把原件移回项目。两者保留各自的文件 ID，原回写槽随之腾空。缺少卷事务能力时，执行在
消费审批前返回 4。文件意图先落库，效果后和操作结束前复核当前路径、原槽及回滚槽。
历史回写的结果和日志继续可查，回滚生效后再次审查原回写会看到其文件已偏离当时记录的结果。
Windows 更新回滚的结果日志同时保存已恢复原件和被移走候选的版本，供恢复审查、续写及候选清理核对。

冲突发生在消费前时记录 ROLLBACK_CONFLICT、零确认写入；开始后失败/中断为
ROLLBACK_INCOMPLETE、files_written=null，未决 INTENT 保留。超时/取消先杀死并回收工作
进程，再只在同一操作锁空闲时协调元数据，不重放文件操作。重复已完成操作返回原历史
结果，不覆盖后续编辑；未完成/冲突操作不能普通重跑。Ctrl+C 不声明零副作用或已确认取消。

rollback 退出 0 表示持久 ROLLED_BACK，3 待审批，4 派发前原子平台能力不支持，6 活动控制者/
中断/未完成/审批消费无开始证据，7 冲突/拒绝，2 缺失/无效 ID，130 为持久 ROLLBACK_CANCELLED。
ROLLED_BACK 为当时观察，
不宣称持续一致性或独立 grader 成功。schema 仍为 7，新生命周期字段有默认值且不进入
身份 hash，旧待执行 JSON/审批兼容；日志与状态使用既有 rollback 表。进入意图后发生的
原子能力或其他错误均保留未完成证据。回滚未决效果可独立登记人工决定。Windows 写入需实机验收。

## 取消回滚

```sh
harness --state-dir /CONTROL cancel-rollback ROLLBACK_ID --json
```

使用独立回滚 ID；Agent run 和原 apply 各自的取消入口仍使用各自 ID。停止标志和唯一
local_user 请求审计先落库，再尝试同一回滚操作锁；活动进程持锁时返回 CANCEL_PENDING、
cancellation_confirmed=false，不丢请求或声称已经停止。取消不要求原项目可读取、native
写入能力或 Docker；尚未执行的回滚可以直接确认 ROLLBACK_CANCELLED，审批未消费。

执行器在审批消费和新文件意图的 SQL 事务边界再次检查停止标志。已提交意图的当前文件
仍可完成，并在结果确认后停止后续派发；不会在效果与结果落库之间伪造安全边界。最终
成功事务也尊重较早的取消，可能在所有文件已恢复后记录 ROLLBACK_CANCELLED，而不宣称
整项回滚成功。已确认停止的 files_written 可能大于零，已恢复文件和尚存的版本均保留，
effects_reversed=false：取消不会撤销此前已经完成的恢复。

控制者已退出且操作锁空闲时，只有没有未决 INTENT 才确认停止。存在未决意图或“审批已
消费但无开始证据”时返回 RECOVERY_REQUIRED，数量仍为 null，不重放、不推断零效果。
已经 ROLLED_BACK/冲突/未完成的终态不被重新标为取消。重复取消/执行返回已确认历史，
后来批准旧请求不能复活取消操作。未执行方案继续时须新准备并重新核对；有已完成部分恢复
的取消操作可使用下节的独立续写方案；未知意图与超出首版范围的情况继续保留证据等待恢复处理。

cancel-rollback 退出 130 为已确认取消，6 为待协调/需恢复/停止请求无法确认，0 为已经
终结，2 为缺失/错误 ID。数据库失败不确认取消。标志、请求事件与开始/结束顺序相互校验，
停止请求之后新增文件意图的伪造日志拒绝。记录/审计/审批的组合读取使用同一短快照。
schema 仍为 7，旧记录缺省 cancel_requested=false，身份与批准 hash 保持兼容。

## 回滚后的只读恢复核对

```sh
harness --state-dir /CONTROL review-rollback-recovery ROLLBACK_ID --project /ORIGINAL/PROJECT --json
```

仅接受已终结的 ROLLED_BACK、ROLLBACK_CANCELLED、ROLLBACK_CONFLICT 或 ROLLBACK_INCOMPLETE。
未终结操作拒绝且不读取项目；先通过既有停止/协调入口处理控制者，核对入口本身不接管
写入锁、不迁移数据库或补写日志。必须显式指定原项目，验证项目根与准备时记录的父身份。

报告覆盖原回写完整范围，分别展示未选择路径、未派发回滚、未决意图、已记录恢复结果。
逐个观察当前文件、原 apply 备份与 rollback 保留槽的版本。Linux 私有路径从已核对方案和序号
计算，逐层 no-follow、owner/0700/同设备检查。Windows 通过同卷原生句柄核对路径和文件，
使用内容与原生版本 hash 记录观察。未派发动作也检查其计算
槽位应为空，发现未记日志的暂存或版本文件时报告偏离。未选择原路径仍须保持原观察版本。
原备份或被替换候选收到迟到编辑，分别显示；链接、硬链接、特殊文件、身份替换和读取
竞争拒绝，不输出文件正文或原始系统异常。

回滚槽的 `EXPECTED_CANDIDATE` 表示当前内容与适用权限匹配方案。Linux 日志记录恢复结果，
恢复审查另记本次观察的版本 hash。Windows 更新回滚核对已恢复原件和被移走候选的两个版本 hash，
两者中任一个被同字节替换，审查都会报告偏离。Windows 恢复删除或更新后预期原回写槽为空，此时
`original_matches_plan=false` 表示与移动前观察不同。
先前已完成的 Windows 日志若缺版本证据且位置和内容匹配，审查返回 `RECORDED_RESTORE_VERSION_UNKNOWN`
与退出码 6。后续写入仍须重新核对。

即使当前内容已为恢复结果，缺少结果日志的 INTENT 仍为 UNRESOLVED_INTENT。
recorded_files_written 沿用原记录（未知保持 null），confirmed_file_results 单独统计已有
RESTORED 日志，不由文件观察补齐总数量。历史 ROLLED_BACK 后的文件偏离只作为新发现，
不重标原操作。原/回滚控制与审批/审计在同一 SQL 快照读取，文件观察后重开快照核对组合
证据 hash；读取期间变化拒绝。原回写控制已与方案不匹配时报告 source_control_matches_plan=false
及 REQUIRES_ATTENTION，不伪造原证据仍有效。

固定可信 -I 读取进程 30 秒/1 MiB/最多 100 项，不执行项目代码、初始化 native 写入或调用
Docker。来源冻结 blobs 不要求仍存在；本命令只核对控制记录和实际版本，不重新证明候选
完整来源或独立评分。逐文件观察不是全项目原子快照，observation_hash 仅标识此次观察；
continuation_authorized=false、files_written=0，未来续写仍需独立方案/批准与新观察。

退出 0 表示观察完成且未发现上述偏离，6 为未完成/未知/偏离或核对失败，4 为平台不支持，
2 为缺失/错误 ID。中断回收可信读取进程并退出 130，原文件和日志不变。读取结果本身不
授权续写。Windows 实机和真实 Docker 链路仍待验收。

## 登记未决回滚的观察决定

未决报告会带有 `decision_evidence_hash`。用同一份报告中的 hash，明确接受实际文件处于回滚前状态
或已恢复状态。登记时持有项目写入锁并重做观察，事务内核对原日志、项目身份和保留版本。

```sh
harness --state-dir /CONTROL record-rollback-recovery ROLLBACK_ID --project /ORIGINAL/PROJECT \
  --decision-evidence-hash HASH --choice accept-before --json
harness --state-dir /CONTROL inspect-rollback-recovery-decision ROLLBACK_ID --json
```

`accept-before` 要求当前文件与批准回滚时的版本一致，原件仍在保留槽。Linux 可保留当次生成的
恢复暂存件。`accept-restored` 核对恢复后的目标和被移走的候选，Linux 复查原件仍在原槽，Windows
核对原槽已腾空。观察变化、文件偏离或选择与观察不符时拒绝登记。

决定作为独立审计事件保存，原 `ROLLBACK_INCOMPLETE`、`INTENT` 和未知写入数继续可查。
登记返回 `files_written=0` 和 `decision_id`。用决定 ID 可单独准备续写审批。相同决定可重试
取得原记录，查询只读取控制库。

## 续写已确认的部分回滚

```sh
harness --state-dir /CONTROL prepare-rollback-continuation PREDECESSOR_ROLLBACK_ID --project /ORIGINAL/PROJECT --json
harness --state-dir /CONTROL approve SOURCE_RUN_ID NEW_APPROVAL_ID --json
harness --state-dir /CONTROL rollback NEW_ROLLBACK_ID --json
```

续写接受初始回滚或上一代续写的 `ROLLBACK_CANCELLED` 或 `ROLLBACK_INCOMPLETE`。普通续写要求该代有
非空 `RESTORED` 前缀，尚有未派发动作，没有未决 `INTENT`，且所有原路径、备份及保留槽与观察
吻合。原操作未执行时可另备普通回滚。全部动作已完成或存在任何偏离时拒绝准备续写。

有未决 `INTENT` 时先登记观察决定，再显式传入 `--recovery-decision-id`。

```sh
harness --state-dir /CONTROL prepare-rollback-continuation PREDECESSOR_ROLLBACK_ID \
  --project /ORIGINAL/PROJECT --recovery-decision-id DECISION_ID --json
```

选择 `accept-before` 时把该文件和其余未派发文件加入新计划。选择 `accept-restored` 时保留该文件与
当前槽位，只选择其余未派发文件。两个选择均绑定完整观察、原始日志和决定，新的批准只适用于新 ID。

`rollback-continuation-plan-v1` 保存上一代方案、身份与控制证据、完整新观察及剩余动作。采用决定的
计划使用 `rollback-recovery-continuation-plan-v1` 并附带决定。独立 ID、host_rollback_continuation、host.rollback.continue、host-rollback-continue-v1
绑定完整计划与观察，新审批不可用原回写或前一回滚批准替代。准备退出 3，批准仅记录决定；
仍由 rollback NEW_ID 执行，查询/取消沿用 inspect-rollback 与 cancel-rollback。

事务内核对实际前一回滚及其文件日志，拒绝伪造观察中的已恢复前缀；计划/审批/首审计/来源
事件同事务提交，失败全回滚。执行前重新核对完整恢复观察，审批消费、新文件意图和最终
成功事务中检查原回写和各代回滚控制。新操作只写剩余文件，既有已恢复文件按完整版本保护。
原备份及各代已用和未用的槽位也纳入检查，新被替换版本存于新操作自己的槽位。
迟到编辑或控制变化保留冲突/未知证据，不覆盖已有恢复或前一回滚版本。

Windows 使用 `windows-text-rollback-continuation-v1`。此前确认移动的文件须匹配结果日志中的
原生版本。恢复删除后已经腾空的原备份槽也纳入核对。消费审批前核对整个原范围，每次移动前后
核对本路径各代槽位，完成前复查所有路径和保留槽。已有恢复日志缺少版本证据时返回退出码 6。

原操作终态、原计数/审批与日志不被重新激活或补写。新 files_written 只数本次剩余动作，
前一操作的未知总数仍为 null，不自动合并成“整体成功”。新操作同样使用日志先行、原子
写入与中断回收。失败或取消后保留新旧版本，可只读核对全部路径及历代槽位，再按上述条件决定
是否生成下一代独立审批。

SQL schema 仍为 7，计划由 schema_version 区分，旧 v1 执行 JSON、身份与审批 hash 保持
兼容。恢复观察使用 `rollback-recovery-review-v2`，`ancestor_counters` 按代列出槽位及版本是否
匹配。旧 v1 观察缓存须重新获取。最大方案与观察载荷沿用 1 MiB，原范围最多 100 个文件。
只读观察仍为 `continuation_authorized=false`。参数或缺失 ID 退出 2，条件、控制或载荷失败退出
6，平台不支持退出 4。原始 source run、模型账本和目标 Docker 工具边界不变。

## 审查并清理已批准的保留版本

```sh
harness --state-dir /CONTROL review-version-cleanup APPLY_OR_ROLLBACK_ID --project /ORIGINAL/PROJECT --json
harness --state-dir /CONTROL prepare-version-cleanup APPLY_OR_ROLLBACK_ID --project /ORIGINAL/PROJECT \
  --index VERSION_INDEX --review-hash REVIEW_HASH --json
harness --state-dir /CONTROL approve SOURCE_RUN_ID APPROVAL_ID --json
harness --state-dir /CONTROL execute-version-cleanup SOURCE_RUN_ID CLEANUP_ID --json
harness --state-dir /CONTROL inspect-version-cleanup SOURCE_RUN_ID CLEANUP_ID --json
```

审查只列已记录的原件槽或回滚槽，使用原项目和既有恢复读取器核对种类、位置及版本。
`ELIGIBLE` 表示已完成的操作中，有一个与记录匹配且暂无活跃引用的保留件。空槽为 `MISSING`。
偏离或缺少必要的版本证据为 `VERSION_CHANGED`。未完成或部分停止操作保留其恢复证据，
对应 `RECOVERY_REQUIRED`。待审批或仍能执行的回滚、续跑和部分恢复列入 `referenced_by`，
已完成操作中的相关槽位会标为 `IN_USE`。拒绝或已过期的待批请求释放引用。已启动的清理
会在源运行的审计中声明该槽，避免后续回滚或续跑引用已被清理的版本。

从审查中显式选择一个 `index`，并传入完整 `review_hash`。申请重做审查，并在事务内复查来源和
所选槽位的引用。申请绑定实际版本、源操作及保留路径，返回独立清理 ID 和 `host.version-cleanup`
审批。申请返回退出码 3，后续使用 `operation.approval_id` 批准，使用 `operation.cleanup_id` 执行或查询。
执行时重新核对项目、父目录、精确文件版本和仍活跃的引用。Linux 要求文件系统支持读租约，既有可写
句柄会导致清理拒绝。确认版本后将该版本捕获到本操作的私有槽，经复核再删除并确认不存在。
Windows 代码使用排除共享访问的原生句柄标记精确版本，关闭句柄后核对原槽的文件已不存在。

`CLEANED` 返回 0 和 `files_removed=1`，重复执行返回已有结果。未审批返回 3，平台或必需文件系统能力
不可用返回 4，无效或缺失 ID 返回 2，冲突和未完成返回 6。审批消费与 `CLEANING` 记录同事务提交。
清理启动后若执行中断，`inspect-version-cleanup` 可查看进度和 Linux 的 `quarantine_path`。
确认控制进程已退出后再次调用执行入口会记录 `CLEANUP_INCOMPLETE`，`files_removed=null`，保留现场供核对。
命令中断返回 130。真实 Windows 删除验收待运行。

## 验证边界

离线测试执行真实可信读取进程和临时文件操作，来源运行记录为明确标注的合成数据，不执行
目标模块。覆盖原字节与 SQL 不变、冲突、已为结果、链接/特殊文件、二进制、模式变化、
大小写、读取期间替换、来源损坏/未决状态、进程超时/输出边界和取消。
真实 Docker 导出再审查的用例单独选择；预检受阻时不把上述离线结果当作真实导出或回写成功。
Linux 回写测试实际执行临时文件的创建/交换/删除，以及真实可信子进程在文件变更后、结果
事务前 os._exit 的窗口；来源 SQL 为合成数据。它验证宿主字节/日志行为，不替代真实 Docker
来源的完整链路、Windows 或目标代码测试。
