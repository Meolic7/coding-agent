# 回写前审查与审批准备（M5 部分实现）

当前提供 POSIX 的 review-apply，以及独立 ApplyOperation/审批准备与查询。实际 apply 写入、
备份/逐文件日志及部分应用恢复尚未实现；Windows 文件读取适配和端到端验收保持待验证。

```sh
harness --state-dir /CONTROL review-apply RUN_ID --project /ORIGINAL/PROJECT --json
```

这是本地调用者显式运行的宿主只读命令，不作为模型工具开放。它只执行固定可信 Python
字节读取模块，不导入项目模块、不解析或执行 patch，不请求模型或 Docker，不读取模型配置。
源 run、原项目文件内容和既有审批不被修改，不创建 ApplyOperation 或授予写入权限。

## 来源和当前文件核对

使用一致性只读 SQLite 快照，不升级数据库；当前读取 schema 3/4/5/6。来源必须为 Docker
agent 的 COMPLETED、FAILED 或 BUDGET_EXCEEDED，不能有取消、未决 attempt 或 incomplete
清理状态。完整冻结快照、全部旧/新 blobs、change set 与 prepared/exported 审计的 ID/hash
必须匹配。默认排除项可保留，其他不完整快照、截断 diff、损坏/缺失字节均拒绝。

明确指定的原项目路径必须同时匹配 session.project_id 与 snapshot.source_root_ref；控制
目录和项目不能重叠。路径不接受父级穿越、控制目录、Windows 设备名/ADS 或大小写碰撞。
创建、更新、删除均只支持普通 UTF-8 文本；旧/新内容含 NUL 或非 UTF-8 时拒绝，更新中的
可执行标志变化拒绝。大小写重命名及文件/目录类型转换需要后续协议，不作为独立操作放行。

只核对受影响的当前路径。逐层使用 descriptor-relative / O_NOFOLLOW 读取，拒绝链接、
硬链接和特殊文件，检查相关目录的大小写别名、读取前后文件版本、父目录和项目根身份。
普通用户在读取期间修改或替换文件/父目录时拒绝该次观察，不返回部分有效审查。
检查可执行标志；当前导出格式没有完整权限模式，审查不宣称完整权限/ACL 已匹配。
审查额外记录当前文件的普通 POSIX 权限位及项目根身份 hash，供后续方案绑定；这些不是
原始导入时的完整权限记录，也不包含 ACL。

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
作为未来写入授权。后续实际 apply 必须再次核对候选、审批和当前文件，不能据旧审查覆盖编辑。

退出 0 仅表示审查完成（含 NO_CHANGES）；冲突/来源拒绝退出 7，run 参数错误退出 2，
缺安全平台能力退出 4，用户中断退出 130；中断这里只确认读取工作进程结束，没有任务执行。

## 独立方案与审批准备

```sh
harness --state-dir /CONTROL prepare-apply RUN_ID --project /ORIGINAL/PROJECT --json
harness --state-dir /CONTROL approve RUN_ID APPROVAL_ID --json
harness --state-dir /CONTROL inspect-apply APPLY_OPERATION_ID --json
```

prepare-apply 先重新执行可信审查，拒绝冲突、空改动和特殊权限位。ApplyPlan 绑定来源 run/
审计、完整候选与基线 hash、原项目路径/根身份、每个当前文件 hash/权限和目标权限。更新
计划保留所观察的普通权限位；新建计划默认为 0600，显式可执行文本为 0700；删除为 null。
这些是方案字段，当前步骤不会写入或 chmod。

方案和通用 ASK 审批请求在一个 SQL 事务内保存，另有独立 apply_events 审计；请求同时绑定
plan_hash、原文件观察 hash、project_id、host-apply-v1 策略和 posix-text-apply-v1 契约。
事务内重新核对来源 run/审计，拒绝读取后发生的控制状态变化。失败会同时回滚操作、审批和
审计，来源 run 的终态、消息、attempt 与 usage 保持不变；来源 trace 增加 apply.prepared。

成功准备退出 3，返回 operation_id 与 approval_id。每次显式 prepare 创建独立请求，不覆盖
已有操作或延长其批准期限；默认 900 秒，可用 --ttl-seconds 指定 1–86400 秒。已过期或拒绝
的请求可保留审计，再由用户显式准备新操作。inspect-apply 使用只读数据库，不升级旧 schema。
中断时项目字节仍不变，SQL 事务可能已提交；可通过来源 trace 的 apply.prepared 找回 ID。

approve 只改变审批记录。查询会显示 WAITING_APPROVAL、APPROVED_NOT_APPLIED、
DENIED_NOT_APPLIED、EXPIRED 或 CONSUMED_REQUIRES_ATTENTION；批准记录不会被本阶段消费。
operation 的持久状态目前仍为 WAITING_APPROVAL，当前审批阶段由 view.status 呈现；
execution_available=false、files_written=0。实际执行器及 APPLYING/APPLIED/部分写入状态
迁移仍待实现。查询或批准成功不表示文件已经应用，未来执行须持项目锁重新核对所有绑定。

准备阶段会事务升级数据库至 schema 6，新增 apply_operations/apply_events，旧 Run JSON
不改写；未知版本与缺失迁移链拒绝。既有试验登记和只读报告兼容 5/6 或 3–6 的相应功能。

## 验证边界

离线测试执行真实可信读取进程和临时文件操作，来源运行记录为明确标注的合成数据，不执行
目标模块。覆盖原字节与 SQL 不变、冲突、已为结果、链接/特殊文件、二进制、模式变化、
大小写、读取期间替换、来源损坏/未决状态、进程超时/输出边界和取消。
真实 Docker 导出再审查的用例单独选择；预检受阻时不把上述离线结果当作真实导出或回写成功。
