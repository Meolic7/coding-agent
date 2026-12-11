window.TUTORIAL_CHAPTERS.push({
  id: "ch08",
  num: "08",
  title: "评测防作弊、SWE-bench 50 题双边对照与四步受控消融",
  shortTitle: "评测体系与 50 题实测",
  freq: "★★★★★ 面试压轴加分",
  difficulty: "数据驱动工程力",
  summary:
    "把“我做了个 Coding Agent”升维成“我用严谨对照实验 + 离线归因，把 10 题消融从 2/10 推到 6/10、28 题从 35.7% 推到 53.6%、50 题全量反超 pi 1.5.2 (+4.0 pp)”的硬核简历杀手锏。",
  pitch:
    "一句话定调：没有独立防作弊评测和失败归因的 Agent 优化都是玄学。我们建了零模型 DockerGrader + 离线 11 类轨迹归因器，用真实轨迹数据驱动四步定向迭代（search 归一化 + 200 行读页 + 无 .git workspace_diff + balanced 尾偏压缩）：10 题单变量消融从 2/10 升到 6/10（Cache Miss -23.7%），28 题从 35.7% 升到 53.6% Raw / 57.1% Flt，最终拉满 50 题跨五仓配对实测以 42.0% Raw / 44.0% Flt（KV 96.62%，总花费 $1.70）全面追平或反超 pi 1.5.2（38.0% / 40.0%）！",
  diagram: {
    title: "数据驱动迭代飞轮：从隔离评分到轨迹归因再到工程升级（点击查看细节）",
    nodes: [
      {
        id: "cand",
        x: 16, y: 58, w: 136, h: 66,
        label: "1. 冻结候选校验",
        sub: "candidates.py\n不复用 Agent 卷",
        color: "#38bdf8",
        detail: {
          files: "src/coding_harness/evaluation/candidates.py · sources.py",
          role: "从原始基线快照 + Agent 导出的冻结 ChangeSet blobs 重建不可变评分输入，校验 baseline_manifest_hash、文件范围策略与体积，绝不直接执行 Agent 的 diff 或复用其工作目录。",
          interviewPoint: "为什么不直接在 Agent 跑完的容器里接着跑隐藏测试？因为 Agent 可能在 /tmp 或 site-packages 埋钩子、改坏环境、或留后台进程干扰评分！"
        }
      },
      {
        id: "grader",
        x: 184, y: 58, w: 146, h: 66,
        label: "2. 反作弊 DockerGrader",
        sub: "PYTEST_DISABLE_PLUGIN\n--noconftest -c /dev/null",
        color: "#34d399",
        detail: {
          files: "src/coding_harness/evaluation/docker_grader.py (L45-L90)",
          role: "新建纯净评分卷注入冻结候选 + 可信隐藏测试，禁用 pytest 插件自动加载、禁用 conftest.py、禁用 pytest.ini/addopts，导出 JUnit XML 核对 fail_to_pass 与 pass_to_pass。",
          interviewPoint: "这是防 Reward Hacking（奖励作弊）的标准工业做法：杜绝 Agent 改写 conftest.py 或 pyproject.toml 让所有测试假通过！"
        }
      },
      {
        id: "bench",
        x: 362, y: 58, w: 148, h: 66,
        label: "3. 50 题配对与消融",
        sub: "SWE-bench 50题 vs pi\n4步消融 + local10",
        color: "#818cf8",
        detail: {
          files: "README.md · swebench-results/lite-pair-50/compare_50.py",
          role: "① local10 首次 10/10 + 30 项三对照验证评分器；② 50 题跨五仓同预算双边对照 pi 1.5.2（21/50 Raw / 22/50 Flt vs 19/50 / 20/50）；③ 10 题单变量消融（2/10→6/10）与 8 题思考模式消融（5/8=62.5%）。",
          interviewPoint: "为什么一定要在 50 题大样本上双边同预算重跑？小样本容易受单题波动影响，50 题跨 5 个仓库全部追平或领先才能站稳脚跟！"
        }
      },
      {
        id: "attr",
        x: 542, y: 58, w: 144, h: 66,
        label: "4. 离线轨迹归因器",
        sub: "analyze_trajectories.py\n11类确定性失败分类",
        color: "#fbbf24",
        detail: {
          files: "scripts/analyze_trajectories.py (L37-L200)",
          role: "只读解析 SQLite 账本，输出 KV 命中率、并发批次数、模糊编辑命中率，并把每道未解题自动归类（如 budget_exhausted_after_edit、unverified_edit、incorrect_fix_passed_local_checks）。",
          interviewPoint: "不要靠人工肉眼翻 50 份日志！自动化失败归因先后精准挖出了 search 报错、32 行读页绕路、缺少 diff 自检与 17 KiB 报错撑爆预算四个真根因！"
        }
      },
      {
        id: "iter",
        x: 716, y: 58, w: 120, h: 66,
        label: "5. 定向四步迭代",
        sub: "200L · diff · balanced\n10/28 → 15/28",
        color: "#f87171",
        detail: {
          files: "git commits f680581 · 41cce8d · edf0c33 · f22880b · 91bf78e · 6f596b2",
          role: "按归因闭环依次落地：search 归一化 + 美元预算钳制 + Docker 抖动重试 + 200 行读页 + 无 .git workspace_diff + balanced 尾偏压缩，每步均做单变量复测！",
          interviewPoint: "讲到这一步，面试官看到的是完整的“定位 → 假设 → 实现 → 单变量消融 → 大样本复验”高级工程师闭环能力！"
        }
      }
    ],
    edges: [["cand", "grader"], ["grader", "bench"], ["bench", "attr"], ["attr", "iter"]]
  },
  coreConcepts: [
    {
      title: "反作弊评测工程（Anti-Reward-Hacking）：为什么 Agent 自己跑 pytest 过 ≠ 任务通过？",
      body: "查看 <code>evaluation/docker_grader.py:45-77</code>，独立评分器做到了四重防作弊：<br>1. <strong>显式区分状态：</strong> Agent 停止只标 <code>NOT_GRADED / SIMULATED_NOT_GRADED</code>，绝不把自测通过当成绩。<br>2. <strong>全新容器卷重建：</strong> 只取冻结的 <code>ChangeSet</code> 字节流（且校验仅改了 fixture 允许的文件范围，不能篡改测试文件！），在新卷里物化文件。<br>3. <strong>锁死 pytest 启动参数：</strong> <code>PYTEST_DISABLE_PLUGIN_AUTOLOAD=1</code>、<code>PYTEST_ADDOPTS=</code>、<code>python -I -m pytest -c /dev/null --noconftest --import-mode=importlib -o addopts= -p no:cacheprovider</code>，彻底封杀 Agent 往仓库塞恶意 <code>conftest.py / pytest.ini</code> 劫持评测的歪门邪道。<br>4. <strong>三对照夹具验证（<code>validate-fixtures</code>）：</strong> 每套题库先跑 10 份原始代码（必败）+ 10 份空候选（必败）+ 10 份参考修复（必过），先证评分器可信，再评 Agent！"
    },
    {
      title: "SWE-bench Lite 50 题严格同条件配对评测（Harness balanced vs pi 1.5.2）",
      body: "覆盖 Flask(3) / Pylint(6) / pytest(12) / Sphinx(14) / SymPy(15) 共 <strong>50 道未见题目</strong>，双边统一 <code>deepseek-flash</code>（关闭思考）、100 万总 Token / 45 轮 / 900s，官方 SWE-bench 5.0.2 判分：<br>• <strong>总榜全面领先：</strong> 本 Harness <code>balanced</code> (<code>6f596b2</code>) 达成 <strong>21/50 Raw (42.0%) / 22/50 Filtered (44.0%)</strong>，净胜 <code>pi 1.5.2</code>（19/50 = 38.0% / 20/50 = 40.0%）<strong>+4.0 pp</strong>，50 题总花费仅 <strong>$1.70</strong>（均 $0.034/题）。<br>• <strong>五个仓库全部 ≥ pi：</strong> Flask 1/3 (pi 0/3 raw)、Pylint 3/6 (pi 3/6)、pytest 7/12 (pi 7/12)、Sphinx 5/14 raw / 6/14 flt (pi 5/14)、SymPy 5/15 (pi 4/15)；胜负矩阵（Raw）：双过 14 · 仅 Harness 7 · 仅 pi 5。<br>• <strong>KV 命中率更高 + 极低工具摩擦：</strong> 全量 50 题 KV Cache 命中率 <strong>96.62%</strong>（高于 <code>pi</code> 的 95.85%），2,314 次工具调用中 <code>search</code> 参数错误仅 <strong>1 次</strong>，新 22 题 44 槽位 0 基础设施故障。<br>• <strong>坦诚工程权衡（面试必加分！）：</strong> 我们的总 Token 开销高于 <code>pi</code>（36.7M vs 22.2M），因为暴露 8 个强类型工具且验证更充分（均 37.2 轮 vs 32.3 轮）——用极廉价的缓存命中 Token（均题 3.4 美分）换取 +4 pp 解决率、更高补丁洁净度与强隔离安全边界。"
    },
    {
      title: "四步受控消融演进（28 题全量 + lite-new-23 10 题单变量消融）",
      body: "同一套预算下，每步只改一个核心变量并跑官方评分：<br>• <strong>Old Harness（升级前）：</strong> 28 题 <strong>10/28 (35.7%)</strong> · 10 题子集 <strong>2/10</strong><br>• <strong>U1-U8 + v7（旧 <code>compact</code>，32 行读页）：</strong> 28 题 <strong>10/28 raw / 11/28 flt</strong> · 10 题 <strong>3/10</strong>（KV 96.95%，但 <code>run_command</code> 高达 253 次）<br>• <strong><code>full</code>（200 行读页 + <code>workspace_diff</code> + v7 收紧）：</strong> 10 题跃升至 <strong>4/10</strong>，<code>run_command</code> 骤降 <strong>-21.3%</strong>，但关闭 <code>compact_tool_text</code> + 17 KiB 报错让 Cache Miss 飙到 338k<br>• <strong><code>balanced</code>（保留 200 行读页 + 4 KiB 尾偏命令截断 + <code>compact_tool_text</code>）：</strong> 10 题直接跳到 <strong>6/10 raw == flt（追平 pi 6/10，Cache Miss -23.7%，KV 96.79%）</strong>，28 题总榜从 35.7% 跃升至 <strong>15/28 Raw (53.6%) / 16/28 Flt (57.1%)</strong>（领先 <code>pi</code> 12/28 达 +10.7/+14.3 pp）！"
    },
    {
      title: "SWE-bench Lite 8 题消融实验（开启思考模式，lite-pi-26 子集）核心结论",
      body: "同一子集下的清晰阶梯跃升，完美证明结构化工具 + 推理模型的协同效应：<br>• <code>pi 1.5.2</code>（关思考）：<strong>2 / 8（25.0%）</strong>，KV 96.04%<br>• 本 Harness <code>balanced</code>（关思考）：<strong>3 / 8（37.5%）</strong>，KV 96.75%（同模式超 pi +1 题）<br>• 本 Harness v6（开思考，<code>lite-upgrade-30</code>）：<strong>4 / 8（50.0%）</strong>，KV 95.29%，缓存未命中较固定前缀前直降 <strong>51.8%</strong><br>• <strong>本 Harness U1-U8+v7（开思考，<code>lite-upgrade-31</code>）：5 / 8（62.5%）</strong>，有效补丁 8/8，<strong>0 故障</strong>，KV <strong>96.09%</strong>，并发只读 <strong>58 批（+38.1%）</strong>，<code>repo_map</code> 4/8、<code>diagnostics</code> 7/8 命中，净新增解出 <code>pylint-7228</code> 且单题 Token <strong>-23.6%</strong>！"
    },
    {
      title: "离线轨迹归因分类体系（scripts/analyze_trajectories.py）",
      body: "构建了 11 类确定性失败归因树：<code>resolved</code>、<code>infra_or_export_failure</code>、<code>budget_exhausted_before_edit</code>、<code>budget_exhausted_after_edit</code>、<code>runtime_failure</code>、<code>cancelled</code>、<code>no_patch_submitted</code>、<code>unverified_edit</code>、<code>failed_verification</code>、<code>edit_friction_unresolved</code>（编辑失败 &gt;=2 且失败率 &gt;=40%）、<code>incorrect_fix_passed_local_checks</code>（本地自测过了但官方隐藏测试挂了——最难但最关键的一类！）。"
    }
  ],
  codeWalkthroughs: [
    {
      file: "src/coding_harness/evaluation/docker_grader.py",
      lines: "L45-L78",
      title: "反作弊隔离评分命令（封杀 conftest.py / 插件自动加载）",
      code: `def grading_argv(bundle: FixtureBundle) -> list[str]:
    argv = [
        "env",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
        "PYTEST_ADDOPTS=",
        "PYTEST_PLUGINS=",
        "python", "-I", "-m", "pytest",
        "-c", "/dev/null",           # 忽略仓库内 pytest.ini / pyproject.toml
        "--rootdir=/workspace",
        "--noconftest",              # 禁止加载候选补丁可能篡改的 conftest.py！
        "--import-mode=importlib",
        "-o", "pythonpath=/workspace",
        "-o", "addopts=",
        "-p", "no:cacheprovider",
        "--junitxml=grader/results.xml",
        "-q",
        *bundle.manifest.fail_to_pass,
        *bundle.manifest.pass_to_pass,
    ]
    return argv`,
      notes: [
        "<strong><code>python -I</code>（Isolated Mode）：</strong> 忽略所有 <code>PYTHON*</code> 环境变量且不把当前目录和用户 site-packages 混入搜索路径，再配合显式 <code>pythonpath=/workspace</code> 精准控制导入边界。",
        "<strong>同时验证 <code>fail_to_pass</code> 与 <code>pass_to_pass</code>：</strong> 既要证明 Bug 修好了，又要证明没有破坏原有回归测试。"
      ]
    },
    {
      file: "scripts/analyze_trajectories.py",
      lines: "L62-L94",
      title: "确定性失败归因决策树（classify_trajectory）",
      code: `if grade == "resolved":
    return "resolved", signals
if grade == "infra_failure" or status == "RECOVERY_REQUIRED" or stop_reason in INFRA_ERRORS:
    return "infra_or_export_failure", signals
if status == "BUDGET_EXCEEDED":
    return ("budget_exhausted_before_edit" if edit_succeeded == 0 else "budget_exhausted_after_edit"), signals
if edit_succeeded == 0:
    return "no_patch_submitted", signals
if post_edit_verifications == 0:
    return "unverified_edit", signals
if last_verify_ok is False:
    return "failed_verification", signals
if grade == "unresolved":
    if edit_failed >= 2 or (edit_calls > 0 and edit_failed / edit_calls >= 0.4):
        return "edit_friction_unresolved", signals
    if last_verify_ok is True:
        return "incorrect_fix_passed_local_checks", signals
    return "unresolved_other", signals`,
      notes: [
        "<strong>为什么区分 <code>budget_exhausted_before_edit</code> 和 <code>budget_exhausted_after_edit</code>？</strong> 前者说明定位太慢/探索发散（应优化 <code>repo_map / search</code> 和 Convergence Nudge），后者说明已经改完代码但测试或预算上限太紧（应优化 <code>--max-cost-usd</code> 或验证效率）——两种根因对应完全不同的工程优化方向！"
      ]
    }
  ],
  simulatorId: "sim-ch08",
  qas: [
    {
      id: "ch08-q1",
      level: "面试必问",
      question: "你怎么评估你的 Coding Agent 做得好不好？为什么不能只靠跑几个 Demo 或者看 Agent 自己说“测试全部通过”？",
      answer: [
        "我们建立了<strong>三层可复现评测体系 + 离线归因闭环</strong>：",
        "1. <strong>离线单测/契约测试（秒级）：</strong> 用 <code>ScriptedModel + InMemoryRunner</code> 覆盖协议、状态机、预算、审批与故障注入。",
        "2. <strong>自建 local10 端到端防作弊开发集：</strong> 首次实测 10/10（20/20 评分测试通过，约 ¥0.0381），并且用独立 <code>DockerGrader</code> 先跑 30 项对照（10 原始全败 / 10 空候选全败 / 10 参考全过）证明评分器无假阳性，且禁用 <code>conftest.py</code> 与插件自动加载防作弊。",
        "3. <strong>真实仓库 SWE-bench Lite 50 题双边对照 + 四步受控消融：</strong> 在 50 道跨五仓未见题目上与 <code>pi 1.5.2</code> 同条件对照，通过 <code>analyze_trajectories.py</code> 驱动 <code>search</code> 归一化、200 行读页、<code>workspace_diff</code> 与 <code>balanced</code> 尾偏压缩四步迭代，最终 50 题达成 <strong>42.0% Raw / 44.0% Flt</strong>（反超 <code>pi</code> +4.0 pp），8 题开思考消融达 <strong>62.5%</strong>！"
      ],
      evidence: "evaluation/docker_grader.py · scripts/analyze_trajectories.py · README.md",
      followups: [
        "<strong>面试官追问：50 题里你们通过率反超了 <code>pi 1.5.2</code>（21/50 vs 19/50），但总 Token 消耗比 <code>pi</code> 高（36.7M vs 22.2M），怎么解释这个权衡？</strong><br>答：<strong>主动拆解 trade-off 是高分关键！</strong> ① <code>pi</code> 只有 4 个极简工具（bash/read/edit/write），我们暴露 8 个强类型工具（含 <code>repo_map / diagnostics / workspace_diff</code>）且验证轮次更充分（均 37.2 轮 vs 32.3 轮）；② 得益于 <strong>96.62%</strong> 的 KV Cache 命中率，多出的主要是极廉价缓存命中输入，50 题总费用仅 <strong>$1.70</strong>（均 $0.034/题），换来了 <strong>+4.0 pp 解决率、更高补丁洁净度（如 flask-4992 原样一次通过而 pi 需滤测）以及强安全审计边界</strong>！"
      ]
    },
    {
      id: "ch08-q2",
      level: "高分追问",
      question: "在真实评测中，最难解决的一类失败是什么？你的归因器把它叫什么，下一步怎么优化？",
      answer: [
        "最难的是 <strong><code>incorrect_fix_passed_local_checks</code></strong>（Agent 改了代码、在容器里跑本地测试也通过了，但官方隐藏的 <code>fail_to_pass / pass_to_pass</code> 评分测试挂了）。",
        "<strong>常见根因：</strong> ① Agent 自己写的复现脚本太浅、漏测边界条件；② 改错了调用层级（修症状没修根因）；③ 在带 <code>editable install</code> 的镜像里不小心测了系统预装旧包而不是 <code>/workspace</code> 源码（注意 <code>tools/schema.py:472</code> 专门写了提示：<em>An installed copy of the project can differ from the selected source; exercise the workspace version</em>）。",
        "<strong>优化方向：</strong> 引导优先跑项目自带相关单测文件而非只跑手写一行 print、引入 <code>reviewer</code> 只读子代理做独立对抗审查边界条件、用 <code>diagnostics</code> 提前抓类型/静态回归。"
      ],
      evidence: "scripts/analyze_trajectories.py (L89-L91) · tools/schema.py (L469-L476)",
      followups: []
    },
    {
      id: "ch08-q3",
      level: "工程深度",
      question: "评测时怎么防止 Coding Agent “作弊”（Reward Hacking）——比如直接删掉测试用例、修改 conftest.py、或者硬编码返回预期值？",
      answer: [
        "四道硬防线（见 <code>evaluation/docker_grader.py</code> 与 <code>candidates.py</code>）：",
        "1. <strong>测试文件物理不可见：</strong> 隐藏的评分测试（<code>grader_files</code>）在 Agent 运行阶段压根不在任务卷里，只在独立评分阶段才注入新评分卷。",
        "2. <strong>冻结候选范围校验：</strong> 评分前校验 Agent 的 <code>ChangeSet</code> 只修改了 fixture 策略允许的源码范围，不允许候选自选修改范围。",
        "3. <strong>pytest 沙箱隔离参数：</strong> <code>--noconftest -c /dev/null PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 -o addopts=</code>，即使 Agent 往源码里塞 <code>conftest.py</code> 或篡改 <code>pyproject.toml</code> 也完全不会生效。",
        "4. <strong>独立无模型新卷执行：</strong> 评分器不复用 Agent 容器卷，完全杜绝残留环境变量、修改过的 <code>site-packages</code> 或后台守护进程干扰。"
      ],
      evidence: "evaluation/docker_grader.py · evaluation/candidates.py",
      followups: []
    }
  ],
  quiz: [
    {
      q: "在 28 题 SWE-bench Lite 关思考配对评测中，离线轨迹归因器发现导致本 Harness 11/18 未解题停止的最主要原因是？",
      options: [
        "Docker 容器崩溃或补丁导出失败",
        "100 万总 Token 上限（包含 96.6% 极廉价的缓存命中输入）在编辑之后提前耗尽（budget_exhausted_after_edit）",
        "模型一直不调用 edit_file",
        "Python 语法错误未修复"
      ],
      answer: 1,
      explain: "见 README.md:50：28 题实现了 0 基础设施/导出/语法故障，但 100 万总 Token 上限不区分廉价缓存命中与新鲜输出，促使项目在 commit 41cce8d 新增 --max-cost-usd 精确美元预算控制。"
    },
    {
      q: "DockerGrader 运行评分 pytest 时，加上 --noconftest 和 -c /dev/null 的目的是？",
      options: [
        "减少内存占用",
        "防止 Agent 修改工作区内的 conftest.py 或 pytest.ini/pyproject.toml 来劫持测试结果（防 Reward Hacking）",
        "加速依赖安装",
        "允许 pytest 访问外网"
      ],
      answer: 1,
      explain: "见 evaluation/docker_grader.py:45-70：禁用外部配置文件、conftest 和插件自动加载是评测系统防作弊的标准工程防线。"
    }
  ]
});
