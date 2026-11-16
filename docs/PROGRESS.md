# 开发进度

更新：2026-11-16（UTC）。当前交付 `0.1.0a0`。

| 阶段 | implementation_status | verification_status |
| --- | --- | --- |
| M0 离线骨架 | COMPLETE | PASS：Linux/Python 3.12 离线验收；Windows CI 已配置，未实测 |
| M1 真实沙箱 | PARTIAL：DockerRunner、worker、任务卷、脚本 CLI、监测、导出和镜像已实现 | BLOCKED_ENVIRONMENT：daemon 缺内存/CPU/PID 限制；真实任务未运行 |
| M2 恢复与审批 | PARTIAL：UNKNOWN、保守 reconcile、resume 已实现；取消/审批待补齐 | 离线恢复协议 PASS；真实 REC01 受环境阻塞 |
| M3–M5 | NOT_STARTED | NOT_RUN |

## 已实现

- 可安装 Python 单包、uv.lock、Typer/Rich CLI、严格配置/数据契约、ScriptedModel、完整流
  组装后调度、顺序工具网关、基础 ALLOW/DENY 策略、模型/工具/时间/重复失败预算。
- SQLite 会话/消息/attempt/usage/单调事件、原子提交、run 锁、执行身份、有界 artifacts。
  JSONL 为事件视图，SQLite 为事实来源；未知用量/费用保留 null。
- demo 仅使用内存字典及预设命令响应，明确 simulated。生产 run 仅组装 Docker 后端，
  不提供宿主执行路径或隐式替身。
- 当前字节快照、排除凭据/链接/特殊文件/嵌套仓库、hash blobs、确定性归档、受控导出、
  diff 与不完整枚举处理。原项目不被修改，Windows 安全快照尚未实现。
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

继续 M2 的取消协调、审批协议与恢复后的明确决策。M1 在支持 cgroup 内存/CPU/PID
控制的环境补真实 Docker F01/F04、超时、输出和隔离验收。无需因这一已知阻塞迁移整个开发。

M3 的真实 API/独立 grader 与十项夹具、M4 压缩/记忆、M5 Windows/apply 仍未实现。
Windows 离线 CI 仅已配置，完整 Windows/Docker Desktop 保持 NOT_RUN_PLATFORM。
数据库 schema=1；未来不兼容版本拒绝打开，当前未新增 SQL 迁移。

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
重放命令、导出或删除证据。未实现完整取消/审批、结果补记及从检查点创建新 run。
详见 [RECOVERY](RECOVERY.md)，不能将本轮结果记为完整 M2 验收通过。

本轮 wheel/sdist 与执行镜像重建通过，镜像 ID / wheel hash 已更新到构建记录。
独立安装 wheel 后，从仓库外对当前真实 Docker daemon 做一次“仅有持久化意图、实体/卷缺失”
的恢复检查：resume 退出 6、attempt=UNKNOWN、workspace=MISSING、观察=ABSENT，
trace JSONL 可解析且序号连续。此检查没有创建或启动执行容器，不等同于 REC01 通过。
