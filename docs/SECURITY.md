# 执行、联网与回写边界

`harness demo` 使用内存文件和预设响应，无需 Docker 或模型密钥。
`harness run` 使用显式 JSON 脚本或已配置的实时模型，项目命令在 Linux 容器内执行。
**任务容器禁用外网，宿主上的控制程序仍可访问配置的服务。**
CLI 运行结束后导出变更，Windows 桌面还可按用户选择自动写回原项目。

## 哪些数据会离开本机

| 功能 | 数据与授权范围 |
| --- | --- |
| [模型调用](MODELS.md) | OpenAI 兼容服务或 [Anthropic](ANTHROPIC.md) 可收到任务、历史消息、规则和工具返回的源码或日志片段。只读规划也可能调用模型。 |
| [截图与视觉分析](PROJECT_ENVIRONMENTS.md#截图和视觉分析) | 默认仅在本机预览图片，模型仍可收到文字结果。选择主模型或独立视觉模型分析后，会向对应服务发送图片及检查问题。 |
| [MCP 服务](MCP.md) | 控制程序将调用参数发给配置的 HTTP 服务。`read_only` 是用户对服务的声明。stdio 服务在单独的禁网容器中运行，不挂载项目，可接收配置允许的环境变量。 |
| [项目环境](PROJECT_ENVIRONMENTS.md) | 确认构建后，构建器可联网获取依赖，软件仓库会看到请求的包名和版本。Windows 本地环境同步需要单独确认，在项目外安装依赖。 |
| [学习笔记本](STUDY.md) | 搜索论文会访问 arXiv。模型推荐、翻译和问答会按功能发送检索要求、摘要或选段等内容。 |

CLI 从可信配置指定的环境变量读取模型凭据。Windows 桌面用当前用户的 DPAPI 加密保存连接密钥。
[模型端点校验](../src/coding_harness/models/configuration.py)要求远程服务使用 HTTPS 和密钥，
本机回环地址允许 HTTP。地址中禁止包含用户信息、查询参数或片段。模型客户端拒绝重定向，
对流式响应的大小和事件数设限，收到完整工具调用后才解析参数。

实时任务在发出请求前[预留预算](../src/coding_harness/models/budget.py)，收到有效用量回执后结算。
`--max-cost-usd` 需要与模型匹配且在有效期内的价格配置。缺少回执时，账本按估算或预留值计入占用。
中断连接后仍可能产生费用，实际账单以服务商为准。

## 项目如何进入容器

- **快照**取自选定目录的当前文件，可能包含未提交的修改。控制程序读取字节、计算 SHA-256，不导入项目模块。
  [POSIX 快照](../src/coding_harness/runtime/workspaces.py)使用目录描述符和 `O_NOFOLLOW`，
  [Windows 快照](../src/coding_harness/runtime/windows_snapshot.py)使用原生目录句柄并核对文件标识和版本。
  链接、特殊文件、`.git`、`.env*` 等默认排除。文件名过滤无法发现写在普通源码里的密钥。
- **执行**前检查 Linux 引擎、资源限制、seccomp 和镜像身份。预检不通过时停止。
  [容器启动参数](../src/coding_harness/runtime/docker_plan.py)指定独立任务卷、用户 `10001:10001`、
  只读根文件系统、`--network none`、移除全部 capabilities、禁止提权以及 CPU、内存和进程数上限。
  容器不挂载原项目、宿主用户目录、Docker socket 或控制数据库。
- **导出**逐项校验归档路径、类型和大小，按哈希保存内容，生成变更清单和补丁。
  [默认限额](../src/coding_harness/contracts/workspace.py)为单文件 2 MiB、快照合计 100 MiB、枚举 10,000 项、补丁 1 MiB。
  工作卷容量监测属于软限制。枚举不全时不推断删除，导出不完整或补丁截断时禁止回写。

隔离依赖可信的宿主内核、Docker 引擎和镜像。预检仅核对可用能力，实际运行记录见
[Windows 验收](WINDOWS.md#powershell-验收记录)。本项目未提供抵御恶意多租户的隔离保证。

## 谁能修改原项目

1. **工具权限**由[本地配置](../src/coding_harness/config.py)和[执行策略](../src/coding_harness/policy/workspace.py)决定。
   项目 `AGENTS.md`、[技能](SKILLS.md)、模型输出和工具结果都不能授予权限。文件工具校验相对路径，拒绝父目录穿越、盘符、设备名及控制目录。
   `run --plan` 禁用编辑和命令工具。`ask_writes` 在执行编辑、命令等工具前暂停，批准后用 `continue` 续接。
   [一次性审批](APPROVALS.md)绑定操作、参数、基线、策略版本和有效期，执行前重新核对。
2. **原项目回写**有独立的审批流程。CLI 可用 `review-apply` 审查，再用 `prepare-apply` 生成方案。
   `approve` 只记录决定，`apply` 才会修改文件。
   [桌面端](../scripts/coding_agent_desktop.py)默认手动审批。选择自动审批后，仅对本次已完成的非只读任务尝试自动核对、批准并写回。
   `COMPLETED` 表示运行完成，测试结果和独立评分需另行核对。
3. **写入与回滚**在 Linux 和 Windows 上支持普通 UTF-8 文本文件的新建、更新和删除。
   写入前复核项目身份、冻结候选和当前文件，遇到冲突停止。多文件写入可能只完成一部分，逐文件日志和保留版本用于核对。
   [回滚](APPLY.md)需要独立方案和审批。手动确认导入项目技能会直接写入预览的技能目录，此操作独立于任务回写。

## 中断与审计

项目外的本地控制目录保存 SQLite 数据库、消息、快照和工具产物，可能包含源码或其他敏感内容。
POSIX 上数据库权限为 `0600`，新建控制目录使用 `0700`。Windows 访问权限取决于本机 ACL。
[试验登记](TRIALS.md)固定配置与输入，失败保留在分母中。审计依赖本地状态和时钟，无法证明外部声明或抵御管理员篡改。

- [取消](CANCELLATION.md)先记录请求，再由持有运行锁的控制程序核对在途请求和容器是否停止。关闭客户端后仍需查看状态，资源清理单独记录。
- [恢复](RECOVERY.md)时先用 `resume` 核对资源身份，未知执行保留为 `UNKNOWN`，不自动重放。
  `--recover-results` 仅补记已捕获并核实的结果。满足条件后可用 `continue-recovered` 续接原运行，
  也可显式 `abandon`，或用 `restart-checkpoint` 从已验证的快照新建运行。
