# Coding Agent Harness

面向个人开发者的 Python Coding Agent CLI。当前交付 **M0 离线骨架**：可重现的
ScriptedModel、顺序工具网关、基础策略、SQLite 会话/事件和 CLI。

**尚不能用于实际项目改码。** `demo` 完全在内存中模拟文件和命令结果，所有结果均标记
`simulated`；没有运行 pytest 或其他项目代码。M1 已加入 DockerRunner、镜像内文件工具、
任务卷与导出接口；生产 CLI 接通、完整恢复/审批、真实模型与回写仍待后续实现和验收。
`run` 目前明确报环境/阶段错误，绝不回退到宿主 shell。

需要 Python 3.12 和 [uv](https://docs.astral.sh/uv/)。目前仅声明 Python 3.12；Windows
离线 CI 已配置，尚未在本次环境实测 Windows 或 Docker Desktop。

```sh
uv sync --locked --group dev
uv run harness --help
uv run harness doctor --json
uv run harness demo --json
# 上条命令返回 run_id；本地持久状态可查询：
uv run harness status RUN_ID --json
uv run harness trace RUN_ID --format jsonl
```

`demo --scenario denied` 演示越界拒绝，`budget` 演示步骤停止，`model-error` 和
`stream-interrupted` 演示模型协议失败。演示成功不等于任务评分通过。

状态默认存于操作系统用户数据目录（platformdirs），不放进目标项目。可显式指定
`harness --state-dir PATH ...`。`--state-dir`、`--config` 是全局选项，写在子命令之前。
配置只读可信用户配置，绝不自动加载目标仓库配置：

```sh
uv run harness --config harness.example.toml doctor --json
uv run ruff check .
uv run ruff format --check .
uv run mypy src/coding_harness
uv run pytest -m "unit or contract"
uv run python scripts/check_docker.py --required
```

最后一条是严格 Docker 预检：daemon、Linux server、内存/CPU/PID 限制或配置镜像缺失
时非零退出。预检成功也不代表 M1 沙箱已验收。默认命令不自动拉取/构建镜像，不发 API
请求，不读取模型凭据值，也不发布包。镜像准备是独立的显式开发操作。

进度与复现记录见 [PROGRESS](docs/PROGRESS.md)，规格见
[DEVELOPMENT_SPEC](docs/DEVELOPMENT_SPEC.md)，边界见 [SECURITY](docs/SECURITY.md)。

实际项目入口 `harness run --project PATH --task TEXT --json` 目前返回 4（CLI 尚未接通
执行后端），不触碰项目内容。预算停止返回 5，需恢复返回 6，模型/协议失败返回 7；参数错误
返回 2。COMPLETED 仅表示 Agent 停止请求工具，不代表独立 grader 通过。

`resume`、审批、diff、apply、eval、memory、cleanup 尚未开放。数据库写入失败后保留
执行意图，不能自动重跑同一 run。完整恢复协议属于 M2。

架构和平台说明见 [ARCHITECTURE](docs/ARCHITECTURE.md)、[WINDOWS](docs/WINDOWS.md)。

当前已补充容器创建/身份持久化/启动/结果提交后清理、超时停止确认、有界 artifacts、任务卷
与导出 finalizer。149 个离线测试通过，4 个真实 Docker 用例单独选择。执行镜像已在云端实际
构建；生产 CLI 集成与真实验收仍待完成，默认入口保留严格拒绝。
实现边界见 [WORKSPACES](docs/WORKSPACES.md)，镜像准备见 [docker/README](docker/README.md)。
