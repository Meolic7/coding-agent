# 策略进化评测

用同一个已提交的 Harness 比较两套策略。先在开发集上筛选，冻结候选后再看保留集。
每次只改 `model.system_prompt_version` 或 `model.tool_result_format` 之一。
评测给出建议，始终由人决定是否更改默认值。

## 自动策略优化器

在仓库根目录使用 `evals/swebench/optimize.py`。`plan` 和 `review` 只读本地证据，不调用模型。
只有 `run --live` 会发起付费请求。每次规划和实测都要指定新的输出目录。

### 1. 离线查看候选（可选）

已有历史结果时，用一个或多个 `--history` 指向固定 Lite 题组的原始结果目录。
每个目录需保留 `summary.json`、`runs/<题号>/state` 和 `logs/run_evaluation`。
也可以用 `--dev 作答目录 评分日志目录` 传入与 `--config` 一致的开发集基线，目录格式见下文的手动评测。

```powershell
$python = ".venv\Scripts\python.exe"
$optimizer = "evals/swebench/optimize.py"
& $python $optimizer plan --config model.deepseek.toml --history swebench-results/lite-pi-budget-10-balanced --history swebench-results/lite-pi-budget-18-balanced --max-candidates 3 --out artifacts/strategy-plan
```

查看 `plan.json` 中的失败统计、候选理由和预算。优化器根据未解题和空补丁的轨迹提出假设。
例如，频繁耗尽上下文时尝试缩短工具回包，反复探索或编辑失败时尝试提示词 v8。
每个 `candidate-*.json` 只改一个设置。无可用假设时返回 `keep_baseline`。
历史记录只用于提出候选，不能替代本轮对照结果。禁止将保留集用作规划输入。

### 2. 自动实测与验收

按 [SWE-bench 配对说明](../evals/swebench/README.md#固定题组的跨版本对比) 准备模型环境变量、
Verified 数据集、镜像和源码。这里的 `resources.json` 需要同时包含开发集和保留集共 10 题。
`--grader-python` 指向装有 `docker` 和官方 `swebench` 包的 Python 解释器。
评分器使用本机默认 Docker、独立工作目录和单个 worker，不继承模型密钥和代理。
每组评分默认超时 3600 秒，可用 `--grader-timeout` 调整。

```powershell
$python = ".venv\Scripts\python.exe"
$optimizer = "evals/swebench/optimize.py"
& $python $optimizer run --live --config model.deepseek.toml --max-candidates 3 --token-limit 30000000 --dataset D:/bench/verified.json --resources D:/bench/resources.json --grader-python D:/bench/grader/Scripts/python.exe --out D:/bench/evo-01
```

默认先跑开发集基线，再从本轮失败轨迹生成候选。要固定第 1 步的候选，追加 `--plan artifacts/strategy-plan`。
两种方式都会重新跑一次开发集基线，所有候选共用这份结果。

- `--max-candidates` 默认为 2，可设为 1 到 3。最多尝试 `5 × (1 + 候选数) + 5 × 2` 次。
  示例每题上限 100 万 token，3 个候选最多 30 次，需预留 3000 万 token。
  `--token-limit` 限制计划用量，无法保证供应商账单上限。单题超额或缺失用量回执会停止后续解题。
- 只有满足下文判定规则的候选可以入选。优先解出更多题，再比较每解成本，平局按提案顺序。
  `selection.json` 冻结开发集结果和唯一入选者。无合格候选时跳过保留集。
- 保留集只比较基线和入选者一次。验收失败就保留基线，不再换另一个候选重试。
  输出含原始作答和评分日志，请保留在本地，避免提交到仓库。

### 3. 复核与导出

```powershell
& $python $optimizer review D:/bench/evo-01
& $python $optimizer review D:/bench/evo-01 --export D:/bench/approved.json
```

`review` 从原始文件重新计算结果，与冻结的选择和 `report.json` 核对。
仅当决策为 `review_candidate` 时才允许显式导出到新的 JSON 文件。试用时通过
`--config D:/bench/approved.json` 指定它，恢复时重新指定原配置。评测不会覆盖已有文件或更改桌面默认值。
若输入不匹配、评分器报错或复核发现证据冲突，命令以退出码 2 停止，不能据此采用候选。

## 离线验证

在仓库根目录运行以下命令。测试用模拟 HTTP 和 Docker 传输跑真实 CLI，覆盖两组独立任务、
冻结补丁、SQLite 用量和本地评分样例。无需 API Key，也不读取个人项目经验。

```powershell
.venv\Scripts\python.exe -m pytest tests/contract/test_swebench_pair.py tests/contract/test_optimizer_cycle.py tests/contract/test_optimizer_grader.py tests/contract/test_optimizer_history.py tests/unit/test_strategy_evaluation.py tests/unit/test_optimizer.py tests/unit/test_evolution_proposals.py -q
```

## 手动评测两份配置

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
MCP 或视觉工具。是否解题以独立评分为准。空补丁计未解决，任务异常中断、单题超额、缺少提交、评分、完整用量或发生基础设施
错误时，保留计划题数，标记证据不足，相关每解指标为 `null`。

分母为解出题数，分子包括同组所有尝试的消耗，含失败和空补丁。配置价格表时按回执用量计算
`usd_per_resolved`，金额为估算值。未配置时只比较 `tokens_per_resolved`。证据齐全后，要求
无退步题、每解成本不增加，同时新增解出题或降低每解成本。基线零解时，候选至少解出一题。
这套对照评估固定提示词或回包格式，不能直接推断桌面记忆或技能学习能提高通过率。
