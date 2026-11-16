# 开发进度

更新：2026-11-16（Asia/Hong_Kong）。当前交付 `0.1.0a0`。

| 阶段 | implementation_status | verification_status |
| --- | --- | --- |
| M0 离线骨架 | COMPLETE | PASS：Linux/Python 3.12 离线验收；Windows CI 已配置，尚未运行 |
| M1 真实沙箱 | PARTIAL：DockerRunner、worker、任务卷/导出/finalizer、镜像与验收用例；CLI 集成/监控边界待补齐 | BLOCKED_ENVIRONMENT：daemon 缺内存/CPU/PID 限制；执行镜像已构建，未开放生产 run |
| M2–M5 | NOT_STARTED | NOT_RUN |

## 已实现

可安装 Python 单包、真实解析的 uv.lock、Typer/Rich CLI、严格配置与数据契约、ScriptedModel、
有界流组装、AgentLoop、基础 ALLOW/DENY 网关、test/demo-only InMemoryRunner、SQLite
会话/消息/attempt/usage/事件、原子状态提交、run 文件锁。CLI 具备 help/version/doctor/demo/
status/trace；真实 run 明确报环境/阶段错误。

固定脚本完成读取 → 编辑 → 预设测试响应 → 最终文本；支持越界拒绝、预算、模型错误和流中断
演示。所有结果明确 simulated，未执行真实 pytest 或项目代码，未运行独立 grader。

## 初始 M0 验证（历史记录）

在 [ENVIRONMENT.md](ENVIRONMENT.md) 记录的 Linux/Python 3.12.14 环境执行。
本机 uv 命令加 `UV_CACHE_DIR=/tmp/coding-harness-uv-cache` 以避开只读默认缓存目录。

| 命令/检查 | 实际结果 |
| --- | --- |
| `uv sync --locked --group dev` | 退出 0，锁定 26 个包，环境检查通过 |
| `uv run harness --help` | 退出 0，列出实际可用命令 |
| `uv run harness doctor --json` | 退出 0，JSON 明确列出 M0 与 Docker blockers |
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 格式检查通过 |
| `uv run mypy src/coding_harness` | 29 个源文件无错误 |
| `uv run pytest -m "unit or contract"` | 72 passed；没有 skip 或 Docker/live 结果混入 |
| `uv build` | wheel 和源码包构建成功 |
| wheel 安装到 `/tmp/coding-harness-wheel-env`，在 `/tmp` 运行 help/demo | 退出 0；导入来自 site-packages；COMPLETED simulated，3 次工具调用 |
| `uv run python scripts/check_docker.py --required` | **预期退出 4**：资源控制/固定镜像不满足要求 |
| Windows / Docker 隔离 / 付费模型 / coding eval | NOT_RUN；不视为通过 |

测试检查正常协议、严格参数/未知工具/越界拒绝、分段 JSON、流中断、异常脱敏、空回复和异常
stop_reason、事件/输出/解析上限、预算截断批次的 call/result 配对、重复失败、真实退出码的
模拟表示、旧 hash 冲突、数据库事务回滚、结果写入失败后的不重放、双控制者锁、重开数据库、
模型/工具超时区分和 JSON/JSONL 可解析性。结果写入失败案例仅为内存契约证据，不能替代 M2
真实容器故障恢复验收。

## 已知限制与下一阶段

- 当前 CLI run 尚未接通 DockerRunner，没有实际项目闭环验收或真实模型 API 适配器。
- 没有 resume/cancel/审批/apply 命令。中断或结果写入失败的 run 保留意图，禁止自动重放。
- 数据库 schema 版本为 1；不兼容的未来版本拒绝打开。当前没有跨版本迁移需求。
- Windows 离线工作流仅已配置；完整 Windows/Docker Desktop 验收保持 NOT_RUN_PLATFORM。
- Docker 的强制资源能力缺失时，不启动弱化的沙箱，不使用宿主 fallback。

接续先核对代码、本文和 DECISIONS，重新运行 doctor 与 required preflight。准备有可用
cgroup 内存/CPU/PID 控制的受支持环境和固定执行镜像，接续 M1 的 DockerRunner、独立任务卷、
归档硬超时和 F01/F04 真实容器闭环。按 DEVELOPMENT_SPEC 第 18 节逐项验收，不将当前
模拟成绩换算成隔离或任务成功率。

## M1 独立模块推进

在同一目标的后续推进中新增：当前字节快照（凭据/链接/特殊文件/嵌套仓库排除、数量/体积
边界）、受控 hash blobs、确定性快照归档、流式候选导出与 diff、不完整导出禁止推断删除、
固定 Docker 参数计划。详见 [WORKSPACES.md](WORKSPACES.md)。这些功能是库接口，未接通
`harness run`，没有宿主工具执行路径。

F01/F04 最小项目、公开测试与参考 patch 已放入 evals/fixtures；只计划将 agent_visible
导入任务卷。它们仍为 m1-draft-1，original-fails/reference-passes 未运行，不是 M3 grader。

上次独立模块验证：Ruff 检查/格式通过；mypy 对 32 个源文件无错误；
`uv run pytest -m "unit or contract"` 为 **111 passed in 2.96s**，无 skip。
其中 25 个新增工作区边界案例、14 个 Docker 参数案例为离线验证；不证明容器隔离。
再次执行 required Docker preflight 仍退出 4，三个资源能力仍为 false。

实际对本仓库执行一次快照 → 归档 → 受控导出：65 个文件、19 个排除项、337920 字节
归档，complete=true、changes=0；输出位于本机 `/tmp/harness-m1-self-snapshot` 与
`/tmp/harness-m1-roundtrip`，没有回写原项目。这是字节导入导出验证，不是容器任务结果。
两个参考 patch 的 `git apply --check --directory=...` 退出 0，仅证明补丁适用。
新增源码后的 wheel / sdist 构建也已通过。

Windows secure snapshot 尚未实现，缺少 descriptor API 时明确拒绝。新增相关用例在该平台
会显式 skip，不能视为 Windows 快照验收。M0 平台契约测试不依赖这部分。

## 继续云端开发：M1 后端与镜像准备

用户明确选择继续云端开发、将无法运行的真实验收单列。新增：

- DockerRunner 的创建/身份核对/启动/停止确认/结果提交后删除；未知 create 回复、归属不匹配、
  action 被替换或启动 RPC 未协调时保留不确定性，不自动重放。
- image-side worker 的 list/read/search/edit，固定 ripgrep 参数、预期 hash、链接/特殊文件拒绝、
  原子替换、原字节/换行与有界模型预览。命令/文件工具共享同一 Docker 执行配置。
- 有界 Docker CLI 传输及 artifacts 配额，任务卷导入/导出、可信归档进程的硬超时，完成前的
  RunFinalizer。生成测试缓存被有界忽略，敏感路径和链接仍拒绝。
- 真实 Docker 验收用例：F01/F04 改码/公开测试/导出、非 root/无控制面 secret/socket、
  timeout/输出边界。默认离线运行不选择这些用例，显式选择时缺条件直接失败。

最新已运行的离线套件为 **149 passed，4 deselected**，没有 skip；Ruff 与 mypy（38 个源文件）
通过。包含实际启动并超时终止一个固定、可信 Python 控制子进程的检查；它不执行目标项目。

执行镜像准备已实际进行：首次构建因云代理 TLS trust 失败；通过可选 BuildKit CA secret
保持证书验证后构建成功。基础镜像固定到 docker/base-image.json 的实际 registry digest，
Python/pytest 等依赖由 uv 导出带 hash 的锁文件。最终本机 image ID 见构建记录。
镜像构建是可信准备工作，不等于产品沙箱隔离验收。

明确选择 Docker 套件时，当前实测在 F01 setup 阶段得到 BLOCKED_ENVIRONMENT：
MEMORY_LIMIT_UNAVAILABLE / PIDS_LIMIT_UNAVAILABLE / CPU_LIMIT_UNAVAILABLE，pytest 退出 1；
没有 Docker 任务进入执行。required preflight 退出 4，镜像显示 AVAILABLE、worker_protocol=1。

接续事项：接通显式 ScriptedModel 的生产 CLI 流程、补齐命令前后与长命令软限额检查的协调，
然后补 M2 的取消/恢复/审批。真实 Docker、Windows 和真实模型成绩继续待验证，不能阻止
可独立进行的实现与离线验证。

本轮最终复核：离线 149 passed / 4 deselected；Ruff 检查和格式通过；mypy 38 个源文件通过；
uv sync --locked、wheel/sdist 构建通过。最新 wheel 安装到独立虚拟环境后，在仓库外运行 demo
得到 COMPLETED / simulated。附件规范与 docs/DEVELOPMENT_SPEC.md 的 SHA-256 完全一致。
执行镜像及其 wheel hash 已记录到 docker/image-build.json；最新 doctor 明确显示
IMPLEMENTED_PENDING_CLI_INTEGRATION、镜像 AVAILABLE、三个资源 blocker，无虚假的隔离成绩。
