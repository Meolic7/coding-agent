# M1 工作区模块（部分实现）

Runner、任务卷生命周期、硬超时、脚本 CLI 和监测已在 Windows Docker Desktop 的 Linux 引擎上运行。
新任务卷需要本机 Docker CLI 和引擎支持命名卷的 `volume-subpath` 挂载。实测版本见 [Windows 验收](WINDOWS.md)。
`harness run` 受严格预检约束；这些模块不会成为宿主文件工具 fallback。

`runtime.workspaces.create_snapshot(project, output)` 读取用户选定根目录的当前字节，不使用
Git HEAD、不加载项目模块、不运行 hooks/filter。输出包含 manifest.json 和以 SHA-256 命名的
blobs。控制输出目录不能与项目重叠。没有成功 manifest 的部分目录不能用作有效快照。

源目录遍历使用目录描述符及 O_NOFOLLOW，逐个核对文件类型、inode、hardlink 数和读取前后的
元信息。排除凭据、.env 类文件、缓存、构建产物、链接、特殊文件和嵌套 Git 仓库，保留排除
清单。默认单文件 2 MiB、总量 100 MiB、10,000 个枚举项；大小写/路径类型碰撞拒绝。
文件名排除无法发现所有源码中的秘密，不能等同于秘密扫描。

`write_snapshot_archive` 仅从通过校验的 hash blobs 生成确定性归档，固定 UID/GID 10001，
保留普通文件可执行位；不从任意项目路径直接打包。`export_archive` 消费项目根 tar 流，逐项
检查路径、类型、重复项、大小写与体积，拒绝链接、稀疏文件、特殊文件、凭据路径和 .git。
它不按归档路径创建宿主文件，只写受控 hash 文件。未完整枚举时绝不推断删除。

导出生成 changes.json、changes.patch 和 blobs，记录新增/更新/删除、hash、大小、可执行位
与换行类型。二进制内容只提供差异提示，未实现回写。diff 默认上限 1 MiB；超限或无效归档
均标记 complete=false，不得用于 apply。原项目不会被导出操作修改。

当前安全快照需要 Linux/POSIX descriptor API；缺少该能力的平台明确拒绝。Windows 上相关
新增测试会报告明确 skip 原因，保留 M0 的独立平台测试；这不代表 Windows 快照已支持。
本轮在 Linux 上没有 skip，真实 Windows 保持 NOT_RUN_PLATFORM。

`runtime.docker_plan.create_plan` 只构造固定参数：非 root、断网、只读 rootfs、volume、
内存/CPU/PID 限制、cap-drop、no-new-privileges、tmpfs、有限日志和可定位 labels。仅接受
严格预检全部满足的报告，使用实际 image ID；命令参数只能出现在镜像之后。显式清空 Docker
CLI 可能从配置自动注入的大小写 proxy 环境变量，避免控制面代理凭据进入任务容器。

执行计划测试验证的是参数构造，不证明 daemon 已实际执行这些约束。

后续云端开发已增加 DockerRunner、DockerWorkspace 与 image-side sandbox_worker。每个工具
先记录意图、创建容器，保存稳定身份后才启动；原始输出捕获合计有界，model preview 有界，
结果事务成功后才删除已停止容器。归属不匹配、create 回复丢失、action 被替换、RPC 未协调
或停止无法确认时保留不确定状态。Runner.cancel 仅返回停止观察，不提供完整的 run 取消/
恢复语义。artifact 字节与元数据位于控制面，配额在重开后继续生效。

任务卷导入使用受控 tar 流和 --archive 保留文件 UID/GID；初始化 helper 验证执行用户及卷
归属。导出先核对没有未协调工具 RPC，再用只读卷的未启动 helper 获取归档。快照、归档、
diff 由固定可信 Python 模块的独立进程处理，控制器可在超时后回收该进程；不加载目标模块。

pytest 等生成的缓存有界计数后忽略，不作为候选文件；敏感路径/链接/特殊文件仍拒绝。finalizer
在 RUNNING/finalizing 时导出并保存报告，随后才提交 COMPLETED。报告引用 SQLite 权威状态；
结果或报告写入失败不得当成完成，也不得盲目重跑已经执行的操作。

Application 现通过 DockerWorkspace 协调显式取消。准备/导出与命令前后都有取消检查；
创建或导入回复不确定时不确认 CANCELLED。确认阶段核对两个 Runner 的 RPC/实体、卷归属
和最终资源 inventory。任务卷与已有证据保留，清理另记；完整恢复决策仍待后续实现。

脚本 CLI 已接通。工作区命令前后由只读 helper 测量，长命令执行期间每两秒测量；
软限额为 200 MiB / 10,000 枚举项，不是磁盘硬配额。后置测量失败时命令的真实结果已经提交。
步骤预算停止仍导出有界候选变更；工作区超限/不可安全枚举时跳过全卷复制，写入
complete=false 与原因，不推断删除。未知执行状态保留证据，不生成可能漂移的完成报告。

真实任务卷权限、stdin/容器输出、限额与超时/取消、F01/F04 的端到端行为均需在合格 Docker
环境实测，未由离线测试替代。

审批指纹增加固定 image-side fingerprint v1 命令，完整读取普通文件字节及必要元信息，
再复查路径/元信息；不导入项目模块、不写任务文件。DockerWorkspace.capture_fingerprint
只通过严格沙箱内的只读 helper 取得它，不提供宿主回退。只保存摘要/counts，scope 另绑定
不可变镜像、同一 run/卷和沙箱配置。目录/空目录、权限/UID/GID/mtime/ctime 均参与，
读取 atime 排除。链接、特殊文件、碰撞、变化与软限额失败均不能返回部分有效指纹。

所有任务卷挂载固定 volume-nocopy，内容只来自明确导入或任务自身修改，避免 Docker 的
默认镜像填充改变空卷。Docker Desktop 29.9.3 保留卷根目录的 root 所有权。新卷带
`com.coding-harness.workspace-layout=project` 标签；控制器向未启动的导入容器复制归档，
在卷内显式创建 UID/GID 10001 的 `project` 目录，然后移除导入容器。首次测量、工具、
指纹及导出都将这个子目录挂在 `/workspace`。历史无布局标签的卷沿用原挂载方式。
旧镜像不强制具备新指纹能力，审批 binder
会检查单独的 workspace-fingerprint=1 能力声明。详见 [APPROVALS](APPROVALS.md)。

## 审阅已提交的变更

```sh
harness --state-dir PATH diff RUN_ID
harness --state-dir PATH diff RUN_ID --json
```

从本地状态目录读取已提交的导出。文本显示变更类型、路径、原因及补丁，JSON 包含完整
变更清单与原补丁文本。完整导出返回 FROZEN_DIFF。不完整导出返回 INCOMPLETE_DIFF，
保留枚举失败或补丁截断的原因及可核实的内容。

读取使用现有 POSIX 安全目录接口。变更和快照清单分别限制为 8 MiB，补丁上限 1 MiB。
固定子进程核对发生变更的文件内容并重新生成补丁，随后与 SQLite 事件及命令读取的
产物比对。缺少已提交的导出或核对失败时退出 6，缺少安全读取能力的平台退出 4。

命令只读取本地证据。移走原项目或清理 Docker 资源后仍可查看。
