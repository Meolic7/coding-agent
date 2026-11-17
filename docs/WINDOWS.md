# Windows 离线验证

状态：NOT_RUN_PLATFORM。已配置 GitHub Actions 的 windows-latest + Python 3.12 离线任务，
本轮没有远程 CI 或 Windows 运行结果，不能据此声称 Windows/Docker Desktop 已兼容。

PowerShell 可执行的 M0 验收步骤：

```powershell
uv sync --locked --group dev
uv run harness --help
uv run harness doctor --json
uv run ruff check .
uv run mypy src/coding_harness
uv run pytest -m "unit or contract"
$state = Join-Path $env:TEMP 'coding-harness 中文 状态'
$result = uv run harness --state-dir "$state" demo --json | ConvertFrom-Json
uv run harness --state-dir "$state" status $result.run.run_id --json
uv run harness --state-dir "$state" trace $result.run.run_id --format jsonl
```

状态持久化与中文/空格路径由离线测试覆盖，但本机测试是在 Linux 上进行。Python 版本、
PowerShell 版本和上述实际退出码需由 Windows 验收者记录。

M1 后真实项目计划通过 Docker Desktop 的 Linux 容器执行，需要先确认 memory/PID/CPU
约束可用、固定镜像已准备。Windows 原生工具链、Ctrl+C、resume、导出与回写未验收，留到
对应阶段；不使用 Windows 宿主 shell 作为 Docker 的替代执行方式。

新增 review-apply 当前只提供 POSIX 的只读文件审查适配；缺 descriptor-relative 安全读取
能力时退出 4，不将 Linux 测试解释为 Windows 支持。独立 ApplyOperation/审批准备与查询
已接通；Linux 写入/保留旧版本/逐文件日志已实现，Windows 回写和部分应用恢复仍待实现。
Windows 不以非原子覆盖替代 Linux 原语，见 [APPLY](APPLY.md)。
