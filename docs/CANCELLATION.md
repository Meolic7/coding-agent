# 取消请求与停止确认（M2 部分实现）

```sh
harness --state-dir PATH cancel RUN_ID --json
harness --state-dir PATH status RUN_ID --json
```

请求先写入 SQLite，连同 run.cancel_requested 原子提交，不需要取得 run 控制锁。
活动控制器持锁时，CLI 返回 CANCEL_PENDING / cancellation_confirmed=false / 退出 6。
控制器独立异步监测取消，在正常调度之外处理模型等待和已知执行实体。

## 当前控制者

- 模型/工具开始意图在事务中检查取消；工具创建、启动、准备与导出边界再次检查。
  已经提交的意图作为待协调请求处理，不丢弃未知结果。
- 模型等待可中止，用量仍按未知记录。工具准备/启动/导入中的请求等待有界结果，
  尚未发出的启动请求会被取消检查拦截。对已发出请求且仍显示 `created` 的容器，取消
  控制者在有限时间内复查状态，使晚到的启动也能进入停止流程。
- 对活动容器发短宽限 stop，必要时 kill，再 inspect，并等待 start/attach 请求结束。
  非 running 但仍 restarting/removing 的状态不能作为停止确认。
- 当前主流程结束后再次核对所有已知 RPC/执行实体、任务卷归属与最终 run inventory；
  有未知资源、丢失回复、失败查询或未协调启动时保留 RECOVERY_REQUIRED。

只有确认后才原子提交 CANCELLED（退出 130）、cancel.observed 与 cleanup_status。
取消前已执行的副作用不会回滚；真实结果与输出保留，没有结果的操作记录 UNKNOWN，
未调度调用写 NOT_EXECUTED。不会自动重跑或创建替代执行。

取消与清理分开。WORKSPACE_RETAINED 表示任务卷/已有证据有意保留，不承诺已删除资源。
NOT_REQUIRED 表示没有执行资源需要清理；INCOMPLETE 表示协调条件不完整。当前不自动导出
取消工作区。最终 SQLite 状态是事实来源。

## 正常完成后的自动清理

Docker 编码任务进入 COMPLETED 后，在运行锁内先清理已停止的容器，再校验宿主机上的完整导出。
核验范围包括原始快照、文件内容、变更清单、补丁字节和项目归属。独立评分还需核对已保存的评分结果。
确认卷的创建记录、标签和未挂载状态后才会移除工作卷，确认卷消失后写入 CLEANED。
核验失败会记录 `workspace.cleanup_blocked`，不改变任务本身的结果。异常中断和取消保留工作卷。

已完成的任务无需等待补丁写回。桌面续聊和命令行 `--continue-from` 读取宿主机上的导出文件，
结合最新项目快照生成新工作卷。清理不修改原项目、历史补丁或审批状态。

## 显式清理

```sh
harness --state-dir PATH cleanup --run RUN_ID --json
```

支持已结束的 Docker 运行。取消运行须有已确认的停止记录，其他终态须保有已结算的工具
结果。命令持同一运行锁，核对已登记的容器身份、停止状态、卷创建记录和完整挂载清单。
发现运行中的实体、未登记容器、外部挂载或归属变化时返回退出 6，保留现场。

在 SQLite 先保存选定资源，再使用普通 `rm` 删除已核实的容器和任务卷。重新查询确认资源
已不存在后写入 CLEANED。遇到中断或响应丢失时，可重试同一命令，按原计划核对剩余对象。
已完成的清理可从持久记录直接查询。原运行终态、原项目、本地快照、变更及审计保留。
清理失败单列审计，原运行已确认的执行结果仍可查询。

## 其他状态与边界

尚未开始且没有任何执行记录的 run 可在持锁后直接取消，不调用 Docker。
已结束任务保留原终态；重复取消已确认任务仍返回 130。

控制者退出后，cancel 可取得锁并用保守 reconcile 停止有有效记录的遗留实体。
新进程不能证明旧 create/start RPC 已协调，因此保持 RECOVERY_REQUIRED / 退出 6。
不能仅凭一次停止观察宣布取消，不能在旧执行可能运行时启动第二份任务。

独立看门狗未实现。控制器被强杀后不保证原超时自动生效；恢复先查找/停止旧执行。
在活动 CLI run 上按一次 Ctrl+C，控制器先写入持久取消请求，再协调已发出的 Docker 调用。
控制器启动的子进程有独立进程组。Windows Docker Desktop 的活动取消与中断重开实测见
[Windows 验收](WINDOWS.md)。

CLI 的未确认 KeyboardInterrupt 出口返回 CONTROLLER_INTERRUPTED / STOP_NOT_CONFIRMED /
退出 6，并附已知 run_id；不会把默认中断退出码当作停止证明。实际持久状态仍需查询，
真实信号与平台组合的完整验收尚未完成。

## 验证

离线契约覆盖取消前后意图、独立连接与锁、模型等待、批次配对、创建窗口、延迟 start RPC、
丢失导入回复、完成竞争、未知实体、宽限停止/强制停止和事务回滚。所有执行面为固定 fake。

`tests/docker/test_cancel_execution.py` 包含两个真实 Docker 用例。CAN01 由工具程序的子进程
写标记，再通过独立 CLI 取消。CAN02 在工具容器已经创建、启动请求仍在传输边界等待时发出
取消。确认 CLI 先返回待协调后放行原启动请求。两例均在 CANCELLED 后用只读探针检查标记
保持稳定，并核对没有活动容器。两例已在 Windows Docker Desktop 上执行通过。
[验证记录](PROGRESS.md)
