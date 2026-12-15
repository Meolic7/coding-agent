# 策略进化评测

用同一个已提交的 Harness 比较两套策略。先在开发集上筛选，冻结候选后再看保留集。
每次只改 `model.system_prompt_version` 或 `model.tool_result_format` 之一。
评测给出建议，始终由人决定是否更改默认值。

## 离线验证

在仓库根目录运行以下命令。测试用模拟 HTTP 和 Docker 传输跑真实 CLI，覆盖两组独立任务、
冻结补丁、SQLite 用量和本地评分样例。无需 API Key，也不读取个人项目经验。

```powershell
.venv\Scripts\python.exe -m pytest tests/contract/test_swebench_pair.py tests/unit/test_strategy_evaluation.py -q
```

## 收集真实任务

按 [SWE-bench 配对说明](../evals/swebench/README.md#固定题组的跨版本对比)准备 Verified 数据集、
各题镜像、干净的源码和官方评分环境。以下 `run` 会调用真实模型并可能计费。
例如准备两份模型配置，只有 `[model]` 中的 `system_prompt_version` 分别为 7 和 8。
固定其余设置，包括模型、端点、思考强度、预算和可选价格表。每组使用新的输出目录。

```powershell
$python = ".venv\Scripts\python.exe"
$runner = "evals/swebench/paired.py"
$common = @("--vary", "model.system_prompt_version", "--dataset", "D:/bench/verified.json", "--resources", "D:/bench/resources.json")
& $python $runner run @common --split dev --config D:/bench/v7.toml --out D:/bench/dev-v7
& $python $runner run @common --split dev --config D:/bench/v8.toml --out D:/bench/dev-v8
```

使用相同版本的官方评分器、评分镜像和服务夹具分别判分。以下示例在评分环境运行。

```powershell
python evals/swebench/grade.py --dataset_name D:/bench/dev-v7/grader-dataset.json --predictions_path D:/bench/dev-v7/predictions.jsonl --run_id dev-v7
python evals/swebench/grade.py --dataset_name D:/bench/dev-v8/grader-dataset.json --predictions_path D:/bench/dev-v8/predictions.jsonl --run_id dev-v8
```

## 读取结果

`evaluate` 只读本地文件。每个参数后依次给出作答目录和评分日志目录，先写基线再写候选。
保留作答目录内的控制库和导出文件。输出为 JSON，参数错误、证据冲突或配对失败时退出码为 2。

```powershell
$dev = @("--dev", "D:/bench/dev-v7", "logs/run_evaluation/dev-v7", "--dev", "D:/bench/dev-v8", "logs/run_evaluation/dev-v8")
& $python $runner evaluate @dev
```

看到 `evaluate_holdout` 后，冻结两份 TOML 和运行版本，将前面的 `--split dev` 改成
`--split holdout`，用新目录和评分编号 `holdout-v7`、`holdout-v8` 重复作答和判分。
随后同时传入两组结果。

```powershell
& $python $runner evaluate @dev --holdout D:/bench/holdout-v7 logs/run_evaluation/holdout-v7 --holdout D:/bench/holdout-v8 logs/run_evaluation/holdout-v8
```

- `keep_baseline` 表示证据不足、没有收益、有退步题或每解成本上升。开发集未通过时不会读取保留集作答和评分日志。
- `review_candidate` 表示两组各自达到筛选条件。查看 `outcomes`、`gains`、`regressions` 和 `incomplete` 后再决定。
- 每组 5 题，每题每种策略只试一次。一次胜出仍可能来自模型波动。保留集只用于验收，不要用它调参、生成技能或写入经验库。

## 判定规则与边界

只接受固定题组的原始补丁。核对题号和题面摘要互斥、源码版本、实际导入清单、模型与运行配置、
独立运行 ID、评分补丁哈希和用量账本。新策略对照启动时清除桌面开关，拒绝开启项目记忆、
MCP 或视觉工具。模型停止原因不参与判分。空补丁计未解决，缺少提交、评分、完整用量或发生基础设施
错误时，保留计划题数，标记证据不足，相关每解指标为 `null`。

分母为解出题数，分子包括同组所有尝试的消耗，含失败和空补丁。配置价格表时按回执用量计算
`usd_per_resolved`，金额为估算值。未配置时只比较 `tokens_per_resolved`。证据齐全后，要求
无退步题、每解成本不增加，同时新增解出题或降低每解成本。基线零解时，候选至少解出一题。
这套对照评估固定提示词或回包格式，不能直接推断桌面记忆或技能学习能提高通过率。
