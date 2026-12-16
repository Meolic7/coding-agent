# Windows 命令行与验收

双击启动和使用图形界面的步骤见[桌面使用指南](DESKTOP.md)。本页记录如何在 PowerShell 中构建镜像、运行真实任务并核验写回。

## 运行第一个真实任务

在仓库根目录打开 PowerShell。安装并启动 Docker Desktop，选择 WSL 2 后端和 Linux 容器。
可以用 `winget install --id Docker.DockerDesktop --exact` 安装桌面端。
等 `docker info --format '{{.OSType}}'` 输出 `linux` 后，使用仓库记录的基础镜像和依赖构建执行镜像：

```powershell
.\harness.cmd --help
uv build --wheel
if ($LASTEXITCODE -ne 0) { throw '构建 wheel 失败' }
$base = (Get-Content .\docker\base-image.json -Raw | ConvertFrom-Json).reference
$build = .\.venv\Scripts\python.exe .\scripts\build_image.py --base-image $base
if ($LASTEXITCODE -ne 0) { throw '构建执行镜像失败' }
$image = ($build | ConvertFrom-Json).image_id
```

运行自带的计算器修复脚本。它在容器内修改文件、执行 pytest 并导出补丁。PowerShell 中用同一个
`$image` 传入刚构建的镜像，用返回的运行编号查看变更：

```powershell
$result = .\harness.cmd run --project .\evals\fixtures\f01\agent_visible --task "Fix calculator.add and run the public tests" --script .\examples\f01-script.json --image $image --json
if ($LASTEXITCODE -ne 0) { $result; throw '任务未完成' }
$runId = ($result | ConvertFrom-Json).run.run_id
.\harness.cmd diff $runId
```

查看自己的项目时，将 `--project` 指向该项目。使用实时模型时，按[模型配置说明](MODELS.md)
设置模型、接口地址、密钥和预算，在 `run` 前提供 `--config`，并省略计算器示例的 `--script`。

## 用 DeepSeek 运行自然语言任务

在仓库根目录打开 PowerShell。首次运行以下命令，在本机窗口填写 API Key：

```powershell
powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\deepseek.ps1 -SetKey
```

密钥由 Windows DPAPI 为当前用户加密，保存在
`%LOCALAPPDATA%\coding-harness\coding-harness\deepseek-key.dpapi`。再次执行同一命令可更新密钥。
已有 `DEEPSEEK_API_KEY` 会话环境变量时，运行入口优先使用该变量。

```powershell
powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\deepseek.ps1 -Project .\evals\fixtures\f01\agent_visible -Task "修复计算器加法，运行现有测试并汇报结果。"
```

把 `-Project` 换成自己的项目路径，`-Task` 换成要完成的任务。DeepSeek Flash 通过官方 API
处理任务描述和工具返回的项目内容，按实际用量计费。入口沿用当前用户配置中已通过预检的
Docker 镜像，模型与工具调用上限取自配置文件。加上 `-Json` 可获得结构化结果；使用输出中的
`run_id` 执行 `.\harness.cmd diff RUN_ID` 可审查补丁。[模型参数与预算](../model.deepseek.toml)

## 添加模型服务

双击「Coding Agent」，打开「模型设置 → 模型 → 添加自定义模型…」。选择 OpenAI Chat Completions 兼容协议或原生 Anthropic Messages，填写配置名称、Base URL、模型 ID 和该服务的 API Key。Base URL 填到 API 前缀，例如 `https://example.com/v1` 或 `http://127.0.0.1:1234/v1`。客户端按协议追加对应的接口路径。远程地址使用 HTTPS。OpenAI 兼容的本机回环服务可以留空密钥。

模型服务需要支持所选协议的流式响应和工具调用。按服务商规格填写上下文窗口及单轮输入、输出上限，选择对应的输出参数。对不接受 `stream_options.include_usage` 的服务可取消「请求流式用量」。

如果手头只有 Base URL 和 API Key，填完点「保存连接」即可。配置名称可选，模型 ID 可以稍后再填。下次添加模型时，在「已保存的连接」中选一项就能用对应的地址和密钥。同一地址有多把密钥时，可在保存前填写不同的配置名称，例如「个人」和「实验室」。

已保存的自定义模型也会出现在连接列表中。为模型更换 Base URL 时，之前的地址和密钥仍可从列表中选用。密钥使用 Windows 当前用户的 DPAPI 加密，界面只显示保存状态。选好连接并填入模型 ID 后，点「保存设置」启用该模型。新任务、只读助手、标题、偏好提炼和学习问答均使用所选模型。

## 模型超时与用量

在「模型设置」可调整连接超时和流式读取等待时间，默认分别为 30 秒和 90 秒，保存后对下次任务及其只读助手生效。读取时间按每次等待响应头或下一块数据计算。DeepSeek 配置另有 180 秒的整轮上限。展开「执行轨迹」里的模型请求，可以看到连接、TLS、发送请求、等待响应头、等首块数据和后续读流，以及触发超时的阶段。

「上下文与预算」分别显示提供方已确认用量、进行中请求的预留、缺少回执的预算占用。收到完整回执后按实报结算。普通运行在 HTTP 请求结束且缺少回执时释放整轮预留，按可能已发的输入和已收到的输出暂估。确认在发送前连接失败时暂计为零。未收到的输出及对应费用仍可能存在，实际计费以提供方为准。旧记录保留原账本值。

## 并行调查

桌面版的 DeepSeek 配置默认开启并行调查。主 agent 可以直接完成简单任务，也可以调用 `investigate`，将可独立查证的问题分给助手。每个任务最多派出两名；一次派出两名时会并行调查。助手读取 Docker 中当前任务的工作区，包括主 agent 尚未写回的改动。助手可以列目录、搜索和读取文件。主 agent 收到简短结论后，负责编辑、运行命令和生成最终补丁。

在右侧「执行轨迹」展开模型轮次下的「并行调查」，可分别查看每个助手的问题、模型用量、查询参数、结果节选和结论。助手有独立的调查上下文，所有模型请求和工具调用都记入当前任务的同一份预算。额度紧张时会优先给主 agent 留出后续处理空间。

要使用单 agent，可把配置文件 [model.deepseek.toml](../model.deepseek.toml) 开头的 `parallel_investigation` 改为 `false`。配置在下一次提交任务时生效。

## PowerShell 验收记录

2026-11-18 在 Windows 11 build 26300、Python 3.12.16、PowerShell 7.6.9 上，
`Offline` 的 help、doctor、demo、status、trace 五步均返回 0。该次本机离线回归为
785 passed、878 skipped、33 deselected（含终端中断回归）。local10 十题静态检查通过。随后在 Docker Desktop
4.99.0、Linux 引擎 29.9.3、WSL 3.0.5 上实测同盘 `Docker`、`CancelActive` 通过。
C 盘合成项目与 E 盘控制目录也完成同一回写及回滚流程，报告记录 `cross_drive=true`。
活动容器上收到 Ctrl+C 后，原始 run 退出 130，新进程中的 `CancelVerify` 通过。
复现时先从仓库目录安装锁定依赖：

```powershell
uv sync --locked --group dev
.\scripts\windows_acceptance.ps1 -Phase Offline
```

`Offline` 验证已安装 CLI、环境诊断、离线演示、SQLite 状态和 JSONL 追踪。默认状态目录含中文和空格。
GitHub Actions 的 Windows 离线任务运行同一入口和 unit/contract 套件。Docker Desktop 验收另行执行。

## Docker Desktop、导出和审批回写

Docker Desktop 使用 Linux 容器与 WSL2 后端。在当前 Docker context 准备好本地固定执行镜像后，
将实际 image ID 或仓库 digest 传给脚本。详见[镜像构建](../docker/README.md)。

构建或导入镜像后，在 PowerShell 中取其不可变 ID：

```powershell
$ExecutionImage = docker image inspect (Read-Host '本地执行镜像名或 ID') --format '{{.Id}}'
```

```powershell
.\scripts\windows_acceptance.ps1 -Phase Docker -Image $ExecutionImage
```

此路径只操作新建的合成项目。脚本核对真实冻结 diff、原始宿主字节、冲突保留、审批等待、批准后
精确写回 CRLF 文件、独立批准后的回滚、两份文件的身份及任务资源清理。为 WIN01 测试跨盘符，
使用两个不同本地磁盘上的现有目录：

```powershell
.\scripts\windows_acceptance.ps1 -Phase Docker -Image $ExecutionImage `
  -EvidenceParent 'C:\harness evidence' -ProjectParent 'D:\harness fixtures'
```

跨盘符参数在 Windows 上要求实际盘符不同。使用同盘默认目录时证据的 `cross_drive` 为 false。
按 `native_windows` 选取的契约用例实测 21 passed、1 skipped。当前用户创建目录符号链接时
系统返回 1314，使用该链接构造项目根目录与祖先 reparse point 的原生案例仍待复验。
另用本机 NTFS 目录联接实测，联接位于项目根或其祖先时均返回 `PROJECT_ROOT_REPARSE`，未生成快照。

## 取消和重新打开终端后的恢复

使用同一固定镜像运行 `CancelActive`，脚本观察原容器已实际运行后通过原控制器发起取消。
它随后核对持久 `CANCELLED`、同一工具尝试及对应资源的清理回执：

```powershell
.\scripts\windows_acceptance.ps1 -Phase CancelActive -Image $ExecutionImage
```

WIN02 的 Ctrl+C 路径分两次运行。先启动负载，记下 `Evidence directory`；看到运行提示后按一次
Ctrl+C。再在新 PowerShell 终端从同一仓库打开证据目录：

```powershell
.\scripts\windows_acceptance.ps1 -Phase CancelStart -Image $ExecutionImage
.\scripts\windows_acceptance.ps1 -Phase CancelVerify -Evidence $EvidenceDirectory
```

`CancelVerify` 核对中断前记录的实际容器和持久尝试，必要时运行 `resume` 留下协调证据，再检查
取消结果。确认停止后才执行清理；先前的启动状态仍不明时保留 `RECOVERY_REQUIRED`。
每次恢复核对保存在新的证据子目录。

## 保存结果

脚本输出证据目录和 JSON 报告路径，保存 OS、Python、PowerShell、Docker 预检、原始步骤输出及退出码。
默认在临时目录为本次运行创建唯一目录，可用 `-EvidenceParent` 指定父目录。
退出 0 表示所选流程通过，2 表示参数错误，4 表示环境或平台能力阻塞，6 表示恢复待确认，130 表示
中断入口需继续核对。其他失败可从阶段报告定位。证据目录包含合成项目或其路径，便于保留复查。

项目快照 worker 已接入 Windows 原生句柄读取器，保留原始字节、规范化相对路径和共同归档格式。
当前支持本地盘符，要求文件系统返回稳定文件 ID。UNC、映射网络盘、根目录或祖先上的 reparse point
会被拒绝，扫描中的 reparse point、硬链接和特殊文件按排除原因记录。Windows 文件导入不推断 POSIX 可执行位。

运行配置、脚本、冻结变更及其 blobs 的只读核验已接入同一 Windows 句柄读取器。`harness diff`
核对既有本地证据，并由独立 worker 重建补丁和比对审计。独立 worker 已在 Windows 原生句柄上完成 diff 核对。

运行配置、脚本、公开模型描述、快照复制文件和结果凭据支持在本地控制目录中独占创建。数据写入
同目录的临时文件并刷盘，再以禁止替换的重命名发布。结果凭据按原句柄核对类型和链接数后清理。
控制目录需由本地用户保护，Windows 文件遵循目录继承的访问控制。本机 Docker 验收已覆盖实际控制目录中的写入。

冻结导出通过同卷目录句柄发布，重试保留各自的归档和变更。发布后若控制器中断，可按已记录的
尝试把未提交变更归回。发布和归回都拒绝覆盖已有目标。本机跨盘用例已完成冻结导出及后续审阅。

`run`、`continue-recovered`、`capture-recovery-workspace` 和 `restart-checkpoint` 已接入
Windows 宿主路径检查。需使用本地盘符，并将控制目录放在项目以外。`PATH` 中应包含 Docker
Desktop 提供 `docker.exe` 的绝对目录。入口仍要求 Linux 容器、固定镜像和全部沙箱资源限制。

`review-apply` 已接入原生只读审查，核对冻结变更和当前项目文件，报告匹配或冲突。

```powershell
harness --state-dir $State review-apply $RunId --project $Project --json
harness --state-dir $State prepare-apply $RunId --project $Project --json
```

`prepare-apply` 绑定当前文件和冻结候选，返回退出码 3。新建和删除使用 `windows-text-apply-v1`。
需要更新已有文件的方案使用 `windows-text-apply-atomic-v2`。经 `approve` 后，`apply` 使用本地
事务卷原子替换，并在同卷 `.harness` 目录保留原件。不具备卷事务能力时，执行在消费审批前返回 4。
Windows Docker Desktop 的 PowerShell 验收已覆盖批准后的原子更新及独立批准的回滚。
回写中断并确认控制器退出后，可核对日志、当前路径和同卷保留原件：

```powershell
harness --state-dir $State review-apply-recovery $ApplyOperationId --project $Project --json
```

该命令为只读审查，未决操作返回退出码 6。已确认的新建、删除和原子更新可生成独立回滚审批：

```powershell
harness --state-dir $State prepare-rollback $ApplyOperationId --project $Project --json
harness --state-dir $State inspect-rollback $RollbackId --json
harness --state-dir $State approve $RunId $RollbackApprovalId --json
harness --state-dir $State rollback $RollbackId --json
```

准备返回退出码 3，方案绑定 `windows-text-rollback-v1`、项目身份和文件版本。用准备结果中的
`operation.rollback_id` 和 `operation.approval_id` 执行上述各步。回滚把新建的候选移入回滚槽，
并把已删除的原件移回空闲目标。回滚更新通过同一个文件事务恢复原件并保留被替换的候选，
审计记录两份文件各自的版本。已有同名文件时拒绝覆盖，更新回滚要求本地卷具备文件事务能力。
回滚终止后，`inspect-rollback` 展示日志状态，并可通过下列命令核对当前文件、保留槽和已记录文件版本。

```powershell
harness --state-dir $State review-rollback-recovery $RollbackId --project $Project --json
```

未决意图、版本偏离或没有版本证据的旧恢复记录返回退出码 6，原文件、审批和日志保留。
若报告提供 `decision_evidence_hash`，可用 `record-rollback-recovery` 登记对未决意图的显式选择。
Windows 验证当前、原件和候选槽的实际观察，原写入结果继续保留为未知。 [操作与查询命令](APPLY.md#登记未决回滚的观察决定)
原回滚确认了部分结果且还有未派发动作时，可为剩余动作取得独立续写审批。

```powershell
harness --state-dir $State prepare-rollback-continuation $RollbackId --project $Project --json
harness --state-dir $State approve $RunId $ContinuationApprovalId --json
harness --state-dir $State rollback $ContinuationId --json
```

用续写准备结果中的 `operation.rollback_id` 和 `operation.approval_id` 执行后两步。续写支持多代，
每代独立审批，并核对先前各代确认的文件及保留槽。基于未决观察决定的续写在准备时额外传入
`--recovery-decision-id $RollbackRecoveryDecisionId`。多代续写与事务提交后中断的案例已在本机原生契约测试中通过。

中断回写可使用 `record-apply-recovery` 登记对未决文件观察的决定。命令绑定恢复报告中的
`decision_evidence_hash`，在相同项目锁下核对原生版本。可用 `inspect-apply-recovery-decision`
查询独立审计记录。本机原生用例已核对移入保留槽的原件。

已接受的回写结果可用 `prepare-rollback --recovery-decision-id` 取得独立审批，再执行回滚。
例如，已接受原件进入保留槽的删除结果，经批准可把同一文件移回空闲目标。此案例已通过 Windows 原生契约测试。

已登记决定且仍有待写入的文件时，可使用 `prepare-apply-resume --recovery-decision-id` 取得新审批。
批准后用 `apply` 执行新操作 ID。已接受或确认的结果保持原位，原回写的日志和保留件继续可查。

`review-version-cleanup` 可核对回写保留件及回滚候选槽的原生版本，并列出仍依赖这些版本的操作。
`prepare-version-cleanup` 为选定版本保存审批请求。批准后，`execute-version-cleanup` 通过独占句柄
重新核对并清理同卷槽中的一个保留件，`inspect-version-cleanup` 展示结果和审批消费记录。Windows 句柄
模拟和本机原生契约均已覆盖按已核实句柄清理。 [操作步骤](APPLY.md#审查并清理已批准的保留版本)

Windows 原生工具链与 GUI 沙箱属于后续工作。 [回写边界](APPLY.md)
