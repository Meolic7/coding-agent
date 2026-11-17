# 评测报告：保留全部计划项与未知费用

```sh
harness --state-dir /CONTROL/agent-state eval report \
  --plan-dir /ABSOLUTE/PATH/report-plan --fixtures /ABSOLUTE/PATH/evals/local10 --json
```

plan-dir 内必须有明确选择的 plan.json。只读取 fixture 字节/AST、冻结产物和 SQLite 一致性
只读快照，不迁移数据库、不改变 run/消息/事件、不启动 Docker、目标代码或模型请求。
已有状态须为 schema 3/4/5；缺状态时仍能输出全部未绑定/缺失项，不创建控制目录。
退出 0 表示报告生成成功，题目是否通过由 summary/trials 判定；非法计划退出 2，无法读取
控制证据退出 6。全部未运行的示例见 [report-example](../evals/report-example/plan.json)。

## 计划与来源

计划记录 plan_id、声明的 harness commit、prompt/参数 hash、memory_namespace=disabled，
以及每个 trial 的 task/version/manifest hash、variant、repetition、预期模型配置/预算/任务
hash、策略、Agent 镜像和可选 Agent/grader run IDs。ID、task/variant/repetition 和 run 绑定
必须唯一，不能重复计入某个成功 run。没有 Agent 绑定时不能填写 grader。

外部计划不提供事前登记证明。--plan-dir 的输出标为 EXTERNAL_DECLARATION_NOT_ATTESTED：
commit、prompt 模板和参数声明尚不能从旧 run 独立验证。报告涵盖提供计划中的每一项，
不能证明调用者列出了其所有实验。新计划可先 eval register，再通过 --registered-plan 报告
不可变的本地登记与分配记录；区别和配置固定值见 [TRIALS](TRIALS.md)。显式脚本批次见
[BATCHES](BATCHES.md)，实时模型批次仍待实现。
示例中 EXAMPLE 派生的配置/预算/任务 hash 需在绑定真实 run 前替换，不能当成真实试验配置。
可选 expected_config_revision 在报告时与 model.configured 的完整配置 revision 核对；
登记计划必须提供该字段，不能仅用实时模型的部分能力配置替代完整上下文/沙箱配置。

源码/预算/模型/策略/Agent 镜像与计划核对，fixture 版本与 manifest hash 必须与可信目录
相符。通过只来自已提交 COMPLETED 的独立 grader run 中的 GradingResult；来源 DTO、
完整候选、fixture/镜像/清单、独立 session、零模型调用、测试节点/结果/退出码需一致。
取消或恢复中 grader 不能因 artifact/旧 final_output 内有 PASSED 就计为成功。
ScriptedModel、协议兼容服务和 unknown 分组显示，不将它们都称作已验证真实模型成绩。

## 分母与费用

summary、by_task、by_variant、by_provider 保留全部声明项；端到端成功率为 passed/planned，
基础设施失败、缺失证据、未运行和未评分都留在分母。不做 best-of 选择，不报告小样本置信区间
或因果收益。每题按版本/variant 合并 repetition，避免只报告一个看似很大的试验总数。

未评分来源按 MODEL_ERROR/TIMEOUT/BUDGET_EXCEEDED/INFRA_ERROR/INCOMPLETE 等区分；
独立评分分类保持 PASSED/FAILED_TESTS/INVALID_CHANGESET/TIMEOUT/INFRA_ERROR/CANCELLED。
NOT_RUN 表示未绑定来源，NOT_GRADED 表示没有独立评分，EVIDENCE_ERROR 表示绑定/证据不可信。
completed_agent_failed_tests 只数 Agent 以 COMPLETED 结束但独立测试/候选校验失败的情况；
基础设施/证据问题另计，不据此声称 Agent 撒谎，也不解析自由文本来判断“声称完成”。

每项保留所有来源 usage，包括失败和部分用量，分别汇总输入/输出/缓存 token；缓存是输入
子集，不再加到输入。reported_sum 是已记录部分，total 在有缺失、未结算或不可读取来源项时为 null。
usage_source_records 按 provider/estimated/unknown 计行，同时给出缺 usage 的已启动轮次和
不可读取/未绑定项数。model_turns 是已结算轮次，model_requests_started 还核对启动事件和
预留账本；reported_request_count 另外保留供应商/适配器报告的请求数。

仅累计带 configured_price/价格版本的精确 cost_usd，以 Decimal 汇总；旧浮点 display cost
不补价或转换成真实账单。known_cost_usd_subtotal 保留已知部分；任何缺失、价格未知、
FAILED/RESERVED 请求或账本不完整都使 cost_usd_total=null。配置计价也不等于供应商发票，
不把保守预算预留当成消费额。未知项不会被当作免费；报告自身 model_requests_in_report=0。

Agent 准备/准备后时长从有序事件估算，标 estimated，缺事件或时钟倒退为 null；准备后的
范围包含导出，不冒充严格活动耗时。grader 准备/执行/总时长来自其独立单调计时记录。
真实 Docker、付费模型成绩和 Windows 验收仍需各自运行证据，离线合成报告不满足这些验收。
