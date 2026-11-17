# 项目记忆：显式登记和文件有效性

当前是 M4 的第一步：只保存有来源的 `observed_test_command`。不自动提炼记忆、不注入模型
上下文，也不执行记忆中的命令；Agent run 和 eval 都不读取此表。构建命令、项目结构、约束、
失败经验和自动检索仍待实现。

```sh
harness --state-dir CONTROL memory record-command RUN_ID ATTEMPT_ID --project PROJECT --json
harness --state-dir CONTROL memory list --project PROJECT --json
harness --state-dir CONTROL memory check --project PROJECT --json
harness --state-dir CONTROL memory disable MEMORY_ID --project PROJECT --json
harness --state-dir CONTROL memory delete MEMORY_ID --project PROJECT --json
```

RUN_ID/ATTEMPT_ID 可从 `status`/`trace` 的持久化记录查看。每个命令都要求明确项目；项目身份
是已解析绝对路径的 SHA-256，与生产 run 的 session.project_id 一致。移动项目不会自动继承
旧记忆。控制目录必须位于项目外。空库 list/check 不创建状态目录，也不扫描项目。

## 准入证据

- 来源必须是同一项目、已 COMPLETED 的 Docker Agent run；模拟、grader、恢复中、取消或
  失败 run 不准入。此约束不会改变来源 run 的状态、消息、工具结果和用量。
- 指定 attempt 必须是经 ALLOW 的规范化 run_command，具有匹配的 Docker 执行身份、
  成功结果和退出码 0，动作 hash/策略与来源绑定。其后不能有修改工作区的 attempt。
- 仅接受 `python -m pytest` 或 `pytest`，加少量无值标志和简单相对测试路径/节点 ID。
  任意选项值、插件、内联代码、环境变量、自由文本过滤和参数化 ID 均不进入首版记忆。
  这是保存内容的准入范围，不改变工具网关原有的命令权限。
- 使用完整冻结的 snapshot/changes，检查全部原始及新 blob 的大小/hash、修改语义、重复、
  路径碰撞、最终清单和限额。SQLite 的唯一 prepared/started/completed/exported 记录必须
  按顺序匹配。凭据路径和 grader/reference/隐藏测试目录不能成为记忆内容或来源文件清单。

内容只有 argv/cwd/exit_code；不保存 stdout/stderr、源文件内容、凭据或评测答案。
同时记录 run/attempt/event IDs、最终文件 hash/大小/可执行位、镜像身份、策略版本和证据 hash。
`trust_level=observed_exit_zero` 只表示指定命令曾报告退出 0，不能代替独立 grader，亦不证明
命令适用于之后的文件、策略、依赖或镜像。

## 有效性与禁用

登记后是 `UNCHECKED`。`check` 使用现有安全快照边界读取当前项目字节，绝不导入/运行项目。
一次扫描供此项目所有记忆比较，包含可导入文件的新增、删除、内容和可执行位：

| validity | 含义 |
| --- | --- |
| UNCHECKED | 尚未检查当前项目 |
| MATCHING | 上次显式检查的文件清单与来源最终清单一致 |
| POSSIBLY_STALE | 文件清单已变化；不能据旧命令推断当前结果 |
| UNKNOWN | 无法完整安全读取；撤销先前的 MATCHING 观察，CLI 退出 6 |

凭据、Git、生成缓存等仍沿用导入排除规则；链接/特殊文件/超限等不完整扫描不能返回匹配。
原项目没有应用 Agent 导出时，记忆可能一开始就过时，这是预期结果。`list` 不刷新文件状态，
必须结合 checked_at 理解上次观察；MATCHING 不证明外部依赖和镜像仍相同。

disabled 与 validity 分开保存；检查和重复登记不会重新启用禁用项。同项目同来源 attempt
重复登记返回已有项，不新增事件。delete 删除可查询的记忆行，保留 ID/证据 hash 审计；
不删除来源 run/artifacts，也不承诺擦除 SQLite/WAL 或备份中的历史字节。

SQL schema 4 增加 memories 表及来源外键，schema 1/2/3 事务升级，失败回滚且不改写旧 JSON。
记忆增删、禁用和检查都与各自审计事件原子提交。离线测试使用明确的合成执行记录，
不作为真实 Docker 准入运行证据。真实 Docker、Windows 与模型使用收益尚未验收。
