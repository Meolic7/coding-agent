# 本轮环境探测

日期：2026-11-16（Asia/Hong_Kong）。仓库初始为空，没有适用的已有 AGENTS.md。

| 项目 | 实际观察 |
| --- | --- |
| Python / uv / Git | 3.12.14 / 0.13.6 / 2.52.0 |
| OS | Linux 6.18.57 x86_64，glibc 2.41 |
| 磁盘 | 初始 overlay 32 GiB，可用约 30 GiB |
| GitHub | 提供的 HTTPS URL clone 成功，空仓库 |
| Python 包网络 | uv sync 成功，锁定 26 个包 |
| Docker | CLI / daemon 29.9.2，Linux server，rootless，vfs |
| Docker cgroup | CgroupDriver=none；daemon 提示 rootless without cgroups |
| 内存 / PID / CPU quota | MemoryLimit=false / PidsLimit=false / CpuCfsQuota=false |
| seccomp | daemon 声明 builtin；没有运行隔离验证 |
| 固定执行镜像 | 未配置；初始 docker image ls 为空 |
| 镜像拉取 / 构建 | NOT_RUN：资源能力已不满足强制条件，未为此拉取镜像 |
| Windows | NOT_RUN_PLATFORM |
| 真实模型 / 评分 | NOT_RUN；M0 无真实 API 适配器，未发生付费请求 |

探测使用 git clone、python/uv/git 版本、uname、df、docker version/info/image ls，仅记录选定
能力字段。另按云环境指引探测标准 socket，可连通，内存/PID 同样为 false。产品诊断遵循
当前 Docker context，不硬编码 socket。Docker info 原始输出含代理等宿主字段，未保存到仓库。

宿主默认 uv cache 目录只读；本轮使用 `UV_CACHE_DIR=/tmp/coding-harness-uv-cache`。
这是开发环境的路径选择，不修改包管理器网络或沙箱权限。普通用户可以直接执行 README
中的命令；复现本机命令时在前面加上这个变量即可。

首次 M0 的 `harness doctor --json` 返回离线演示可用、production_runner=NOT_IMPLEMENTED_M1，Docker
状态 BLOCKED_ENVIRONMENT。`scripts/check_docker.py --required` 返回 4，并列出
MEMORY_LIMIT_UNAVAILABLE、PIDS_LIMIT_UNAVAILABLE、CPU_LIMIT_UNAVAILABLE、NOT_CONFIGURED。

恢复环境后应重新运行 doctor/required preflight，不从本记录推断新环境能力。

## 继续云端开发后的准备验证

后续已从官方 registry 解析并固定 Python 3.12 Linux 基础镜像 digest，记录在
docker/base-image.json（manifest 声明版本为 3.12.16-slim-bookworm）。基础镜像拉取成功，
apt 安装 Git/ripgrep 成功。首次 pip 阶段因代理 TLS trust 失败；通过 BuildKit CA secret
提供受信任 bundle 后，带 hash 的 Python 依赖与本项目 wheel 安装成功，并构建出执行镜像。

image inspect / doctor 确认执行镜像 AVAILABLE、worker_protocol=1、默认 UID/GID 10001。
最终 image ID 与 wheel hash 见 docker/image-build.json。该记录只代表本次本机准备结果，
不代表任意其他环境已拥有该镜像，不替代 Docker 资源/隔离/取消验收。

再次 required preflight 仍退出 4，剩余三项均为资源能力 false。显式选中的 Docker 测试在
setup 阶段报 BLOCKED_ENVIRONMENT（pytest 退出 1），没有执行 Agent 容器任务。

接通脚本 CLI 后再次构建包含新 wheel 的执行镜像，ID 和 hash 已更新到构建记录。
已安装 CLI 在仓库外使用该镜像/F01 脚本执行，退出 4；镜像 AVAILABLE、protocol=1，
仍缺三个资源能力。状态目录未创建、源文件字节未改变。doctor 当前标记
production_runner=DOCKER_SCRIPTED，不能将实现状态解读为真实隔离已通过。

M2 首轮新增 resume 的已安装 wheel 检查：使用真实 daemon 查询随机生成、从未创建实体的
持久化意图，确认 ABSENT / MISSING 并保留 UNKNOWN / RECOVERY_REQUIRED，trace 可解析。
这是实际缺失资源查询路径的验证；未运行目标代码或真实容器崩溃用例。执行镜像同步重建，
最新 ID / wheel hash 继续以 docker/image-build.json 为准。

显式 cancel 的安装包验证：schema 1 合成记录缺少新增取消字段时可迁移读取；未开始任务在
不可用 daemon 配置下确认取消，退出 130。旧执行意图/实体缺失的合成记录用当前实际 daemon
查询后保留 RECOVERY_REQUIRED / UNKNOWN，退出 6。没有项目执行或新任务容器。
真实 CAN01 独立用例仍在 fixture 预检阶段被三个资源 blocker 拒绝，主体未运行。

M3 协议库引入 HTTPX 0.28.1，实际 uv 锁定总包数为 32；对应生产/镜像 requirements 带 hash
导出并安装。独立 wheel 从仓库外对真实 loopback HTTP 服务验证 SSE 与合成 usage，
没有调用真实模型服务。执行镜像含新 wheel/依赖，构建记录同步更新，资源验收仍保持阻塞。

## 2026-11-18 最终验收预检

当前执行机为 Linux，用户 UID 1000，`/sys/fs/cgroup` 为只读 cgroup v2。默认 Docker context 和云端
提供的 `/var/run/docker.sock`、`/run/codex-docker/docker.sock` 均返回 daemon 29.9.2、
`CgroupDriver=none`、`MemoryLimit=false`、`PidsLimit=false`、`CpuCfsQuota=false`。
固定执行镜像可见，严格预检返回 4。显式选择 `tests/docker` 的 33 个非付费用例均在预检退出，
真实容器与 APP02 保持 `BLOCKED_ENVIRONMENT`。

local10 的十份清单固定同一个评分镜像
`sha256:0ca3de7e74e7779f9a6133dbca9aed1a8e5703e084fc002857265b20e186fd5c`，当前 daemon
报告 `IMAGE_NOT_LOCAL`。安装包的 `eval validate-fixtures` 返回 4，`graded_jobs=0`，未创建控制目录。
评分机须同时具备严格资源限制和清单固定的受信镜像。 [评分复现](EVALUATION.md#docker-夹具运行验证)

当前 Linux 执行机可运行离线回归和 Windows 句柄模拟。Windows 离线原生用例、Docker Desktop 及
PowerShell 验收需在可提供相应条件的 Windows 主机运行。实际模型批次保留待授权状态。
[Windows 验收步骤](WINDOWS.md) [模型批次](BATCHES.md)
