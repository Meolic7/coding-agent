# 通用审批契约（M2 部分实现）

```sh
harness --state-dir PATH approvals RUN_ID --json
harness --state-dir PATH approve RUN_ID APPROVAL_ID --json
harness --state-dir PATH approve RUN_ID APPROVAL_ID --deny --json
harness --state-dir PATH continue RUN_ID --json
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

通用契约、工具阶段 API、生产 ASK 配置与 CLI 续接已通过离线替身验证，不执行目标代码。
默认工作区策略仍为 ALLOW/DENY；Docker 工作区指纹与 binder 已接入，真实 Docker 待验收。
真正 apply 与宿主基线重验待 M5。
本模块不读取宿主项目以计算基线；实际操作的可信调用者必须在执行前重新计算当前状态。

审批隶属于 operation，允许关联已完成的来源 run，不把来源 run 改回 WAITING_APPROVAL。
默认 CLI run 没有待审批记录。启用 ask_writes 后写操作先暂停；没有自动发现仓库审批或模型自授权限的路径。

## 工具阶段 API 暂停与继续

可信调用者可向 Gateway 注入 ToolApprovalBinder 和返回 ASK 的策略。binder 必须先确认
执行面静止，以 baseline_hash 绑定当前工作区文件，以 artifact_hash 绑定镜像/沙箱/执行范围，
返回规范化参数 hash 和当前策略。DockerApprovalBinder 已在 ask_writes 生产组装中接入；
没有 binder 的 ASK 明确拒绝，不当作批准。

网关只准备 PREPARED/ASK 意图，不创建待批准工具的执行实体。控制器原子保存 approval、
最终未决批次的消息/历史 hash、活动时间与连续失败计数，把 run 置为 WAITING_APPROVAL。
不为未执行动作伪造 tool result，不处理余下调用，也不向模型发送半个工具批次。
CLI 的状态退出映射为 8；approve 仍仅记录决定，不能调用模型替用户批准。

显式 `await application.continue_approval(run_id)` 才进入继续路径：持原 run 锁验证 checkpoint、
完整历史和未决顺序，拒绝 pending/过期/已消费批准及其他未确认执行。重新判定策略和范围，
当前 DENY 或用户拒绝只产生 denied 结果；参数/文件/镜像/策略变化使旧批准不能执行，
返回等待状态与 APPROVAL_RECHECK_REQUIRED，不延长批准期限。

批准消费、attempt 的 ALLOW 授权及审计在一个事务内提交，随后才准备执行实体，保存身份、
STARTED、执行和结果仍走统一网关。消费后发生中断不能把旧 attempt 自动重试；RUNNING/
RECOVERY_REQUIRED 仍须走协调与明确选择。结果提交前后失败都有一次性消费和原始意图证据。

只继续原批次未执行的后缀，之前已提交工具不重放，完成配对后才请求下一模型轮次。
model/tool/token 预算继续使用原持久计数/账本，已预留的待批工具不重复计数；活动时间跨
继续累计，人工等待不计入活动时间，连续失败计数也保留。模拟等待取消会按顺序补齐
未执行结果；Docker 取消继续遵循已有保守确认规则，不凭等待状态声称资源已经停止。

直接 API 调用者负责恢复同一可信执行面、配置和模型位置；CLI 按下述保存记录重组。
`harness resume` 仍只做协调、不执行待批动作。内存执行器或 fake transport 的重建验证
不等同真实 Docker/实时服务恢复验收。

## 生产 CLI 配置与续接

在显式可信配置中加入：

```toml
[policy]
profile = "ask_writes"
```

读取操作仍可直接执行；edit_file/run_command 要求审批，readonly 的 DENY 优先。
严格 Docker 预检及镜像 workspace-fingerprint=1 能力检查先于新 run、项目准备和模型凭据。
等待状态退出 8；approve/--deny 只记录决定。随后显式 continue 使用原 run，不创建新 session。

初始组装将公开的完整配置、原始预算、模型或脚本身份、实际镜像、策略/控制器/工具协议、
系统提示与工具定义 hash 写入 0600 的 run-setup.json，以 SQL 事件中的原始字节 hash 绑定。
仅保存模型环境变量名称与 endpoint hash，不保存 API key 或 endpoint 明文。不读取项目配置。
旧 run 没有可信 setup 时拒绝猜测，配置/协议/包版本不兼容时也不自动迁移续接契约。

continue 先读取 schema 3/4/5 的一致性只读 SQL 快照和受限控制文件。PENDING 时直接退出 8，
不探测 Docker 或读模型环境变量。默认不读取当前配置；显式 --config 必须与保存配置相同，
没有更换项目、镜像、脚本或预算的覆盖参数。批准或拒绝后先预检原实际镜像，再重组执行器。
实时模型从原变量重新解析，同一模型/endpoint/参数/价格身份必须一致；密钥可轮换，账本不重置。

持 run 锁再次核对原 checkpoint/轮次/计数、setup 和脚本，防止另一个控制器已推进后使用旧游标。
只恢复原卷，核对准备审计、原始快照清单及全部有界 hash blob，验证卷归属、空容器 inventory
与无未结模型预留。不会访问、解析或重新导入宿主原项目，原项目移走也可续接。发现已有导出、
清理、残留执行、卷丢失或损坏控制文件时保持暂停，不自动新建卷或停止未知资源。

重新捕获当前卷与执行范围指纹后，原网关消费一次性批准并执行未完成后缀。镜像引用在范围
hash 中规范化为实际 image ID，原 digest 别名与续接固定 SHA 不会造成虚假变化。
文件或元信息变化仍使原批准失效，返回等待；不要编辑审批记录绕过，应取消并新建任务。
过期/消费/状态或配置无效退出 2，环境阻塞 4，预算停止 5，控制器锁/执行面不确定 6。
CONTINUATION_BLOCKED 是 CLI 观察结果，不宣称数据库已被改成 RECOVERY_REQUIRED。

## Docker 审批范围指纹

DockerApprovalBinder 使用已准备的同一任务卷：捕获前后检查运行状态、取消、管理器中的
RPC/身份和整个 run 的容器 inventory；任何遗留容器都要求先协调，不自动停止/删除未知资源。
预检和 fingerprint v1 能力声明必须满足，镜像/卷准备审计须一致。固定 helper 以相同 UID、
断网、只读根文件系统、资源限制和只读任务卷执行，只返回版本/hash/计数，不回传文件内容。

指纹包含所有普通文件的字节 hash、相对路径、大小、权限、UID/GID、mtime/ctime，以及根和
空目录。拒绝链接、特殊文件、大小写/类型碰撞和超限；流式读取后复查整树的路径及元信息，
检测扫描期间变化。最多 200 MiB / 10,000 个枚举项，atime 不参与 hash，避免读取使自身失效。
权限或时间戳变化也会使旧批准失效，不只比较文本内容。

baseline_hash 绑定当前卷清单，artifact_hash 绑定 run/卷/实际镜像、沙箱配置、读写模式和
执行/指纹协议。新沙箱执行契约 docker-tools-v2 固定 volume-nocopy，避免默认镜像填充
改变空任务卷。初始化依赖受控 UID/GID=10001 的导入归档，空/非空卷真实验收单独保留。

helper 意图和身份先保存，完整/失败结果及 artifact 引用落库后才清理其停止资源；持久化失败
保留身份供协调。拒绝缺失/重复/错误版本、截断或状态矛盾的输出，已确认捕获失败为待批
工具保存 not_executed，既不消费批准也不再次请求模型。未知执行则保持恢复语义。

旧 worker protocol=1 镜像仍可用于普通运行/评分；只有声明 workspace-fingerprint=1 的
镜像才能进入此 binder。协议与离线测试不证明真实隔离，也不抵御有 Docker 管理权限的恶意
操作者；当前云端仍未通过资源预检，真实 CLI 续接和恢复验收待后续。

## 存储与验证

schema=2 新增 approvals 表，schema=1 自动在事务内升级，保留旧 session/run/message
数据与迁移历史。失败回滚，不留下部分表或版本；未知版本/不完整迁移链在写 schema 前拒绝。

25 个离线审批契约覆盖绑定替换、到期、一次性消费、跨 run、当前策略拒绝、审计回滚、
两个连接竞争与 CLI 决定后来源终态不变；4 个迁移用例覆盖升级、旧数据和失败回滚。
这些结果不代表完整 M2 或 M5 的宿主应用验收通过。
