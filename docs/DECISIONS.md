# 实施决策

## 2026-11-16：首轮交付 M0

仓库为空。采用附件确定的 Python 单包架构，先固定 Python 3.12（本机 3.12.14）；声明
范围为 >=3.12,<3.13。uv.lock 由实际依赖解析生成。Windows 同版本离线 CI 已配置，未实测。

Docker daemon 可访问，但 MemoryLimit/PidsLimit/CpuCfsQuota 均为 false，不满足强制资源
约束。选择完成 M0 并将 M1 保持 BLOCKED_ENVIRONMENT，不弱化限制、不改为宿主执行。
镜像准备与 DockerRunner 等待具备验收条件后实施。

## 2026-11-16：模拟执行入口显式隔离

测试和 `demo` 使用 InMemoryRunner；模拟文件为字符串字典，命令为 argv 精确匹配的预设
结果。真实 `run` 返回错误，不能自动选择此替身。没有网络模型或 API Key 时不妨碍离线验证。

## 2026-11-16：原子状态用例与阶段接口

StateStore 在 M0 暴露原子用例方法，由 SQLiteStore 内部事务绑定事件；不让核心循环跨异步
等待持有 SQLite 事务。先实现当前使用的会话、run、消息、attempt、事件、usage 和迁移表。
审批、artifacts、执行身份/UNKNOWN 状态和完整恢复协议按 M1/M2 增加，不创建未使用占位类。

未知 token/费用保留 null。模型失败请求也记录一次 request 和 unknown usage。模型错误
无自动重试，避免在部分流或不确定计费时重复请求。真实服务价格/预算协议留在 M3。

## 2026-11-16：控制器超时保留不确定性

等待模型超时可停止为 BUDGET_EXCEEDED；工具已进入执行时超时则保留 STARTED，并进入
RECOVERY_REQUIRED。不能把协程被取消当成真实执行实体已经停止。M0 不提供 resume，禁止
重放未完成 run；真实 reconcile 和取消协调必须在后续阶段补齐。

## 2026-11-16：M1 环境受阻时先完成可验证边界

后续目标继续推进时，先独立实现字节快照、受控归档导出和固定 Docker 参数构造，并以小规模
恶意输入测试约束。它们不调用目标项目代码，不构成宿主工具 fallback，也不替代真实容器
验收。M1 保持 PARTIAL / BLOCKED_ENVIRONMENT，生产入口继续拒绝。

Linux 使用 descriptor-relative traversal 与 O_NOFOLLOW，Windows 缺少相同 API 时先明确
拒绝，而不是静默使用存在链接竞态的路径拼接。跨平台安全快照适配留待有 Windows 环境时
实现验证。F01/F04 为可审阅的最小草案，未运行的失败/通过预期不写成实测成绩。

Docker CLI 可能从用户 config 自动向新容器注入代理环境变量。固定计划覆盖大小写 proxy
字段为空值，后续真实测试仍需 canary 验证；不把只检查 argv 当作凭据隔离通过。

## 2026-11-16：继续云上实现，验收状态分开记录

用户明确选择继续云端开发，无需搬迁整个项目。资源能力只阻塞真实沙箱验收，后端、镜像准备
与离线协议检查继续推进；不因同一已知环境问题提前停止所有开发。阶段分别记录实现和验证
状态，不把 fake transport 或镜像构建成功计为 Docker 隔离通过。

Runner 新增 prepare_execution / result_committed：创建完成后先保存稳定身份，再启动执行；
结果事务失败时保留容器，不删除恢复证据。可选执行身份字段兼容已有 schema=1 JSON，
没有改变 SQL 表结构或伪造迁移版本。完整审批/UNKNOWN/reconcile 仍属于 M2。

快照与导出使用固定可信 Python 模块的独立进程，硬超时会回收该子进程；目标模块和启动脚本
不进入控制面。容器内 worker 的文件/搜索操作与命令使用同一任务卷和固定 DockerSpec。

镜像准备可联网，运行中工具不联网。云代理 CA 只通过可选 BuildKit secret 提供给 pip，
不关闭 TLS、不 COPY 到镜像层、不作为运行时 env。基础镜像 digest 取自真实 registry 响应；
系统包版本记录在镜像内，最终执行身份使用不可变 image ID。

## 2026-11-16：显式脚本入口与预算证据

在真实 API 接入前使用显式有界 JSON ScriptedModel 接通生产 Docker CLI。脚本为纯数据，
不自动发现或执行目标仓库配置；保存规范化 hash 与副本，不保留重复的完整模型请求历史。
预检先于状态/项目准备，镜像报告与配置引用绑定，防止复用其他镜像的预检结果。

命令前后与长命令工作区软限额检查是生产后端的强制组成。后置检查先保留实际命令结果，
再停止下一步调度。预算耗尽保存已经产生的 diff；工作区超限时保存不完整报告并跳过全卷
复制。未知执行状态不强行导出，保留待恢复资源；离线测试不替代真实 Docker 验收。

## 2026-11-16：恢复先做观察和 UNKNOWN，不自动重放

resume 首轮仅支持有锁的保守 reconcile。未保存结果的 PREPARED/STARTED 在恢复中记为
UNKNOWN，不用退出码、卷内 receipt 或日志伪造完整工具结果。已有结果不可覆盖，新观察的
执行身份须绑定到同一 run/attempt；没有有效记录的资源不被停止或清理。

即使观察到容器停止，也不能证明未知启动 RPC 已协调，因此保留 RECOVERY_REQUIRED，
不开放自动继续/导出或提前宣布取消。schema=1 的 SQL 结构不变，新 JSON 字段有默认值。
真实 Docker REC01 单列；离线测试进程的真实退出与 fake 执行面分别说明。

## 2026-11-16：通用审批按操作绑定，schema 2 事务迁移

M2 先交付合成操作的通用审批契约及记录命令，默认工作区策略仍为 ALLOW/DENY。
不为每次沙箱编辑弹审批。审批查找和消费依据受控 run/operation，不能凭模型提供的 ID 放行。
同 operation 不换绑、不延长；消费时重新核对最终动作、当前策略、候选、基线与有效期。

增加 approvals 表，SQL schema 从 1 升到 2。固定迁移语句在同一事务内执行，不使用会隐式
提交的 executescript；保留旧数据与版本历史。决定和一次性消费各自与事件原子提交。
通用记录不改变来源 run 的终态；真实 apply 的审批消费/意图日志与文件状态重验留待 M5 联调。
