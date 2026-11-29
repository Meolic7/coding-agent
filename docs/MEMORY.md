# 项目记忆：显式登记和文件有效性

桌面创建编程对话时会读取所选项目根目录的 `AGENTS.md`。每次发送任务都会从实际导入的
工作区取规则，因此续聊也能读到尚未写回的补丁里的版本。每一轮普通模型请求的轨迹下可
展开「本轮规则 · AGENTS.md」查看内容。支持 UTF-8 和带 BOM 的 UTF-16。超过 32 KiB 会
先提供开头并提示模型按需继续读取。当前用户要求优先于项目规则。

在对话消息旁点「记住这条」，可以编辑要保存的文字，选择「仅当前项目」或「所有项目」。
手动更正时，可在「新增或替换已有规则」里选中旧条目再点「更新规则」。侧栏「已记住的规则」
也可以直接修改范围、编辑或忘记条目。保存的规则随新的桌面编程任务加载。项目以所选
目录的绝对路径识别，所有项目的规则在这台机器的桌面编程任务间共享。每轮模型请求下可查看
当时送入的规则内容、范围和版本。后续编辑不会改写历史轨迹。

也可以直接在桌面编程对话中说「以后都这样做」或「今后先运行测试再总结」。发送任务和运行中
补充指令都支持这种用法。检测到长期偏好表达时，桌面会用当前选择的 DeepSeek 模型另发一次
短请求，结合当前用户消息、本会话最近的对话，以及已确认的全局和当前项目规则，提炼新偏好并
判断与哪些旧规则冲突。这次请求单独计费，最多输出 400 个 token。最多参考 6 条前文，
共 4800 个字符，当前消息另取最多 2400 个字符。其他项目的专属规则不会发给提炼模型。

在聊天里点「选择保存范围…」可以修改候选内容，选择项目范围，也可以选中旧规则进行替换。
确认后的规则从下次发送任务起生效。未处理的候选保留在原会话，重开桌面可继续处理；
点「忽略」可丢弃该候选。无法确定所指或请求失败时，桌面会提示，可以使用「记住这条」。

改口时可以直接说「我改主意了，今后先写结论，再列依据」。如果与已有偏好冲突，聊天会
显示新旧内容，确认框自动选中匹配的旧规则并沿用它的范围。多条命中时会优先选择当前项目的
规则，同范围的其他匹配会预先勾选，你可以逐条调整。替换全局规则会影响所有项目。
如果只想给当前项目增加例外，可以选择新增项目规则并保留原来的全局规则。
确认前旧规则继续生效；确认后新任务使用更新版本。如果其他窗口已修改旧规则，桌面会请你
重新核对，整次替换都不会写入。历史运行的规则与版本仍可在原轨迹中查看。

这些用户确认的规则保存在本机控制目录的 `desktop-rules.sqlite3`。每条最多 2048 个字符，
每个范围最多 32 条、合计 8192 个字符。下文的 `memory` 命令用于登记、核对工具证据。

当前支持有来源的测试与构建命令、观察到的文件结构、历史失败退出和用户确认约束。用户显式
登记并启用引用，引用受上下文预算约束。结构化模型摘要另有独立配置。 [CONTEXT](CONTEXT.md)

```sh
harness --state-dir CONTROL memory record-command RUN_ID ATTEMPT_ID --project PROJECT --json
harness --state-dir CONTROL memory record-structure RUN_ID ATTEMPT_ID --project PROJECT --json
harness --state-dir CONTROL memory record-failure RUN_ID ATTEMPT_ID --project PROJECT --json
harness --state-dir CONTROL memory record-constraint RUN_ID ATTEMPT_ID --preserve-file src/api.py --project PROJECT --json
harness --state-dir CONTROL memory list --project PROJECT --json
harness --state-dir CONTROL memory check --project PROJECT --json
harness --state-dir CONTROL memory disable MEMORY_ID --project PROJECT --json
harness --state-dir CONTROL memory delete MEMORY_ID --project PROJECT --json
```

RUN_ID/ATTEMPT_ID 可从 `status`/`trace` 的持久化记录查看。每个命令都要求明确项目；项目身份
是已解析绝对路径的 SHA-256，与生产 run 的 session.project_id 一致。移动项目不会自动继承
旧记忆。控制目录必须位于项目外。空库 list/check 不创建状态目录，也不扫描项目。

## 准入证据

- 来源必须是同一项目、已 COMPLETED 的常规 Docker Agent run。已登记的评测试次与 grader
  不作为项目记忆来源。
- 指定 attempt 必须经 ALLOW，具有匹配的 Docker 执行身份和已提交结果，动作 hash/策略与来源绑定。
  其后不能有可能修改工作区的 attempt。
- 成功命令来源必须是规范化 `run_command`，退出码须为 0。
- 测试命令接受 `python -m pytest` 或 `pytest`，支持少量无值标志和简单相对测试路径或节点 ID。
- 构建命令接受 `python -m build --no-isolation --wheel` 或 `python -m build --no-isolation --sdist`，
  两种格式可以同时指定。只支持这三个标志，每个最多一次，无位置参数，通过已核对的 cwd
  选择构建目录。原执行镜像需具备 `build` 和项目所需的构建依赖。登记只读取已有工具记录。
- 选项值、插件、内联代码、环境变量和自由文本过滤不进入命令记忆。
- 失败经验接受同范围的 pytest 退出码 1–5 和 Python build 退出码 1。指定尝试必须有原始
  Docker 进程退出和对应的 `tool.failed` 事件，基础设施错误、取消、超时和模拟结果拒绝登记。
  整个来源 run 只能有这一次可能修改工作区的动作，完整导入与冻结最终文件清单必须一致。
- 结构来源必须是实际 worker 格式的 `list_files`。要求 `glob="*"`、完整且未截断、带至少一个文件。
  以选定目录和规范化相对路径为准，将工具返回的有序列表与冻结最终清单逐项比对。
  冻结清单记录文件，空目录无法提供这种证据。
- 已确认约束首版支持 `preserve_file`。用户提供 `--preserve-file`，必须与选定的 `read_file`
  规范路径完全一致，且 worker 返回的完整文件 hash 需与冻结最终文件一致。结果预览可截断。
  显式确认事件与新记录同事务提交，在读取引用时核对来源和确认事件。
- 使用完整冻结的 snapshot/changes，检查全部原始及新 blob 的大小/hash、修改语义、重复、
  路径碰撞、最终清单和限额。SQLite 的唯一 prepared/started/completed/exported 记录必须
  按顺序匹配。凭据路径和 grader/reference/隐藏测试目录不能成为记忆内容或来源文件清单。

命令内容保留 argv/cwd/exit_code。结构内容保留目录、匹配文件总数及排序后最多 32 条相对路径。
`trust_level=observed_frozen_listing` 表示历史列表与该次冻结清单一致，证据摘要包含完整列表的 hash。
`trust_level=observed_exit_nonzero` 记录命令类别、argv/cwd 和历史退出码。诊断原因需用当前工具调查。
`trust_level=user_confirmed` 记录约束类型、原相对路径和文件 hash。确认审计绑定路径 hash 和来源证据。
各类记录均排除 stdout/stderr、源文件内容、凭据和评测答案，并记录 run/attempt/event IDs、
最终文件 hash/大小/可执行位、镜像身份、策略版本和证据 hash。
`trust_level=observed_exit_zero` 只表示指定命令曾报告退出 0，不能代替独立 grader，亦不证明
命令适用于之后的文件、策略、依赖或镜像。构建记忆不检查 wheel/sdist 内容或发布状态。

## 有效性与禁用

登记后是 `UNCHECKED`。`check` 使用现有安全快照边界读取当前项目字节，绝不导入/运行项目。
一次扫描供此项目所有记忆比较，包含可导入文件的新增、删除、内容和可执行位：

| validity | 含义 |
| --- | --- |
| UNCHECKED | 尚未检查当前项目 |
| MATCHING | 上次显式检查的文件清单与来源最终清单一致 |
| POSSIBLY_STALE | 文件清单已变化，旧记忆需要重新观察 |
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

## 显式启用预算内引用

示例见 [project-memory.toml](../examples/project-memory.toml)，与普通 run 的 project/image/
script 或明确模型配置一起使用。`observed_test_commands` 只引用测试命令。
`observed_test_and_build_commands` 包含测试与构建命令。`observed_project_structure` 只引用
文件结构。`observed_commands_and_structure` 同时引用这三种记忆，使用同一组候选、数量和输入预算。
`observed_command_failures` 只引用失败退出。`observed_all` 包含全部观察类记忆。
`confirmed_constraints` 只引用用户确认约束，`all_project_memories` 在同一预算内包含两者。
memory 未配置时保留原完整/近期历史行为，不读取记忆表。
启用时必须同时声明有界 context；默认 max_input_tokens=2048、max_entries=3、max_candidates=16，
上限分别为 8192、10、32。命名为 tokens 的限额继续采用保守 UTF-8 JSON 字节估算，不是供应商
报告用量；引用同时受独立预算和完整上下文剩余预算限制，不额外裁掉既有用户约束或完整工具组。

每次构建使用固定 -I Python 模块、10 秒可终止的独立只读进程。它仅查询选定控制库及冻结
snapshot/changes/hash blobs，不访问或导入宿主原项目，不请求 Docker、模型或网络。按
memory_id 稳定扫描有界候选，按类型和内容去重。

读取条件包含：

- 当前为运行中的非评测 Docker Agent，项目身份与来源一致，没有取消请求。
- 当前导入的完整原始文件清单/全部 blob 通过校验，且与来源最终清单一致；非默认排除使
  基线不完整时不引用。实际镜像与 policy revision 必须相同。
- 重验来源准入，包括已完成 Agent、结构化 attempt、审计、全部有界冻结字节，以及匹配的
  命令参数、文件列表或确认事件。返回后再根据当前配置核对记忆类型和记录内容。
- 任意编辑或通用命令曾准备/执行且没有被明确拒绝/标记未执行时，保守停止本轮后续引用。
  命令退出非零也可能写文件，因此同样停止；只读工具不会撤销原始基线匹配。
- 禁用/删除均生效；进程返回后还要重新核对当前记录及全部引用字段，拒绝并发改变或替换。

返回 validity=IMPORTED_BASELINE_MATCHING，明确只绑定本轮导入基线；不声称持续检查当前
任务卷或宿主原项目，也不更新上次显式 check 的缓存状态。宿主项目在导入后移动不会重新读取
其新路径。实际 Docker 管理权限与控制目录仍为可信边界，不抵御管理员直接改写运行卷。

引用以明确标为 UNTRUSTED HISTORICAL PROJECT REFERENCES 的派生 assistant 数据消息
进入模型视图。每条引用包含结构化内容、信任级别、来源 run/attempt/event IDs、清单/证据 hash、镜像和策略。
保留文件约束作为历史参考提供，当前任务与控制面决定本轮操作。模型提出执行时仍须经统一网关、当前策略、审批和预算。

context.memory_selected 保存选择/跳过原因、来源 IDs/hash、候选截断与输入估算；
context.view_built 的最终估算覆盖全部引用，derived_message_ids 区分未持久化的视图消息。
超时、损坏或记录变化使引用缺省为空，不将不完整结果交给模型。取消会终止读取进程；
读取耗时计入原活动时间预算，只有后续实际模型请求才进入原模型用量/费用账本。

登记试验与脚本批次拒绝启用 memory，进入模型/分配前停止；grader 不读取记忆。
外部报告也拒绝把明确启用记忆的来源计入 memory_namespace=disabled 的成绩，仍保留其失败/
未知用量和费用。未启用时 Config.revision 不包含新增可选字段，旧配置/脚本/审批续接绑定保持兼容。
