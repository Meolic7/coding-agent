# 开发进度

更新：2026-11-18（UTC）。当前交付 `0.1.0a0`。

| 阶段 | implementation_status | verification_status |
| --- | --- | --- |
| M0 离线骨架 | COMPLETE | PASS：Linux/Python 3.12 离线验收、Windows 11 本机 Offline 五步与适用离线回归。见 [Windows 验收](WINDOWS.md) |
| M1 真实沙箱 | DockerRunner、worker、任务卷、脚本 CLI、监测、导出、变更审阅和镜像已实现 | Windows Docker Desktop 真实执行、冻结导出和资源清理通过。云端开发机仍缺资源限制 |
| M2 恢复与审批 | UNKNOWN、协调/取消、显式清理和放弃、工具 ASK、审批续接、检查点重启、结果补记、续接、导出恢复及本地 OTLP 追踪 | Windows 真实容器的审批续接、活动取消、Ctrl+C 后重新核对通过 |
| M3 模型与评测 | 实时入口/预算、local10、独立评分、登记及批次编排已实现 | 十题评分对照 30/30 符合预期。DeepSeek Flash 真实 API 首次作答 10/10 通过。历史版本固定镜像仍待验证。[实测结果](../README.md#deepseek-flash-十题实测) |
| M4 上下文与记忆 | 完整和近期视图、确定性证据压缩、结构化模型摘要、四类项目记忆及来源、失效和预算引用 | 离线 CTX01/CTX02、真实容器读取与证据压缩通过。模型质量与成本影响待测 |
| M5 Windows/apply | 回写、独立回滚、取消、恢复审查、未决决定与独立续写、保留版本清理及 Windows 验收脚本 | Windows Docker Desktop 同盘和跨盘均通过冲突检测、审批、CRLF 原件回滚、资源清理。Linux 宿主的 APP02 中断用例需独立运行 |

本机 Windows 离线回归 785 passed、878 skipped、33 deselected。断网 Linux 容器中运行离线
回归为 1635 passed、27 skipped、33 deselected。最终 wheel 的 Linux 取消、任务卷与客户端
定向回归另有 36 passed。两种平台目标的 mypy 均检查 130 个源文件，Ruff 检查和格式检查通过。
最终本机非付费 Docker 全套为 32 passed、1 skipped（Linux 宿主专用 APP02），耗时 17 分 20 秒。
执行镜像和十题评分夹具均显式选择本地固定版本。十题评分使用的 30 个任务卷已通过身份核对清理，评分记录可独立复查。
[十题版本及复验命令](EVALUATION.md#windows-docker-desktop-十题实测)

## 已实现

- 可安装 Python 单包、uv.lock、Typer/Rich CLI、严格配置/数据契约、ScriptedModel、完整流
  组装后调度、顺序工具网关、基础 ALLOW/DENY 策略、模型/工具/时间/重复失败预算。
- SQLite 会话/消息/attempt/usage/单调事件、原子提交、run 锁、执行身份、有界 artifacts。
  JSONL 为事件视图，SQLite 为事实来源；未知用量/费用保留 null。
- demo 仅使用内存字典及预设命令响应，明确 simulated。生产 run 仅组装 Docker 后端，
  不提供宿主执行路径或隐式替身。
- 当前字节快照、排除凭据/链接/特殊文件/嵌套仓库、hash blobs、确定性归档、受控导出、
  diff 与不完整枚举处理。任务执行期间原项目保留原样。Windows 提供原生安全快照读取路径。
- 固定非 root/断网/只读 rootfs/CPU/内存/PID/cap-drop 配置；create → 保存身份 → start →
  停止确认 → 提交结果 → 删除已停止容器。不确定状态保留证据，不自动重放。
- 镜像内 list/read/search/edit 与 argv 命令共享任务卷。Docker CLI 捕获、模型预览、磁盘、
  日志、单文件和归档有界。快照/导出在固定可信、可超时回收的独立进程中处理。
- `harness run --project ... --task ... --script ... --image ...`：显式有界 JSON 脚本，
  预检先于状态/项目准备，准备在 run 锁内完成；脚本 hash 和副本随 run 保存。
- 命令前后强制工作区监测，长命令轮询软限额。实际命令结果先提交，后置监测失败仍保留
  事实。步骤预算停止保存 diff；工作区超限时保存 incomplete 报告，不扩大枚举或推断删除。
- 完成前 finalizer 冻结 diff 和报告；COMPLETED / NOT_GRADED 不表示独立评分通过。

## 实际验证与可复现边界

环境见 [ENVIRONMENT](ENVIRONMENT.md)。本机 uv 命令使用
`UV_CACHE_DIR=/tmp/coding-harness-uv-cache` 避开只读默认缓存。

上一提交的离线套件：149 passed / 4 deselected，Ruff 与 mypy（38 源文件）通过；
wheel/sdist 构建和仓库外 wheel 演示通过。本轮脚本入口/监测增量最终验证
173 passed / 4 deselected，Linux 无 skip；Ruff 检查/格式、mypy（39 源文件）通过。

新增测试涵盖 CLI fake Docker 完整流、源文件保持原字节、脚本/状态目录拒绝、准备失败前
不请求模型、锁内准备、工作区前/后监测、长命令限额停止、预算后的冻结变更、超限后的
不完整报告。fake transport 不运行目标代码，不构成真实容器隔离证据。

F01/F04 agent_visible、公开测试和参考 patch 为 m1-draft-1；真实 Docker 套件单独选择。
本环境显式选择 Docker 测试在 setup 阶段失败：
MEMORY_LIMIT_UNAVAILABLE / PIDS_LIMIT_UNAVAILABLE / CPU_LIMIT_UNAVAILABLE，
pytest 退出 1，没有 Agent 任务进入执行。required preflight 退出 4。

执行镜像已在云端实际构建。基础 digest 由官方 registry 解析；Python 依赖带 hash 锁定。
云代理 CA 通过可选 BuildKit secret 提供，TLS 校验保持开启。构建结果、实际 image ID 和
wheel hash 见 [image-build.json](../docker/image-build.json)。
镜像准备成功不表示资源/隔离/取消验收通过，也不表示其他机器已经拥有该镜像。

附件规范与 docs/DEVELOPMENT_SPEC.md 的 SHA-256 相同；保留附件内容，不将其中的操作指令
当作用户额外授权。没有付费模型请求、推送、PR 或发布。

## 下一步

继续补齐 v0.1 的剩余验收。M1 在支持 cgroup 内存/CPU/PID 控制的环境补
真实 Docker F01/F04、超时、输出和隔离验收。云端仍可继续独立开发。

M3 的实时入口预算、独立 grader、十项夹具、来源绑定、本地登记/分配、脚本/显式实时批次、公开输入核对与只读报告已实现，后续补真实模型批次验收；
M4 模型摘要与其他记忆类型、M5 回写恢复、清理与 Windows 适配仍待实现。
Windows 离线 CI 仅已配置，完整 Windows/Docker Desktop 保持 NOT_RUN_PLATFORM。
数据库当前 schema=7，事务升级既有 schema=1/2/3/4/5/6；未知版本或缺失迁移链拒绝打开。

## 本轮安装包与入口复核

wheel/sdist 构建通过。wheel 安装到独立虚拟环境后，从仓库外运行 help、demo 和脚本加载均
通过；demo 为 COMPLETED / simulated。按新 wheel 重建执行镜像成功，实际 ID 已更新到
image-build.json，镜像 AVAILABLE / worker_protocol=1。

仓库外的已安装 CLI 使用该镜像和 F01 脚本运行：预期退出 4，准确列出三个资源 blocker，
没有创建控制状态，也没有修改原项目。这验证预检拒绝路径，不计为真实任务成功。

## M2：保守恢复的首轮实现

新增 UNKNOWN attempt、恢复观察契约、RecoveryCoordinator / DockerReconciler 和
`harness resume`。持同一 run 锁查询/核对/停止已有执行，恢复观察和 UNKNOWN 状态原子
提交。保留已提交结果与未决消息，禁止普通执行接口覆盖 UNKNOWN。创建后 ID 未落库的
窗口通过持久化 attempt 与确定性名称定位；恢复观察到的身份后续继续绑定。

新增 18 个离线恢复案例，包括固定可信测试进程在标记写入后、结果提交前 os._exit(91)，
随后 CLI 重开两次，标记仍只有一次。此用例的执行面是 fake，不是容器隔离证据。
完整离线套件 **191 passed / 5 deselected**；Ruff 与 mypy（41 源文件）通过。

真实 Docker REC01 已加入独立套件，使用容器内标记写入和真实控制进程退出；显式选择
该用例时在 fixture 预检处失败（pytest 退出 1），三个资源 blocker 不变，测试主体未执行。

resume 仅做保守协调，始终保留 RECOVERY_REQUIRED / REPLAN_REQUIRED，不自动继续模型、
重放命令、导出或删除证据。该轮尚未实现取消/审批、结果补记及从检查点创建新 run。
详见 [RECOVERY](RECOVERY.md)，不能将本轮结果记为完整 M2 验收通过。

本轮 wheel/sdist 与执行镜像重建通过，镜像 ID / wheel hash 已更新到构建记录。
独立安装 wheel 后，从仓库外对当前真实 Docker daemon 做一次“仅有持久化意图、实体/卷缺失”
的恢复检查：resume 退出 6、attempt=UNKNOWN、workspace=MISSING、观察=ABSENT，
trace JSONL 可解析且序号连续。此检查没有创建或启动执行容器，不等同于 REC01 通过。

## M2：通用审批契约与状态迁移

新增 ApprovalBinding / Approval、ApprovalService、持久化审批表，以及 approvals / approve
CLI。批准绑定 run、operation ID/类型、最终参数、候选 hash、基线、策略版本和有效期。
创建记录始终 PENDING；approve 只记录决定。消费按受控 operation 查找，不接受模型提供的
approval ID；完整绑定、当前 ASK 判定、有效期和一次性消费均需重新核对。

相同 operation 的重复请求幂等，不更换动作或延长有效期；不同候选需新 operation。
决定与消费均绑定审计事件并原子提交。审批对象可关联已完成来源 run，不改变其终态。
新增 SQL schema=2；升级失败不留下部分表或版本记录，旧会话/run JSON 保留。

新增 25 个审批契约、4 个迁移用例；完整离线套件 **220 passed / 5 deselected**。
Ruff 与 mypy（42 源文件）通过。两个独立连接竞争同一批准时只有一个消费成功。

通用非交互 ASK 返回 WAITING_APPROVAL；默认工作区策略仍为 ALLOW/DENY，
生产 run 的工具批次挂起/恢复及专用等待退出码尚未接入。该轮尚无宿主 apply 或取消实现，
不能将通用审批契约通过记为完整 M2/M5 通过。详见 [APPROVALS](APPROVALS.md)。

本轮 wheel/sdist 与执行镜像重建通过。已安装 wheel 在仓库外验证旧 schema 1 的合成来源
数据 → CLI 查询触发升级 → 请求/批准 → 一次性消费 → 重复消费拒绝；迁移历史为 [1,2]，
来源终态与数据不变，没有执行项目操作。image-build.json 已同步新 image ID 与 wheel hash。

## M2：取消请求与当前控制器协调

新增 cancel CLI、持久化 cancel_requested / cleanup_status、CANCELLED 状态、独立异步取消
监测和 CancellationCoordinator。取消请求不依赖 run 锁；只有持锁控制者能停止/确认执行。
模型与工具开始意图在事务中拒绝先到的取消，未调度批次写 NOT_EXECUTED，完成提交也检查取消。

创建/导入中的 RPC 先协调结果，确认前不再启动工具。命令采用短宽限 stop、必要时 kill，
等待 start/attach 请求结束并核对状态；工作区最终 inventory 中的未知实体也阻止确认。
已确认取消返回 130，活动控制器待处理返回 6；创建/启动/导入结果不明时保持恢复状态。
取消与清理分开：保留任务卷、已提交结果、输出与状态，不自动导出或删除证据。

新增 27 个取消契约、2 个停止边界案例；完整离线 **249 passed / 6 deselected**，
Ruff / mypy（43 源文件）通过。覆盖模型等待、批次配对、独立连接/锁、创建与启动窗口、
延迟启动、丢失导入回复、完成竞争、未知实体和原子回滚；fake 不证明真实容器隔离。
旧 schema 1 JSON 缺少新字段时可读取，迁移不改写旧行；SQL 继续为 schema 2。

真实 CAN01 CLI 取消/停止后标记不再增长的用例已加入。显式选择时在 fixture 预检阶段退出 1，
三个资源 blocker 不变，测试主体未运行。真实 CAN02、强杀/取消平台验收和完整 M2 仍待完成。
详见 [CANCELLATION](CANCELLATION.md)。

CLI run/demo/resume/cancel 的未确认 KeyboardInterrupt 返回 CONTROLLER_INTERRUPTED / 退出 6，
携带已知 run_id，不让 CLI 的默认中断退出码冒充已确认取消。四个出口有离线注入验证，
真实 Ctrl+C / Windows 平台验收仍单列。

已安装 wheel 在仓库外验证：缺少取消字段的 schema 1 合成记录升级后，未启动任务在不可用
daemon 配置下两次 cancel 均退出 130、请求事件只一次；仅有旧执行意图的记录通过真实 daemon
缺失资源查询返回 6 / RECOVERY_REQUIRED / UNKNOWN，没有启动项目操作。镜像与 wheel 同步重建。
最终 wheel 的仓库外中断注入也返回 6 / STOP_NOT_CONFIRMED，保留已知 run_id，没有项目执行。

## M3：OpenAI 兼容协议库

新增显式模型配置/环境引用解析、HTTPS（或明确 loopback HTTP）、Bearer 凭据封装、
Chat Completions 文本/函数工具流适配器。声明模型上下文、输出字段和工具能力，不猜模型、
不自动探测、不重试/跳转/切换服务。凭据不进入请求消息、配置摘要或事件。

SSE 按字节分段并有行/帧/总量/事件/可见输出上限，等待 [DONE] 后才交付完整工具调用，
支持名称与参数分段、CR/LF、UTF-8、usage 尾块及 cached 输入子集。异常响应与重定向不回显
供应商原文。中断、取消、超时或无效调用前已收到的用量保留，缺失保持 null，不假设免费。
核心仍只依赖契约；取消保留原 CancelledError 类型，避免改变 asyncio.timeout 的预算分类。

新增 73 个配置/SSE/协议案例，包括实际 loopback HTTP 服务；完整离线实测
**322 passed / 6 deselected**，Linux 无 skip；Ruff 检查/格式与 mypy（46 源文件）通过。
Mock/loopback 不是模型能力或任务评分成绩。
HTTPX 0.28.1 与新增依赖已由实际 uv 解析锁定，总锁定 32 个包。

实时 CLI 仍为 DISABLED_PENDING_BUDGET_GUARD；库调用未提供金额上限保证，不能直接当作
已具备 token/费用护栏的生产运行入口。未发出真实服务或付费模型请求，也未运行 grader。
接续先做预算保留/结算和实时组装，再做十项夹具与独立 grader；详见 [MODELS](MODELS.md)。

wheel/sdist 与带新依赖的执行镜像重建成功，依赖由哈希锁文件安装。独立 wheel 环境从仓库外
加载模型示例配置，连接实际 loopback HTTP 服务，完成 SSE/usage/输出字段检查；
input=10/output=2 为合成服务报告，cost=null、external_api_requests=0，没有项目执行。
docker/image-build.json 已记录新 image ID、wheel 与 requirements hash；附件原文保持不变。

## M3：持久化模型预算与实时入口

新增显式 max_total_tokens、可选十进制 max_cost_usd，以及按模型 ID / 来源 / UTC 有效期绑定
的价格配置。每次请求按完整声明输入窗口和最大输出预留 token/费用，预留与开始事件原子提交；
完整服务用量后结算，未知、估算、失败和中断保留至少原预留。缓存输入作为输入子集计价，
无缓存计数且配置折扣价时不释放未知费用。更大的已知消耗仍被记账，工具开始前再次查预算。

SQLite schema 3 模型账本保存公开配置/价格版本、prompt hash、预留与结算，1/2 升级失败回滚，
旧 JSON 不改写。两个独立连接竞争同一剩余额度仅一个成功；进程退出或数据库重开不释放未知预留。
usage 区分精确 cost_usd / configured_price 与实际预算占用，浮点 cost 仅用于兼容展示。

run 省略 --script 时才使用显式模型配置；仍先做严格 Docker 预检，再解析模型引用与预算，
最后创建状态/工作区。传入 --script 不解析实时凭据，也没有自动服务切换、重试或付费试跑。
公开 model-profile.json 不包含端点明文与 API Key，status / summary 可查询用量和账本。

新增 40 个预算/实时 CLI/迁移/金额配置验证，完整离线实测 **362 passed / 6 deselected**，
Ruff 检查/格式、mypy（48 源文件）通过。CLI 合成 HTTPX + fake Docker 完成读/改/命令/最终
diff 串联，验证原项目不变；覆盖不足额度不 dispatch、原子回滚、重启/并发和取消后保留预留。
这些不等同于真实 Docker 或模型任务成绩。

当前容量按操作者声明处理，无自动 tokenizer/上下文压缩。计价仅覆盖所配置 token 单价，
不代表服务账单或额外工具费用。真实模型与十题独立 grader 未运行；当前云端的三个 Docker
资源限制 blocker 仍然存在，M2 后续协调/ASK 衔接及 M4/M5 尚未完成。

云端执行器更新曾中断连接，恢复后已核对工作区改动仍在、镜像构建已完成，未重复构建。
独立安装 wheel 在仓库外使用真实 loopback HTTP 完成一轮合成响应：
schema=[1,2,3]、input=10/output=2/cached=3、配置计价 USD 0.000025、账本 SETTLED，
verification=SIMULATED_NOT_GRADED；没有外部 API 请求或项目代码执行。
安装后 CLI 使用当前真实 daemon 和新镜像确认预检返回 4，状态目录未创建，模型环境值未提供。

## M3：独立评分候选校验与冻结重建

新增 GradingPolicy / CandidateReview、候选字节校验与确定性归档。输入来自独立原始 snapshot、
冻结 ChangeSet 和显式可信策略目录，校验 schema/身份/完整性、每个原始与新 blob、
创建/更新/删除语义、逐文件允许范围、冲突与体积。删除/替换的原始文件也重新核对。
测试、评分文件和启动/pytest 配置默认不能修改，即使误列入策略也拒绝。

新增 eval inspect-candidate，只读取产物，不连接模型/执行容器、不写项目或状态；
成功输出 VALIDATED_NOT_GRADED。原始/新字节在校验后冻结，源 blob 变化不会改变评分输入。
安全读取用目录描述符逐层拒绝链接、硬链接和特殊文件，JSON 重复字段等拒绝；Windows 不回退。

新增 45 个候选边界/重建/归档/CLI 案例，完整离线 **407 passed / 6 deselected**，
Ruff 检查/格式及 mypy（52 源文件）通过。未执行目标项目代码。
评分容器、可信测试注入/结果解析、local10 完整 fixture 与原始/参考验证仍未实现或运行；
该轮仅为 grader 准备层，不能记为独立评分通过。详见 [EVALUATION](EVALUATION.md)。

wheel/sdist 和执行镜像重建通过。独立安装 wheel 后，从仓库外对惰性合成源码字节创建
原始快照与冻结导出：inspect-candidate 返回 VALIDATED_NOT_GRADED；篡改候选 blob 后
返回 2 / CANDIDATE_BLOB_MISMATCH。原始字节不变，没有 import 或执行源码、模型或 Docker 任务。
image-build.json 已同步新镜像及 wheel hash；附件原文 hash 保持不变。

## M3：local10 十题开发集与静态清单检查

新增独立 evals/local10，涵盖分页、Unicode 解析、无效输入、跨文件契约、新筛选参数、
CLI 退出/通道、配置优先级、异常资源释放、缓存失效和去重重构。每题有可见源码/需求/公开测试、
可信 grader、参考源码/patch、hash 清单、逐文件编辑范围、真实构建 image ID、预算与目标/回归引用。
F10 额外有独立 AST 结构检查。所有题目标记 DEVELOPMENT_REVIEWED，无未见保留集声明。

新增 FixtureManifest、受限源文件读取、inspect-fixtures CLI，检查 ID、schema、实际文件清单、
字节、语法、测试引用、参考 patch/source 一致性，并分别重建原始/参考候选输入。
源码/评分代码只作字节与 AST 处理，不 import 或执行。静态检查返回 STRUCTURE_VALID_NOT_EXECUTED，
不代表原始失败、参考通过、回归稳定或空补丁失败已经实测。相关 Docker 验证仍待接入。

新增 17 个清单契约，包括篡改、占位镜像、错误引用、未列出文件、链接与“不执行顶层代码”；
完整离线 **424 passed / 6 deselected**，Ruff / 格式 / mypy（53 源文件）通过。
例题与参考均未在宿主机或容器中执行，没有真实模型任务成绩或新增 API 费用。

wheel/sdist 和执行镜像重建通过。仓库外独立 wheel CLI 读取显式 local10 目录，返回十题
STRUCTURE_VALID_NOT_EXECUTED；sdist 核对包含全部 76 个 fixture/说明文件。
版本化 fixture 数据使用 Git LF 属性并排除自动格式化；固定数据镜像保持其声明版本，
本轮控制/执行包镜像另在 image-build.json 记录，不静默改写 fixture 身份。

## M3：Docker 评分后端、JUnit 与夹具运行入口

新增 DockerGrader、GradingResult/TestObservation、严格 JUnit 解析、FixtureValidation，
以及 eval validate-fixtures。每题原始/参考/空候选各新建 run/session/任务卷，不使用模型；
在私有临时输入重建冻结字节并注入可信 grader，经同一 Gateway、监测和 Docker 约束运行固定 pytest。
原始 fixture 不改写，参考目录/patch 不挂入评分进程。run.purpose 默认 agent，评分标为 grader，
新 JSON 字段兼容旧记录，SQL 继续 schema 3。

报告解析逐测试匹配 node ID，结合实际退出状态，拒绝缺失/重复/未知/跳过/收集错误、DTD/entity、
计数矛盾与不完整证据；评分文件修改返回无效候选。原始与空候选必须目标全失败/回归全通过，
参考全部通过才验证夹具。报告先准备 artifact，再提交 SQL，失败提交不返回 PASSED。
保留超时/未知/取消边界；基础设施或取消停止后续调度，并列明原计划与未运行项。

新增 45 个离线报告/评分/组合/CLI 用例，完整 **469 passed / 7 deselected**，
Ruff / 格式 / mypy（56 源文件）通过。使用 fake Docker、合成 XML 和合成验证后端，
未在宿主机执行 fixture，也不是真实评分或模型成绩。

真实 CLI validate-fixtures 实测退出 4 / BLOCKED_ENVIRONMENT / graded_jobs=0，状态目录未创建，
三个内存/CPU/PID blocker 不变。新增真实 local10 30-job 验收用例；显式选择时预检退出 1，
评分主体未执行，没有把七个 Docker deselected 当通过。真实模型、Windows 和 coding eval
trial/Agent 候选评分衔接尚待接续。详情见 [EVALUATION](EVALUATION.md)。

wheel/sdist 与执行镜像重建通过，image-build.json 已同步实际 ID 和 wheel hash。
仓库外独立 wheel 验证新命令与合成 JUnit 解析；实际 daemon 预检仍退出 4、graded_jobs=0，
状态目录未创建，没有执行 fixture 或请求外部模型。附件原文 hash 未变。

## M3：Agent 冻结候选与独立评分衔接

新增 CandidateSource、来源证据校验和 eval grade-candidate。只接受已确认终态的 Docker
Agent 来源及完整冻结导出；候选权限来自可信 fixture，并与 SQLite 的唯一准备/导出事件
核对 snapshot、基线、ChangeSet 和完整性。评分前再次绑定证据，不改变来源终态/消息/用量/事件。
失败和预算停止但完整冻结的候选可评分，恢复中、取消、模拟或评分 run 被拒绝。

摘要记录来源 model/task/budget/策略、provider、源镜像、停止类别、步骤和审计 hash；
ScriptedModel/unknown 明确标记，live profile hash 矛盾或多条配置记录拒绝。
来源 usage 原样保留，评分模型请求单列 0，不伪造未知费用或真实模型成绩。

新增 20 个来源/CLI/后端边界用例，完整离线 **489 passed / 8 deselected**，
Ruff / 格式 / mypy（57 源文件）通过。数据源、评分与容器均为合成或 fake，
未执行 fixture 源码、真实模型或真实容器评分；coding eval trial 编排与真实运行验收仍待接续。

新增真实 ScriptedModel 工具编辑 → 冻结 → 来源绑定 → 新卷评分的端到端验收用例；
显式选择时在预检处退出 1，三个资源 blocker 不变，工具/评分主体未执行。
wheel/sdist 与执行镜像重建通过。独立安装 wheel 从仓库外读取合成来源和冻结文件，
来源绑定通过，实际 daemon 预检退出 4、graded_jobs=0，未创建评分 run，来源状态/事件保持不变。
合成来源标记 unknown，不作为真实 Agent 或模型成绩；没有项目源码执行或外部模型请求。

## M4：完整/近期上下文视图与保护边界

新增显式 ContextConfig、完整消息组校验和 BoundedHistoryContext，提供 none/recent_only
两种基线。默认未配置 context 时保持完整历史路径；选择近期视图时保留全部用户约束和至少
最近完整轮次，工具批次与全部结果不拆开，保留顺序/角色。先校验完整历史，旧未决或损坏组
不能靠截断隐藏；任务缺失、跨 run、重复/乱序配对转入恢复状态，不请求模型。

估算包含可信 prompt、固定工具定义、所选消息和 framing 余量；以 UTF-8 JSON 字节标记
estimated，不冒充供应商 tokenizer 或账单。实时窗口预留输出及下一工具结果，最小视图超限
在请求前以 CONTEXT_BUDGET_EXCEEDED 停止。SQLite 原始消息不改写，只追加带版本、来源
hash/范围、保留 ID、配置/信封 hash、估算/阈值的视图事件。上下文等待进入可取消的 model 阶段。

新增 23 个视图/配对/保护预算/取消用例，完整离线 **512 passed / 8 deselected**，
Ruff / 格式 / mypy（59 源文件）通过。内存演示在保留完整 8 条消息的同时，可将最后模型
请求视图缩至用户任务加最近工具轮次 3 条；这仅证明选择机制，不代表真实解题质量/费用改善。
结构化模型摘要、CompactionRecord 与项目记忆尚未实现，没有额外模型请求。
示例与边界见 [CONTEXT](CONTEXT.md)。

wheel/sdist 与执行镜像重建通过。独立安装 wheel 后，在仓库外以 ScriptedModel/内存文件
验证近期视图，结果 SIMULATED_NOT_GRADED：完整消息 8 条、最后请求 3 条，视图事件四次，
最后丢弃早期消息 4 条。没有目标代码执行、模型 API 请求或真实质量/成本成绩。
image-build.json 已记录新镜像与 wheel hash，附件原文保持不变。

## M4：有来源的命令记忆与文件失效管理

新增 observed_test_command 契约、确定性准入、项目作用域与 memory CLI 的登记/查看/检查/
禁用/删除。来源必须是已完成 Docker Agent 的成功 pytest attempt，核对动作/策略/执行
身份与唯一有序的准备/执行/导出事件，后续修改工具使该 attempt 无法绑定最终源码。
完整 snapshot/changes 的原始和新 blob、增删改语义、清单 hash/碰撞/限额重新检查。
不保存输出、源码内容、凭据或 grader/reference/隐藏测试信息，不自动执行或注入模型。

记忆从 UNCHECKED 开始；显式 check 对安全导入范围内的全部文件 hash/大小/可执行位比较，
产生 MATCHING/POSSIBLY_STALE；无法完整读取时标 UNKNOWN，撤销旧匹配观察并退出 6。
禁用状态与文件有效性独立，重复登记不启用/覆盖旧项。删除保留最小审计和原始来源执行。
SQL schema 4 的变更和事件原子提交，schema 1/2/3 事务迁移不改写旧 JSON。

新增 36 项离线验证，完整 **548 passed / 8 deselected**；Ruff、格式和 mypy（63 源文件）
通过，Linux 无 skip。覆盖跨项目读写拒绝、重复登记/禁用、文件新增/删除/修改/模式变化、
未知扫描、来源篡改、重算 hash 的替换导出、CLI 退出码、迁移和事件失败回滚。
这些执行证据为明确的合成记录，没有宿主运行项目代码或真实容器测试。

wheel/sdist 与执行镜像重建通过；安装 wheel 后，从仓库外验证完整 CLI 生命周期：
UNCHECKED → MATCHING → POSSIBLY_STALE → disabled → deleted，schema=[1,2,3,4]，
模型请求和目标代码执行均为 0；结果明确为 SYNTHETIC_EVIDENCE_NOT_DOCKER_ACCEPTANCE。
实际 daemon 预检再次退出 4，内存/PID/CPU 三项限制仍不可用；镜像 AVAILABLE/protocol=1，
新的 image ID/wheel hash 见 image-build.json。真实 Docker/Windows/付费模型均未运行。

详见 [MEMORY](MEMORY.md)。M4 仍为部分实现：构建/结构/约束/失败经验记忆、预算内检索与
结构化模型摘要待补齐；M3 trial 编排/汇总、工具 ASK/恢复决策及 M5 仍待后续开发。

## M3：声明计划的只读试验汇总

新增 EvaluationPlan/TrialSlot/Report 与 eval report，保留每个声明的 task/version/variant/
repetition 和 Agent/grader 绑定。ID、重复项和 run 重用拒绝；fixture/模型/预算/任务/策略/
Agent 镜像逐项匹配。评分需绑定完整冻结来源、独立 session、可信 fixture/镜像/清单、零
模型评分调用和完整测试/退出结果，取消或恢复中的旧 PASSED 内容不能计为通过。

所有声明项留在分母，输出端到端计数、逐题/variant/provider 分组和失败类别；缺失与未评分
不被丢弃。COMPLETED 但测试失败和评分基础设施/证据问题分开统计，不解析任意完成叙述。
读取 schema 3/4 一致性只读快照，不自动迁移，缺状态也不创建目录，不检查 Docker 或读模型凭据。

完整/失败/部分 usage 都保留；缓存 token 不重复加到输入。精确配置价 Decimal 累计已知部分，
旧浮点/无价格来源不补价。启动事件和预留账本覆盖未结算模型调用，未知/缺失或账本不完整
保持 token/cost total=null，不把预算保留额当消费。Agent 事件时长标 estimated，评分时长
保留独立记录。外部 commit/prompt/参数和事前计划无法独立证明，明确输出
EXTERNAL_DECLARATION_NOT_ATTESTED；自动 registry/trial 调度仍待实现。

新增 36 项验证，完整离线 **584 passed / 8 deselected**，Linux 无 skip；Ruff、格式与
mypy（65 源文件）通过。覆盖固定分母、计划和来源替换、失败费用、部分/未知账本、精确金额、
缓存子集、伪造/未提交评分、缺失状态、schema 3 不迁移和只读 SQL 写入拒绝。

wheel/sdist 与执行镜像重建通过。仓库外的已安装 CLI 汇总两项合成计划：一项合成 PASSED、
一项 NOT_RUN，费用 total=null、状态行未改变、报告请求模型/运行目标代码均为 0；结果标
SYNTHETIC_EVIDENCE_NOT_MODEL_OR_DOCKER_SCORE，不能当成真实模型或 Docker 成绩。
实际 daemon 预检仍退出 4，内存/PID/CPU 限制缺失；新 image ID/wheel hash 已记录，
未执行真实 Docker/Windows/付费模型。详见 [REPORTING](REPORTING.md) 与未绑定的示例计划。

## M2：工具 ASK 的持久化暂停与显式应用 API 继续

新增 WAITING_APPROVAL、版本化工具 checkpoint、可信 ToolApprovalBinder 契约与
Application.continue_approval。ASK 仅准备未启动意图，控制器将批准记录、历史/批次 hash、
活动时间和失败计数与等待状态原子保存，余下调用保持未执行，不给模型伪造等待结果。
继续时持原 run 锁，验证完整前缀和最后未决后缀，重判策略并重验文件/执行范围；拒绝、
过期、跨范围或已消费记录不能执行。授权消费与 attempt 的 ALLOW 意图原子提交，随后才
按原网关准备、STARTED、执行和提交结果。消费后中断保留恢复路径，不自动重试旧意图。

已完成工具不重放，未决批次完成配对后才进入下一模型轮次。原模型/工具/token 预算和
连续失败计数不重置，预留的待批工具不重复计数；人工等待不计入累计的单调活动时间。
模拟等待/复核中取消按原顺序保存未执行结果。JSON 新字段兼容旧记录，SQL 仍为 schema 4；
生产默认策略仍为 ALLOW/DENY，未自动启用审批。

新增 28 项离线验证，完整 **612 passed / 8 deselected**；Ruff、格式和 mypy（66 源文件）
通过，Linux 无 skip。覆盖跨控制器重建、已完成前缀不重放、多次 ASK、当前策略/参数/历史/
文件/沙箱变化、拒绝/过期、预算和失败计数保留、取消顺序、两连接竞争、审计回滚、批准消费
后准备不确定与执行后结果提交失败。既有审批/上下文/取消回归也通过。

wheel/sdist 与执行镜像重建通过。独立安装 wheel，在仓库外验证：内存工具暂停，CLI approve
只记录决定，关闭原控制状态连接后显式重建执行器/剩余脚本，通过应用 API 完成原批次；
脚本轮次总计 2、内存工具执行 3 次，已完成前缀未重放，真实模型请求/目标代码执行均为 0。
结果明确为 SIMULATED_NOT_DOCKER_OR_LIVE_RECOVERY。记忆和评测报告的仓库外安装验证
继续通过，新 image ID/wheel hash 已记录；真实 Docker 预检仍退出 4，三个资源 blocker 不变。

本阶段不提供生产工具 ASK 配置或 CLI 自动继续：真实卷静止确认、内容/执行范围指纹与可信
Docker/模型重组待后续接入，真实 Docker/Windows/live 恢复均 NOT_RUN。现有 harness resume
仍只协调、不执行动作；API 重建测试不替代这些未实现或未运行项。详见 [APPROVALS](APPROVALS.md)。

## M2：Docker 审批范围指纹与只读捕获

新增受限镜像内 fingerprint v1、WorkspaceFingerprint/FingerprintLimits、
DockerWorkspace.capture_fingerprint 与 DockerApprovalBinder。整个当前任务卷的文件字节
hash、目录/空目录、权限/UID/GID/mtime/ctime 纳入清单，atime 排除；有界描述符读取后再
核对整树路径/元信息，拒绝链接、特殊文件、碰撞、超限或读取中变化。仅回传版本/hash/计数，
不执行/导入目标代码，也不回传文件内容。生产控制器只经 Docker helper 捕获，不提供宿主回退。

捕获前后必须确认当前 run、卷归属、准备镜像和管理器一致，拒绝未结 RPC、不确定标记和
任何遗留容器。严格预检及单独的 workspace-fingerprint=1 能力声明先于 helper 创建，旧
worker protocol=1 镜像仍可运行普通工具/评分，不被默默当成支持指纹。只读 helper 意图和
身份先保存，结果/失败元信息落库后清理；新 helper 意图可由现有协调器定位，未知执行不重放。
已确认捕获失败会记录待批调用未执行，不消费批准或请求下一模型轮次。

scope hash 另绑定 run/卷、实际镜像、沙箱配置、读写模式与协议。固定挂载增加
volume-nocopy，执行契约为 docker-tools-v2，防止镜像默认填充空卷；初始化 UID/GID 来自
明确的受控导入归档。空卷/非空卷的实际权限和重复指纹稳定性有独立 Docker 验收项。

新增 53 项离线验证，完整 **665 passed / 10 deselected**，Linux 无 skip；Ruff、格式与
mypy（68 源文件）通过。覆盖内容/目录/权限/时间变动、类型/大小写/链接/竞态/限额、旧
镜像兼容、前后容器及配置变化、输出完整性/版本、审计失败保留身份、新 helper 恢复与
原批次结果配对。新增两项真实 Docker 用例，默认不选；显式选择后退出 1，两项都在预检处
因内存/PID/CPU 三项限制缺失而失败，尚未进入卷导入或指纹执行，不记为通过。

wheel/sdist 与执行镜像重建通过。实际镜像能力标签经 daemon 检查为 fingerprint=1，
required preflight 仍退出 4。仓库外已安装 wheel 以可信字节检查器验证重复指纹、变更失效和
字节限额，宿主 worker 主入口明确退出 4；结果 TRUSTED_BYTE_INSPECTION_NOT_DOCKER_ACCEPTANCE，
目标代码执行/模型请求为 0。新 image ID/wheel hash 已记录，附件原文保持不变。

生产 ASK 配置、持久化组装信息与 CLI 安全续接仍待接入；真实 Docker/Windows/live 继续
保持待验证。只读指纹假定可信控制面及 Docker 管理权限，不宣称抵御恶意 daemon/管理员。

## M2：显式写审批配置与生产 CLI 续接

新增可信配置 policy.profile=ask_writes，读取仍 ALLOW，写入/命令先 ASK，readonly DENY
优先。默认 workspace 策略不变。严格资源预检与 fingerprint 能力检查先于新 run/模型凭据。
初始 run 保存 0600 run-setup.json，原始字节 hash 以 SQL 事件绑定；只包含公开配置、预算、
脚本/模型身份、实际镜像和控制器/工具/提示协议，不保存 key 或 endpoint 明文。

harness continue RUN_ID 明确复用原 run。先读取一致性只读快照，待决定时直接退出 8，
不探测 Docker/凭据；批准或拒绝后预检同一实际镜像，再按保存配置重组。默认不读当前配置，
显式配置必须相同，不允许更换任务/项目/脚本/镜像或增加预算。实时模型重新解析原环境引用，
模型/endpoint/参数/价格身份必须一致；API key 可轮换，既有用量与费用账本保留。

在原 run 锁内复核 checkpoint/脚本游标/setup/计数，拒绝其他控制器已经推进的旧实例。
只重开既有任务卷，验证原始快照全部有界 blobs、准备审计、卷标签、空容器 inventory 和无
未结模型预留；不访问/解析/重新导入宿主原项目。损坏/缺失卷、已有导出或未知执行保持暂停。
实际 image ID 统一进入执行范围 hash，避免 digest 别名与续接固定 SHA 产生虚假不匹配。
网关再验当前卷指纹、原子消费批准并执行未完成后缀，已完成前缀不重放，原预算/失败计数不重置。
resume 仍只协调 UNKNOWN；CLI 观察失败不凭空声称数据库已进入 RECOVERY_REQUIRED。

新增 **28 项**离线验证；完整 **693 passed / 11 deselected**，Linux 无 skip。Ruff 检查/格式
与 mypy（69 源文件）通过。覆盖多次暂停、拒绝、不重导入已删除宿主项目、预算保留、模型/
端点变化、未结账本、配置覆盖、setup/脚本/快照/blob/链接损坏、卷丢失、残留容器、已有导出、
指纹漂移、过期、锁竞争与旧游标。HTTP 用 httpx.MockTransport 合成回复，无真实 API 请求。

wheel/sdist 构建和执行镜像重建通过。从 /tmp 使用独立安装 wheel 的 Python 执行这 28 项
契约，全部通过；确认包来自 site-packages，测试仅借用仓库的 fake Docker transport。
它验证安装后 CLI/重新组装，不构成真实 Docker 或模型服务成绩。新 image ID、wheel/锁定依赖
hash 已核对并记录在 image-build.json，开发规范原文未改动。

新增真实 CLI Docker 续接验收项，显式选中后 **1 failed at preflight**，退出 1；在创建项目/
控制状态或调用 worker 前即遇到内存/PID/CPU 限制缺失。已安装 CLI 的实际 doctor 退出 4，
新镜像 AVAILABLE、worker protocol=1、fingerprint=1。真实 Docker 续接、Windows 和付费模型
保持 NOT_RUN，未推送 GitHub。详见 [APPROVALS](APPROVALS.md) 和显式配置示例。

## M3：固定本地计划与原子分配独立试验

新增 RegisteredPlan/TrialReference/TrialBinding、本地 TrialRegistry 与 eval register/trials。
登记前校验可信 fixture 字节/清单和原始文件版本，拒绝已绑定旧 run 的计划；记录的分母不能
缩减或修改。同 ID/同内容重复登记返回原记录和原时间，注册时间由存储事务内控制器生成。
完整 expected_config_revision 成为登记必填项，避免实时模型 profile 漏掉上下文或沙箱配置。
外部历史报告继续兼容没有该字段的旧计划，不将其追认成事前登记。

run 和 eval grade-candidate 新增成对的 --registered-plan/--trial-id。在原单包、统一网关与
Docker 边界内，核对模型、完整配置、预算、任务、策略和实际镜像后，原子创建新 session/run/
初始 user 消息、一次性绑定及双侧审计。每个角色只分配一次，两连接争抢只有一个成功；
已有成功或失败 run 不能被绑定/替换。导入文件清单不匹配登记基线时，在请求模型前停止。
重复试验不继承上一候选/对话/评分反馈；grader 绑定精确来源与 fixture，另用独立会话/卷。
人工审批 continue 沿用原 run 与账本，不重新分配槽位或扩大预算。

登记报告 --registered-plan 在同一一致性只读 SQL 快照中读取固定计划、全体分配和运行证据，
核对登记/分配事件、run 起始审计、顺序/时间和身份，不提供外部文件覆盖受控记录的路径。
未运行、准备失败、未评分和错误都保留在分母；原始登记 hash 与含绑定的报告计划 hash 分列。
REGISTERED_IN_LOCAL_STATE 仅表示本地协议，Git commit、prompt 模板和全局参数声明仍为
EXTERNAL_DECLARATION_NOT_ATTESTED，不证明全部外部试验都已登记，也不宣称抵御恶意管理员。

SQL **schema 5** 新增计划/绑定/登记事件表，现有 1–4 事务升级，旧 JSON 不改写；失败迁移
及登记/分配/审计写入失败完整回滚。查询和登记报告不自动升级，外部报告只读兼容 schema 3/4/5。
自动批量 trial 编排、不可变构建源码证明及真实模型成绩仍待后续，未引入任何隐式付费评测。

新增 **29 项**离线验证；完整 **722 passed / 12 deselected**，Linux 无 skip。Ruff/格式与
mypy（72 源文件）通过。覆盖配置/任务/镜像/预算漂移、完整配置固定、分母不变、时钟回退、
双连接竞争、登记和 run 审计回滚、损坏/替换/缺失绑定、只读 CLI、旧 schema 升级失败、
重复试验的独立会话/原始字节、基线失配前阻断模型，以及真实组装器配合 fake Docker/XML 的
来源→新 grader→登记报告链。此链为合成执行证据，不是容器或模型成绩。

wheel/sdist 与执行镜像重建通过；从 /tmp 确认独立环境加载 site-packages 后运行新增 29 项，
全部通过，测试仅借用仓库的 fake transport。新 image ID 和 wheel/锁定依赖 hash 已核对并
记录到 image-build.json，附件开发规范 SHA-256 不变。新增真实 Docker 重复试验用例，显式
选择 **1 failed at preflight**，退出 1，尚未创建控制状态或分配试验；已安装 CLI 实际 doctor
退出 4，仍缺内存/PID/CPU 限制。真实 Docker/Windows/付费模型保持 NOT_RUN，未推送 GitHub。
使用方式及可信范围见 [TRIALS](TRIALS.md)。

## M3：显式脚本批次、独立评分与保守续调度

新增有界 ScriptedBatch/ScriptedTrialInput、inspect-batch/run-scripted 和顺序批次控制器。
输入必须覆盖原登记全部槽位，先整体匹配配置/脚本/任务/预算/策略及原始 fixture 清单，再
检查全部 Agent/grader 沙箱和实际镜像；任一预检阻塞都在分配第一个运行前返回。
输入读取拒绝链接、重复 JSON 字段、未知 provider/版本、超限或固定值变化；检查入口完全
只读，不访问 Docker 或模型环境引用。执行入口只使用 ScriptedModel，不转为实时模型。

持按 plan ID 生成的批次锁再次核对登记和绑定，原组装器/统一网关仍负责新 run 的独立
session/任务卷、基线、预算和导出；独立 grader 另建会话/卷。新 Agent 记录批次 manifest
与登记 record hash，输出本次分配的明确 IDs。来源 run 锁与全 run 容器 inventory、已有
RPC/执行/导出记录一起阻止对未确认执行评分。评分失败保留并继续后续独立槽位，不做 best-of。

再次显式调用只分配未分配的角色，已完成 Agent 可只补新 grader，已有 grader 不重跑。
CREATED/RUNNING/RECOVERY_REQUIRED、未知容器/清理、取消或审批等待会停止后续调度。
批准不自动 continue，分配后文件失败也不重置槽位；仍按原取消/协调/审批入口处理。
批次 disposition 与全登记报告分列，FINISHED 仍可能退出 7；报告保留全部分母、失败与
未知费用。SQL 继续 schema 5，不新增能覆盖登记事实的“成功批次”表。实时模型批次仍待实现。

新增 **33 项**离线验证；完整 **755 passed / 13 deselected**，Linux 无 skip。Ruff/格式及
mypy（73 源文件）通过。覆盖完整批次与评分失败、独立会话/输入、重复调用不重放、已完成
来源只补 grader、完整输入先验证、版本/链接/重复字段/限额、Agent/grader 预检、实际镜像
冲突、旧未完运行、审批决定不执行、锁冲突、分配后文件失败、容器创建不确定和遗留容器，
以及配置含模型字段时仍不解析凭据。测试均为 fake Docker/XML 和脚本，不执行目标代码。

wheel/sdist 与执行镜像重建通过；仓库外 /tmp 的独立安装环境新增 33 项全部通过。
最终 wheel 的 73 个 Python 文件与安装环境逐字匹配，新 image ID 与 wheel/依赖 hash 已
核对到 image-build.json，附件开发规范 SHA-256 不变。新增真实 Docker 批次验收，显式
选择 **1 failed at preflight**，退出 1，尚未创建控制状态、分配试验或执行任务。
已安装 CLI 实际 doctor 退出 4，镜像 AVAILABLE/protocol=1/fingerprint=1；内存/PID/CPU
限制仍缺失。真实 Docker/Windows/付费模型继续 NOT_RUN，没有推送 GitHub。
格式、操作与边界见 [BATCHES](BATCHES.md)。

## M4：显式预算内读取有来源的项目命令记忆

新增 MemoryConfig、MemoryReference/Selection、只读检索模块和 ProjectMemoryContext。
默认关闭；启用必须提供有界 context，先构造原完整/近期视图，再在独立引用预算及请求
剩余容量内补充低权限历史引用，不挤掉用户约束或拆开工具组。引用是明确标为不可信的
派生 assistant 数据，不写入原始 messages，不是当前工具结果或新的执行授权。

固定 -I Python 子进程以一致性只读 SQL 快照核对当前导入基线及全部 hash blobs、项目/
镜像/策略，以及来源已完成 run 的完整冻结字节和执行审计；仅返回结构化 pytest 命令、
来源 IDs/hash。进程有 10 秒硬超时和输出限额，取消会回收。稳定 ID 扫描及条目上限限制
工作量，无模型选择/摘要或网络请求。主进程再次核对禁用/删除和全部引用字段，拒绝并发
变化或替换；缺失/损坏/超时不提供部分未经验证的数据。

validity=IMPORTED_BASELINE_MATCHING 只描述本轮导入文件，不假定宿主项目或任务卷持续
不变；不读取原项目、不修改上次显式 check 的缓存。编辑或通用命令曾可能执行后，保守
停止后续引用，非零退出同样处理；只读工具可继续引用。最终 context.view_built 包含全部
预算估算和派生 ID，context.memory_selected 保存选择/跳过原因、范围、来源与截断标记。

评测/批次继续 memory_namespace=disabled，启用记忆的配置在分配前拒绝，CLI 也在解析
模型环境前拒绝。报告不能将启用记忆的来源冒充 disabled 实验，失败/预留/未知费用仍完整
保留。SQL 继续 schema 5。memory=None 不参与默认 Config.revision，系统提示/工具协议
未改动，旧脚本和审批 setup 的身份保持兼容。结构化摘要及其他记忆类型仍待实现。

新增 **25 项**离线验证；完整 **780 passed / 14 deselected**，Linux 无 skip；Ruff/格式与
mypy（75 源文件）通过。覆盖真实只读字节进程、派生视图与原消息不变、预算不挤掉约束、
读工具与可能写入的失效、来源/基线/镜像/策略/记录变化、超时/取消、并发禁用、字段替换、
注册命名空间禁用、费用保留和旧 setup 缺少新字段的兼容。生产组装器配合 fake transport
验证首轮/读后引用、命令执行后撤销，未执行目标模块。默认 2048 引用预算的独立合成检查
实际增加 1529 个估算字节，仍在上限内，不计作真实 token 或模型成绩。

wheel/sdist 与执行镜像重建通过。/tmp 独立安装环境加载 site-packages，新增 25 项全部
通过；image ID 和 wheel/依赖 hash 已核对并记录，附件原文 SHA-256 不变。新增真实
Docker 记忆引用验收，显式选择 **1 failed at preflight**、退出 1，尚未创建项目/控制状态或
执行命令。已安装 CLI 实际 doctor 退出 4；镜像 AVAILABLE/protocol=1/fingerprint=1，
内存/PID/CPU 限制仍缺失。真实 Docker/Windows/模型质量与成本影响继续 NOT_RUN；没有
付费模型调用或 GitHub 推送。显式配置示例和完整规则见 [MEMORY](MEMORY.md)。

## M4：有来源的确定性证据压缩

新增显式 evidence_summary 视图、CompactionRecord、固定 renderer 和独立来源 verifier。
完整历史超阈值后，保留全部用户消息与最新完整工具组；较早完整组提取工具状态/退出码、
有限参数元数据及输出摘录，assistant 自述独立标为 claim。参数/结果/原组与完整历史 hash
绑定来源；完整 argv、内联代码和编辑内容不复制到摘要。截断及未覆盖消息明确记录，
semantic_completeness=NOT_CLAIMED。固定策略无额外模型请求或摘要账单，模型语义摘要仍待实现。

摘要具有独立输入预算，默认 2048 估算字节，最终视图同时受全请求阈值约束。与项目记忆
组合时先完成压缩，再使用剩余容量引用记忆；不拆工具组或移除用户约束。原 messages
不覆盖、不递归压缩，context.compacted 保存记录及 hash，后续可按原历史前缀重放校验。
控制循环在本地上下文整理返回后再次检查活动时间与取消，再规划/预留模型请求。
默认 inactive 字段不改变既有配置身份，旧脚本/审批 setup 继续兼容。SQL 保持 schema 5。

新增 **28 项**离线验证；完整 **808 passed / 15 deselected**，Linux 无 skip。Ruff/格式与
mypy（77 源文件）通过。覆盖阈值触发、预算极小/溢出、全部用户约束、完整多调用组、
未决调用拒绝、来源/事实/边界/顺序/估算篡改、非递归前缀校验、工具失败与模型 claim、
内联代码不复制、记忆共用预算、旧配置 hash、同步整理耗时/取消后不预留或请求模型。
脚本循环验证 6 次模型回合/5 次内存工具调用，未增加摘要调用，未运行目标代码。

wheel/sdist 构建与仓库外安装通过，确认加载 site-packages 后新增 28 项全部通过；显式
配置示例可解析。执行镜像真实重建成功，image ID 与 wheel/requirements hash 已核对并
更新 [image-build.json](../docker/image-build.json)。附件原文 SHA-256 未变。
已安装 CLI 的 doctor 退出 4：镜像 AVAILABLE/protocol=1/fingerprint=1，但内存/PID/CPU
限制仍缺失。新增真实文件读取/证据压缩验收显式选择后 **1 failed at preflight**，退出 1，
尚未创建项目/控制状态或执行任务，测试主体为 NOT_RUN_BLOCKED_PREFLIGHT。
真实 Docker、Windows、模型质量与成本影响继续待验证；没有付费模型调用或 GitHub 推送。
使用及估算边界见 [CONTEXT](CONTEXT.md) 与 [配置示例](../examples/evidence-context.toml)。

## M2：绑定恢复观察的显式放弃决定

新增 RecoveryDecision、协调器 abandon API 和 `harness abandon`。resume 返回本次完整观察
事件的 observation_hash；本地调用者明确提供 hash 与原因后，持同一 run 锁核对最新观察、
Docker/RECOVERY_REQUIRED 状态和已协调 attempt，再将决定、取消标志和恢复阶段原子落库。
决定绑定观察序号/hash、原消息与 attempts hash。过期/其他 run 的观察或不同的后续选择拒绝；
相同最初 hash/原因幂等返回，不重复写入或查询。持久化失败前不发起 Docker RPC。

首次放弃保存后再次协调遗留资源；查询失败/中断也不丢决定。原 UNKNOWN、未决消息、已保存
工具结果和模型账本保留；取消标志阻止后续调度。旧 create/start RPC 的结果仍可能未知，
因此保持 RECOVERY_REQUIRED / recovery_abandoned、cleanup_status=INCOMPLETE，退出 6，
不声称执行停止、结果已补齐或资源已清理，不重放、不导出、不启动模型。再次 resume 更新
观察并保留原决定。无 SQL 迁移或 Run/config 序列化变化，schema 继续 5。
重新规划、检查点新 run 及完整结果补记后续接仍待实现；M2 保持部分实现。

新增 **30 项**离线验证，完整 **838 passed / 15 deselected**，Linux 无 skip；Ruff/格式与
mypy（78 源文件）通过。覆盖观察绑定/过期/跨 run、状态与输入边界、锁、原子回滚、幂等/
拒绝覆盖、决定先于 RPC 持久化、查询中断、重开数据库、旧结果/未知消息保留、停止调度和
CLI 明确退出码。既有真实测试进程崩溃用例已增加 resume → abandon → 重复 abandon：
固定 fake 标记仍仅一个，未执行目标代码，不构成真实容器证明。

wheel/sdist 构建与仓库外安装通过；从 /tmp 确认加载 site-packages 后，新增 30 项及崩溃用例
共 **31 passed**。执行镜像真实重建，image ID、wheel/requirements hash 核对并记录于
[image-build.json](../docker/image-build.json)，附件原文 SHA-256 不变。已安装 doctor 退出 4：
镜像 AVAILABLE/protocol=1/fingerprint=1，但仍缺内存/PID/CPU 限制。扩展后的真实 Docker
崩溃/放弃用例显式选择为 **1 error at setup/preflight**、退出 1；主体
NOT_RUN_BLOCKED_PREFLIGHT，未创建任务项目或执行容器。真实 Docker、Windows 与付费模型
继续待验证，没有付费调用或 GitHub 推送。完整使用规则见 [RECOVERY](RECOVERY.md)。

## M5：POSIX 回写前的只读来源与文件审查

新增 `harness review-apply`、ApplyReview/Entry 契约和固定可信读取工作进程。核对一致性只读
SQL 中已停止 Agent run、session/原项目身份、完整冻结基线和候选 blobs、change set hash
及 prepared/exported 审计，再读取原项目受影响文件。逐项报告基线匹配、已为目标结果或
内容/可执行标志冲突；输出 review_hash 和观察时间，不返回文件内容，不更改源 run/原字节。
明确 apply_authorized=false、files_written=0、NOT_GRADED，不创建 ApplyOperation 或审批。

将既有命令记忆的冻结字节核对提取为共享验证模块，记忆继续在读取字节前拒绝评测专有路径，
保留原诊断前缀和准入规则。无 SQL 迁移或 Run/config/系统提示/工具协议身份变化，schema 5。
当前文件逐层 descriptor-relative / O_NOFOLLOW 读取，拒绝链接/硬链接/特殊文件、大小写
碰撞、二进制和更新中的模式标志变化，检查读取前后版本、父目录和项目根身份。固定 -I
工作进程 30 秒墙钟、1 MiB 输出，取消回收；超限/变化不提供部分有效审查。

这不是全项目一致性快照，也不验证完整权限/ACL、当前 Docker 生命周期或测试成绩。实际
ApplyOperation、审批后写入、备份/逐文件日志、部分应用恢复及 Windows 安全适配仍待实现；
M5 保持部分实现，未来写入必须重新校验来源、审批与文件，不能把旧观察当成授权。

新增 **47 项**离线验证，完整 **885 passed / 16 deselected**，Linux 无 skip；Ruff/格式与
mypy（83 源文件）通过。覆盖创建/更新/删除、已为结果、用户编辑/模式冲突、无关字节保持、
SQL 原状态不变、二进制、特殊类型、目录别名/替换、文件读取期间变化、损坏/不完整来源、
未决/其他用途 run、预算、空变更、进程输出/超时/取消与 CLI 退出码。真实可信读取工作进程
处理合成来源记录和临时项目，不运行目标代码，不将其称为真实 Agent 导出证据。

wheel/sdist 与仓库外安装通过；确认加载 site-packages 后，新审查 47 项与既有记忆 60 项
共 **107 passed**。镜像真实重建成功，实际 image ID 与 wheel/requirements hash 已核对并
记录 [image-build.json](../docker/image-build.json)，附件 SHA-256 不变。已安装 doctor
退出 4，镜像 AVAILABLE/protocol=1/fingerprint=1，内存/PID/CPU 限制仍缺失。新增真实 Docker
导出后审查用例显式选择为 **1 failed at preflight**、退出 1，尚未创建项目/控制状态或执行
任务，主体 NOT_RUN_BLOCKED_PREFLIGHT。实际回写、Windows 与付费模型未运行，没有付费
调用或 GitHub 推送。使用规则与能力边界见 [APPLY](APPLY.md)。

## M5：独立回写方案、原子审批准备与只读查询

新增 ApplyPlan/ApplyOperation、prepare-apply 和 inspect-apply。新观察包含项目根身份 hash、
逐文件当前普通权限和目标可执行标志；方案绑定来源/候选/当前文件及目标权限，拒绝冲突、
空变更和特殊权限位。更新计划保留当前普通权限；新建计划为 0600/0700。准备只保存元数据，
不 chmod 或写原项目文件，不消费审批。每次显式准备产生新的操作/审批 ID，保留旧请求期限。

方案、独立审计、通用 ASK 请求和来源 apply.prepared 事件在一个 SQL 事务内提交，事务中
重读来源控制状态/审计，拒绝读取后变化。损坏的方案/列/首事件或被替换的审批绑定均拒绝；
批准、拒绝、过期分别呈现，APPROVED_NOT_APPLIED 不冒充应用完成。当前操作持久阶段为
WAITING_APPROVAL，execution_available=false、files_written=0；写入器、项目锁、逐文件
备份/日志及部分应用恢复继续待实现。来源 run 终态、原消息/attempt 和模型账本保持不变。

SQL **schema 6** 新增 apply_operations/apply_events，既有 1–5 事务升级，原 Run JSON
不改写；失败迁移全回滚。试验登记兼容 schema 5/6，只读报告/记忆/审查兼容 3–6；旧 schema
查询不升级或隐式创建操作。未知版本/迁移缺口仍拒绝。模型系统提示、配置 hash、工具协议
与来源证据 hash 的语义未改变；回写准备不作为模型工具暴露。

新增 **21 项**离线检查（20 项准备/审批 + 1 项迁移），完整 **906 passed / 16 deselected**，
Linux 无 skip；Ruff/格式与 mypy（86 源文件）通过。覆盖双记录/审计原子回滚、并发独立请求、
批准/拒绝不写文件、权限/根身份变化不能套用旧批准、来源变更、持久化篡改、过期不续期、
CLI 待审批/查询以及 5→6 迁移失败与旧只读访问。既有试验/报告的旧 schema 测试继续通过。

wheel/sdist 与仓库外安装通过，确认加载 site-packages 后新准备 20 项、既有审查 47 项与
迁移 7 项共 **74 passed**，安装 CLI 的准备/查询 help 可用。执行镜像真实重建，实际 ID 与
wheel/requirements hash 已核对并更新 [image-build.json](../docker/image-build.json)，附件
原文 SHA-256 不变。已安装 doctor 退出 4；镜像 AVAILABLE/protocol=1/fingerprint=1，但内存/
PID/CPU 限制仍缺失。真实导出→审查→准备/批准用例已扩展，显式选择 **1 failed at preflight**、
退出 1，未创建任务/执行写入，主体 NOT_RUN_BLOCKED_PREFLIGHT。实际回写、Windows 与
付费模型未运行，没有付费调用或 GitHub 推送。完整流程和边界见 [APPLY](APPLY.md)。

## M5：显式审批后的 Linux 原子回写、实际旧版本与故障日志

新增 `apply APPLY_OPERATION_ID` 和固定可信 -I 执行进程；按独立操作选择批准，不按来源 run
隐式挑选方案。持操作锁与项目根 inode flock 重验来源、全部当前文件/普通权限，再将批准
消费和 APPLYING 同事务提交。每步先保存 file.intent，再有界准备/校验/fsync 内容，使用
Linux renameat2 no-replace 创建、exchange 更新、保留式移动删除；没有普通覆盖或宿主
项目代码执行回退。父目录须已存在、每操作最多 100 变更，仅支持当前 UID/默认有效 GID、
无 xattr/ACL/特殊权限的普通文本；不静默改变未支持的元数据。

实际被替换 inode 保留在父目录的私有 .harness/操作 ID/序号.original 中，模型工具和后续
导入继续排除该路径。保留版本不会自动清理，尚有编辑句柄的 inode 也能保留后续写入。
交换后的实际旧内容、每个新结果、父/根身份和最终整体再次核对；迟到编辑、路径竞争或
中断不会记为 APPLIED。多文件非事务，部分效果与历史槽位保留，需重新验证才能恢复。

逐文件结果和计数同事务记录，未决 INTENT 或中断的 files_written=null，不把未知当零。
工作进程期限 60 秒、控制响应 64 KiB；退出回收后仅在操作锁空闲时记录 APPLY_INCOMPLETE，
不继续文件操作。真实写入后、结果事务前崩溃也不盲目重跑。已完成操作重复 apply 只返回
原结果，不覆盖后来的用户编辑；APPLIED 是当时文件观察，非独立评分或持续一致性证明。
明确恢复/回滚、操作取消及备份清理入口和 Windows 写入仍待后续；M5 保持部分实现。

状态/日志继续使用 schema 6，身份 hash 排除可变生命周期字段，旧待审批 JSON 兼容。
读取时验证完整生命周期序号、批准消费、意图/结果、计数及来源路径，拒绝孤立成功声明或
日志替换。来源 run 的终态、消息/attempt、模型预算与费用不改写；host_apply 不进入模型
工具 schema，Docker 目标执行边界保持原样。

新增 **42 项**检查，完整 **948 passed / 16 deselected**，Linux 无 skip；Ruff/格式与
mypy（89 源文件）通过。实际临时文件覆盖创建/更新/删除、保留版本、重复完成不覆盖用户
编辑、无批准/拒绝/过期不写、scope/内容/权限/根变化、原子窗口前后编辑、父链接替换、
私有目录/所有权/真实 xattr 拒绝、锁竞争、容量与 SQL 故障。真实可信子进程在文件已改变、
结果未提交时 os._exit(91)，重开后保留 INTENT/旧内容且禁止重放；超时/取消后的元数据
协调也保留未知结果。来源记录为合成数据，未执行目标模块，不冒充真实 Docker 来源。

wheel/sdist、仓库外安装和 apply help 通过；确认加载 site-packages 后，执行 42、准备 20、
审查 47 项共 **109 passed**。镜像真实重建，实际 ID 与 wheel/requirements hash 已核对并
更新 [image-build.json](../docker/image-build.json)，附件原文 SHA-256 不变。已安装 doctor
退出 4；镜像 AVAILABLE/protocol=1/fingerprint=1，但仍缺内存/PID/CPU 限制。真实 Docker
导出→审查→审批→冲突拒绝/新方案实际回写用例已扩展，显式选择 **1 failed at preflight**、
退出 1，尚未创建任务项目/执行回写；主体 NOT_RUN_BLOCKED_PREFLIGHT。真实 Docker 来源
完整链路、Windows 和付费模型未运行，没有付费调用或 GitHub 推送。详见 [APPLY](APPLY.md)。

## M5：可持久取消回写与一致快照读取

新增 `cancel-apply APPLY_OPERATION_ID --json`：先原子记录停止标志和审计，再尝试操作锁。
未执行方案可确认取消且不消费审批；活动写入器持锁时返回 CANCEL_PENDING，不丢请求。
写入器在新派发前及已确认文件边界检查标志，当前文件可能先完成，最终完成事务也尊重较早
的取消。CANCELLED 只确认不再派发，保留已完成文件和旧 inode，不表示回滚或零副作用。

进程退出且锁空闲后，没有未决 INTENT 才确认停止；未知效果或有消费而无开始证据仍需
恢复，计数 null。重复取消/执行不复活旧操作，不改写已完成/冲突/未完成证据。取消不读取
项目、不依赖 native 写入能力；原项目已移动也可撤销未执行方案。确认取消退出 130，待协调
或需恢复退出 6。schema 6 与旧批准身份保持兼容，来源 run 终态和账本不变。

操作、审批与审计的组合读取复用同一短 SQL 快照，避免并发取消/审批消费混入不同版本，
误判合法记录损坏或产生错误的消费状态。两个独立连接的确定性交错覆盖上述读取窗口；
数据库事务不跨越文件操作。

新增 **25 项**取消/并发检查，覆盖撤销、重复批准不能复活、持锁请求、派发/完成事务竞争、
停止记录失败回滚、标志/审计篡改、已消费但无开始证据、CLI 状态与旧记录兼容。真实可信
子进程分别停在文件效果前、效果后结果落库前、结果提交后三处，继续/杀进程两种情形
验证部分已确认数量与未知数量分开处理；不派发后续文件。来源运行仍为合成数据。

完整离线回归 **973 passed / 16 deselected**，Linux 无 skip；Ruff/格式和 mypy（90 个源
文件）通过。附件原文 SHA-256 保持不变，未将合成来源或环境预检结果计为 Docker 验收。

wheel/sdist 构建和仓库外安装通过，确认从 site-packages 加载后取消 25、执行 42、准备
20 项共 **87 passed**，安装 CLI 的 apply/cancel-apply help 可用。镜像真实重建并核对
实际 ID、wheel/requirements hash，更新 [image-build.json](../docker/image-build.json)。
已安装 doctor 退出 4，镜像 AVAILABLE/protocol=1/fingerprint=1，仍缺内存/PID/CPU 限制。
真实导出→审批/撤销→冲突/回写用例扩展后显式运行 **1 failed at preflight**，退出 1，
未创建任务项目/执行回写，主体 NOT_RUN_BLOCKED_PREFLIGHT。真实 Docker 来源全链路、
Windows 和付费模型继续待验证；没有付费调用或 GitHub 推送。恢复/回滚/保留版本清理仍
待实现，M5 保持部分实现，操作说明见 [APPLY](APPLY.md)。

## M5：恢复前只读核对实际文件与保留版本

新增 `review-apply-recovery APPLY_OPERATION_ID --project ORIGINAL --json`，只接受已终结
的 Linux 回写操作。显式核对原项目/根身份、日志中的父身份和私有保留目录，逐个观察当前
文件与保留槽的内容/普通权限/版本，分别显示未派发、跳过、已记录结果、未决意图和偏离。
不会把历史保留路径直接作为可信文件；父目录重建、私有目录替换和链接等情况拒绝。

未决 INTENT 即使结果字节/旧版本符合预期，也不补记成功或确定数量。原 APPLIED 后发生
用户编辑只在报告显示偏离，不改写历史操作。报告保留 recorded_files_written 的未知值，
自身 files_written=0、restore_authorized=false；观察 hash 不能作为恢复批准。保留 inode
中的迟到编辑会被观察到，不自动清理。实际继续写入、回滚和清理仍待实现，M5 保持部分。

固定可信 -I 读取进程限时 30 秒/1 MiB/100 项，不执行目标模块、不初始化 native 写入或
Docker。SQL 只读快照验证方案/审批/审计，关闭后才读取文件，再重开核对控制证据 hash；
读取期间合法审批变化也不能混入同一报告。来源 blobs 缺失时仍可观察实际保留 inode，
这不重新证明完整候选来源。全项目非原子观察的限制明确保留，schema 继续为 6。

新增 **36 项**检查，包括真实创建/交换/删除后的观察、当前/保留版本迟到编辑、链接/
硬链接/FIFO/不安全目录、根/父身份替换、读取期间当前/父/私有目录替换、旧日志缺失父身份、
冻结 blobs 缺失、控制快照变化、worker 绑定/输出/取消和 CLI。真实可信子进程分别停在
文件效果前、效果后结果落库前、结果落库后三处并被杀死，重开后保留日志事实与未知数量，
不改写原状态。观察前后完整 SQL dump 与实际文件字节保持一致；来源运行记录为合成数据。

完整离线回归 **1009 passed / 16 deselected**，Linux 无 skip；Ruff/格式与 mypy（92 个源
文件）通过。附件原文 SHA-256 不变，没有将合成来源当作真实 Docker 验收。

wheel/sdist 构建与仓库外安装通过；确认加载 site-packages 后恢复核对 36、取消 25、执行
42 项共 **103 passed**，安装 CLI 的新入口 help 可用。镜像真实重建并核对实际 ID、wheel/
requirements hash，更新 [image-build.json](../docker/image-build.json)。已安装 doctor
退出 4，镜像 AVAILABLE/protocol=1/fingerprint=1，内存/PID/CPU 限制仍缺失。扩展真实
Docker 导出→审查/审批/撤销→回写→恢复核对用例，显式选择 **1 failed at preflight**，
退出 1；未创建任务项目或执行主体，NOT_RUN_BLOCKED_PREFLIGHT。真实 Docker 来源全链路、
Windows 和付费模型继续待验证，没有付费调用或 GitHub 推送；详见 [APPLY](APPLY.md)。

## M5：独立回滚方案、审批与 schema 7

新增 `prepare-rollback APPLY_OPERATION_ID --project ORIGINAL --json` 与只读
`inspect-rollback ROLLBACK_ID`。新的恢复核对生成逆向方案，仅包含日志已确认 APPLIED
且当前结果/实际保留版本与原方案匹配的文件；创建/删除/更新分别转换为删除/重建/恢复。
绑定原方案执行前 current_hash/current_mode，保留完整原范围观察。未决意图、任何偏离、
缺失父身份或空动作拒绝；无未决意图的已确认部分写入可准备，原未知总计数仍为 null。

独立 rollback ID、host_rollback/host.rollback、host-rollback-v1 与完整方案/观察 hash
绑定新的 ASK。原 apply 批准不能复用。方案、审批、首审计及来源事件同事务保存；事务中
重读原操作和文件日志，拒绝控制变化或观察伪造的日志状态。SQL 事务不跨越文件进程。
元数据查询显示 APPROVED_NOT_ROLLED_BACK、DENIED_NOT_ROLLED_BACK、EXPIRED 或消费异常，
execution_available=false、files_written=0。当前只有准备/查询/审批，没有实际回滚执行；
原文件、保留槽、原 apply 历史与模型账本不改写，实际恢复/回滚/清理仍待后续。

schema **7** 新增 rollback_operations/rollback_events，旧 1–6 事务升级且保留 Run/config/
原操作 JSON 和身份；迁移失败全回滚。只读适配兼容 3–7，试验登记兼容 5–7；旧 schema 6
查询不隐式升级。共享 SQLiteStore.snapshot 与回写控制证据读取，保持原 hash 语义，并
核对审批正文 ID 与受控选择一致性。每次准备独立请求，旧请求期限和决定不续期。

新增 **31 项**检查（回滚准备 29、原回写审批正文 ID 1、6→7 迁移失败 1），覆盖真实
临时文件的新观察/逆向范围、独立审批/拒绝、并发请求、事务失败全回滚、来源/日志错配、
方案/列/审计/批准篡改、过期与项目已移动的只读查询。真实可信子进程在文件效果前、效果后
结果未落库、结果提交后三处被杀死，验证未知意图拒绝与已确认部分方案，原数量不被补写。
来源执行记录仍为合成数据；原项目/保留版本字节和来源 run/消息/账本保持不变。

空间恢复后完整离线回归 **1040 passed / 16 deselected**，Linux 无 skip；Ruff/格式及
mypy（95 个源文件）通过。附件原文 SHA-256 不变，未将合成来源计为真实 Docker 验收。

首轮完整测试、安装测试及镜像构建因磁盘 ENOSPC 中断，结果未计为通过。确认主要为 Docker
VFS 历史镜像/构建缓存占用；清理已结束 pytest 目录、26 个无标签历史任务镜像及本项目
wheel 步骤的 107 个缓存项后恢复约 14 GiB，再重跑验证。当前/新镜像保留。清理也移除了
local10 固定的旧镜像 sha256:0ca3de7e74e7779f9a6133dbca9aed1a8e5703e084fc002857265b20e186fd5c；
已实际确认 IMAGE_UNAVAILABLE，夹具清单未修改。真实夹具验收前需要恢复受信镜像或完整复核
后重新固定，不能把新的执行镜像视为原固定版本。旧构建记录为历史记录，不保证本机仍保留。

wheel/sdist、仓库外安装通过；确认从 site-packages 加载后回滚准备 29、恢复核对 36、取消
25、迁移 8 项共 **98 passed**。镜像重新构建并核对 ID 与 wheel/requirements hash，更新
[image-build.json](../docker/image-build.json)。已安装 doctor 退出 4，新镜像 AVAILABLE/
protocol=1/fingerprint=1，仍缺内存/PID/CPU 限制。真实导出→审查/审批/撤销→回写→恢复核对
→回滚准备/审批用例已扩展，显式选择 **1 failed at preflight**，退出 1，未创建任务项目，
主体 NOT_RUN_BLOCKED_PREFLIGHT。真实 Docker、Windows 和付费模型继续待验证；无付费调用
或 GitHub 推送，操作说明见 [APPLY](APPLY.md)。

## M5：独立审批后的 Linux 原子回滚与真实被替换版本

新增 `rollback ROLLBACK_ID --json` 与固定可信 -I 写入进程，持独立操作锁和项目根 inode
flock，完整重验原恢复观察/版本、来源控制与大小写别名后原子消费自身批准并开始
ROLLING_BACK。每个新文件意图及最终成功事务内再查来源控制，数据库事务不跨越文件操作。
原 apply 批准不能复用，原 apply 的历史终态/计数与来源 run/消息/模型账本不改写。

从原私有槽有界读取原字节及元数据，复制到独立回滚槽；原备份 inode 从不移动/删除。
Linux no-replace 重建、exchange 恢复更新、保留式移动撤销创建，真实被替换的候选 inode
在回滚槽保留，编辑器已有句柄的后续写入也保留。新目录/槽位逐层 no-follow、身份、owner/
0700/同设备检查，沿用普通权限、当前 UID/默认 GID、无 xattr/ACL/特殊位与 2 MiB 限制。
更新前内容以副本恢复，不宣称原编辑器 inode 重新连接或完整元数据迁移。

file.intent 先保存，效果后核对实际被替换内容、当前结果、原备份、私有目录及 fsync，再
保存 file.restored 与计数。迟到编辑仅在当前仍为本次结果时尝试换回实际被替换版本，否则
保留双方并停止，均为 ROLLBACK_INCOMPLETE。最终复核全部原范围、未选择路径与两套保留
版本才记录 ROLLED_BACK。多文件非事务，后续用户编辑不改写历史已完成结果；重复完成只
返回原结果。开始后失败/中断数量为 null，未决意图保留，禁止普通重跑或自动续写。

工作进程 60 秒/64 KiB 控制响应；真实超时/取消先杀死并回收进程，之后仅在操作锁空闲时
协调元数据。Ctrl+C 不声明已确认取消或零副作用；显式回滚取消、未决恢复与版本清理继续
待实现。schema 保持 7，新状态/日志用既有 rollback 表，新增生命周期字段有默认值且不
进入身份 hash，旧待执行记录/审批兼容。缺少开始证据的消费显示需关注及未知计数。

新增 **40 项**实际临时文件检查，包含创建/更新/删除逆向、无批准/拒绝/过期不写、版本/
权限/根/链接变化、迟到编辑与原/候选 inode 保留、私有目录/父链接替换、原控制事务变化、
并发旧方案不能重复回滚、部分范围外的用户编辑、旧 JSON、原子能力不足、审批消费无开始
证据与伪造成功/槽位/计数。真实可信子进程分别在原子效果前/后 os._exit(91)，另在文件已
变更但结果未落库时被实际超时/取消终止，验证已回收、锁已释放且未决日志/未知计数保留。
来源运行记录仍为合成数据，不执行目标模块、不替代 Docker 来源链路或真实模型验收。

完整离线回归 **1080 passed / 16 deselected**，Linux 无 skip；Ruff/格式与 mypy（97 个源
文件）通过。wheel/sdist 与仓库外安装通过，确认加载 site-packages 后回滚 40、准备 29、
原回写执行 42 项共 **111 passed**，安装 CLI help 可用。镜像真实重建并核对实际 ID 与
wheel/requirements hash，更新 [image-build.json](../docker/image-build.json)，附件原文
SHA-256 保持不变。磁盘约 13 GiB 可用，夹具清单保持原固定值。

已安装 doctor 退出 4，新镜像 AVAILABLE/protocol=1/fingerprint=1，仍缺内存/PID/CPU
限制。真实导出→回写/撤销/恢复核对→回滚准备/审批/执行用例已扩展，显式选择
**1 failed at preflight**、退出 1，未创建任务项目，主体 NOT_RUN_BLOCKED_PREFLIGHT。
local10 旧固定镜像缺失的前轮待处理项保留；清单未改。真实 Docker 来源完整链路、Windows
与付费模型继续待验证，没有付费调用或 GitHub 推送，详见 [APPLY](APPLY.md)。

## M5：回滚停止请求与已确认文件边界取消

新增 `cancel-rollback ROLLBACK_ID --json`，独立保存停止标志、唯一 local_user 请求审计与
来源事件，再尝试同一回滚锁。待执行方案不要求原项目存在或 native/Docker 能力即可撤销，
不消费批准；持锁写入器返回 CANCEL_PENDING、cancellation_confirmed=false，不丢请求。
开始/新文件意图事务检查标志，当前已提交意图的文件可完成，结果确认后停止后续派发。
最终成功事务也尊重较早取消；全部文件已恢复时仍可能记录 ROLLBACK_CANCELLED。

确认停止只证明不再派发，不撤销已有恢复：effects_reversed=false，原文件结果、原备份与
回滚槽保留，已确认数量可能大于零。控制者退出且锁空闲后，仅在无未决 INTENT 时确认。
存在未决意图或消费无开始证据则保持 RECOVERY_REQUIRED/null 数量，不重放或推断零效果。
原已完成/冲突/未完成终态不改标取消，重复取消/执行返回历史，后来批准不能复活旧操作。
未执行方案可新备请求；已有部分恢复的取消操作尚无自动续写入口，继续保留证据待恢复。

请求标志、唯一审计、开始/结束顺序和文件日志共同核对，停止后新增意图的伪造记录拒绝。
组合读取保持同一短 SQL 快照。确认取消退出 130，待协调/需恢复退出 6；停止请求存储失败
不确认取消。schema 保持 7，新增标志缺省 false、排除身份 hash，旧 JSON/批准继续可核对。
来源 run/原 apply 历史、模型账本与工具/Docker 边界不变；未决恢复/续写与版本清理仍待补齐。

新增 **28 项**检查，覆盖待执行撤销、重复批准不能复活、持锁请求、无项目/native 仍能
撤销、开始/新意图/结束事务竞争、存储失败回滚、标志/审计篡改、取消后伪造意图、消费无
开始证据、终态不重标、旧 JSON、两个连接的确定性交错与 CLI 退出码。真实可信子进程在
文件效果前、效果后结果落库前、结果提交后三处暂停，分别继续/强杀，验证最多继续当前
文件，后续文件不派发；已确认数量与未知数量分别保留。来源运行记录仍为合成数据。

完整离线回归 **1108 passed / 16 deselected**，Linux 无 skip；Ruff/格式与 mypy（98 个源
文件）通过。wheel/sdist 与仓库外安装通过，确认加载 site-packages 后取消 28、回滚执行
40、回滚准备 29 项共 **97 passed**，安装 CLI help 可用。镜像真实重建、实际 ID 与 wheel/
requirements hash 核对，更新 [image-build.json](../docker/image-build.json)，附件原文
SHA-256 不变。本轮没有清理历史镜像或修改夹具清单，旧固定镜像缺失待处理项继续保留。

已安装 doctor 退出 4，新镜像 AVAILABLE/protocol=1/fingerprint=1，仍缺内存/PID/CPU 限制。
真实导出→回写/恢复核对→回滚准备/审批/撤销/执行用例已扩展，显式选择 **1 failed at
preflight**、退出 1，未创建任务项目，主体 NOT_RUN_BLOCKED_PREFLIGHT。真实 Docker 来源
链路、Windows 与付费模型继续待验证，没有付费调用或 GitHub 推送；详见 [APPLY](APPLY.md)。

## M5：回滚日志、完整原路径与两套保留版本的只读核对

新增 `review-rollback-recovery ROLLBACK_ID --project ORIGINAL --json`，只接受已终结
回滚并显式绑定原项目。规范化回滚记录/审批/审计与原 apply 控制同一只读快照读取，文件
观察后重开快照核对组合 hash；中途控制变化拒绝。原控制已与方案不匹配时单独显示
source_control_matches_plan=false 与恢复需求，不重写历史回滚结果或伪造原来源仍有效。

覆盖原回写完整范围，区分未选择、未派发、未决意图及已记录恢复。逐个核对当前文件、
原 apply 备份及 rollback 保留槽的内容/普通权限/版本；私有引用从方案/序号计算，验证
根/父身份、大小写别名、no-follow/owner/0700/同设备及文件类型/元数据。未派发动作的计算
槽位也检查为空，未记日志的暂存/版本报告偏离；未选择路径须保持原观察版本。原备份与
被替换候选的迟到编辑分别可见。回滚槽内容匹配不宣称其历史 inode/完成后版本未经替换。

INTENT 即使字节看似恢复也保持未决，原 recorded_files_written 未知仍为 null，单独
confirmed_file_results 只统计已有 RESTORED 日志，不用观察补齐总数量。历史 ROLLED_BACK
后的偏离只作为新发现。冻结 blobs 缺失仍可观察实际版本，这不重新证明完整候选来源或
grader 结果。files_written=0、continuation_authorized=false，观察 hash 不是写入批准。
全项目非原子观察的限制保留，实际续写仍需后续独立方案/批准与新观察。

固定可信 -I 读取进程 30 秒/1 MiB/100 项，不执行目标模块、初始化 native 写入或调用
Docker；不创建操作锁文件，不改写 SQL 控制/审批/日志。schema 保持 7，旧 JSON/身份、
模型/工具协议与 Docker 边界保持原样；未决效果的显式决策、续写和版本清理继续待补齐。

新增 **39 项**检查，覆盖完整创建/更新/删除逆向后的双版本观察、迟到编辑、取消后部分
恢复/未派发、原范围未选择路径、未记录槽位、未终结拒绝、路径/身份/类型与读取竞争、
缺失 blobs、来源控制不匹配/并发批准变化、worker 绑定/截断/超时/取消及 CLI。真实可信
子进程在三种逆向文件操作的原子效果前/后 os._exit(91)，元数据协调后数量保持未知，
INTENT 不因所见字节而被补记成功。观察前后完整 SQL dump 与项目文件字节相同；来源
运行记录仍为合成数据，不替代真实 Docker 或模型验收。

完整离线回归 **1147 passed / 16 deselected**，Linux 无 skip；Ruff/格式与 mypy（100 个源
文件）通过。wheel/sdist 与仓库外安装通过，确认加载 site-packages 后恢复核对 39、执行
40、取消 28 项共 **107 passed**，安装 CLI help 可用。镜像真实重建，实际 ID 与 wheel/
requirements hash 已核对并更新 [image-build.json](../docker/image-build.json)，附件原文
SHA-256 保持不变。本轮无历史镜像清理或夹具清单修改，旧固定镜像缺失待处理项继续保留。

已安装 doctor 退出 4，新镜像 AVAILABLE/protocol=1/fingerprint=1，内存/PID/CPU 限制仍
缺失。真实导出→回写/回滚准备/审批/撤销/执行→回滚恢复核对用例扩展后显式选择
**1 failed at preflight**，退出 1，未创建任务项目，主体 NOT_RUN_BLOCKED_PREFLIGHT。
真实 Docker 来源链路、Windows 与付费模型继续待验证，没有付费调用或 GitHub 推送；
操作说明见 [APPLY](APPLY.md)。

## M5：已确认部分回滚的首代受控续写

新增 `prepare-rollback-continuation PREDECESSOR_ID --project ORIGINAL --json`：只接受原始
v1 回滚的已确认非空 RESTORED 前缀，以及仍有未派发动作的 ROLLBACK_CANCELLED 或
ROLLBACK_INCOMPLETE。任何未决 INTENT、当前路径/原备份/前序槽偏离或控制变化拒绝。
前序原始未知数量仍为 null，不用文件观察补齐历史。首版只支持一代，续写中断后继续保留
证据，不生成第二代或重启旧操作；未决效果决策与版本清理继续待实现。

新方案、rollback ID、approval ID 与 host.rollback.continue 绑定，独立审批后由现有
`rollback` 命令执行剩余动作；原批准不可代用。准备、开始、每文件意图及最终事务核对
前序真实日志/控制，观察报告不能跳过未完成文件。根 inode 锁下重新观察完整原范围，
已恢复路径与前序已用/未用保留槽作为锚点；暂存后、效果后和最终复核。新被替换版本留在
新操作槽位，前序记录和原备份保留；本次 files_written 只统计本次确认恢复。

SQL schema 保持 7，原 v1 计划 JSON/身份/批准 hash 兼容。只读核对输出升级为
rollback-recovery-review-v2，补充祖先槽观察；旧 v1 观察缓存须重新读取。续写结果可独立
核对/取消，但不能据此生成多代链。来源 run 的终态、消息与模型账本保持原样。

新增 **27 项**检查，覆盖取消/未完成后的剩余恢复、独立待批/拒绝/过期批准、完整原范围
和两套保留版本变化、控制竞争、准备事务回滚、伪造观察、并行续写、首代限制、当前文件
意图前后真实可信子进程退出、暂停进程取消及 CLI 全流程。暂存后的祖先迟到编辑也在原子
写入前被拒绝；已恢复路径 inode 不再替换。测试来源运行仍为合成记录，不替代真实 Docker。

完整离线回归 **1174 passed / 17 deselected**，Linux 无 skip；Ruff/格式与 mypy（100 个源
文件）通过。wheel/sdist 与仓库外安装通过，确认加载 site-packages 后续写 27、执行 40、
只读核对 39 项共 **106 passed**，安装 CLI help 可用。升级前实际安装的 v1 解码器核对
**2 个**新生成已提交 v1 记录和首审计通过。镜像真实重建，实际 ID 与 wheel/requirements
hash 已核对并更新 [image-build.json](../docker/image-build.json)，附件原文 SHA-256 不变。

已安装 doctor 退出 4，新镜像 AVAILABLE/protocol=1/fingerprint=1，内存/PID/CPU 限制
仍缺失。新增双文件真实 Docker 来源的取消→续写验收用例，显式选择两项 Docker 用例得到
**2 failed at preflight**、退出 1；均在创建任务项目/状态前停止，主体为
NOT_RUN_BLOCKED_PREFLIGHT。真实 Docker 来源链路、Windows 与付费模型仍待验证；前轮
local10 固定镜像缺失待处理项保留，未修改夹具镜像 pin。本轮未清理历史镜像、调用付费
模型或推送 GitHub。命令和边界见 [APPLY](APPLY.md)。

## M3：实时模型批次的公开输入与预算只读核对

新增 `eval inspect-live --registered-plan PLAN_ID --inputs-dir INPUTS --fixtures FIXTURES`。
live-batch-v1 输入包含每个登记试次的严格 config/task/公开 ModelBudgetProfile，全量核对
模型 descriptor/hash、容量、输出参数、价格和登记的 config/model/task/budget/policy hash，
再核对可信夹具版本/hash 与原始基线。全部试次恰好一次，不能缩小固定分母；记忆仍禁用。
脚本批次保持 scripted，不因输入中有模型配置而读取凭据或切换 provider。

实时入口与本入口共用公开 descriptor、价格日期与逐项保守预留检查，原模型身份序列化和
预算语义保持。必须显式设置 token 上限；费用上限需匹配且当前有效的价格。上限汇总用
80 位 Decimal 局部精度，完整保留最大允许金额的小数；任一试次未设费用上限则总费用上限
为 null 并计数，不当作零费用或预计账单。工具结果预留和容量也须匹配。

输入文件经 8 MiB/no-follow/单链接/重复字段拒绝检查。只读 SQLite 快照不迁移、创建缺失
状态库或分配身份；不解析模型环境变量、不构造 provider 或探测 Docker。报告显式记录
endpoint=DECLARED_HASH_ONLY、credentials/Docker=NOT_RUN、execution_authorized=false。
该核对不是实际服务能力/连通性验证或未来付费调用授权；实时批次调度继续待实现。

新增 **31 项**检查，覆盖无凭据成功核对、固定登记失配、公开 profile 内部漂移、最后一项
预算不足、价格过期、缺失价格/费用上限、记忆禁用与上下文预留、输入链接/过大/重复 JSON、
CLI 错选计划和缺失状态库，以及低环境精度下的大额小数汇总。观察前后 SQL dump 相同、
无 run 分配。价格和 profile 全为合成数据，不执行目标代码或调用真实模型。

最终完整离线回归 **1205 passed / 17 deselected**，Linux 无 skip；Ruff/格式与 mypy（101
个源文件）通过。wheel/sdist 构建和仓库外安装通过；确认加载 site-packages 后，实时输入
31、模型预算与脚本批次共 **90 passed**。另用已安装 CLI、实际合成登记、无任何模型环境
变量运行 inspect-live 成功，SQL dump/试次绑定未变，输出零调用/零分配及未知总费用上限。

执行镜像真实重建，实际 ID 与 wheel/requirements hash 已核对，更新
[image-build.json](../docker/image-build.json)；附件原文 SHA-256 保持不变。已安装
`doctor --require-docker` 退出 4，新镜像 AVAILABLE、protocol=1、fingerprint=1，仍缺
内存/PID/CPU 限制。真实 Docker 来源全链路、Windows、模型服务/能力/费用继续待验证；
本轮未用新输入发起任何真实模型评测，也未将公开声明核对当作服务预检通过。
local10 原固定镜像缺失待处理项保留，未修改 fixture pin、清理历史镜像或推送 GitHub。
实时批次执行器及 M2/M4/M5 的其他待实现项继续保留，输入和命令说明见 [BATCHES](BATCHES.md)。

## M3：显式实时模型批次调度与独立评分

新增 `eval run-live`，在公开输入核对后复用批次固定分母、全量严格沙箱预检、计划锁、来源
与候选冻结、独立 grader 及停止规则。PreparedBatch/BatchRunner 泛型共享脚本/实时流程；
脚本入口继续拒绝实时输入，不读取模型凭据，保留 live_model_requests=0。单包、统一工具
网关和 Docker 目标执行边界保持，不新增模型工具、宿主执行、重试或备用服务。

已绑定未决控制/取消/审批先阻止新调度，全部 Agent/grader 预检先于凭据读取与身份分配。
锁内再次核对完整输入/夹具/登记，只解析尚未分配 Agent 的实际模型设置；全部新配置的
profile、价格与预算都匹配后才创建第一个 run。设置一次捕获，在后续试次中不重新读环境；
调用退出释放缓存，凭据不持久化。已有完成来源可无模型凭据只补独立 grader。

新 run SQL 分配后立即通过 on_created 记录身份，再写产物。产物失败保留 CREATED/可定位
身份并停止。旧 setup/profile 或账本数量/身份失配、RESERVED/FAILED 请求都需核对，不自动
重试或继续后续付费试次。缺 usage 的完整 SETTLED 响应仍按原规则保守占额，未知费用为
null；独立评分失败继续保留在分母和费用中，不重置失败槽位。审批等待和取消不启动后续项。

结果区分整批持久请求意图与本次新 Agent 的快照累计数，标记
request_count_source=PERSISTED_DISPATCH_INTENTS，不宣称服务端收到次数或已发生精确费用。
本次新 Agent 的数值也不排除其他显式控制器后来对该身份的推进。SQL schema 仍为 7，
旧模型/工具/setup 身份和配置保持。实际调用 run-live 可产生费用，本轮仅验证离线协议。

新增 **37 项**检查，使用 MockTransport 与 fake Docker/XML：独立上下文/评分、失败费用与
固定分母、完整和部分历史无重放、无凭据补 grader、全部预检先于凭据读取、最后一项缺
凭据/实际 profile 漂移、捕获设置抵抗环境变化、HTTP 失败/缺 usage、未决控制/账本/产物、
准备对象变化、锁竞争、审批等待、取消模型等待、分配后产物失败、价格过期重查和 CLI
0/2/4/6/7/8 出口。目标代码与真实模型均未执行，mock 成功不作为真实模型成绩。

完整离线回归 **1242 passed / 18 deselected**，Linux 无 skip。Ruff、格式及 mypy（102 个
源文件）通过。wheel/sdist 构建并在仓库外安装，确认使用 site-packages 后的相关回归
**109 passed**。已安装 `run-live` 对合成登记执行实际预检，退出 4，模型环境变量缺失，
SQL dump、试次绑定保持原样，分配和持久请求意图均为零。

实际重建镜像，核对镜像 ID、wheel 和依赖哈希并更新 [image-build.json](../docker/image-build.json)。
安装后 `doctor --require-docker` 退出 4，镜像 AVAILABLE，protocol=1、fingerprint=1，环境
仍缺内存/PID/CPU 限制。显式选择真实 Docker 脚本批次与真实 Docker 配合 HTTP mock 的
批次用例，均在预检停止（2 failed at preflight，退出 1）。测试主体记录为
NOT_RUN_BLOCKED_PREFLIGHT。local10 原 grader 镜像仍缺失，夹具的固定镜像 ID 保留。
Windows 和真实模型能力、费用保持待验证。操作说明见 [BATCHES](BATCHES.md)。

## M2 从原始检查点启动新脚本运行

新增 `inspect-checkpoint` 和 `restart-checkpoint`。只读检查需要原始工作区准备事件和
后续恢复观察，核对完整快照清单与归档字节。启动前先通过严格 Docker 预检，再在旧运行
锁内重查证据。在同一事务创建新会话、运行、用户消息和双向关联事件。每个来源可分配一个
后继，相同请求直接报告已分配身份，可在中断后用检查命令查询。

新任务和脚本由用户明确提供，禁用项目记忆。新运行复核并复制原始归档，使用独立快照和
卷，通过现有工具网关与导出流程执行。合法来源可以是已放弃或旧卷缺失的恢复运行，文件始终
来自原始基线。原未决工具、消息、批准与账本保留。后续还需要当前任务卷重新规划及完整结果补记。

新增 9 项检查，涵盖原项目移动、独立新运行、重复请求、归档损坏、过期观察或清单、预检
拒绝、原运行锁、事务回滚和分配后字节变化。检查读取真实临时文件，执行面为假 Docker。
完整离线回归 **1251 passed / 18 deselected**，Ruff、格式及 mypy（105 个源文件）通过。
wheel 和 sdist 构建通过，仓库外 wheel 安装后运行检查点、恢复、普通运行和审批续接相关
套件，共 **93 passed**。
已安装 CLI 用合成来源和实际归档，原项目移动后检查成功，重启因严格预检退出 4，SQL 与
分配保持原样。已安装 doctor 确认新镜像可用，协议及指纹版本均为 1，缺内存/PID/CPU 限制。

真实 Docker REC01 增加原始检查点的新卷验证。显式选择时在 fixture 预检处退出 1，测试
主体 NOT_RUN_BLOCKED_PREFLIGHT。镜像实际重建，核对构建记录、wheel/依赖哈希与原规范
SHA-256。Windows
与真实付费模型验收保持待验证。命令和状态见 [RECOVERY](RECOVERY.md)。

## M4 构建命令记忆

`memory record-command` 新增 `observed_build_command`，从已完成的常规 Docker Agent 运行
中登记符合参数范围的 Python wheel/sdist 构建退出观察。记录复用执行身份、成功结果、事件
顺序和冻结文件清单，保存命令及来源。构建的实际产物与可重复性单独验证。

新增 `observed_test_and_build_commands` 配置。只读检索和主控制器都检查类型，沿用项目、
镜像、策略、来源哈希和上下文预算。原测试模式只返回测试命令，注册评测试次排除在记忆
来源之外，数据库 schema 保持 7。

新增 10 项离线检查，涵盖 wheel/sdist 登记、无效构建参数和失败退出、评测来源隔离、
显式引用及归档损坏。来源使用合成执行记录，归档检索走实际只读进程。
仓库外安装 wheel 后，记忆、证据压缩和上下文相关验证共 **121 passed**。
完整离线回归 **1261 passed / 18 deselected**，Ruff、格式和 mypy（105 个源文件）通过。
wheel/sdist 与源码一致，核对镜像构建记录、依赖哈希和原规范 SHA-256。

新执行镜像实际重建。安装后 `doctor --require-docker` 退出 4，镜像可用，协议和指纹版本
均为 1，环境仍缺内存、PID、CPU 限制。显式选择已有真实 Docker 记忆用例在预检阶段退出 1，
主体 NOT_RUN_BLOCKED_PREFLIGHT。真实构建命令记忆、Windows 和付费模型保持待验证。

## M2 中断后补记已捕获的工具结果

新增 `resume --recover-results`。Docker attach 与同一容器的退出状态、退出码一致时，
网关可在 SQLite 结果事务前保存已完整取得的原结果。捕获记录由控制器写入私有目录。
显式补记核对结果校验和、规范化动作、原启动事件、容器与退出码、待配对调用和输出产物。
工具结果、消息、审计及恢复观察在同一事务提交，重复调用不重复补记。
缺少完整证据的旧工具仍为 UNKNOWN，补记后的运行仍等待续接决定。操作见 [RECOVERY](RECOVERY.md)。

仓库外安装最终 wheel 后，恢复、审批、检查点、Docker 传输、独立评分、CLI 与批次相关
验证 **160 passed**。实现版完整离线回归 **1269 passed / 19 deselected**。此后新增的退出码
不匹配和补记事务回滚两项通过仓库外安装回归。Ruff、格式和 mypy（106 个源文件）通过。
真实测试包含 REC01 的普通协调和显式补记，以及 REC02 创建窗口、REC03 活动写入窗口。
四项均在预检处退出 1，测试主体 NOT_RUN_BLOCKED_PREFLIGHT。

wheel/sdist 和执行镜像实际构建，固定镜像 ID 和 wheel 哈希见
[image-build.json](../docker/image-build.json)。已安装 doctor 确认镜像 AVAILABLE，协议和
指纹版本均为 1，严格预检退出 4，缺内存、PID 和 CPU 限制。Windows 和真实付费模型待验证。

## M2 从中断时的工作区快照重新规划

`capture-recovery-workspace` 绑定最新恢复观察和原镜像，通过严格预检后在源运行锁内核对本地
任务卷。复制前后检查每个挂载容器，拒绝未知或活动挂载、启动情况未决的旧工具，以及观察到的
状态变化。只读临时容器通过有界 tar 管道复制，控制子进程按工作区边界校验并冻结快照。
SQLite 同事务登记捕获证据。当前工作区和原始检查点共用一个后继运行名额。新任务通过
`restart-checkpoint --current-workspace` 导入独立卷，源运行及 UNKNOWN 记录保留。

新增 14 项离线检查，使用真实归档和 fake Docker，覆盖当前文件读取、独立修改、删除和生成目录的
文件范围、容器清单与卷状态变化、取消、坏档、丢失创建响应、重复执行和旧卷不再可达。完整
离线回归 **1285 passed / 22 deselected**。从仓库外载入发布 wheel 后，恢复、审批、Docker
生命周期和 CLI 相关检查 **128 passed**。Ruff、格式和 mypy（107 个源文件）通过。

实际构建 wheel/sdist 和执行镜像。已安装 CLI 使用新镜像运行 `capture-recovery-workspace`
预检，退出 4，数据库和归档目录无变化。已安装 doctor 核对所选镜像可用，协议及指纹版本均为
1，当前 daemon 缺内存、PID、CPU 限制。真实 REC01/REC02/REC03 共五个实例在预检阶段退出
1，主体 NOT_RUN_BLOCKED_PREFLIGHT。Windows 和真实付费模型待验证。

## M2 在同一脚本运行中续接已确认结果

`continue-recovered` 核对观察哈希、原脚本游标、工具结果、消息和用量，使用原任务卷与预算。
严格预检后在运行锁内复核已退出的挂载容器。对有持久结果的原执行补做清理，必要时补做命令后的
工作卷检查，再原子提交同一运行的启动事件与预算。尚未发出的调用通过统一网关处理。
硬中断的历史时段保守计入活动预算，连续失败计数从已提交结果重建。

同时修正结果补记对 stdout/stderr 产物根目录的定位。原补记记录的路径保持可读，读取时核对
实际产物路径及哈希。本轮保持脚本续接范围，实时模型及已有最终回复的收尾仍待实现。

新增 17 项离线检查，覆盖带输出的完整结果补记、结果事务已提交的情况、工具批次剩余调用、
预算、状态竞争、工作卷变化、容器清理响应丢失及后置检查失败。完整离线回归
**1302 passed / 23 deselected**。仓库外加载最终 wheel 后的相关验证 **145 passed**。
Ruff、格式和 mypy（108 个源文件）通过。

实际重建 wheel/sdist 和执行镜像。已安装 CLI 的严格预检退出 4，数据库与控制锁无变化。
镜像可用且协议与指纹版本均为 1，daemon 仍缺内存、PID、CPU 限制。真实 REC01/REC02/REC03
共六个实例在预检处退出 1，主体 NOT_RUN_BLOCKED_PREFLIGHT。Windows 和真实付费模型待验证。

## M2 导出前中断时保留并使用最终回复

原运行最后一条助手消息和模型轮次已经提交、导出尚未开始时，`continue-recovered` 会直接使用
原回复完成变更导出和报告。支持脚本及已结清用量账本的实时模型运行。运行继续使用原预算和任务卷。
导出不增加模型轮次，未知用量仍按既有账本保守计入。存在导出意图时保留已有记录及文件。

新增 9 项离线检查，使用真实 SQLite 和归档、fake Docker 及 MockTransport，覆盖无工具回复、
有工具回复、已耗尽模型轮数、缺少脚本或密钥、未知用量、未结清账本、预算越界与已有导出意图。
完整离线回归 **1311 passed / 24 deselected**，仓库外安装 wheel 后的相关验证 **184 passed**。
Ruff、格式和 mypy（108 个源文件）通过。

实际重建 wheel/sdist 和执行镜像。已安装续接命令对最终回复夹具的真实预检退出 4，数据库和
控制锁无变化。镜像可用，协议及指纹版本均为 1；daemon 缺内存、PID、CPU 限制。
真实 REC01/REC02/REC03 共七个实例在预检处退出 1，主体 NOT_RUN_BLOCKED_PREFLIGHT。
Windows 和付费模型保持待验证。

## M2 从已结算工具轮次续接实时模型

`continue-recovered --live` 在最新恢复观察下核对完整工具结果、消息及模型账本，沿用原模型、
端点、计价、会话和工作卷。用公共 profile 检查剩余预算能否容纳一次完整预留的请求，
并把预算检查放在凭据解析之前。原请求 ID 和账本保留，下一请求仍由既有原子预留与结算处理。
本地最终回复收尾按原流程进行。

新增 12 项离线检查，使用真实 SQLite、归档、fake Docker 与 MockTransport，覆盖同一运行的新
请求及剩余工具调用、密钥轮换、token/费用边界、未知用量、未结清请求、价格或端点变化、缺少凭据、
预检拒绝以及限流失败的保守计费。完整离线回归 **1323 passed / 25 deselected**。
仓库外安装 wheel 后的相关验证 **188 passed**。Ruff、格式及 mypy（108 个源文件）通过。

实际重建 wheel/sdist 和执行镜像。已安装实时续接入口在没有配置凭据时进行真实 Docker 预检，
退出 4，数据库及控制锁无变化。镜像可用，协议和指纹版本均为 1；daemon 缺内存、PID、CPU
限制。七个恢复用例和一个真实 Docker 配合 MockTransport 的续接用例均在预检退出 1，
主体 NOT_RUN_BLOCKED_PREFLIGHT。Windows 与付费模型待验证。

## M2 完整导出后的本地收尾

`continue-recovered` 可从已提交的最终回复及完整导出本地完成原运行。核对原快照、变更和文件
哈希，并由固定子进程用普通导出规则重建补丁。已有报告按原状态核对并复用；缺少报告时将新引用
与完成状态一起提交。沿用最近一次保存的恢复观察，旧工作卷丢失后仍可使用完整导出。
活动时间以已提交的完整导出为界。部分导出或仅有意图时保留现场。

新增 10 项离线检查，使用真实 SQLite、真实归档与 fake Docker，覆盖补生成及复用报告、
旧卷丢失、补丁/文件/报告损坏、导出审计不符、事务重试、已结清模型账本及延迟恢复。
完整离线回归 **1333 passed / 26 deselected**。仓库外安装 wheel 后相关验证 **149 passed**。
Ruff、格式及 mypy（110 个源文件）通过。以空可执行文件搜索路径直接调用安装后的 CLI，
成功完成一个合成的完整导出运行。

实际重建 wheel/sdist 和执行镜像。镜像可用、协议与指纹版本为 1。已安装 doctor 的
严格预检仍因缺内存、PID 和 CPU 限制退出 4。选中的九个真实 Docker 恢复实例均在预检
退出 1，主体 NOT_RUN_BLOCKED_PREFLIGHT。Windows 和真实付费模型待验证。

## M2 中断后的未提交导出重试

独立尝试目录隔离了仍可能写入的旧子进程。运行锁内确认原卷和挂载、保留临时归档和变更，
再用同一卷完成只读导出。旧版共享目录下的未提交导出保留现场，可从当前工作区快照重启。
旧版完整导出保留本地收尾能力。

新增 10 项离线检查，以真实 SQLite 和归档、模拟 Docker 传输覆盖意图、创建响应丢失、
临时输出、移动后重复中断、旧进程晚写、容器状态不符和旧版兼容。源码离线回归
**1343 passed / 27 deselected**，从仓库外加载最终 wheel 重跑完整离线套件结果相同。
Ruff、格式及 mypy（111 个源文件）通过。

wheel/sdist 构建通过。仓库外安装的 CLI 对合成的部分导出使用真实 Docker 做严格预检，退出 4。
SQLite 主库、控制锁和导出证据的 18 个文件保持原样，SQLite 建立了只读连接使用的
`-shm` 和 `-wal` 辅助文件。沿用现有镜像验证预检，构建记录仍指向该镜像原有 wheel。
真实 Docker 恢复的 10 个实例均在 fixture 阶段拒绝，缺少内存、PID 和 CPU 限制。

已安装 CLI 的 local10 静态检查返回 STRUCTURE_VALID_NOT_EXECUTED。运行校准预检另报
IMAGE_NOT_LOCAL，评分任务为 0。真实模型请求与 Windows 验收仍待运行。

本地 trace 复核使用合成 HTTPX 传输与模拟 Docker。工具结果入库后，下一次模型请求抛出带
合成凭据的异常。CLI 返回 MODEL_TRANSPORT_ERROR，27 行 JSONL 序号连续，事件 ID 唯一，
工具执行与两条模型账本可关联。两条记录分别占用 12 和 2112 token，后者为失败请求保留的
预算。CLI 输出和 JSONL 均未包含该凭据。远程 trace 验收待运行。

## M2 延迟启动取消与本地 trace 验收

加强的离线取消用例复现了取消控制者错过延迟启动的竞态。等待 start/attach 期间复查原
容器，发现启动则执行停止；确认前仍要求原请求结束并核对终态。离线运行器、工作区和取消
相关测试共 45 项通过，延迟启动回归连续通过 10 次独立运行。

仓库外安装的 CLI 以模拟 Docker 复核同一竞态。独立取消请求先退出 6，原控制者看到延迟
启动后停止执行并持久化 CANCELLED，保留任务卷和未修改的原项目。

CAN01 使用工具程序派生的子进程写标记。新增 CAN02 在真实 Docker 传输边界延迟一次原
启动请求，在收到待协调状态后放行，核对只提交一次启动且取消后标记稳定。显式选择两例
均在严格预检退出 1，主体尚未运行。云端 daemon 仍缺内存、PID 和 CPU 限制。

新增 TRC01/TRC02 的本地契约，将模拟工具退出失败和后续带合成凭据的模型传输异常串联。
核对文本日志、JSONL、CLI 输出、事件 ID、工具身份和两条模型账本。第一条记录依据合成
服务用量结算，失败请求保守保留预留。远程 trace 和真实模型仍待验收。

最终 wheel 从仓库外运行完整离线回归，**1344 passed / 28 deselected**。Ruff、格式和
mypy（111 个源文件）通过，wheel 与 sdist 构建通过。真实预检沿用已固定的执行镜像，
安装后的 doctor 退出 4，镜像构建记录保留其原有 wheel。

## M2 显式清理已停止的 Docker 资源

`harness cleanup --run RUN_ID` 使用原运行锁和只读盘点核对容器身份及卷挂载。删除前保存
资源计划，新卷通过创建标签绑定到原尝试。普通删除后重新确认不存在。若控制器中断或删除
响应丢失，可依旧计划重试，遇到替换资源、活动容器或外部挂载则保留现场。

原运行终态与历史保留。成功时原子提交 CLEANED 和清理事件，失败有单独审计记录。快照、
导出、数据库与原项目继续保留。真实 Docker 双卷隔离验收在 fixture 阶段退出 1，
daemon 缺内存、PID、CPU 限制，主体尚未运行。

新增 17 项离线清理契约，包括归属、挂载、等待、确认删除、响应丢失与完成事务失败。
清理、恢复、取消和工作区相关测试共 92 项通过。仓库外安装的 CLI 向真实 daemon
核对合成运行的资源缺失，返回 ABSENT，重复调用返回 ALREADY_CLEANED。
另用模拟 Docker 让控制进程在容器删除后以 91 退出，重开后只清理剩余卷；验证任务卷
清理前后的回写审阅来源哈希及文件条目一致。

最终 wheel 从仓库外运行完整离线回归，**1361 passed / 29 deselected**。Ruff、格式和
mypy（112 个源文件）通过，wheel 与 sdist 构建通过。真实预检沿用已固定的执行镜像。

## M1 只读审阅冻结变更

`harness diff RUN_ID` 读取已提交的变更、补丁和原快照。固定子进程核对发生变更的
文件内容并重建预期补丁，命令再对照 SQLite 事件和读取的产物。输出标明完整、未完整枚举
或补丁截断状态。移走原项目或清理 Docker 资源后仍可通过本地证据查看。

新增 15 项离线契约，覆盖实际脚本导出后的审阅、空导出、不完整变更、补丁截断、
旧事件绑定、篡改、链接和文本控制字符。全部使用本地工件或模拟 Docker。

仓库外安装后的 CLI 在可执行文件搜索路径为空、原项目目录已移走的情况下，成功读取完整、
工作区超限及补丁截断三类本地导出。SQLite 主库和两项导出文件的内容哈希保持一致。
Linux 上另验证了中文路径、CRLF 和二进制变更提示。
真实 Docker 用例已加入清理后的审阅步骤，当前严格预检仍缺内存、PID 和 CPU 限制，
在 fixture 阶段退出 1，测试主体尚未运行。

最终 wheel 从仓库外运行完整离线回归，**1376 passed / 29 deselected**。Ruff、格式和
mypy（113 个源文件）通过。wheel 和 sdist 构建通过，真实预检沿用已固定的执行镜像。

## M2 只读 OTLP 追踪导出

`harness trace RUN_ID --format otlp-json` 从一致的 SQLite 快照生成根 span、模型请求、
工具尝试、策略、工作区准备和上下文压缩。稳定 ID 关联原事件、工具及模型轮次，事件
范围保留未完成标志。区分服务报告的 token 用量、预算账本占用与按配置价格计算的费用。原有文本与 JSONL
时间线继续可用。

导出使用诊断字段白名单，覆盖合成凭据、未识别的异常和私有模型标识的泄露检查。
另验证重复动作的独立尝试、待结算预留、时钟回退及导出前后 SQLite 逻辑内容一致。
追踪相关定向测试共 20 项通过。

从仓库外使用安装包和空可执行文件搜索路径生成演示 trace。按 OTLP JSON 规则核对十六进制
标识，转换后以官方 ExportTraceServiceRequest 消息解析，共 11 个 span 和 3 个模型关联。
临时校验环境使用 opentelemetry-proto 1.45.2。另用本地模拟接收端返回 HTTP 503，
核对已失败示例的运行状态、SQLite 主库和 JSONL 时间线保持一致。远程 collector 端到端验收尚未运行。

最终 wheel 从仓库外运行完整离线回归，**1382 passed / 29 deselected**。Ruff、格式和
mypy（114 个源文件）通过。wheel 与 sdist 构建通过，原锁文件与执行镜像保持一致。

## M4 已观察项目结构记忆

`memory record-structure RUN_ID ATTEMPT_ID --project PROJECT` 接受有持久来源、非评测试次的
完整 `list_files` 结果。登记时逐项比对源目录下的冻结文件清单，保存文件总数和最多 32 条路径，
证据摘要覆盖原完整列表。新配置可只选用结构记忆，或在现有预算内引用结构和命令。
引用绑定符合来源的导入文件、镜像和策略，沿用修改后失效、禁用、删除和有界只读检索。

新增 12 项离线契约，覆盖登记与 CLI 生命周期、截断、筛选、伪造列表、快照漂移、项目/评测隔离、
预算、去重、受损来源和既有命令模式。记忆相关定向套件共 **82 passed**。真实 Docker 验收
新增结构参数。命令与结构两项均因环境缺少内存/PID/CPU 限制在预检阶段退出，未执行容器任务。

仓库外安装 wheel 后，在临时项目验证 worker 列表格式、登记 CLI 和独立检索进程。
预设运行证据包含 40 个文件，登记保留 32 条路径；匹配的导入快照可以引用，新增文件后
检索跳过旧记录，显式检查返回 `POSSIBLY_STALE`。此项使用合成运行证据和实际本地文件，
登记与检索的可执行文件搜索路径为空。
另用上一提交生成 SQLite 命令记忆，安装版读取到相同的记录字节与引用字段，重复登记及
既有配置 revision 一致。

最终 wheel 从仓库外运行完整离线回归，**1394 passed / 30 deselected**。Ruff、格式和
mypy（114 个源文件）通过。wheel 和 sdist 构建通过，原开发规格、依赖锁和执行镜像保持一致。

## M4 带来源的失败经验记忆

`memory record-failure` 接受经允许的 pytest 或 Python build 非零进程退出。核对 Docker 身份、
源策略、`tool.failed`、完整导入及冻结文件；如果来源有其他可能修改工作区的尝试、文件发生
变化或有基础设施错误，拒绝登记。记忆保留命令类别、参数、目录、退出码和来源证据。

只有显式选择失败或全部记忆模式时引用。历史退出码随来源附于预算内的派生视图，原始历史保留。
新增 14 项离线契约，覆盖允许的退出、日志排除、模拟与超时、篡改、失败基线、既有模式和评测隔离。
真实 Docker 扩至命令成功、结构及失败退出三项，均在内存/PID/CPU 限制预检阶段退出。

仓库外安装 wheel 后，以预设的 Docker 退出证据驱动实际 CLI 和隔离检索进程，验证登记、来源事件
匹配、文件检查、禁用、删除，以及来源消息和工具尝试保留。该检查将可执行文件搜索路径设为空。
上一提交生成的命令和结构记忆可原样读取，重新登记及既有配置 revision 一致。

记忆定向套件共 **96 passed**。最终 wheel 从仓库外运行完整离线回归，**1408 passed / 31 deselected**。
Ruff、格式和 mypy（114 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和执行镜像保持一致。

## M4 结构化模型摘要

实时模型运行可显式选择 `structured_summary`。超过输入阈值才触发，保留用户消息与最新完整工具组，
只向独立提示词提供早期完整组和已核验的上次摘要。验证目标、事实、修改文件、测试、失败与下一步
字段及来源 ID，重新核算视图。增量运行绑定原始消息范围、前一记录、模型配置、提示词版本和用量。

摘要与正常模型请求使用同一 SQLite 账本，调度前检查是否可同时容纳本次摘要和一次正常请求。
摘要提交、用量结算和来源审计同事务保存。离线 CLI 使用真实 SSE 协议适配器、预设 HTTP 响应和
模拟 Docker 传输，覆盖分批与增量、启动预算、伪造引用、格式错误、中断结算、OTLP 和已保存
最终回复的同 run 恢复。真实服务、成本收益和 Docker 隔离验收待补齐。

相关定向套件共 **85 passed**。安装版使用显式结构化摘要配置执行真实预检，确认已固定镜像可识别，
仍缺内存、PID 和 CPU 限制，CLI 退出 4。预检未创建控制目录，项目文件保持原样。
仓库外还用合成价格验证单次请求可承受、两次请求合计超限时返回 `MODEL_COST_BUDGET`，
模型调用和用量记录保持为空。

最终 wheel 从仓库外运行完整离线回归，**1418 passed / 31 deselected**。Ruff、格式和 mypy
（115 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和已固定执行镜像保持一致。

## M4 用户确认的文件保留约束

`memory record-constraint RUN_ID ATTEMPT_ID --preserve-file PATH --project PROJECT` 校验指定路径、
对应 `read_file` 的完整文件 hash 和冻结版本。登记在同一事务中保存确认事件和记忆，重复登记保留
已禁用状态。`confirmed_constraints` 或 `all_project_memories` 可在匹配的导入基线下引用。

12 项新离线契约覆盖显式确认、路径不符、模拟或错误 hash、跨项目与评测隔离、确认和记录的
原子性、去重、视图预算、基线变化、损坏及丢失确认事件。真实 Docker 用例增加约束参数，
四项均在缺少内存/PID/CPU 限制的预检中退出，测试主体未运行。

记忆定向套件共 **108 passed**。仓库外安装版核对带中文和空格路径的 worker 完整文件 hash，
在预设 Docker 读取证据下验证 CLI 确认和只读检索。新增文件后跳过历史引用，显式检查返回
`POSSIBLY_STALE`。登记和检索使用空可执行文件搜索路径。
上一提交生成的测试命令、结构和失败记忆可原样读取与重新登记，既有 `observed_all` 配置 revision 一致。

安装版长历史夹具再次触发结构化摘要，保守 UTF-8 字节估算由 16,768 降至 4,667（阈值 7,400），
视图消息从 11 条变为 4 条。四次模拟摘要共报告 48 token，按合成价格入账 0.000112 美元。
原始历史完整保留。真实模型的成本和质量影响尚未实测。

最终 wheel 从仓库外运行完整离线回归，**1430 passed / 32 deselected**。Ruff、格式与 mypy
（115 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和已固定执行镜像保持一致。

## M5 PowerShell 验收入口

`scripts/windows_acceptance.ps1` 调用已安装 CLI，保存平台和版本信息、每步退出码、输出与报告。
离线模式检查 CLI、状态和追踪，接入 Windows CI。Docker 模式只运行新建的 CRLF 合成项目，
覆盖冻结 diff、回写冲突、显式审批、回写与资源清理，可指定不同盘符的证据和项目父目录。

取消模式区分活跃控制器协调和 Ctrl+C 后重新打开的检查。后者记录已实际运行的容器，核对
原尝试、调用恢复与取消，并保留未确认状态。只有持久取消确认后才清理。Windows 原生文件适配
和实机验证仍待完成。 [验收手册](WINDOWS.md)

8 项离线契约覆盖 CLI 和保留证据、无 Docker 预检、参数校验、合成回写审批流程，以及恢复状态分支。
从仓库外用 PowerShell 7.4.22 Linux 执行入口，Offline 退出 0，Docker、CancelActive 和
CancelStart 均在真实 Docker 资源预检退出 4，缺少内存/PID/CPU 限制。CancelVerify 对非夹具目录退出 2。
该执行环境保留 `windows_phase_status=NOT_RUN_PLATFORM`。本地未发起远程 CI 或真实模型请求。

另从仓库外用安装版 CLI 和合成 Docker 传输运行完整 Docker 验收流程。Linux 文件真正执行
冲突检查与原子回写，冲突退出 7，准备和未批准执行退出 3，批准后的回写退出 0、写入一项，
宿主文件按预期保留 CRLF。资源清理和原 run 查询均返回 0，清理证据来自合成传输。

最终 wheel 从仓库外运行完整离线回归，**1438 passed / 32 deselected**。Ruff、格式与 mypy
（115 个源文件）通过。wheel 和 sdist 构建通过，验收脚本随 sdist 提供。

## M5 Windows 原生项目快照读取

现有可信快照 worker 在 Windows 上通过本地盘符和保留的祖先句柄打开项目。目录按句柄枚举，
文件由 `NtCreateFile` 相对父句柄打开，禁用 reparse traversal，比较同卷文件 ID、元数据和读取版本。
沿用公共路径限制、入口数与字节限额、哈希 blobs 和确定性归档。Windows 普通文件按不可执行导入。

离线测试覆盖目录记录布局、恶意偏移、保留设备名、网络根、相对打开参数、排除、替换与迟到编辑、
限额及归档字节。Windows 专用测试覆盖直接/worker 快照、中文空格与 CRLF、硬链接、根和祖先
reparse point 以及并发写句柄。后者需要原生 Windows 执行。Windows 生产入口仍依赖后续控制目录与回写适配。

快照、归档及 worker 的定向套件共 **51 passed / 4 skipped**。安装包用模拟 Windows 句柄生成
包含中文、空格和 CRLF 的快照，再由独立归档 worker 读取，验证原始字节和 POSIX 归档模式 0644。
另以含 CRLF、二进制、执行位和排除项的同一 POSIX 源目录比较上一提交 `a993e3d`，除生成 ID 外的
清单及完整归档字节一致。真实 Docker 预检继续返回 4，固定镜像可识别，内存/PID/CPU 限制缺失。

最终 wheel 从仓库外运行完整离线回归，**1460 passed / 4 skipped / 32 deselected**。Ruff、格式和
mypy（117 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和执行镜像保持一致。

## M5 Windows 控制目录只读核验

共同的控制目录读取接口复用 Windows 原生句柄打开已保存配置、脚本、清单和 blobs。沿用相对名称、
单文件大小、原始字节与 hash 核对。读取同卷普通文件，拒绝重解析点、硬链接与版本变化。
`harness diff` 通过该接口读取冻结变更，仍由独立 worker 读取和重建补丁，再核对 SQLite 审计。

结果凭据删除与导出发布仍走 POSIX 写接口，显式要求目录描述符。增加 15 项离线契约，覆盖有界
读取和拒绝分支、运行配置 hash、Windows 读取路径与独立 diff 核验，以及写操作不会误用当前目录。
两项原生 Windows 读核验待实机运行。Windows 运行配置写入、导出发布和原子回写仍待适配。

定向套件共 **75 passed / 2 skipped**。仓库外使用安装版 CLI，在源项目目录已移走、可执行文件搜索
路径为空时读取冻结 diff，主数据库和导出文件内容 hash 一致。篡改补丁时 CLI 退出 6。
真实 Docker 预检返回 4，固定镜像可识别，仍缺内存/PID/CPU 限制。

最终 wheel 从仓库外运行完整离线回归，**1475 passed / 6 skipped / 32 deselected**。Ruff、格式和
mypy（117 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和执行镜像保持一致。

## M5 Windows 控制文件独占创建与结果凭据清理

运行配置、脚本、公开模型描述、恢复快照复制文件与 Docker 执行结果凭据接入原生文件写入。
在已打开的控制目录中独占创建临时文件，写入原始字节、刷盘，再以禁止替换的方式发布最终名称。
失败时只清理该次写入持有的句柄。凭据清理核对同卷、普通文件及单链接。配置与脚本沿用原身份
及审计绑定，凭据继续检查执行身份、内容校验值及所引产物。

定向套件验证短写、刷盘失败、已有目标、异常类型、路径约束与审计唯一性，共 **102 passed / 3 skipped**。
新增原生 Windows 凭据用例与既有配置/脚本用例待实机执行。真实 Docker 预检返回 4，固定镜像可识别，
缺少内存、PID 和 CPU 限制。Windows 运行入口仍待冻结导出和恢复适配，宿主原子回写独立推进。

从仓库外用安装版与上一提交交叉读取彼此保存的执行结果凭据，核对序列化字节一致、重复保存不覆盖、
两版可清理对方已保存的凭据。安装版对经过符号链接的 POSIX 控制目录拒绝保存和删除，原凭据保持原样。

最终 wheel 从仓库外运行完整离线回归，**1481 passed / 7 skipped / 32 deselected**。Ruff、格式和
mypy（117 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和执行镜像保持一致。

## M5 Windows 冻结导出发布与中断保留

Windows 控制目录支持独占创建导出尝试。发布和归回使用源目录及目标目录的原生句柄，核查同卷、
类型与链接数，禁止替换已存在的目标。POSIX 通过父目录描述符打开归档和尝试，沿用原目录刷盘。
发布位置须符合原运行的尝试目录布局。按 Windows 文档调整共享重命名缓冲区长度，也覆盖控制文件写入。

定向套件共 **52 passed / 5 skipped**，覆盖原进程中断后归回与重试、候选归档硬链接、
重解析点、移动时冲突和 Windows 句柄参数。新增两项原生 Windows 用例待实机运行。
真实 Docker 预检返回 4，固定镜像可识别，缺少内存、PID 与 CPU 限制。

在仓库外使用安装版和上一提交交替准备、发布、归回和再发布导出目录。合成归档包含 CRLF 文件，
独立 `verify-diff` worker 在归回前后核对相同的变更 hash 和补丁字节，原项目文件保持原样。

最终 wheel 从仓库外运行完整离线回归，**1485 passed / 9 skipped / 32 deselected**。Ruff、格式和
mypy（117 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和执行镜像保持一致。

## M5 Windows 运行、恢复与检查点入口

新运行、同 run 续接、恢复卷捕获和检查点重启接入 Windows 宿主文件接口。新运行先做严格 Docker 预检，
随后用原生句柄检查项目和状态路径，在分配运行状态前拒绝重解析点和路径重叠。
显式脚本使用有界读取和单链接普通文件核对。Docker 探测和传输通过 `PATH` 的绝对目录查找 `docker.exe`。

已有脚本运行、结果补记与同 run 续接、导出恢复、检查点重启契约在 Windows 离线 CI 中启用。
定向套件共 **163 passed / 6 skipped**，覆盖模拟 Windows 路径检查、拒绝同名 Docker 程序及
链接脚本、原执行尝试恢复和检查点重启。从仓库外用安装版 CLI 运行真实预检，未创建状态目录，
合成项目的 CRLF 文件字节保持原样。
真实 Docker 预检退出 4，固定镜像可识别，缺少内存、PID 和 CPU 限制。Windows 实机验收仍待运行，
宿主项目回写接口继续保留平台检查。

最终 wheel 从仓库外运行完整离线回归，**1493 passed / 9 skipped / 32 deselected**。Ruff、格式和
mypy（118 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和执行镜像保持一致。

## M5 Windows 回写前的只读审查

`review-apply` 在 Windows 使用原生目录句柄核对受影响的目标路径。项目身份绑定规范路径、
卷和文件 ID。拒绝重解析点、硬链接、目录替换、大小写与短名称别名。结果继续区分当前基线匹配、
候选已存在、冲突和无变化，文件字节与冻结来源按原限额验证。

定向套件共 **251 passed / 4 skipped**，包括 Windows 句柄模拟、独立 worker 协议、原有 Linux
回写和回滚。Windows 审查报告当前 POSIX 权限为空，审批准备在持久化前退出 4。既有审查契约已启用
Windows 离线 CI，原生用例待实机运行。真实 Docker 预检返回 4，仍缺内存、PID 和 CPU 限制。

在仓库外以安装版与上一提交读取同一份合成 POSIX 冻结证据，核对 CRLF 基线和用户编辑冲突的完整
审查字段。除观察时间外结果一致。空可执行文件搜索路径下，项目文件和 SQLite 业务记录保持原样。

最终 wheel 从仓库外运行完整离线回归，**1506 passed / 9 skipped / 32 deselected**。Ruff、格式和
mypy（119 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和执行镜像保持一致。

## M5 Windows 审批方案与平台绑定

`prepare-apply` 复用可信 Windows 审查，持有控制目录和项目句柄，复核根身份后保存独立方案及审批。
`windows-text-apply-v1` 绑定当前文件观察、冻结候选和审批。执行能力为 false 时保留审批，
CLI、写入 worker 和操作状态入口均拒绝启动当前 Windows 方案。

定向套件共 **212 passed / 1 skipped**，覆盖模拟 Windows 的申请/批准、替换根目录、无效文件观察及
跨平台执行拒绝。新增原生 Windows 准备用例待实机运行。仓库外以安装版打开上一提交保存的 POSIX
方案和审批，方案字节、操作身份及审批绑定一致。用该旧审批真实执行 Linux 三文件回写，创建、更新、
删除均通过，更新文件保留 CRLF。真实 Docker 预检返回 4，仍缺内存、PID 和 CPU 限制。

最终 wheel 从仓库外运行完整离线回归，**1512 passed / 10 skipped / 32 deselected**。Ruff、格式和
mypy（119 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和执行镜像保持一致。

## M5 Windows 经审批的新建、删除和保留原件

Windows `apply` 在按项目根身份命名的互斥量下复查审批方案和目标，持久化文件意图后执行。
新建通过同目录刷盘和禁止替换的发布完成。删除通过独占验证过的原件句柄把文件移入本操作的同卷
备份，保持原件身份，核对最终路径。未经批准或需要替换已有内容时保留原状态和审批。

定向套件共 **205 passed / 3 skipped**。合成 Windows 测试覆盖同名用户文件、迟到编辑、删除移动后
中断和重试查询，另核对 Windows 独占打开、重命名参数及互斥量忙状态。从仓库外使用上一提交保存的
Windows 审批方案，安装版通过模拟句柄创建文件并移走原件，保留原 CRLF 字节。

Windows 原子更新、恢复审查、回滚和原生验收仍待完成。真实 Docker 预检返回 4，仍缺内存、PID 和 CPU 限制。

最终 wheel 从仓库外运行完整离线回归，**1520 passed / 11 skipped / 32 deselected**。Ruff、格式和
mypy（120 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和执行镜像保持一致。

## M5 Windows 回写中断后的只读恢复核对

`review-apply-recovery` 使用原生句柄核对已记录的项目、父目录、当前文件和同卷保留件。Windows 观察
保留文件内容与版本 hash，POSIX 权限为空。采用共同规则区分已记录结果、未派发、未决意图和当前偏离。
已移动原件但尚未记录完成时，审查保留未决状态，记录和文件保持原样。

定向套件共 **158 passed / 2 skipped**，覆盖删除中断、迟到编辑、备份缺失、重解析点与读取期间变更。
安装版读取上一提交生成的 POSIX 恢复观察、回滚方案和审批，序列化及绑定一致。在合成项目中使用该旧
审批真实完成三个文件的 Linux 回滚，保留 CRLF。Windows 原生验收仍待执行，真实 Docker 预检因缺少
内存、PID 和 CPU 限制返回 4。

最终 wheel 从仓库外运行完整离线回归，**1527 passed / 12 skipped / 32 deselected**。Ruff、格式和
mypy（120 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和执行镜像保持一致。

## M5 Windows 新建与删除的独立回滚审批

`prepare-rollback` 为确认的新建与删除生成逆向方案，绑定原回写、项目根身份、完整范围及当前文件
与保留原件的内容和版本 hash。保存前复查项目根身份，遇到偏离、未决日志或平台证据混用时拒绝。
当前 Windows 回滚执行退出 4，审批保留，项目文件不变。

定向套件共 **81 passed / 2 skipped**，覆盖 Windows 句柄模拟、根目录替换、未决或偏离的证据、
执行前审批保留与 POSIX 回滚。在仓库外使用安装版读取上一提交保存的 Linux 回滚方案和审批，方案
序列化、观察 hash 和审批绑定一致。旧审批真实完成三文件回滚，原 CRLF 保留。
安装版用模拟 Windows 句柄验证 CLI 流程，准备／批准／回滚／查询分别返回 3／0／4／0，批准未消费。

Windows 原生验收仍未运行。真实 Docker 预检返回 4，当前守护进程缺少内存、PID 和 CPU 限制。

从仓库外运行最终 wheel 的离线回归，**1532 passed / 13 skipped / 32 deselected**。Ruff、格式和
mypy（120 个源文件）通过。wheel 与 sdist 构建通过，原开发规格、依赖锁和执行镜像保持一致。

## M5 Windows 经批准回滚新建与删除

回滚执行共用 Windows 回写的项目根互斥量，审批前核对原完整观察和回滚槽。已创建的文件通过原句柄
移入同卷回滚槽，已删除的原件通过原句柄移回空闲目标。两类操作均禁止替换同名文件，保留原生文件
身份和内容。逐文件保存意图和结果，持久记录成功前再复查完整范围。中断保留未决意图，取消停止后续派发。

定向回归 **190 passed / 4 skipped**。覆盖同字节文件替换、原槽变化、预存回滚目录、迟到同名文件、
移动后中断、文件间取消和最终版本偏离。安装版读取上一提交保存的 Windows 方案与审批，验证序列化
和绑定一致，随后通过模拟句柄执行两项逆向移动，保留文件身份和 CRLF。安装版也用上一提交保存的
Linux 审批实际完成三文件回滚，保留原 CRLF。

Windows 原子替换、回滚恢复审查、续写和实机验收仍待补齐。真实 Docker 预检返回 4，当前守护进程
缺少内存、PID 和 CPU 限制。原开发规格、依赖锁和执行镜像保持一致。

从仓库外运行最终 wheel 的离线回归，**1543 passed / 14 skipped / 32 deselected**。Ruff、格式和
mypy（121 个源文件）通过，wheel 与 sdist 构建通过。

## M5 Windows 回滚后的只读恢复审查与版本证据

`review-rollback-recovery` 在 Windows 上通过原生句柄核对项目根、父目录、当前路径和两类保留槽。
回滚在结果事务内记录移动后的内容与版本。即使字节相同，替换过的原件或候选也会标为偏离。
旧日志保留原完成记录，缺少版本证据时报告 `RECORDED_RESTORE_VERSION_UNKNOWN`。
未决意图保持未知，审查无需改动项目、审批和日志。

定向回归 **194 passed / 5 skipped**。安装版读取上一提交生成的审查报告、Linux 续写方案和审批，
序列化及绑定一致，实际执行剩余一项恢复。对上一提交完成的模拟 Windows 回滚，安装版读取旧日志并
报告版本未知，未写入控制或项目。Windows 实机未运行。真实 Docker 预检返回 4，仍缺内存、PID 和 CPU 限制。

从仓库外运行最终 wheel 的离线回归，**1547 passed / 15 skipped / 32 deselected**。Ruff、格式和
mypy（121 个源文件）通过，wheel 与 sdist 构建通过。原开发规格、依赖锁与执行镜像保持一致。

## M5 Windows 已确认部分回滚的首代续写

`prepare-rollback-continuation` 为剩余未派发动作生成 `windows-text-rollback-continuation-v1`
计划。已完成动作的观察须与原生版本结果日志一致，已腾空的原备份槽也纳入核对。共享项目锁下
重新核对完整观察，移动前后验证前序槽，完成前检查所有路径、前序槽和本次槽。

定向回归 **200 passed / 6 skipped**，覆盖先恢复删除和先撤销新建、同字节替换前序候选、意图后
前序槽迟到变化、伪造版本证据，以及已移动
但未记录结果的情况。安装版以此前提交产生的已确认 Windows 部分回滚日志准备并执行剩余动作，
在模拟句柄下保留原操作、前序文件身份和 CRLF。安装版读取旧 Linux 续写审批并完成真实文件恢复，
序列化与审批绑定一致。

多代续写、Windows 原子替换与实机验收仍待完成。真实 Docker 预检返回 4，当前守护进程缺少
内存、PID 和 CPU 限制。

从仓库外运行最终 wheel 的离线回归，**1553 passed / 16 skipped / 32 deselected**。Ruff、格式和
mypy（121 个源文件）通过，wheel 与 sdist 构建通过。原开发规格、依赖锁与执行镜像保持一致。

## M5 Linux 与 Windows 多代回滚续写

续写可以引用上一代续写计划。每代使用新审批，只写此前尚未派发的文件。读取控制证据时只沿绑定
的前序链核对，把历代审批和日志纳入组合 hash。各路径保留各代槽位观察，包括已确认的文件和空槽。
任何未决意图、版本偏离或无进展取消均拒绝继续生成下一代。

定向回归 **194 passed / 5 skipped**。Linux 实际文件操作及 Windows 句柄模拟均验证了三次独立
续写。覆盖最早一代槽位同字节替换、最早审批记录变化和遗漏历史槽位。仓库外安装版在 Linux 上
通过九次独立续写恢复十个文件，所有保留槽匹配。上一提交保存的 Linux 首代审查、方案、审批绑定
按原格式读取，并继续执行第二代。该提交的 Windows 首代批准也通过新包在模拟句柄下执行。

Windows 实机未运行。真实 Docker 预检返回 4，当前守护进程缺少内存、PID 和 CPU 限制。
未决回写恢复、版本清理和 Windows 原子替换继续待完成。

从仓库外运行最终 wheel 的离线回归，**1558 passed / 17 skipped / 32 deselected**。Ruff、格式和
mypy（121 个源文件）通过，wheel 与 sdist 构建通过。原开发规格、依赖锁与执行镜像保持一致。

## M5 未决回写的显式观察决定

`record-apply-recovery` 根据恢复报告登记 `accept-result` 或 `accept-baseline`。可信进程持项目锁
重新核对版本，SQLite 事务再次核对原操作及控制证据，再写入独立 `apply.recovery_decided` 事件。
原文件、审批、`APPLY_INCOMPLETE`、未决 `INTENT` 和未知计数照旧保留。同一决定重试返回原记录，
`inspect-apply-recovery-decision` 可直接查询审计。

定向回归 **157 passed / 4 skipped**，覆盖 Linux 进程在文件效果前后终止、同字节替换、缺少保留原件、
冲突决定及锁竞争。Windows 句柄模拟
验证了已移动删除原件的决定，原生用例仍待运行。安装版读取上一提交生成的原恢复报告，观察序列化与
hash 一致，登记后原控制证据和两个文件版本均保持原样。

未决恢复执行、版本清理和 Windows 原子替换仍待补齐。真实 Docker 预检返回 4，当前守护进程
缺少内存、PID 和 CPU 限制。

从仓库外运行最终 wheel 的离线回归，**1565 passed / 18 skipped / 32 deselected**。Ruff、格式和
mypy（123 个源文件）通过，wheel 与 sdist 构建通过。原开发规格、依赖锁与执行镜像保持一致。

## M5 已登记回写决定的独立回滚

`prepare-rollback --recovery-decision-id` 按新观察验证决定，创建绑定完整记录的独立审批。
接受结果时将该文件纳入逆向动作。接受基线时仅回滚此前已确认的写入，保留目标和暂存件。
执行前核对项目版本，消费审批、记录意图及结束事务复核决定。回滚续写继承绑定，原回写的
`APPLY_INCOMPLETE`、`INTENT` 和未知数量保留。

定向回归 **125 passed / 5 skipped**。覆盖真实 Linux 恢复、决定或同字节文件替换引起的冲突、
基线接受后仅恢复已确认前缀，以及 Windows 句柄模拟中的删除回滚与续写。安装版使用上一提交的
决定和独立审批恢复 Linux 原件，原审计及 CRLF 保持可核对。旧 Linux 和 Windows 回滚方案及审批
按原格式读取并验证旧执行路径。

Windows 实机未运行。真实 Docker 预检返回 4，当前守护进程缺少内存、PID 和 CPU 限制。
未决回写续跑、版本清理和 Windows 原子替换继续待完成。

从仓库外运行最终 wheel 的离线回归，**1572 passed / 19 skipped / 32 deselected**。Ruff、格式和
mypy（123 个源文件）通过，wheel 与 sdist 构建通过。原开发规格、依赖锁与执行镜像保持一致。

## M5 未决回写决定后的独立续跑

`prepare-apply-resume` 把原操作、观察决定、实际版本及冻结候选绑定到新审批。已确认及已接受的
结果记为跳过，只写其他文件并核对原保留槽。原 `APPLY_INCOMPLETE`、`INTENT`、未知写入数和审批
仍可独立核对。执行时重新核对决定和版本，跳过路径的迟到编辑会让完成检查拒绝成功。

定向回归 **132 passed / 5 skipped**。覆盖 Linux 接受基线或结果后的续跑、同字节替换、保留槽变化、
审计变化、无剩余动作和已跳过文件的迟到编辑。Windows 句柄模拟验证了接受删除后只写剩余新建文件。
安装版用上一提交登记的决定新建审批，只写一个剩余 Linux 文件，已接受文件与备份的 inode 和字节保留。
原 `apply-plan-v1` 及旧回滚方案、审批格式保持兼容。

Windows 原生用例未运行。真实 Docker 预检返回 4，守护进程仍缺内存、PID 和 CPU 限制。
版本清理和 Windows 原子替换仍待完成。

从仓库外运行最终 wheel 的离线回归，**1580 passed / 20 skipped / 32 deselected**。Ruff、格式和
mypy（123 个源文件）通过，wheel 与 sdist 构建通过。原开发规格、依赖锁与执行镜像保持一致。

## M5 保留版本清理审查与独立审批

`review-version-cleanup` 核对原回写保留件或回滚候选槽，标示缺失、偏离、恢复所需和仍在使用的版本。
`prepare-version-cleanup` 以完整审查 hash 和显式索引绑定一个版本，事务内重新检查来源和活跃引用。
`host.version-cleanup` 审批与 `version_cleanup.prepared` 审计同事务保存，可独立查询。当前执行能力为
`false`，没有删除保留件。

定向回归 **170 passed / 4 skipped**。覆盖同字节替换使旧审查失效、迟到编辑、事务内新增依赖、
部分回滚祖先槽和未完成回写续跑引用。安装版使用上一提交生成的 Linux 保留件，实际完成审查和通用审批，
来源审计、文件身份及 CRLF 保留。Windows 句柄模拟核对回滚保留版本，原生用例待实机执行。

清理执行及 Windows 原子替换仍待完成。真实 Docker 预检返回 4，当前守护进程缺少内存、PID 和 CPU 限制。

从仓库外运行最终 wheel 的离线回归，**1587 passed / 21 skipped / 32 deselected**。Ruff、格式和
mypy（126 个源文件）通过，wheel 与 sdist 构建通过。原开发规格、依赖锁与执行镜像保持一致。

## M5 已审批保留版本的清理执行

`execute-version-cleanup` 在项目锁内核对精确版本和活跃引用，在持久声明槽位的同一事务中消费审批。
Linux 使用读租约及私有槽确认删除，已存在的可写句柄和同字节替换都会阻止清理。Windows 使用独占
句柄发起删除并重新核对原槽。进程退出仍未确认时，结果可查询为 `CLEANUP_INCOMPLETE`，删除数为
`null`，Linux 暴露用于核对的私有槽路径。并发回滚准备和回写续跑检查已声明的槽位。

清理定向回归 **17 passed / 2 skipped**，覆盖 Linux 原件和回滚候选、迟到替换、回滚引用、无审批、
已有可写句柄，以及实子进程移入私有槽后退出。安装版读取并消费 `e08a302` 已保存的审批，删除一个
槽且保留当前文件的 inode、CRLF 和原审计。Windows 句柄模拟通过，原生 Windows 用例待实机运行。

Windows 原子替换和回滚未决效果的人工决策仍待完成。真实 Docker 29.9.2 可达，固定镜像可用，
严格预检因缺内存、PID 和 CPU 限制返回 4。单独运行真实候选评分用例时，预检还报告 local10 的
固定评分镜像 `IMAGE_NOT_LOCAL`，未启动任务。规格中的真实任务、独立评分和实际模型批次仍待验收。

从仓库外运行安装 wheel 的完整离线回归，**1597 passed / 22 skipped / 32 deselected**。
Ruff、格式、mypy（127 个源文件）和 wheel/sdist 构建通过。原开发规格、依赖锁与执行镜像保持一致。

## M5 Windows 已审批的原子更新

需要更新已有文件的 Windows 方案使用 `windows-text-apply-atomic-v2`。执行在消费审批前检查本地卷
事务能力，写入文件意图后暂存候选。在同一文件事务内发布候选并保留原件，提交前核对两份文件各自的
身份、内容和受支持的属性。失败保留中断记录。原生工作进程还有独立的安装包用例。

安装包定向回归 **47 passed / 6 skipped**，覆盖事务接口模拟、属性和命名流保护、迟到编辑、卷能力不足、
提交后中断窗口、恢复查询和 PowerShell 验收流程。安装版可原样读取 `4bbd246` 保存的 v1 更新计划
及其审批绑定。PowerShell Docker 验收新增对原件身份、CRLF 和恢复审查结果的检查。

Windows 实机测试尚未运行，Windows 更新的受控回滚和未决回滚处置仍待完成。真实 Docker 预检返回 4，
当前守护进程缺少内存、PID 和 CPU 限制。local10 固定评分镜像与实际模型验收仍待处理。

从仓库外运行安装 wheel 的完整离线回归，**1610 passed / 24 skipped / 32 deselected**。
Ruff、格式、mypy（128 个源文件）和 wheel/sdist 构建通过。原开发规格、依赖锁与执行镜像保持一致。

## M5 Windows 原子更新的独立回滚

确认的更新可以准备独立回滚审批。执行使用同一原生文件事务将原件移回项目，并把被替换的候选
保留在本次回滚槽。结果日志同时记录两个版本 hash，恢复审查和多代续写核对两者，候选清理以被
移走的精确版本为准。卷能力不足在消费审批前拒绝，事务完成但控制器中断则保留 INTENT 和未知计数。

定向回归 **53 passed / 7 skipped**。覆盖事务后中断、迟到编辑、同字节替换两种文件、独立续写审批、
候选清理引用和 Windows 验收脚本分支。安装包原样读取 `7cab111` 已完成的 Windows 回滚计划、审批和
日志。PowerShell 验收已纳入 CRLF 更新恢复与文件身份核对，Windows 原生用例仍待实机运行。

真实 Docker 预检返回 4，当前守护进程缺少内存、PID 和 CPU 限制。回滚未决效果的人工决定、Windows
端到端及真实 Docker、独立评分和经授权的实际模型试跑继续待验收。

从仓库外运行安装 wheel 的完整离线回归，**1617 passed / 26 skipped / 32 deselected**。
Ruff、格式、mypy（128 个源文件）和 wheel/sdist 构建通过。原开发规格、依赖锁与执行镜像保持一致。

## M5 未决回滚的人工观察决定

`review-rollback-recovery` 为未决意图提供稳定观察 hash。`record-rollback-recovery` 持项目锁重做观察，
根据当前文件、原件、回滚候选和历代关联槽核对 `accept-before` 或 `accept-restored`，再将决定写入
`rollback.recovery_decided`。原 `INTENT`、历史终态和未知写入数保留，登记与查询均不写项目文件。

安装包定向回归 **86 passed / 3 skipped**。验证 Linux 的新建、更新和删除逆向动作共六个实际进程退出
窗口、错误选择、迟到编辑、项目锁、CLI 登记和只读查询，以及 Windows 事务前后两种句柄模拟。
安装版登记了 `34312c8` 产生的真实未决回滚，文件身份和 CRLF、原操作视图与审批保留。基于决定的
独立续写仍待接入。

真实 Docker 预检返回 4，缺少内存、PID 和 CPU 限制。Windows 及 Docker 端到端、local10 独立评分与
经授权的真实模型批次继续待验收。

从仓库外运行安装 wheel 的完整离线回归，**1627 passed / 26 skipped / 32 deselected**。
Ruff、格式、mypy（130 个源文件）和 wheel/sdist 构建通过。原开发规格、依赖锁与执行镜像保持一致。

## M5 使用未决回滚决定续写

`prepare-rollback-continuation --recovery-decision-id` 为当前决定及剩余范围准备独立审批。
接受回滚前状态时重试该文件，接受已恢复状态时保留该文件的身份和关联槽。新操作每次写入前
核对完整观察及各代保留版本，原 `ROLLBACK_INCOMPLETE` 和未知计数继续可查。

安装包定向回归 **56 passed / 3 skipped**，覆盖 Linux 实际中断前后、Windows 句柄模拟、旧决定失效、
保留版本同字节替换和独立 CLI 审批。安装包读取 `dac29c1` 的既有续写计划并消费原审批，只恢复既有
审批选择的一个 Linux 文件。原计划 hash、审批绑定及前序文件身份保持一致。

新增 APP02 真实 Docker 来源用例。在第二个文件写入后、结果落库前终止真实宿主控制进程，下一次
审批只继续写第三个文件。宿主中断和续写已在合成冻结输入上通过，真实用例在严格预检退出，主体
保持 `BLOCKED_ENVIRONMENT`。显式选择的 33 个非付费 Docker 用例均在预检退出。local10 评分预检返回 4，
评了 0 项。Windows 实机和已授权真实模型批次待运行。 [验收环境](ENVIRONMENT.md#2026-11-18-最终验收预检)

从仓库外运行安装 wheel 的完整离线回归，**1634 passed / 27 skipped / 33 deselected**。
Ruff、格式、mypy（130 个源文件）和 wheel/sdist 构建通过。原开发规格、依赖锁与执行镜像保持一致。

## 源码包独立安装复核

从 `8b16a13` 的 sdist 解包，核对全部 371 个跟踪文件。使用 Python 3.12.14 新建环境，从锁文件
离线安装并校验运行依赖，再从解包目录重建 wheel。重建产物的 SHA-256 为
`5604768db54a4e2bf99d0265d85a3ee23a19e1b9925cf1fdadc814de26ec8c06`，与运行完整离线回归的产物一致。

从源码目录之外运行安装版，`Offline` 验收的帮助、诊断、演示、状态与追踪步骤均返回 0。
证据标记 `windows_phase_status=NOT_RUN_PLATFORM`。`eval inspect-fixtures` 确认 10 个 local10 夹具结构
有效，未创建控制目录。恢复云端执行机后，实际 Docker 严格预检仍返回 4，评分镜像仍是
`IMAGE_NOT_LOCAL`。 [剩余验收条件](ENVIRONMENT.md#2026-11-18-最终验收预检)
