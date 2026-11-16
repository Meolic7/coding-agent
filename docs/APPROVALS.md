# 通用审批契约（M2 部分实现）

```sh
harness --state-dir PATH approvals RUN_ID --json
harness --state-dir PATH approve RUN_ID APPROVAL_ID --json
harness --state-dir PATH approve RUN_ID APPROVAL_ID --deny --json
```

list 展示受控记录中的实际动作/参数、绑定 hash、有效期、决定和消费状态。approve 只写
本地用户决定，输出 operation_executed=false；不会启动容器、执行命令或修改原项目。
过期、已消费、跨 run 或不可逆更改的决定被拒绝。成功记录决定退出 0，选择/状态无效退出 2，
控制状态不可用退出 6。

## 绑定与消费

ApprovalBinding 包含 run_id、operation_id、operation、规范化 arguments_hash、
artifact_hash（可选）、baseline_hash 和 policy_revision。记录同时保存可审阅 ProposedAction、
expires_at、decision 和 consumed_at。所有时间有时区；有效期为半开区间，不在到期瞬间放行。

可信控制组件调用 ApprovalService.request，核对完整 action hash 与当前 ASK 判定，创建
PENDING 记录。非交互调用返回 WAITING_APPROVAL，不自动批准。相同 operation 的相同请求
返回原记录，不延长有效期；动作/候选/基线变化必须建立新 operation。

approve 记录 APPROVED 或 DENIED。实际消费调用需要重新提供当前最终动作、策略判定和
完整绑定；只按受控 run/operation 查记录，不接受模型提供的 approval ID。当前 DENY、
待决定/拒绝/过期、参数/候选/基线/策略变化或重复消费都会失败。

SQLite BEGIN IMMEDIATE 使消费和 approval.consumed 事件在同一事务提交；两个连接并发
消费时只有一个成功。审计写入失败会回滚决定或消费。授权消费先于外部执行，不承诺与
文件/容器副作用跨系统 exactly-once；M5 还须将应用意图、文件状态重验与日志协调。

## 当前范围

通用契约使用合成 ProposedAction 验证，不执行目标代码。默认工作区策略仍为 ALLOW/DENY；
生产 run 的 ASK 批次挂起/恢复、等待退出码、真正的 apply 与文件基线重验尚未接入。
本模块不读取宿主项目以计算基线；实际操作的可信调用者必须在执行前重新计算当前状态。

审批隶属于 operation，允许关联已完成的来源 run，不把来源 run 改回 WAITING_APPROVAL。
现有 CLI run 通常没有待审批记录；没有自动发现仓库审批或模型自授权限的路径。

## 存储与验证

schema=2 新增 approvals 表，schema=1 自动在事务内升级，保留旧 session/run/message
数据与迁移历史。失败回滚，不留下部分表或版本；未知版本/不完整迁移链在写 schema 前拒绝。

25 个离线审批契约覆盖绑定替换、到期、一次性消费、跨 run、当前策略拒绝、审计回滚、
两个连接竞争与 CLI 决定后来源终态不变；4 个迁移用例覆盖升级、旧数据和失败回滚。
这些结果不代表完整 M2 或 M5 的宿主应用验收通过。
