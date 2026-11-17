# 回写前只读审查（M5 部分实现）

当前提供 POSIX 的 review-apply。实际 apply、独立 ApplyOperation、写入审批、备份/逐文件
日志及部分应用恢复尚未实现；Windows 文件读取适配和端到端验收保持待验证。

```sh
harness --state-dir /CONTROL review-apply RUN_ID --project /ORIGINAL/PROJECT --json
```

这是本地调用者显式运行的宿主只读命令，不作为模型工具开放。它只执行固定可信 Python
字节读取模块，不导入项目模块、不解析或执行 patch，不请求模型或 Docker，不读取模型配置。
源 run、原项目文件内容和既有审批不被修改，不创建 ApplyOperation 或授予写入权限。

## 来源和当前文件核对

使用一致性只读 SQLite 快照，不升级数据库；当前读取 schema 3/4/5。来源必须为 Docker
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

## 验证边界

离线测试执行真实可信读取进程和临时文件操作，来源运行记录为明确标注的合成数据，不执行
目标模块。覆盖原字节与 SQL 不变、冲突、已为结果、链接/特殊文件、二进制、模式变化、
大小写、读取期间替换、来源损坏/未决状态、进程超时/输出边界和取消。
真实 Docker 导出再审查的用例单独选择；预检受阻时不把上述离线结果当作真实导出或回写成功。
