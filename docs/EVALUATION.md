# 独立评测准备（M3 部分实现）

当前实现候选产物校验、冻结重建、local10 静态检查、Docker 评分后端与夹具运行验证入口。
当前云端资源预检受阻，真实评分执行尚未验证；真实模型 trial 也未运行。候选有效不等于题目通过。
M1 的 F01/F04 仍为草稿，见 [fixtures](../evals/fixtures/README.md)。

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
未执行任何目标项目代码。尚无真实评分或 local10 运行验收结果，
Docker 后端已接固定镜像、独立任务卷、可信测试注入、退出/测试报告解析；
fixture 原始/参考/空候选的真实运行结果仍待具备资源能力的环境验证。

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
但“原始目标失败、原始回归通过、参考全部通过、空补丁失败”尚未运行，
不能由静态结构成功推断。运行结果与真实模型解题成绩后续分别记录。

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
夹具验证不是 coding eval，不产生模型成功率。正式模型 trial 与 Agent 候选评分入口仍待接续。

评分 run 标记 purpose=grader、model_turns=0；摘要记录 image、manifest/候选/config hash、
有效命令时限、准备/执行/总时长、每个测试结果和 package version。
run 的 COMPLETED 表示评分控制流程结束，评分结果以 GradingResult.status 单独判定。
grading-result artifact 先准备，SQL run 成功提交终态后才返回；失败提交不返回 PASSED。
未知执行保留 RECOVERY_REQUIRED，不重放；取消复用持久化请求和停止确认，任务卷/证据保留。
完整源码 commit/trial 元数据与模型费用汇总后续由 coding eval 记录。

离线使用合成 JUnit、fake Docker 和合成验证后端检查组合行为，不算真实容器验收。
tests/docker/test_fixture_grading.py 显式运行时检查全部十题的 30 个独立评分任务；
当前环境在预检处非零退出，评分主体未执行。Windows 与恶意作弊抵抗不在本轮验证范围内。
