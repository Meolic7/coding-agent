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
  不把客户端被取消等同于 daemon 停止。创建完成但尚未启动时禁止继续启动。
- 对活动容器发短宽限 stop，必要时 kill，再 inspect，并等待 start/attach 请求结束。
  非 running 但仍 restarting/removing 的状态不能作为停止确认。
- 当前主流程结束后再次核对所有已知 RPC/执行实体、任务卷归属与最终 run inventory；
  有未知资源、丢失回复、失败查询或未协调启动时保留 RECOVERY_REQUIRED。

只有确认后才原子提交 CANCELLED（退出 130）、cancel.observed 与 cleanup_status。
取消前已执行的副作用不会回滚；真实结果与输出保留，没有结果的操作记录 UNKNOWN，
未调度调用写 NOT_EXECUTED。不会自动重跑或创建替代执行。

取消与清理分开。WORKSPACE_RETAINED 表示任务卷/已有证据有意保留，不承诺已删除资源。
NOT_REQUIRED 表示没有执行资源需要清理；INCOMPLETE 表示协调条件不完整。当前不自动导出
取消工作区或提供 cleanup 命令。最终 SQLite 状态是事实来源。

## 其他状态与边界

尚未开始且没有任何执行记录的 run 可在持锁后直接取消，不调用 Docker。
已结束任务保留原终态；重复取消已确认任务仍返回 130。

控制者退出后，cancel 可取得锁并用保守 reconcile 停止有有效记录的遗留实体。
新进程不能证明旧 create/start RPC 已协调，因此保持 RECOVERY_REQUIRED / 退出 6。
不能仅凭一次停止观察宣布取消，不能在旧执行可能运行时启动第二份任务。

独立看门狗未实现。控制器被强杀后不保证原超时自动生效；恢复先查找/停止旧执行。
Ctrl+C、强杀与 Windows 的完整平台行为仍待真实验收。本模块不以结束 CLI 进程作为取消证明。

CLI 的未确认 KeyboardInterrupt 出口返回 CONTROLLER_INTERRUPTED / STOP_NOT_CONFIRMED /
退出 6，并附已知 run_id；不会把默认中断退出码当作停止证明。实际持久状态仍需查询，
真实信号与平台组合的完整验收尚未完成。

## 验证

离线契约覆盖取消前后意图、独立连接与锁、模型等待、批次配对、创建窗口、延迟 start RPC、
丢失导入回复、完成竞争、未知实体、宽限停止/强制停止和事务回滚。所有执行面为固定 fake。

tests/docker/test_cancel_execution.py 用真实 CLI/容器写标记，确认 CANCELLED 后用只读验收
探针检查标记不再增长，并检查无运行任务。当前环境预检失败，测试主体未执行；真实 CAN01/
CAN02 与完整 M2 不记为通过。具体限制与记录见 PROGRESS。
