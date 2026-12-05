# Python 定义与引用搜索

`search` 默认按文本匹配。定位 Python 函数、方法或类时，可先查名称，再用返回的完整符号限定引用范围。

```json
{"mode":"definition","query":"encode"}
{"mode":"references","query":"relay.codec.encode"}
```

第二条返回指向该定义的静态导入和使用位置，包含文件、行号、代码、完整名称和匹配类型。它能追踪相对导入、别名和再次导出。`path` 可限定结果到一个文件或目录。每次查询解析工作区的当前源码，可以看到刚完成的编辑。遇到动态导入、运行时替换或依赖实例类型才能确定的方法调用时，可继续用文本搜索核对。`truncated` 表示结果或分析范围受限，跳过文件时会给出数量及示例。扫描上限为单个文件 2 MiB、总计 24 MiB、2,500 个 Python 文件。

## 真实模型对照

三道独立的 Python API 迁移，涉及同名函数、导入别名和多层跨文件调用。每题每组各跑三次，每次从干净源码开始。A 使用 `7b10fae` 的文本搜索，B 在同一个工具中增加符号查询，模型自主选择搜索方式。两组使用相同的题面、Docker 镜像、DeepSeek Flash、关闭思考和助手、compact 工具结果，每次最多 10 万 token、20 轮和 300 秒。每个补丁都在独立容器用模型不可见的行为检查验收。空补丁在三道题上均未通过迁移检查。

| 9 次运行合计，另注明中位数 | A 文本搜索 | B 增加符号搜索 |
| --- | ---: | ---: |
| 完整通过 | 9/9 | 9/9 |
| 未通过的调用方检查 | 0/27 | 0/27 |
| 首次改动前的调查轮数，中位数 | 3 | 3 |
| 首次改动前的调查轮数，合计 | 27 | 29 |
| 首次实际改动所在轮，中位数 | 5 | 4 |
| 模型请求，合计 / 中位数 | 76 / 8 | 69 / 8 |
| 供应商回报的总 token | 308,433 | 280,401 |
| 按回报用量与实验时单价估算费用 | ¥0.10864 | ¥0.10456 |

首次实际改动按工具返回后工作区文件的内容变化统计。调查轮指调用过 `list_files`、`search` 或 `read_file` 的模型轮，同轮多次只算一轮。表中只计严格早于首次改动的轮次，shell 命令不计入这项指标。调用方检查覆盖外部入口和兼容导出，并另验新 API 和无关同名代码。费用按每百万 token 缓存命中 ¥0.02、缓存未命中 ¥1、输出 ¥4 折算。[单次运行、补丁哈希和评分明细](results.json) · [DeepSeek 官方计价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)

B 的 19 次搜索中有 18 次文本搜索、1 次查定义、0 次查引用。两组的行为检查都已全部通过。这组小样本里，模型请求和 token 总量下降，但没有观察到调查轮数中位数或漏改数下降，也无法把用量差异归因于引用查询。

## 等查询次数的工具对照

另用相同的 Docker 镜像，直接执行两组搜索。两边都预先给定目标，A 查函数短名，B 查完整符号的引用。跨文件题两边都查目标函数及其上一层调用函数。按人工标注的可执行调用行计分，导入行和定义行单独出现均不计命中。

| 场景 | 每组查询数 | A 命中调用行 | B 命中调用行 |
| --- | ---: | ---: | ---: |
| 同名函数 | 1 | 2/2 | 2/2 |
| 别名导入及再次导出 | 1 | 1/3 | 3/3 |
| 跨文件、两层调用 | 2 | 4/4 | 4/4 |
| 合计 | 4 | 7/9 | 9/9 |

`relay.codec.encode` 分别以 `dump(...)` 和 `emit(...)` 调用，这两行不含 `encode`。一次引用查询命中了它们。文本搜索在三个场景均返回了预设的无关文件，引用查询均排除了它们。这个对照衡量单次检索覆盖，也解释了为什么真实任务里模型通过追加阅读仍能完成同一修改。

## 复现

在仓库根目录使用已安装开发依赖的 Python 和已构建的执行镜像。以下 PowerShell 例子使用一个新的输出目录。独立评分和固定查询对照只需要本地 Docker。运行真实模型的步骤需要在环境中提供 `DEEPSEEK_API_KEY`，18 次运行的累计上限为 180 万 token。

```powershell
$py = ".\.venv\Scripts\python.exe"
$out = "swebench-results/symbol-search-repeat"
$env:HARNESS_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
$env:HARNESS_DEEPSEEK_MODEL = "deepseek-flash"
& $py evals/symbol_search/run.py prepare $out --image coding-harness-execution:local
& $py evals/symbol_search/run.py run $out
& $py evals/symbol_search/grade.py $out
& $py evals/symbol_search/lookup.py $out
& $py evals/symbol_search/report.py $out "$out/results.json"
```

`prepare` 固定实际镜像 ID、A/B 源码指纹、输入文件和模型配置。`run` 交错安排两组，仅允许在新目录创建试次。已完成运行的 `grade`、`lookup` 和 `report` 均可重复执行。
