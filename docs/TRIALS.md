# 本地试验登记与显式运行

登记先固定分母与配置，再为每个槽位创建新的 Agent/grader run。全部命令只操作选定的本地
控制状态；没有付费调用、推送或外部发布。显式脚本批次见 [BATCHES](BATCHES.md)，
实时模型批量调度仍待实现。真实 Docker 与模型成绩仍须实际验收。

```sh
harness --state-dir /CONTROL eval register \
  --plan-dir /TRUSTED/plan --fixtures /TRUSTED/evals/local10 --json
harness --state-dir /CONTROL eval trials PLAN_ID --json
harness --state-dir /CONTROL --config /TRUSTED/config.toml run \
  --project /TRUSTED/evals/local10/F01/agent_visible --task 'EXACT_PLANNED_TASK' \
  --script /TRUSTED/script.json --registered-plan PLAN_ID --trial-id TRIAL_ID --json
harness --state-dir /CONTROL eval grade-candidate AGENT_RUN_ID \
  --fixtures /TRUSTED/evals/local10 --fixture F01 \
  --registered-plan PLAN_ID --trial-id TRIAL_ID --json
harness --state-dir /CONTROL eval report --registered-plan PLAN_ID \
  --fixtures /TRUSTED/evals/local10 --json
```

register/trials/report 不读取模型凭据、不执行目标代码、不请求模型或 Docker。
run 保留既有语义：显式 --script 为离线 ScriptedModel，省略时须有明确模型配置和预算；
登记本身不授权任何真实模型评测。本轮开发与验证仅用脚本或合成协议。

## 计划格式与配置固定

plan-dir 中使用既有 EvaluationPlan 格式的 plan.json；所有 agent_run_id/grading_run_id
必须为空，不能将已有成功 run 追认成事前登记。每项还必须提供 expected_config_revision。
外部历史报告可继续读取没有该字段的旧计划，登记入口会明确拒绝缺少完整配置固定值的计划。
旧 report-example 仅作外部报告格式示意，其中派生的占位 hash 不能用于真实运行。

固定值来自可信控制配置和受控数据契约，均为 SHA-256：

| 字段 | 构造来源 |
| --- | --- |
| fixture_manifest_hash | content_hash(bundle.manifest.model_dump_json()) |
| expected_config_revision | Config.revision，包含预算、沙箱引用、模型能力、价格、上下文与策略 |
| expected_model_config_hash（脚本） | content_hash(f"scripted:{script.digest}:{config.revision}") |
| expected_model_config_hash（实时） | 已解析的公开 ModelBudgetProfile.identity_hash，另固定实际 endpoint/model/价格身份 |
| expected_budget_hash | content_hash(config.run.model_dump_json()) |
| expected_task_hash | content_hash(task)，文本必须逐字相同 |
| expected_policy_revision | config.policy_revision |
| expected_agent_image_id | 实际 doctor 返回的不可变 image_id；独立于配置中可能使用的 digest 别名 |

fixture_id/version/variant/repetition/trial_id 仍须唯一，最多 1,000 个槽位；namespace 固定 disabled。
登记校验所有 fixture 字节/AST 与清单固定值，保存原始快照的 manifest hash，不执行 fixture。
同 plan_id、同内容重复登记返回原记录，不改变时间；改变内容或分母需新 plan_id。

## 原子分配与执行隔离

SQL schema 5 新增计划、绑定和登记事件。注册时间由存储事务内的控制器时钟生成，不采用
输入文件指定的时间。分配 Agent 时核对完整配置 revision、模型、预算、任务、策略和实际镜像。
新 session/run/初始 user 消息、一次性槽位绑定、登记与 run 审计在同一事务提交；失败全部回滚。
两个控制器争抢同一槽位只有一个成功。没有接收已有 run ID 的绑定/替换/重置接口。

新 run 使用原有 DockerWorkspace，任务卷名称由新 run ID 派生。导入后比对登记的完整原始
文件清单 hash，失配在请求模型前停止。每个重复试验只从新 user 消息开始，不继承上一试验
候选、对话、评分反馈或项目记忆。原项目字节保持不变；不存在宿主执行的替代路径。

grader 要求精确的已分配来源 ID、同一 fixture/version/manifest，另创建新的 session/run/卷；
已完成的其他 grader 也不能追认。它仍只运行固定可信测试 argv，不读取模型叙述作为通过依据。
费用与失败保留在原来源 run，人工审批 continue 沿用同一绑定，不分配新的重复试验。

资源预检失败时尚未分配槽位，报告保持 NOT_RUN。分配后准备/模型/工具/评分失败都保留记录，
再次 run/grade-candidate 同一角色会拒绝，不将失败删掉后补成成功。需要新的完整尝试时另建
明确计划并保留原计划；不能用反复调用命令绕过未知执行或增加原 trial 的预算。

## 报告与可信范围

--registered-plan 与 --plan-dir 必须二选一。登记报告在同一只读 SQL 快照中核对全部计划、
绑定、登记事件与 run 起始审计，再使用既有完整候选/独立评分/费用验证。缺失未运行项都保留
在分母；损坏登记证据拒绝生成可信登记报告，不以外部文件覆盖受控记录。

plan_provenance=REGISTERED_IN_LOCAL_STATE 只表示选定本地控制库中的先登记、后分配协议。
registry.registered_plan_hash/registered_record_hash 固定原计划，report.plan_hash 还包含已分配
的 run IDs；bindings_hash 固定报告所读取的绑定集合。提交版本、prompt 模板、全局参数声明
仍标 EXTERNAL_DECLARATION_NOT_ATTESTED。完整 config revision 仅核对实际控制配置，不证明
人为填写的 variant 标签含义、Git 工作区字节或全部试验都已向此控制库登记。

本地 SQL/时钟和控制器为可信边界，不提供远端签名、外部时间戳或抵御恶意管理员修改数据库
的保证。默认 CLI 写入会事务升级 schema 1–4；trials/登记报告只接受已存在的 schema 5，
不迁移或创建缺失状态。外部历史报告继续只读兼容 schema 3/4/5。

无效选择/配置/计划退出 2，严格预检阻塞 4，预算停止 5，控制证据不可用 6；任务、审批、
取消和评分的既有退出映射保留。退出 0 表示所调用操作完成，不自动代表独立评分通过。
