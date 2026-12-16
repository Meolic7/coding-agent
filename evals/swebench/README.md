# SWE-bench evaluation

[SWE-bench Lite 50 题配对实验](lite-pair-50.md)记录了五个仓库的原始补丁通过数和模型用量。下载[逐题 CSV](lite-pair-50.csv) 即可离线复算汇总。

Run `grade.py` with the Python environment containing the official SWE-bench Docker grader.
It forwards the standard grader arguments. On Windows it writes the Linux evaluation script
and prediction diff with LF line endings. This launcher has been exercised with SWE-bench 5.0.2.

For a same-budget example with optional read-only assistants, see the [Pylint #6528 comparison](pylint-6528-investigations.md).

See the [ten-task SWE-bench Lite comparison with pi](lite-pi-harness-10.md) for paired official scores, token usage, timings, and failure analysis.

从原 50 题中分层选取 20 题，比较旧版、P0 和 pi 的通过率与 token 消耗。见 [v8 提示词与 lean 回包对照](lite-p0-20.md)和[逐题数据](lite-p0-20.json)。

同一批 20 题补测了 [v8 + balanced](lite-v8-balanced-20.md)，可对照 v7 + balanced 和 v8 + lean，查看逐题得失、已确认用量及异常题对结果的影响。另附[配对统计与明细](lite-v8-balanced-20.json)。

[v7 + balanced + 只读 PTC](lite-v7-ptc-20.md) 沿用这 20 题，记录实际调用次数、内部读取、首轮输入增量及中断对得分的影响。另附[逐题数据](lite-v7-ptc-20.json)。

### Lite 十题的求解环境

准备这十题需要原对照实验的公开源码归档（每题一个 `inputs/<instance_id>/source.tar`）、
本机 Docker 中[记录的求解镜像](lite-pi-harness-10.json)、构建用的
`python:3.9-slim-bookworm` 镜像，以及仓库的 Python 3.12 虚拟环境。首次下载依赖时联网，
逐题验证在断网容器内进行。以下命令从仓库根目录运行，输出目录必须是新目录。

```powershell
python -m pip download --only-binary=:all: --no-deps --require-hashes -r evals/swebench/requirements/flask20.txt -r evals/swebench/requirements/pylint213.txt -d swebench-results/lite-env-21/wheels
.venv\Scripts\python.exe evals/swebench/lite_env.py --inputs swebench-results/lite-paired-18/inputs --wheels swebench-results/lite-env-21/wheels --out swebench-results/lite-env-21/prepared
```

准备程序核对归档和代码清单的 SHA-256，按原始提交为两道 pytest 题生成版本文件，
为 Flask #4045 和 Pylint #5859 安装匹配的历史依赖。随后用普通用户、求解器的
Python 和实际的工作区快照导入项目，确认加载的是工作区源码，收集指定公开测试模块，
再执行其中一个既有用例。每题日志在输出目录的 `<instance_id>.json`。
全部通过才会生成 `resources.json`。整个准备过程可以独立运行，无需模型 Key。

运行下一轮 harness 对比时，给下方的 `paired.py run` 使用 `--split lite`、
Lite 数据集和新生成的 `--resources`。该入口会在调用模型前重新验证十个环境。
与 pi 对照时，两边使用同一个清单里的镜像和输入（`archive` 是交给 pi 的工作区归档）。
公开用例用于确认求解环境可用，题目是否解出仍由官方评分器检查最终补丁。

这批历史输入有一处已知的公开测试夹具差异。Flask #5063 的
`tests/test_apps/.env` 被工作区的环境文件过滤规则排除。干净求解工作区运行整个
`tests/test_cli.py` 时，54 项通过，`test_load_dotenv` 失败。公开冒烟测试检查的是
CLI 能否运行。排查该题路由输出时，可将 dotenv 夹具的基线失败与候选补丁引起的失败分别记录。

### 固定题组的跨版本对比

[`paired-suite.json`](paired-suite.json) 固定了两组 SWE-bench Verified 题的源码提交和题面摘要。
`dev` 是历史上跑过的 Flask、Requests、Pylint、Sphinx、SymPy 五题，用于调试。
`holdout` 是另选五题，用于在策略确定后验收。每组每个版本各跑五次，每题一次，
每次都有独立的容器工作区和控制目录。两组分开出成绩。

1. 在解题工作区以外准备官方 Verified 数据集的 JSON 数组（包括评分字段），以及受信任的模型 TOML。
   TOML 的 `[run].max_total_tokens` 是**每题**上限。按 TOML 中的变量名在本机提供模型 ID、
   Base URL 和 API Key。如果已有官方 parquet，可在装有 pyarrow 的评分环境运行
   `python -c "import pyarrow.parquet as p,json,pathlib; pathlib.Path('verified.json').write_text(json.dumps(p.read_table('verified.parquet').to_pylist()), encoding='utf-8')"`。
2. 为选中的每个实例准备干净的 Git checkout，切到对应 base commit，准备兼容 harness worker
   协议的项目镜像。在 `resources.json` 按实例 ID 列出五条记录。每条包含 `project`（相对该
   JSON 或绝对的 checkout 路径）和 `image`（本机不可变的 `sha256:` 镜像 ID）。
   例如 `"pylint-dev__pylint-6528": {"project": "src/pylint-6528", "image": "sha256:<64位摘要>"}`。
3. 在仓库根目录用 harness 虚拟环境启动一组付费实测。程序校验全部题面和 checkout 后执行，
   仅把公开题面和相应项目交给 solver。它保留每次 CLI 回执、冻结的配置、候选预测以及给
   独立评分器的输入。输出目录必须是新目录。下面的路径替换为你的本机路径。

```powershell
.venv\Scripts\python.exe evals/swebench/paired.py run --split dev --runtime D:/work/harness-before --config model.deepseek.toml --dataset D:/bench/verified.json --resources D:/bench/resources.json --out D:/bench/before
```

4. 在安装了官方 SWE-bench 的评分环境，从同一工作目录评分。两个版本使用同一评分器版本、
   评分镜像及服务夹具。随后换一个已提交的 harness checkout 和新目录重复步骤 3 和 4，
   例如输出到 `D:/bench/after`，评分 run ID 用 `dev-after`。

```powershell
python evals/swebench/grade.py --dataset_name D:/bench/before/grader-dataset.json --predictions_path D:/bench/before/predictions.jsonl --run_id dev-before
.venv\Scripts\python.exe evals/swebench/paired.py score --arm D:/bench/before logs/run_evaluation/dev-before --arm D:/bench/after logs/run_evaluation/dev-after
```

第一个 `--arm` 是基线，也可以只传一组。比较代码版本时，两组使用相同的题、模型、
端点、配置和 solver 镜像。若要在同一提交比较一种设置，可在两次 `run` 都加
`--vary parallel_investigation` 或 `--vary context.strategy`，只调整 TOML 中对应的值。
评分从官方逐题报告取结果，校验评分器收到的补丁与导出补丁的 SHA-256。准备失败、未导出、
空补丁、未评分的运行均留在分母。报告逐题列出 solver 停止原因与独立判定。
每解出一题的 token 使用整组已确认的输入和输出（包含失败尝试）除以解出数。
有不完整用量、待评分补丁或解出数为零时，该指标为 `null`，仍列出已确认的小计。

离线验证此入口可运行 `python -m pytest tests/contract/test_swebench_pair.py -v`。

```powershell
python grade.py --dataset_name sample.json --predictions_path predictions.jsonl --run_id trial-01
```

Projects whose tests use external services can run against dedicated Docker fixtures. Start the
services, then pass `--fixture-config path/to/services.json` before the regular grader arguments.
The trusted JSON file names the grader's Docker network, optional environment variables, and
optional read-only mounts. Mount source paths are relative to the configuration file.

```json
{
  "network": "project-test-services",
  "env": {"REQUESTS_CA_BUNDLE": "/opt/test-service-ca.pem"},
  "mounts": {"service-ca.pem": "/opt/test-service-ca.pem"}
}
```

Record the service images, DNS aliases and trust configuration with the results. Validate
each environment using the same images, services, test patch and scoring rules for the
unmodified project, reference repair and candidate repair. Give the model only the original
project snapshot and public issue. The fixture configuration applies exclusively to grading
containers and can be omitted for a standard run.

For offline Python candidate runs, `python-worker.Dockerfile` accepts a protocol-compatible
worker image, a compatible Debian-based Python project runtime and a pytest version as the
`WORKER_IMAGE`, `PROJECT_IMAGE` and `PYTEST_VERSION` build arguments. Use trusted image
references and record the resulting image ID. Build from an empty context. The image removes
pip and its bundled wheels after installing the test runner so they cannot provide a newer
copy of the project under evaluation. Preinstall project-specific dependencies during trusted
image preparation when required.

### Historical Requests service fixture

From this directory, use the grader's Python environment to provision the test services:

```powershell
python fixtures/requests/prepare.py results/requests-services
python grade.py --fixture-config results/requests-services/fixture.json --dataset_name sample.json --predictions_path predictions.jsonl --run_id trial-02
docker compose -f fixtures/requests/compose.yaml down
```

The Docker network is internal. It provides HTTP and HTTPS using upstream httpbin and a
second independent HTTP server for the historical suite's cross-host redirect. The suite's
designated connection-timeout address is reserved without a listener. Only the grading
container trusts the fixture certificate. Re-run preparation into a new output directory
after recreating the services so the grader trusts the current certificate.

## Tool-result comparison

Set `tool_result_format = "compact"` in the solver TOML’s `[model]` section to enable smaller initial file and directory previews and head/tail previews for successful commands. The default is `"full"`. Continue a saved preview with `read_file` using its path and read reference. Explicit ranges, failed commands and the underlying tool attempts retain their original detail.

Compact mode saves the exact model-facing text with each new tool message. The trace keeps the full execution result. To compare UTF-8 body sizes and check status, diagnostics and read cursors on saved B runs, run `python evals/swebench/replay_tool_results.py <batch>/runs`. Replay runs offline.

Local replacements accept a path and a list of unique old/new text pairs. Omitting the hash binds the edit to the latest successful `read_file` or `edit_file` result for that path in the current chat lineage. Consecutive edits use the hash returned by the previous write. The sandbox checks that version at execution and reports a conflict if another tool changed the file. Deleting the file clears the binding. Complete rewrites and deletes still require an explicit version.
