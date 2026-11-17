# 中断后的保守协调（M2 部分实现）

```sh
harness --state-dir PATH resume RUN_ID --json
```

适用：Docker 模式、状态为 RUNNING（控制者已退出）或 RECOVERY_REQUIRED 的本地 run。
命令取得与正常执行相同的 run 锁；有活动控制者时退出 6，不与其同时操作。已完成或其他
终态拒绝恢复。数据库不存在时退出 2，不创建新的空状态。

## 观察与持久化

1. 从 SQLite 的 attempt、工作区 helper 意图、执行身份和既有恢复观察重建资源记录。
2. 核对确定性名称、容器 ID、managed/run/attempt 标签。缺失身份时用持久化 attempt 名称
   定位创建窗口；发现身份后保存绑定，不能在下次恢复中替换成同名新实体。
3. 对已核对归属的活动实体发 stop，必要时 kill，再 inspect。归属不匹配、查询/停止失败、
   未登记的同标签实体保留 blocker，不操作无有效记录的资源。
4. 查询任务卷与标签；卷缺失明确报告 MISSING，不新建空卷替代。
5. 在同一事务保存 recovery.observed、未决 attempt 的 UNKNOWN 状态和 RECOVERY_REQUIRED。
   已持久化结果保持原样；UNKNOWN 没有伪造的工具结果消息，普通执行接口禁止重放或覆盖它。

每次控制 RPC 有超时/输出上限，整体协调最长 60 秒，最多检查 512 个登记实体。超限、
中断或未知结果均保留恢复状态。查询/停止不需要当前环境具备创建新任务所需的资源能力；
新任务仍需通过严格 Docker 预检。

## 当前边界

停止是观察结果，不足以确认未知 start/create RPC 已完全协调或原工具结果完整。
因此当前入口始终返回 REPLAN_REQUIRED / 退出 6。它不创建/启动容器，不执行命令/模型，
不自动导出可能漂移的工作区，也不删除容器或任务卷证据。

当前未实现从完整结果补记后继续、检查点新 run 或放弃未知操作的决策。
WAITING_APPROVAL 的工具批次可显式 continue；该入口拒绝 UNKNOWN/RUNNING/RECOVERY_REQUIRED，
不作为恢复未知副作用的替代路径。配置与重组边界见 APPROVALS。
独立取消请求/当前控制者监测见 CANCELLATION，通用审批契约与记录命令见 APPROVALS。
后续需要显式决策，不能用重复调用 resume 代替授权或偷偷重跑 UNKNOWN。
恢复字段有默认值，保留既有 run/attempt JSON。通用审批表另通过 schema=1 → 2 事务迁移引入。

## 验证状态

离线测试用实际受控测试进程 os._exit(91) 制造“标记写入、结果未提交”的窗口；执行面为
固定 fake，不执行目标代码。重开数据库、重复协调后标记仍只出现一次，并覆盖双控制者、
身份替换、丢失卷、归属错误、停止失败和事务回滚。

tests/docker/test_crash_recovery.py 使用真正的 Docker 标记写入及控制进程崩溃；当前云端
预检在 fixture 阶段拒绝，测试主体未运行。该用例的存在不构成 REC01 或完整 M2 验收通过。
