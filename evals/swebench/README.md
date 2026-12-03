# SWE-bench evaluation

Run `grade.py` with the Python environment containing the official SWE-bench Docker grader.
It forwards the standard grader arguments. On Windows it writes the Linux evaluation script
and prediction diff with LF line endings. This launcher has been exercised with SWE-bench 5.0.2.

For a same-budget example with optional read-only assistants, see the [Pylint #6528 comparison](pylint-6528-investigations.md).

See the [ten-task SWE-bench Lite comparison with pi](lite-pi-harness-10.md) for paired official scores, token usage, timings, and failure analysis.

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
