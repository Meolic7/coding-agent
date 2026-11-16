# M1 工作区模块（部分实现）

状态：离线文件边界已实现并测试；生产 Runner、任务卷生命周期、硬超时与真实 Docker
验收未完成。`harness run` 的关闭行为保持不变；这些模块不会成为宿主文件工具 fallback。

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

执行计划测试验证的是参数构造，不证明 daemon 已实际执行这些约束。后续还需要实现/验证
任务卷初始化、stdin/输出捕获、容器身份持久化、超时/取消与停止确认、软磁盘监测、导出硬
超时及 F01/F04 的真实容器流程。未完成前不开放生产执行入口。
