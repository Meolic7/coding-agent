# 开发进度

更新：2026-11-16（Asia/Hong_Kong）。当前交付 `0.1.0a0`。

| 阶段 | implementation_status | verification_status |
| --- | --- | --- |
| M0 离线骨架 | COMPLETE | PASS：Linux/Python 3.12 离线验收；Windows CI 已配置，尚未运行 |
| M1 真实沙箱 | NOT_STARTED（仅已实现环境诊断） | BLOCKED_ENVIRONMENT：daemon 缺内存/CPU/PID 限制，无固定镜像 |
| M2–M5 | NOT_STARTED | NOT_RUN |

## 已实现

可安装 Python 单包、真实解析的 uv.lock、Typer/Rich CLI、严格配置与数据契约、ScriptedModel、
有界流组装、AgentLoop、基础 ALLOW/DENY 网关、test/demo-only InMemoryRunner、SQLite
会话/消息/attempt/usage/事件、原子状态提交、run 文件锁。CLI 具备 help/version/doctor/demo/
status/trace；真实 run 明确报环境/阶段错误。

固定脚本完成读取 → 编辑 → 预设测试响应 → 最终文本；支持越界拒绝、预算、模型错误和流中断
演示。所有结果明确 simulated，未执行真实 pytest 或项目代码，未运行独立 grader。

## 实际验证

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

- M0 不访问或修改真实项目；没有 DockerRunner、快照、变更导出、真实测试和 API 适配器。
- 没有 resume/cancel/审批/apply 命令。中断或结果写入失败的 run 保留意图，禁止自动重放。
- 数据库 schema 版本为 1；不兼容的未来版本拒绝打开。当前没有跨版本迁移需求。
- Windows 离线工作流仅已配置；完整 Windows/Docker Desktop 验收保持 NOT_RUN_PLATFORM。
- Docker 的强制资源能力缺失时，不启动弱化的沙箱，不使用宿主 fallback。

接续先核对代码、本文和 DECISIONS，重新运行 doctor 与 required preflight。准备有可用
cgroup 内存/CPU/PID 控制的受支持环境和固定执行镜像，再实现 M1 的 DockerRunner、独立任务卷、
有界快照/导出和 F01/F04 真实容器闭环。按 DEVELOPMENT_SPEC 第 18 节逐项验收，不将当前
模拟成绩换算成隔离或任务成功率。
