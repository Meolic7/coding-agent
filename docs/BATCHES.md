# 批次输入与显式脚本运行

本入口顺序执行已登记计划的脚本试验和独立 grader，不调用实时模型。不把 ScriptedModel 的
预设动作或 fake transport 的验证当作模型能力成绩；真实 Docker 成绩仍须对应的执行证据。
登记方式见 [TRIALS](TRIALS.md)，报告的分母和费用规则见 [REPORTING](REPORTING.md)。

```sh
harness --state-dir /CONTROL eval inspect-batch --registered-plan PLAN_ID \
  --inputs-dir /TRUSTED/inputs --fixtures /TRUSTED/evals/local10 --json
harness --state-dir /CONTROL eval run-scripted --registered-plan PLAN_ID \
  --inputs-dir /TRUSTED/inputs --fixtures /TRUSTED/evals/local10 --json
```

inspect-batch 只读登记状态、可信 fixture 字节和输入文件，核对全部配置/脚本/任务的 hash。
它不探测 Docker、不读取模型环境变量、不分配 run、不迁移或创建缺失控制库。输出范围/hash，
不打印完整任务或脚本。run-scripted 也不读取当前默认用户配置，使用输入中与登记相符的配置。

## inputs.json

inputs-dir 必须明确包含普通、单链接的 inputs.json。目录描述符/O_NOFOLLOW 读取拒绝软链接、
hardlink、特殊文件、重复 JSON 字段和非有限数。文件最多 8 MiB，schema_version 为整数 1。

| 字段 | 内容 |
| --- | --- |
| provider | 固定 scripted，不接受 live、备用模型或命令注入控制器 |
| plan_id | 已存在的本地计划 ID，须与命令参数相同 |
| registered_plan_hash | eval trials 输出的 registration.plan_hash |
| inputs | 全部已登记 trial 的输入，每个 trial_id 恰好一次，不得省略失败或已完成项 |
| inputs[].task | 与登记逐字相同的原始任务文本，最多 64 KiB UTF-8 |
| inputs[].config | 严格 Config 对象，必须匹配 expected_config_revision 及预算/策略等固定值 |
| inputs[].script | 完整 ScriptDefinition 对象，每项序列化后最多 1 MiB |

可使用公开的 ScriptedBatch/ScriptedTrialInput 和已有 Config/ScriptDefinition 契约生成该
JSON；script 仍有 1,000 轮和 10,000 事件上限。provider 以及版本不能以布尔值或未知字段
绕过。配置可保留模型环境引用，但显式脚本适配器绝不解析这些引用或转为真实模型调用。

所有输入先整体校验；最后一项失配也不会先执行前面的任务。执行顺序来自原始登记计划，
不由输入列表重新排序。运行使用已校验的数据对象，不在任务之间重新读取被修改的输入文件。

## 预检、分配和停止

启动前逐一确认全部声明的 Agent 和 grader 沙箱配置/实际镜像，重复配置合并探测；grader
镜像仍由可信 fixture 固定。严格资源限制、只读/断网等边界不放宽，ASK 要求指纹能力。
任何预检阻塞都在分配第一个 run 前返回，全部既有登记/运行记录保留，不自动拉取或构建镜像。
run-scripted 每次都会预检完整声明范围；纯粹查询历史请使用不依赖 Docker 的 eval report。

通过后取得按 plan ID 生成的批次锁，再次核对登记和当前绑定。每项经既有组装器/统一工具
网关创建独立 Agent run/session/卷，先核对原始清单，再执行脚本和冻结候选；独立 grader
另建会话/卷、使用固定可信 argv。批次不把前一试验候选、对话、评分反馈或记忆交给下一项。
新 Agent 的 evaluation.batch_input 事件保存输入 manifest hash 与登记 record hash。

持来源 run 锁、确认无遗留容器/RPC/不确定标记后，才读取冻结候选并分配 grader。已确认
停止的失败/预算来源也可按既有候选规则评分；完整性错误记录 SOURCE_UNAVAILABLE，不伪造
测试失败或通过。评分失败会保留原结果，并允许调度后续独立试验。

再次显式调用批次时：已分配的运行不重建，已有 grader 不重跑；已完成来源尚未分配 grader
时可只创建新 grader。尚未分配的槽位可以继续，但不会重放 CREATED/RUNNING/UNKNOWN/
RECOVERY_REQUIRED 的旧动作。已有审批等待、取消请求/取消、未确认清理或未知容器立即停止
后续调度。批准本身不会驱动批次继续，仍须显式 harness continue 完成原暂停 run。

失去执行确认、分配后产物写入失败或锁竞争时，保留已分配身份及原始事实，不重置槽位。
Ctrl+C 不启动下一项；输出不声称未知执行已停止。按 status/trace、approve/continue、cancel
或 resume 的既有边界处理；resume 只协调，不能以重新运行批次替代明确恢复决策。

## 输出与验证边界

输出包含本次新分配的 Agent/grader IDs、逐项调度 disposition、预检 blocker，以及全部登记
项的独立只读报告。report 始终保留原分母、失败类别、部分/未知费用与外部声明标记。
items 描述本次调度，不能替代持久 run 状态或独立测试结果。部分中断时余项标 NOT_STARTED，
已有运行结果继续在 report 中显示。live_model_requests=0 描述此脚本入口的调用行为。

| 退出码 | 含义 |
| --- | --- |
| 0 | 检查成功，或批次结束且全部登记项独立评分通过 |
| 2 | 输入/固定值/登记选择无效 |
| 4 | 严格环境预检阻塞，未分配新运行 |
| 6 | 执行/控制证据需检查，或控制器锁被占用 |
| 7 | 批次结束，但存在失败、不可评分或未通过项 |
| 8 | 等待工具审批，未调度后续项 |

## 实时模型批次的只读输入核对

```sh
harness --state-dir /CONTROL eval inspect-live --registered-plan PLAN_ID \
  --inputs-dir /TRUSTED/live-inputs --fixtures /TRUSTED/evals/local10 --json
```

此入口只校验输入与已登记计划，不运行模型、Docker 或 grader，不读取环境中的 API Key、
模型 ID 或 endpoint，也不写入/迁移数据库、分配 run 或修改登记。缺失状态库不创建空库。
使用前仍须按 [TRIALS](TRIALS.md) 登记完整固定分母，不能删去失败、已完成或未准备好的项。

inputs-dir 中 inputs.json 仍受普通单链接文件、逐层 no-follow、重复字段拒绝与 8 MiB 限制。
实时格式与脚本格式独立，不能在 inspect-batch/run-scripted 中切换 provider：

| 字段 | 内容 |
| --- | --- |
| schema_version | 固定字符串 live-batch-v1 |
| provider | 固定 openai_compatible |
| plan_id / registered_plan_hash | 完整本地登记 ID 与 plan_hash，ID 须匹配命令参数 |
| inputs | 每个登记 trial_id 恰好一次；输出顺序采用原计划 |
| inputs[].trial_id / task / config | 与登记相同；task 最多 64 KiB UTF-8，config.model 必填 |
| inputs[].profile | 完整公开 ModelBudgetProfile，与登记 expected_model_config_hash 绑定 |

profile 可从已有 model-profile.json 的 profile 取得；这不会授权复用来源运行或结果。
新计划也可在本地用公开配置生成 profile，endpoint 明文和凭据不放入清单：

```python
import json
from coding_harness.contracts.types import ModelBudgetProfile, content_hash
from coding_harness.models.configuration import public_model_descriptor


def declared_profile(config, model_id, base_url):
    model = config.model
    endpoint_hash = content_hash(base_url.rstrip("/"))
    descriptor = public_model_descriptor(model, model_id, endpoint_hash)
    return ModelBudgetProfile(
        model=model_id,
        endpoint_hash=endpoint_hash,
        configuration_hash=content_hash(json.dumps(descriptor, sort_keys=True, ensure_ascii=True)),
        context_window_tokens=model.context_window_tokens,
        max_output_tokens=model.max_output_tokens,
        output_token_field=model.output_token_field,
        price=config.pricing,
    )
```

使用 LiveBatch/LiveTrialInput 契约构造 JSON，profile.identity_hash 作为登记的模型身份。
profile 的模型 ID、endpoint hash、模型配置 hash、容量、输出参数和价格必须内部一致；
随后按登记核对 config、任务、模型 profile、预算、策略、fixture 版本/hash 与原始基线。
记忆仍在评测中禁用。完整输入全部核对后才返回成功，不提前接受部分项。

每次检查都使用与实时运行相同的预算规则：必须显式设 token 上限，至少容纳一轮保守预留；
如设费用上限，必须配置匹配模型、当前有效的价格，并能容纳该轮最高预留费用。容量与上下文
工具结果预留也须相容。未设费用上限可保留，但报告 trials_without_cost_limit；任一项未设
上限时 declared_total_cost_limit_usd 为 null，不伪造零。全已设时以 Decimal 精确相加。
declared_total_token_limit/declared_total_cost_limit_usd 是逐项声明上限之和，不是预计收费、
真实用量或已建立的批次总额授权。

成功状态 LIVE_BATCH_VALIDATED_NOT_EXECUTED；runs_allocated/live_model_requests 均为 0，
execution_authorized=false。公开 hash 只是本地声明，不能证明真实 endpoint、凭据可用性或
服务能力：endpoint_validation=DECLARED_HASH_ONLY，credential_validation/docker_validation
为 NOT_RUN。输出包含公开 profile/hash 与范围，不打印任务全文或读取任何环境秘密。
退出 0 表示核对成功，2 表示输入/预算/登记失配，6 表示控制证据不可用。

本阶段不提供实时批次调度；未来执行必须重新解析显式服务配置、核对实际 profile、价格、
预算及全部严格 Docker 预检，不能把本报告当写入批准或付费调用授权。单项实时入口仍见
[MODELS](MODELS.md)。不提供自动审批、未知动作重试或分母重置。真实 Docker、Windows 和
模型能力分别验证，脚本/fake/公开声明的通过不会使未运行项目升级为通过。
