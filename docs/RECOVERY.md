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

## 补记已捕获的工具结果

```sh
harness --state-dir PATH resume RUN_ID --recover-results --json
```

Docker 执行的 attach 返回后，控制器核对同一容器的退出状态和退出码。对已完整取得的正常工具结果，
网关在 SQLite 结果事务前保存一份临时记录，内含执行身份、规范化动作哈希和原始 `ToolResult`。
正常事务完成后移除临时记录。记录位于控制目录，并校验输出产物的大小和哈希。

显式 `--recover-results` 在原运行锁内重新核对已退出容器、原 `tool.started` 事件、待配对调用、
动作及产物。匹配时同一事务补记原 attempt 的结果、工具消息和 `tool.result_recovered` 审计事件，
JSON 的 `attempts` 字段展示提交后的结果，`recovery.observations` 保存提交前的 Docker 观察。
重复调用只保留一个结果。缺少记录、输出截断、身份或退出码不符、容器曾由恢复命令强制停止、
没有原始启动事件或已经取消的运行继续保留 `UNKNOWN`。

命令仍返回 6 和 `RECOVERY_REQUIRED`，等待本地调用者选择后续操作。

## 在原运行中从已确认的工具结果续接

```sh
harness --state-dir PATH resume RUN_ID --recover-results --json
harness --state-dir PATH continue-recovered RUN_ID --observation-hash OBSERVED_HASH --json
```

工具轮次续接支持常规 Docker 脚本和实时模型运行，沿用原镜像、任务卷、会话和预算。最近的模型
工具轮次需已经提交，所有已发出的工具调用需有持久结果及对应消息。同一轮尚未发出的调用可继续
交给统一工具网关。登记评测试次和已分配检查点后继的运行需要各自的恢复流程。

运行锁内核对原快照、挂载容器和任务卷归属。对存在持久结果且状态、身份和退出码得到核对的
已退出工具容器，补做正常的容器清理。缺少命令执行后检查时，会先重新测量任务卷。验证完成后
原子更新状态和续接审计，再恢复调度。`UNKNOWN`、未提交的模型轮次及未处理的审批会拒绝续接。
已提交工具结果和预算计数继续保留。硬中断的活动时间以原控制器启动至首次恢复观察的时长保守计入。

预算不足退出 5，状态或脚本证据不符退出 2，环境预检阻塞退出 4，锁占用或资源核对失败退出 6。
容器清理响应中断后可重新 `resume` 观察。若续接进程退出，先通过 `status` 检查原运行状态。

### 实时模型从已结算的轮次继续

```sh
harness --state-dir PATH continue-recovered RUN_ID \
  --observation-hash OBSERVED_HASH --live --json
```

`--live` 允许用原模型配置发出新请求。命令核对原模型、端点、计价和各轮账本，用剩余 token
及费用预算检查能否为下一次完整请求预留额度，然后执行 Docker 预检并配置凭据。下一次实际
请求仍由原账本原子预留和结算。已有请求保持其原有 ID 与用量；未结清请求会拒绝续接，已结清但
没有可靠用量的请求继续计入原保守预留。价格过期、模型或端点变化、预算不足及缺少凭据均在新
请求前返回错误。最终回复已入库时，使用下述本地收尾流程。

### 最终回复已入库时收尾

最近一条助手消息已在 SQLite 提交为最终回复且尚未开始导出时，可用同一条 `continue-recovered`
命令从原工作卷导出变更、生成报告并完成原运行。它直接使用原回复文本，即使模型轮数已用尽
也可在剩余活动时间预算内完成。此路径支持脚本及用量账本已结清的实时模型运行，无需 API Key。
模型用量未知时保留原账本采用的保守计数。存在未结清模型请求时会拒绝收尾。

### 导出中断时重新导出

导出意图已保存但完整产物尚未提交时，先 `resume` 获取新观察，再显式调用 `continue-recovered`。
原任务卷须仍可用，经严格 Docker 预检及运行锁内的归属、挂载容器、原快照核对。已经创建但
未启动的原导出助手可按精确身份移除。新尝试重新只读复制原卷，沿用已保存回复和模型账本。

每次尝试有自己的 `recovery-exports/ATTEMPT_ID` 目录。导出进程退出后，控制器才把新产物
移到正式位置并提交事件。重试保留旧目录及临时文件，并以 `retry_of` 连接原尝试。即使旧子
进程在控制器退出后仍在运行，其写入也局限在原尝试目录。旧版共用目录下未提交的导出保留供
检查，可从当前工作区快照开始新运行。

### 完整导出已提交时收尾

已有最终回复和完整 `workspace.exported` 事件时，同一命令核对原快照、变更清单、文件哈希和
补丁，然后补生成或复用已有报告，并原子标记原运行完成。使用最近一次已经保存的恢复观察即可，
此路径无需 Docker 执行预检或 API Key。原工作卷丢失后仍可完成，原运行的资源清理独立保留。
中断前的活动时间按完整导出时间计入预算。产物校验失败时，保留已有记录和文件。

## 显式放弃

先阅读 resume 的恢复观察、attempt 和 blocker；返回值 observation_hash 绑定本次完整观察事件，
包括 run、序号、时间、资源身份和结果状态。然后使用同一个状态目录显式选择：

```sh
harness --state-dir PATH abandon RUN_ID --observation-hash OBSERVED_HASH --reason "停止此任务" --json
```

仅接受 Docker 模式的 RECOVERY_REQUIRED，必须已执行过恢复观察。命令先取得同一 run 锁，
核对最新观察 hash；过期或其他 run 的观察拒绝，不发起 Docker RPC，也不写停止意图。
reason 去除首尾空白后须为 1–512 字符，由本地调用者提供；不会从模型文本接受决定。

RecoveryDecision 绑定观察序号/hash、当前完整消息和 attempts hash，记录本地调用者、原因和时间。
在一个 SQL 事务内保存 recovery.decision_recorded、cancel_requested=true 和恢复阶段；
事务失败不发起后续 Docker 操作。随后再次协调已登记的遗留资源。即使 Docker 不可用或观察中断，
决定和停止意图也不丢失。取消标志阻止后续调度，原始 UNKNOWN、未决消息、已持久化结果和账本保留。

放弃的是本 run 的继续工作。返回 ABANDONED_RECOVERY_REQUIRED / 退出 6，run 仍为
RECOVERY_REQUIRED，phase=recovery_abandoned、cleanup_status=INCOMPLETE；不将其标为
COMPLETED 或已确认 CANCELLED。execution_stopped_claimed、unknown_results_resolved、
resources_deleted、continuation_authorized 均为 false。新观察与 hash 随输出返回；决定中的
observation_hash 始终引用用户最初查看并选择的那次观察。

相同最初 hash 与规范化 reason 的重复调用返回同一决定，不重复写入或重新协调；更换原因/hash
不能覆盖已记录的选择。需要再次检查资源时显式 resume；resume 保留放弃决定与停止意图。
决定复用事件表，无额外迁移。
查询和停止遗留资源不要求创建新任务的资源能力，不会因此跳过创建执行时的严格沙箱预检。

## 从原始检查点开始新运行

```sh
harness --state-dir PATH inspect-checkpoint RUN_ID --json
harness --state-dir PATH restart-checkpoint RUN_ID --checkpoint-hash HASH \
  --task "从原始文件重新完成任务" --script NEW_SCRIPT.json --image SHA256 --json
```

首先对中断运行执行 `resume`，然后检查其已归档的原始工作区快照。检查需要 Docker Agent
处于 `RECOVERY_REQUIRED`，并具备原始准备记录和恢复观察。检查只读 SQLite 和归档文件，
用有时限的进程逐一核对路径、普通文件类型、大小和内容哈希。原项目已移动或旧任务卷已
丢失时，只要归档完整，仍可得到 `CHECKPOINT_VERIFIED` 和 `checkpoint_hash`。

`restart-checkpoint` 要求显式的新任务和 JSON 脚本，使用本次 CLI 的预算、策略和镜像配置，
禁用历史项目记忆。通过严格 Docker 预检后，取得原运行锁，刷新快照和控制证据并匹配哈希。
新会话、初始消息及双方的关联事件以一个事务提交。新控制者复核归档字节、复制到新快照，
再创建独立 Docker 卷，并通过统一网关执行新脚本。原工作区的未知变更、消息、批准及模型
账本留在原运行。新运行的试次身份独立于任何原评测登记。

每个原运行可分配一个检查点后继。重复提交同一任务、脚本、配置和哈希时，返回已分配的
运行及其当前状态。使用其他输入返回 `CHECKPOINT_ALREADY_USED`（退出 2），也附带现有
运行。分配后中断时可用 `inspect-checkpoint` 查到后继 ID，仍由 `status`、`cancel` 或
`resume` 检查和处理其状态。检查点过期或快照缺失退出 2，Docker 预检阻塞退出 4，运行锁
占用或控制证据异常退出 6。新运行执行时使用常规运行退出码。

默认检查点使用原始文件基线。原运行是否已停止及资源能否清理仍由原运行的观察决定。
当前入口支持显式脚本。

## 从中断时的当前工作区重新规划

```sh
harness --state-dir PATH resume RUN_ID --json
harness --state-dir PATH capture-recovery-workspace RUN_ID \
  --observation-hash OBSERVED_HASH --image ORIGINAL_IMAGE_ID --json
harness --state-dir PATH inspect-checkpoint RUN_ID --current-workspace --json
harness --state-dir PATH restart-checkpoint RUN_ID --current-workspace --checkpoint-hash HASH \
  --task "检查并继续处理当前文件" --script NEW_SCRIPT.json --image IMAGE_ID --json
```

捕获使用最近一次 `resume` 的 `observation_hash` 和原执行镜像。需要仍处于恢复状态的 Docker
Agent 运行、可核验的原始快照、已登记的本地任务卷以及通过严格预检的 Docker 环境。捕获前后
都检查卷归属和所有挂载容器，包括外部容器。活动挂载、尚未启动的旧工具容器、归属不明，或两次
检查间出现的容器与卷状态变化都会拒绝捕获。捕获使用单独的只读容器复制归档，随后移除该临时容器。

控制进程逐项校验归档路径、普通文件、文件大小和数据哈希，保存新的快照。快照保留允许的文件和
可执行位。生成目录会被排除，链接及不支持的文件类型会拒绝捕获。每个源运行只登记一份工作区
快照。命令中断后可通过 `inspect-checkpoint --current-workspace` 查证是否已成功。

重启时从归档导入新任务卷，使用显式脚本。原控制器的工具、审批、账本和 `UNKNOWN` 记录留在原
运行。原始与当前工作区快照共用一个后继运行名额。后续 `resume` 会更新观察和检查点哈希，可用
`inspect-checkpoint --current-workspace` 重新获取哈希。源工作卷之后丢失时仍可使用已捕获快照。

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
预检在 fixture 阶段拒绝，测试主体未运行。用例包含显式放弃和从当前工作区快照重启时仍只有一个标记的检查；
该用例的存在不构成 REC01 或完整 M2 验收通过。离线崩溃子进程也覆盖 resume → abandon →
重复 abandon，固定 fake 标记仍只写一次；不替代真实容器停止或启动 RPC 已协调的证明。
