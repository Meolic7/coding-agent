# 独立评测准备（M3 部分实现）

当前实现候选产物校验和评分输入的冻结重建，尚未实现评分容器、可信测试执行、
十题 local10 套件或真实模型 trial。候选有效不等于题目通过。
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
未执行任何目标项目代码。尚无真实评分或 local10 验收结果，
后续需要固定镜像、独立任务卷、可信测试注入、真实退出/测试结果解析和 fixture 原始/参考校验。
