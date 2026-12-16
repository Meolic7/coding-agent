# 故障回归与候选补丁的独立评分

## 历史故障离线回归

在仓库根目录运行 `python -m pytest tests/contract/test_incident_replays.py -v`。
Windows 项目虚拟环境可以用 `.venv\Scripts\python.exe`。这些用例也随默认的
contract 测试运行。它们经由当前 CLI、模型适配器、SQLite 账本、补丁导出和桌面轨迹取数，
用本地 HTTP 流和内存卷替代模型服务与 Docker 守护进程。

| 故障来源 | 最小输入 | 判定条件 |
| --- | --- | --- |
| 桌面创建文件时报 `INVALID_TOOL_JSON` | 完整流中的 edit_file 参数在第二行缺值，下一轮发来修正参数 | 模型收到工具名和行列；轨迹显示重试；仅执行一次写入，导出含预期内容 |
| [Pylint #6528 超时记录](../evals/swebench/pylint-6528-investigations.md) | 连续两次收到部分文本后读取超时，均缺用量回执，第三次正常返回 | 空回执保持未知；仅本地估算占用预算；重试获准，桌面显示读取阶段与最终账本 |
| 同一题在已有补丁时触发 `MODEL_TOKEN_BUDGET` | 第一次编辑成功，第二次请求的保守预留超过余额 | 第二次没有发出请求；CLI 如实报告预算停止，冻结补丁可读，桌面显示变更，独立评分仍待执行 |

三例只重建和故障有关的输入，缩小了文件、轮数和预算。超时被注入在读取后续流数据的阶段，
历史请求实际卡住的位置无法从旧轨迹确定。添加案例时，记录来源、最小刺激和用户可观察的判据；
使用新建的临时状态库，避免把私人对话、密钥或原工作区内容带入测试。

当前实现候选产物校验、冻结重建、local10 静态检查、Docker 评分后端与夹具运行验证入口。
Windows Docker Desktop 已运行十题评分对照和 DeepSeek Flash 真实 API 批次。[模型实测结果](../README.md#deepseek-flash-十题实测)
M1 的 F01/F04 仍为草稿，见 [fixtures](../evals/fixtures/README.md)。
评测关闭项目记忆，评分 run 不能作为命令记忆来源。日常任务中的记忆设置见[记忆说明](MEMORY.md)。
已有试验的计划绑定、只读汇总与费用边界见 [REPORTING](REPORTING.md)。

## Windows Docker Desktop 十题实测

2026-11-18，本地版本 `local10-dev-1-local-378bdd77ac9c` 使用镜像
`sha256:378bdd77ac9c79b502f012b9fc58c9600a2be73278ba8c090db53b66fa7f4977`。
从仓库的 `evals/local10` 复制夹具后，更新 suite 与十份 manifest 的版本号以及各 manifest 的
`image_ref`。题面、源码、参考修复和评分测试沿用原字节。十份参考修复通过，十份原始代码和
十份空候选均被测试拒绝。共使用 30 个独立评分任务，模型请求数为 0。候选独立评分与脚本及模拟
HTTP 批次也在此版本上通过。本机导出镜像 tar 的 SHA-256 为
`31db454cc64a91d8a6b418576dde8380062280082be2c3e5b82573defabd1171`。

2026-11-19（UTC+8），`deepseek-flash` 在同一本地夹具版本上每题首次作答一次，10 题均通过独立评分，共 20/20 个测试。
49 次模型请求均发生在作答阶段，输入 91,857 token，其中 77,568 命中缓存，输出 5,573 token。
按实验时的闲时单价估算约 ¥0.0381，按当时的美元价估算约 $0.00572。开发集题目与评分逻辑公开，结果仅用于验证这套流程。

在已准备好本地夹具与镜像的 Windows 项目根目录，可用以下命令复验。每次选择新的状态目录以保留证据。

```powershell
$suite = (Resolve-Path (Read-Host '已准备的 local10 夹具目录')).Path
$env:HARNESS_TEST_LOCAL10 = $suite
$env:HARNESS_TEST_IMAGE = (Get-Content "$suite\F01\manifest.json" -Raw | ConvertFrom-Json).image_ref
$state = Join-Path $env:TEMP ("harness-grading-" + [guid]::NewGuid())
uv run harness --state-dir $state eval validate-fixtures --fixtures $suite --suite local10 --json
uv run pytest -m "docker and not live_llm"
```

仓库历史版本固定的镜像以 `0ca3de7e` 开头。复验该版本需要持有者提供精确镜像与校验值。
[镜像导入步骤](../docker/README.md#transfer-the-local10-dev-1-grading-image)

## 输入与信任边界

评分准备使用三个明确选择的控制面目录：

- baseline：原始 fixture 的 snapshot，含 manifest.json 和 blobs；不来自 Agent 修改后的目录。
- candidate：冻结导出的 changes.json 和 blobs；不执行 changes.patch。
- policy-dir：可信 fixture 的 policy.json，绑定原始 manifest hash 和逐文件允许修改路径。

policy.json 契约：schema_version=1、fixture_id、fixture_version、
baseline_manifest_hash（64 位 SHA-256）和 editable_paths（非空、规范的相对 POSIX 路径列表）。
hash 必须来自已经核对的原始 fixture，不接受候选自行指定的基线或编辑策略。
当前采用准确文件名，不支持 glob。该策略是评分准备契约，不是完整 fixture manifest。

```sh
uv run harness eval inspect-candidate \
  --baseline /CONTROL/original-snapshot \
  --candidate /CONTROL/frozen-export \
  --policy-dir /CONTROL/trusted-fixture-policy \
  --json
```

命令只读取产物，不创建状态、不连接模型或 Docker、不导入项目模块、不写回文件。
成功返回 VALIDATED_NOT_GRADED（退出 0）；候选无效返回 INVALID_CHANGESET，
其他输入/策略错误返回 INVALID_EVALUATION_INPUT（退出 2）。
命令退出 0 不能用于 coding 成功率统计。

## 校验与重建

先核对 schema、完整导出、snapshot ID、原始 manifest hash、ChangeSet hash 和独立策略；
再核对所有原始字节及创建/更新/删除的 old/new hash、大小、文件模式和允许范围。
删除/替换的原文件也需校验，避免把损坏的原始 fixture 当作正常基线。
拒绝重复变更、路径越界、大小写或文件/目录冲突、超量文件和体积。

测试、grader、pytest 配置、conftest、Python 启动钩子、.pth 和原生库等不允许通过该默认策略修改，
即使误写入 editable_paths 也会拒绝。涉及这些文件的题目需要另外设计策略和执行方式，
不能用此入口默许更大范围。原始 grader 命名空间保留给后续可信评分测试。

文件读取采用逐层目录描述符和 O_NOFOLLOW，有大小上限，拒绝链接、硬链接、FIFO 及特殊文件；
JSON 重复字段、非有限数和未知字段也拒绝。当前安全文件适配器要求 POSIX，Windows 不回退普通读取。
候选代码只作为字节处理，不执行、import、compile 或调用补丁命令。

重建从独立原始快照开始，应用已校验的候选内容，保留未改变的原文件和公开测试。
输出包含不可变字节、最终文件清单及 hash，可生成确定性的普通文件/目录 tar，供未来新建评分卷导入。
源 blob 在校验后变化不会改变该冻结输入；归档不包含隐藏测试或参考补丁。
空候选可通过输入校验，后续仍必须由可信测试判定是否通过。

## 验证状态

离线契约覆盖基线/候选不匹配、完整性、不可编辑路径、内容篡改、字节上限、
新建/删除、冲突、冻结后源变化、归档确定性、特殊文件与 CLI 结构化输出。
离线检查不执行目标项目代码。真实 Docker 评分使用固定镜像、独立任务卷和可信测试，
核对进程退出码及测试报告。不同夹具版本的验收状态见[十题实测](#windows-docker-desktop-十题实测)。

## local10 开发集

[十题目录](../evals/local10/README.md) 与 M1 F01/F04 草稿分开保存；manifest 版本为
local10-dev-1。全部题目在开发中创建/审阅，包含 F07–F10，不能宣称这些题目未见。
每题有 Agent 可见需求/源码/公开测试、独立 grader、参考源码/patch、文件 hash、
允许修改路径、实际构建的固定 image ID、预算和 FAIL_TO_PASS/PASS_TO_PASS node ID。
参考修复和可信测试不进入 Agent snapshot。

```sh
uv run harness eval inspect-fixtures --fixtures /ABSOLUTE/PATH/evals/local10 --json
```

显式选择可信套件目录，不搜索目标项目。静态检查十题 ID、schema、完整源文件清单、
字节 hash、Python 语法、测试引用、参考 patch 与源码的一致性，并通过候选校验重建
原始/参考输入。为核对可见目录完整性使用临时受控 snapshot，结束即删除，不修改源码。
评分代码只解析 AST，不执行 import、模块顶层代码或测试；状态始终 STRUCTURE_VALID_NOT_EXECUTED。
占位镜像配置不通过 schema；固定 digest 是否可用及资源能力仍需实际 Docker 预检。

F10 的参考和 grader 同时覆盖共享 helper 结构与行为回归。其余题目也声明目标/回归测试，
静态结构检查无法判断原始目标测试是否失败、参考修复是否通过或空补丁能否被拒绝。
复验仓库锁定的原版镜像与复验本地镜像是两个独立实验。

## Docker 夹具运行验证

```sh
uv run harness --state-dir /CONTROL/local10-validation eval validate-fixtures \
  --fixtures /ABSOLUTE/PATH/evals/local10 --suite local10 --json
```

检查套件结构后，对 manifest 中的不可变镜像做严格预检。资源或镜像不满足时退出 4，
graded_jobs=0，不创建控制状态或任务卷。该入口不解析模型凭据，不发起模型请求。
状态目录须在 fixture 目录之外；CLI 不从目标仓库发现配置或评分扩展。

每题计划 original / reference / empty 三次运行，每次新 session、run 和命名任务卷。
以冻结原始/候选字节生成受控临时输入，再注入可信 grader 文件，不复制 reference 目录或 patch。
项目字节只在容器中由固定 pytest argv 执行，统一经过 Gateway、工作区前后/长命令监测、
固定 UID、网络/挂载/资源限制和有界输出。准备/执行/导出有时限，原始 fixture 不被修改。

pytest 禁用自动插件、conftest 和项目 addopts，使用固定配置/根路径、明确测试 node ID，
生成 grader/results.xml。只解析完整、有界 UTF-8 JUnit：拒绝 DTD/entity、缺失/重复/未知测试、
计数矛盾、多重结果；退出码也必须一致。跳过、测试错误、收集错误和缺报告不能判为通过。
可信评分文件在执行中被修改则 INVALID_CHANGESET。报告和固定摘要不采用 Agent 的测试叙述。

夹具 VALIDATED 必须同时满足：原始与空候选的全部 FAIL_TO_PASS 失败且 PASS_TO_PASS 通过，
参考修复的全部可信测试通过；三次证据必须绑定同一 fixture/版本/镜像和不同 run。
产品行为不匹配继续记录其他夹具；基础设施错误或取消停止后续调度，报告所有计划数与未运行项。
夹具验证不产生模型成功率。[多题批次](BATCHES.md)可编排模型作答与评分，
已有 Agent 候选也可通过下述独立入口评分。

评分 run 标记 purpose=grader、model_turns=0；摘要记录 image、manifest/候选/config hash、
有效命令时限、准备/执行/总时长、每个测试结果和 package version。
run 的 COMPLETED 表示评分控制流程结束，评分结果以 GradingResult.status 单独判定。
grading-result artifact 先准备，SQL run 成功提交终态后才返回；失败提交不返回 PASSED。
未知执行保留 RECOVERY_REQUIRED，不重放；取消复用持久化请求和停止确认，任务卷/证据保留。
现有模型费用可用 `eval report` 汇总。固定试验元数据的步骤见[试验登记](TRIALS.md)。

离线使用合成 JUnit、fake Docker 和合成验证后端检查组合行为，不算真实容器验收。
`tests/docker/test_fixture_grading.py` 显式运行时检查全部十题的 30 个独立评分任务。
预检失败时不会运行评分主体。

## 已有 Agent run 的候选评分

```sh
uv run harness --state-dir /CONTROL/agent-state eval grade-candidate RUN_ID \
  --fixtures /ABSOLUTE/PATH/evals/local10 --fixture F01 --json
```

只接受 purpose=agent、Docker 模式且已确认 COMPLETED / FAILED / BUDGET_EXCEEDED 的来源；
还必须有完整冻结导出。恢复中、取消、模拟或评分 run 不作来源。输入从同一控制目录的
runs/RUN_ID/snapshot 和 changes 读取，逐文件策略来自可信 fixture，不采用候选自带权限。

除 fixture 基线和每个 blob，还核对 SQLite 中唯一的 workspace.prepared / workspace.exported：
snapshot ID、基线、完整性、ChangeSet hash 与顺序须一致。替换产物并重新计算文件 hash 仍会
因导出记录不匹配而拒绝。评分前再次绑定来源证据，不能把另一来源关联到该候选。
该验证依赖可信控制状态；不宣称抵御拥有 SQLite 写权限的恶意管理员。

评分创建新的 session/run/卷，不改变来源 run 的终态、消息、用量或事件。摘要关联来源 ID、
停止类别、模型配置/task/budget hash、策略、模型/工具次数、snapshot/ChangeSet 和审计 hash。
来源执行镜像与评分镜像分别记录，手动评分不假设二者相同。model.configured 标明
scripted / openai_compatible / unknown，缺失来源类型保持 unknown，矛盾记录拒绝。
协议适配器类型不等于已证明真实模型能力；ScriptedModel/未知来源的通过不能算真实模型成绩。

输出将 source_usage、source_model_turns 与 grading_model_requests 分开。来源失败或未知费用
保持原值，不在评分时重新计价或当作免费；本次评分不调用模型。成功退出 0 只表示独立测试通过，
不是来源 Agent run 终态改变；多个 trial 可用 eval report 单独汇总。测试失败退出 7，非法候选退出 2，
预检阻塞退出 4，需恢复退出 6，已确认取消退出 130。

`tests/docker/test_candidate_grading.py` 覆盖从 ScriptedModel 工具编辑、导出到独立评分的流程。
工具调用由脚本给定，模型解题成功率需通过单独的实时实验测量。
