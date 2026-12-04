# 科研学习助手 RAG 基线

2026-12-04，在 `a7a4317f54855f1d701497448eb668b02843b57f` 的桌面笔记本上，四篇英文论文全文共 51 页，入库后得到 221 个片段。四篇放在同一本笔记本，保留附录、表格和参考文献。每题从空对话历史开始，检索整本，无论文范围过滤。每组三种问法指向同一事实，均保留论文模型名。题目、参考答案和标准证据在首次检索前编写。

| 问法 | 首条命中 | Recall@6 | 题数 |
|---|---:|---:|---:|
| 英文原词 | 19/24（79.2%） | 24/24（100.0%） | 24 |
| 英文同义改写 | 3/24（12.5%） | 6/24（25.0%） | 24 |
| 中文问英文论文 | 8/24（33.3%） | 11/24（45.8%） | 24 |

每题只有一个目标事实，若多个原文位置支持同一事实，可以标注替代位置。前六段中任一片段完整覆盖该论文的一个标注区间即得 1 分。因此这里的证据 Recall@6 也等于逐题命中率。统计衡量指定原文的找回能力，其他未标注段落有时也能支持答案。此轮在模型收到候选证据前截取结果，没有评价生成答案或引用质量。24 个同领域事实，每题约占 4.17 个百分点，适合做配对回归；性能提升还应在新题、新论文上验证。

## 论文与题目

| 论文版本 | PDF 页数 | 六个问题的主题 |
|---|---:|---|
| [BERT v2](https://arxiv.org/abs/1810.04805v2) | 16 | 词表、句对负例比例、百科清洗、训练轮数、训练时长、长短输入日程 |
| [RoBERTa v1](https://arxiv.org/abs/1907.11692v1) | 13 | 新闻采集时间、网页筛选、动态遮盖、文档边界、字节级词表、静态遮盖 |
| [ALBERT v6](https://arxiv.org/abs/1909.11942v6) | 17 | 层间共享、句序负例、遮盖跨度、学习率、加速器数、移除 dropout |
| [DistilBERT v4](https://arxiv.org/abs/1910.01108v4) | 5 | 手机推理、学生初始化、推理温度、删减组件、预训练硬件与时长、余弦损失 |

[papers.json](papers.json) 固定论文标题、下载地址、版本和文件 SHA-256。[cases.json](cases.json) 保存每道题的三种问法、参考答案和证据定位。页码按 PDF 从 1 开始，字符区间为桌面 PDF 解析器输出的页内 Unicode 字符偏移 `[start, end)`。每个证据区间另带原文 SHA-256，重跑时逐一校验。偏移独立于 1,100 字符的切块策略。

## 中文查询发生了什么

首轮 BM25 在 24 题里命中 1 题（4.2%）。全部 24 题都触发了生产代码的英文查询扩展，使用桌面选定的 `deepseek-flash` 与原有提示词。20 次调用完成，其中 3 次经项目的英文词提取后为空；另外 4 次服务报告回复不完整，问答流程提前结束。这 4 题计为未命中。只看成功返回的 20 道题，最终命中 11 道（55.0%）。首次请求的关键词和错误都保存在 [keywords.json](keywords.json)，没有用参考答案或人工翻译替换。

- **英文改写的损失最大。** 从原词改写为语义相同的问题后，有 18 个原本命中的事实掉出前六。例如，DistilBERT 学生模型如何从教师层初始化，英文原词排第 1，改为询问“小模型的初始权重取自大模型哪些模块”便未命中。可在相同候选数和同一切块下做 BM25 与语义召回融合的配对实验。
- **扩展既找回证据，也会丢掉已有证据。** 11 题从初检未命中变为命中；1 题走相反方向。后者是 DistilBERT 预训练硬件与时长，初检排第 2，扩展调用出错，最终没有候选交付。可先单独测试保留初检结果作为错误回退。
- **扩展质量有波动。** 查询 BERT 的子词表大小时，清洗后的扩展只有 `30522`，该题三组中的英文原词排第 5，中文未命中。另有一些扩展只有论文名。关键词质量与服务可用性适合分开统计。

## 复现

### 混合检索对照

在相同的 221 个片段和 72 个问题上重跑，BM25 对照的逐题结果与历史基线文件完全一致。
混合检索使用 CPU 版 ONNX Runtime 和 384 维多语 MiniLM。BM25 和余弦相似度各取前 24 段，
以等权倒数排名融合（RRF 常数 10），最终仍取 6 段。中文关键词扩展沿用基线缓存，
仅用于 BM25；向量检索使用原始问题。扩展出错时，混合检索交付首轮候选。
[模型卡](https://huggingface.co/sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2) · [逐题结果](hybrid.json)

| 问法 | BM25 Recall@6 | 混合 Recall@6 | BM25 首条命中 | 混合首条命中 |
|---|---:|---:|---:|---:|
| 英文原词 | 24/24（100%） | 24/24（100%） | 19/24 | 16/24 |
| 英文同义改写 | 6/24（25.0%） | 11/24（45.8%） | 3/24 | 4/24 |
| 中文问英文论文 | 11/24（45.8%） | 18/24（75.0%） | 8/24 | 9/24 |

英文改写新增 6 个命中，丢失 1 个（RoBERTa 动态遮盖）。中文共有 7 题从未命中变为命中，
其中 1 题来自扩展报错时保留的首轮候选。中文混合检索在扩展前为 8/24，扩展后为 18/24。
这些结果来自用于开发的四篇论文，尚需独立论文验证。首次下载模型后，用如下命令复测。

```powershell
.\.venv\Scripts\python.exe scripts/install_study_model.py
.\.venv\Scripts\python.exe evals/study_rag/run.py --retrieval hybrid --output artifacts/study-rag/hybrid-replay.json
```

### BM25 对照

使用本仓库由 `uv.lock` 锁定的 Python 环境。本次使用 Python 3.12.16、SQLite 3.53.1 和 pypdfium2 5.15.2。在项目根目录执行以下 PowerShell 命令。首次准备语料需要联网，本机已下载的 PDF 可直接用于回放。

```powershell
$corpusDir = 'artifacts/study-rag'
New-Item -ItemType Directory -Force $corpusDir | Out-Null
$papers = Get-Content -Raw -Encoding UTF8 evals/study_rag/papers.json | ConvertFrom-Json
foreach ($paper in $papers) {
    $pdfPath = Join-Path $corpusDir ($paper.version + '.pdf')
    if (!(Test-Path -LiteralPath $pdfPath)) {
        curl.exe --fail --location --show-error $paper.url --output $pdfPath
        if ($LASTEXITCODE -ne 0) { throw "下载失败 $($paper.version)" }
    }
}
.\.venv\Scripts\python.exe evals/study_rag/run.py --output artifacts/study-rag/replay.json
```

[run.py](run.py) 新建临时笔记本，调用正式 `Library.add` 和桌面的 `ask` 入口，在最终生成答案前记录模型会收到的候选。默认回放已捕获的扩展，所有 PDF 解析、入库、查询、排序和评分都会重新执行。要重新测量在线模型，使用 `--live --cache artifacts/study-rag/fresh-keywords.json` 并指定 `--output`。选用新的缓存文件可得到新样本，沿用缓存文件可接续中断的测量。新模型输出可能改变中文得分。

[baseline.json](baseline.json) 保存版本、汇总和 72 条逐题记录。`initial_rank` 和 `rank` 分别为首次检索与最终候选中第一段标准证据的排名，从 1 开始，空值表示未命中。`candidates` 按排序列出论文标识、页码、起止偏移。`keyword_error` 记录触发扩展后提前结束的原因。已用全新临时库离线回放，并核对输出文件与在线基线的 SHA-256 一致。
