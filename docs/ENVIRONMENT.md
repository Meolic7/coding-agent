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

`harness doctor --json` 返回离线演示可用、production_runner=NOT_IMPLEMENTED_M1，Docker
状态 BLOCKED_ENVIRONMENT。`scripts/check_docker.py --required` 返回 4，并列出
MEMORY_LIMIT_UNAVAILABLE、PIDS_LIMIT_UNAVAILABLE、CPU_LIMIT_UNAVAILABLE、NOT_CONFIGURED。

恢复环境后应重新运行 doctor/required preflight，不从本记录推断新环境能力。
