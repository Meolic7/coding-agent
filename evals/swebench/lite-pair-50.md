# SWE-bench Lite 50 题配对实验

这组历史实验比较了两套编码代理在相同模型和预算下修复同一批问题的表现。**Harness 通过 21 题，pi 通过 19 题，前者多用 65.5% 的 token。** 每个组合仅运行一次，结论限于这 50 道题。部分题目也用于早期调试和后续策略比较。

[逐题结果 CSV](lite-pair-50.csv) · [用量拆解](../../docs/TOKEN_EFFICIENCY.md) · [后续 20 题对照](lite-p0-20.md)

## 评测条件

- Harness 使用提交 `6f596b2`、v7 提示词和 `balanced` 工具回包，对照使用 pi 1.5.2。
- 两边使用 `deepseek-flash`，关闭思考。每题最多 100 万 token、45 次模型请求和 900 秒。
- 按题号配对源代码快照和运行环境。统计 SWE-bench 5.0.2 独立容器评分的原始补丁结果。空补丁也计入分母，失败题的用量计入总量。
- 两边都通过 14 题，只有 Harness 通过 7 题，只有 pi 通过 5 题，都未通过 24 题。

| 仓库 | 题数 | Harness 通过 | pi 通过 |
| --- | ---: | ---: | ---: |
| Flask | 3 | 1 | 0 |
| Pylint | 6 | 3 | 3 |
| pytest | 12 | 7 | 7 |
| Sphinx | 14 | 5 | 5 |
| SymPy | 15 | 5 | 4 |
| **合计** | **50** | **21** | **19** |

历史记录中，两边分别提交了 46 和 45 份非空补丁。另一次统计先剔除测试文件的变更再评分，通过数为 22 和 20。本文及 CSV 均采用未过滤的原始补丁。

## 离线复算

CSV 按题号和代理各占一行。`resolved` 为 1 表示原始补丁通过，`cached_tokens` 已包含在 `input_tokens` 内。以下 Python 代码在仓库根目录运行，只汇总已记录的结果，无需 API Key、Docker 或原始运行目录。

```python
import csv

with open("evals/swebench/lite-pair-50.csv", encoding="utf-8", newline="") as f:
    rows = list(csv.DictReader(f))

for agent in ("harness", "pi"):
    group = [r for r in rows if r["agent"] == agent]
    assert len(group) == len({r["instance_id"] for r in group}) == 50
    solved = sum(int(r["resolved"]) for r in group)
    tokens = sum(int(r["total_tokens"]) for r in group)
    print(f"{agent}  {solved}/{len(group)}  {tokens:,} tokens")
```

前 28 题的 Harness 数据取自两个 `balanced` 批次，pi 取自[首批十题](lite-pi-harness-10.json)、[新增十题](lite-new-ten-pair.json)和[八题](lite-fresh-eight-pi.json)的 `pi` 字段。另 22 题取自 `lite-pair-50` 的两组原始评分汇总。[分层抽样记录](lite-p0-20.json)包含全部 50 个题号和其中 20 对的逐题数据。仓库未收录原始会话和运行目录，重新判分还需要补丁、测试数据和对应镜像。

## 如何选择工具回包格式

早期轨迹里，短短几行的读取窗口迫使模型反复翻页，长命令日志又会随历史消息反复发送。`balanced` 保留较长的源码页，对过长的命令输出保留开头和末尾。实现见[回包压缩](../../src/coding_harness/tools/compact.py)和[文件分页](../../src/coding_harness/tools/file_pages.py)。

下表是早期版本的原始补丁记录。10 题来自 28 题中的同一批，28 题也包括在上方的 50 题中。各版本同时涉及工具、提示词和回包的改动，不能将全部差异归因于一个参数。

| 历史配置 | 28 题通过 | 其中 10 题通过 | 10 题未命中缓存的输入 token |
| --- | ---: | ---: | ---: |
| pi 1.5.2 | 12 | 6 | 190,379 |
| 早期五工具版本 | 10 | 2 | — |
| v7 与 compact | 10 | 3 | 244,483 |
| full · `e65f3fe` | — | 4 | 337,920 |
| balanced · `6f596b2` | 15 | 6 | 257,819 |

另在[八题子集](lite-fresh-eight-pi.md)上，关闭思考的 pi 和 `balanced` 分别通过 2 和 3 题。开启思考时，v6（`87cd170`）通过 4 题，v7（`d0a4c61`）通过 5 题。版本和思考设置均有变化，每题占 12.5 个百分点。

后续[同题复测](lite-v8-balanced-20.md)比较了 v7 + balanced、v8 + lean 和 v8 + balanced。评估候选策略时，同时查看通过数、失败开销和每解一题的估算成本。
