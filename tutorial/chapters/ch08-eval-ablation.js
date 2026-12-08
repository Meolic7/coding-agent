window.TUTORIAL_CHAPTERS.push({
  id: "ch08",
  num: "08",
  title: "评测防作弊、SWE-bench 28 题对照、消融实验与轨迹归因闭环",
  shortTitle: "评测体系与 SWE-bench 实测",
  freq: "★★★★★ 面试压轴加分",
  difficulty: "数据驱动工程力",
  summary:
    "把“我做了个 Coding Agent”升维成“我用严谨对照实验 + 离线归因把解决率从 25%→62.5%、KV 命中推到 96.58%”的硬核简历杀手锏：反作弊 DockerGrader、28 题配对对比 pi 1.5.2、8 题思考模式消融、以及 11 类失败自动归因器。",
  pitch:
    "一句话定调：没有独立防作弊评测和失败归因的 Agent 优化都是玄学。我们 built 了独立零模型 DockerGrader（禁用 conftest/插件自动加载 + 原始/参考/空候选三对照验证），在 SWE-bench Lite 28 题与外部标杆 pi 1.5.2 做了同条件配对评测（KV 命中率 96.58% 三方最高、0 基础设施故障），在 8 题思考模式消融中把解决率推至 5/8（62.5%，较 pi 25% 与升级前均大幅提升），并沉淀离线轨迹归因脚本形成“评测 → 归因 → 精准修工程短板 → 复测”的完整飞轮！",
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
        label: "3. 配对对照与消融",
        sub: "SWE-bench 28题 vs pi\n8题消融 + local10",
        color: "#818cf8",
        detail: {
          files: "README.md (L38-L62, L138-L155) · evals/local10",
          role: "① local10 首次 10/10（20/20 测试，仅 ¥0.0381）+ 30 项原始/参考/空候选对照验证评分器区分度；② 28 题五仓配对对比 pi 1.5.2；③ 8 题消融量化 U1-U8 + v7 + 思考模式增益。",
          interviewPoint: "为什么评分器自己要先跑“原始代码全败 + 空候选全败 + 参考修复全过”的 30 项验证？确保评测集本身没有坏题或假阳性漏洞！"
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
          interviewPoint: "不要靠人工肉眼翻 28 份几百 KB 日志！自动化失败归因直接定位出“search 占一半参数错误”与“11/18 卡在总 Token 预算”两个最高 ROI 优化点！"
        }
      },
      {
        id: "iter",
        x: 716, y: 58, w: 120, h: 66,
        label: "5. 精准工程修复",
        sub: "f680581 Search\n41cce8d Cost",
        color: "#f87171",
        detail: {
          files: "git commits f680581 & 41cce8d",
          role: "直接针对归因暴露的两大瓶颈落地修复：① search 零歧义参数归一化；② --max-cost-usd 精确美元预算钳制与剩余成本反馈。",
          interviewPoint: "讲到这一步，面试官看到的是完整的“定位→量化→修复→回归”高级工程师闭环能力！"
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
      title: "SWE-bench Lite 28 题配对评测（关闭思考模式，DeepSeek Flash）核心结论",
      body: "覆盖 Flask / pytest / SymPy / Pylint / Sphinx 五大真实仓库，严格同条件（100 万总 Token / 45 轮 / 900s，官方 SWE-bench 5.0.2 独立评分）：<br>• <strong>KV Cache 命中率三方最高：</strong> 升级后 <strong>96.58%</strong> &gt; <code>pi 1.5.2</code> (96.21%) &gt; 升级前 (95.99%)；缓存未命中输入较旧版下降 <strong>13.6%</strong>。<br>• <strong>工程可靠性满分：</strong> 有效非空补丁 <strong>27/28</strong>（高于 <code>pi</code> 的 25/28），<strong>0 基础设施/导出/语法故障</strong>，并独立解出 <code>pi</code> 未解出的 <code>sympy-15678 / sphinx-10325 / sympy-23262</code>（滤测冲突后另含 <code>sphinx-8595</code>，11/28 = 39.3%）。<br>• <strong>坦诚归因弱项（面试超加分！）：</strong> 为什么关闭思考时 <code>pi</code> 通过 12/28 且总 Token 更低（12.4M vs 19.6M）？因为极简 <code>bash+edit</code> 对非思考模型参数摩擦小，而我们 7 个强类型工具出现 26 次 <code>INVALID_TOOL_ARGUMENTS</code>（<code>search</code> 占 13 次），且 100 万<em>总 Token</em> 上限让 11/18 未解题卡死在 <code>budget_exhausted_after_edit</code>（明明缓存极便宜却被总 token 砍停）——由此直接驱动了后续 <code>search</code> 归一化与 <code>--max-cost-usd</code> 两个核心提交！"
    },
    {
      title: "SWE-bench Lite 8 题消融实验（开启思考模式，lite-pi-26 子集）核心结论",
      body: "同一子集下的清晰阶梯跃升，完美证明结构化工具 + 推理模型的协同效应：<br>• <code>pi 1.5.2</code>（关思考）：<strong>2 / 8（25.0%）</strong>，KV 96.04%<br>• 本 Harness U1-U8+v7（关思考）：<strong>3 / 8（37.5%）</strong>，KV 96.38%（同模式超 pi +1 题）<br>• 本 Harness v6（开思考，<code>lite-upgrade-30</code>）：<strong>4 / 8（50.0%）</strong>，KV 95.29%，缓存未命中较固定前缀前直降 <strong>51.8%</strong><br>• <strong>本 Harness U1-U8+v7（开思考，<code>lite-upgrade-31</code>）：5 / 8（62.5%）</strong>，有效补丁 8/8，<strong>0 故障</strong>，KV <strong>96.09%</strong>，并发只读 <strong>58 批（+38.1%）</strong>，<code>repo_map</code> 4/8、<code>diagnostics</code> 7/8 命中，净新增解出 <code>pylint-7228</code> 且单题 Token <strong>-23.6%</strong>！"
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
        "3. <strong>真实仓库 SWE-bench Lite 配对对照 + 消融：</strong> 28 题五仓同条件对比外部标杆 <code>pi 1.5.2</code> + 8 题消融量化 U1-U8/v7/思考模式增益，再用 <code>analyze_trajectories.py</code> 把每道失败题归因到 11 类根因指导下一轮迭代！"
      ],
      evidence: "evaluation/docker_grader.py · scripts/analyze_trajectories.py · README.md (L38-L65)",
      followups: [
        "<strong>面试官追问：你的 28 题配对实验里，关思考时 <code>pi 1.5.2</code> 过了 12/28，你的 Harness 原始 10/28（滤测 11/28），你怎么向面试官解释这个“没有全面碾压”的数据？</strong><br>答：<strong>千万不要掩饰，这反而是最显高级工程素养的亮点！</strong> 坦诚分析：① 同条件下我们 KV 命中率 96.58% 反超 <code>pi</code>（96.21%）、有效补丁 27/28 高于 <code>pi</code>（25/28）、0 基础设施故障，并独立解出 3~4 道 <code>pi</code> 解不出的题；② 通过离线归因脚本精准定位出差距原因——非思考模型在强类型工具上出现 26 次参数报错（<code>search</code> 占 13 次），且 1M 总 Token 上限误杀了 11/18 已改出补丁的题；③ 随后精准补上 <code>search</code> 参数归一化与 <code>--max-cost-usd</code> 成本预算，同时在开思考 8 题消融中证明结构化工具把解决率拉到 <strong>62.5%（5/8）</strong>，远超关思考基线！"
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
