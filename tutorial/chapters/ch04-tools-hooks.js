window.TUTORIAL_CHAPTERS.push({
  id: "ch04",
  num: "04",
  title: "工具工程学：三层容错编辑、3 阶段 Hooks 与代码智能",
  shortTitle: "工具设计与 3 阶段 Hooks",
  freq: "★★★★★ 必考",
  difficulty: "落地实战",
  summary:
    "拆解直接决定 Coding Agent 解决率的工具层设计：edit_file 三层严格唯一匹配与乐观锁、Pre/Post/Stop 三阶段 Hook 生命周期、AST 多语言 Repo Map、以及从 SWE-bench 失败轨迹反推的 search 归一化。",
  pitch:
    "一句话定调：工具层的核心哲学是“对模型常见小失误做确定性容错，对高风险歧义绝不胡乱猜测”。我们用三层唯一匹配 + 乐观锁 content_hash + 2KiB 即时 diff_preview 显著降低编辑摩擦；用 PostToolUse 秒级 Python 语法/Ruff 检查 + StopHook 交卷拦截至多 2 次自修把语法故障清零；用 AST 依赖排序 Repo Map + Search 参数归一化帮模型用更少轮次精准定位代码。",
  diagram: {
    title: "Tool Gateway 完整执行管线（含 3 阶段 Hook，点击查看详情）",
    nodes: [
      {
        id: "norm",
        x: 12, y: 58, w: 124, h: 64,
        label: "1. 归一化 & Schema",
        sub: "tools/schema.py\n乐观锁自动绑定",
        color: "#38bdf8",
        detail: {
          files: "src/coding_harness/tools/schema.py (L301-L422) · executor.py (L296-L317)",
          role: "search 别名/空路径/def前缀归一化 → POSIX 相对路径防穿越 → edit_file 自动从 SQLite 绑定最新 content_hash → Pydantic strict 校验 → 精准中文修正提示。",
          interviewPoint: "为什么 edit_file 要求先读后改（expected_hash）？乐观并发控制（OCC）防止模型凭过期记忆盲改文件导致覆写丢失。"
        }
      },
      {
        id: "pre",
        x: 162, y: 58, w: 124, h: 64,
        label: "2. Policy + PreHook",
        sub: "ALLOW / ASK / DENY\nPreToolUseHook",
        color: "#818cf8",
        detail: {
          files: "src/coding_harness/policy/workspace.py · tools/hooks.py (L124-L141)",
          role: "策略引擎按 profile (workspace / ask_writes / plan_only) 裁决，再执行确定性 PreToolUseHook（allow/deny/warn）。",
          interviewPoint: "Hook 与 Policy 均基于规范化后的 ProposedAction + action_hash 判定，杜绝“校验一个参数、执行另一个参数”的绕过。"
        }
      },
      {
        id: "exec",
        x: 312, y: 58, w: 132, h: 64,
        label: "3. 沙箱 Worker 执行",
        sub: "3-Tier Edit / AST\nRepoMap / Search",
        color: "#34d399",
        detail: {
          files: "src/coding_harness/tools/replacements.py · repo_map.py · python_symbols.py",
          role: "容器内执行 edit_file 三层严格唯一匹配、符号定义/跨文件引用追踪、多语言 RepoMap 依赖入度排序或命令行工具。",
          interviewPoint: "所有内联静态工具（repo_map / diagnostics / symbol search）都兼容既有 protocol-v1 镜像，零镜像重打成本！"
        }
      },
      {
        id: "post",
        x: 470, y: 58, w: 136, h: 64,
        label: "4. PostToolUseHook",
        sub: "沙箱 compile() 语法\n+ 可选 Ruff 诊断",
        color: "#fbbf24",
        detail: {
          files: "src/coding_harness/tools/hooks.py (L54-L122, L185-L208) · docker_runner.py (L40-L78)",
          role: "edit_file 成功后立即在沙箱用 `compile(source, path, 'exec', dont_inherit=True)` 检查语法（绝不 import 执行项目代码），可选叠加 Ruff 静态检查，结果直接拼进本次 tool_result！",
          interviewPoint: "把语法反馈从“等下轮跑 pytest 才发现”提前到“edit_file 返回的同一毫秒”，省去至少 1~2 轮模型调用！"
        }
      },
      {
        id: "stop",
        x: 632, y: 58, w: 146, h: 64,
        label: "5. StopHook 交卷门禁",
        sub: "UnresolvedSyntax\n有界重试 <= 2 次",
        color: "#f87171",
        detail: {
          files: "src/coding_harness/core/loop.py (L374-L426) · tools/hooks.py (L149-L179)",
          role: "模型宣布 StopReason.END 准备交卷前，扫描全历史 attempts 检查是否仍有未解决的语法错误文件；若有且有预算余量（最多重试 2 次，5s 超时保护），注入 Runtime verification 驳回交卷！",
          interviewPoint: "为什么 StopHook 要设重试上限（2次）且检查剩余 Token/美元预算？防止模型卡死在某个无法修复的语法错误里无限打回烧光预算。"
        }
      }
    ],
    edges: [["norm", "pre"], ["pre", "exec"], ["exec", "post"], ["post", "stop"]]
  },
  coreConcepts: [
    {
      title: "edit_file 为什么选“三层严格唯一匹配”而不是行号编辑或模糊相似度（Levenshtein）？",
      body: "<strong>行号编辑的痛点：</strong> 模型极易数错行号，尤其是连续多次编辑后行号漂移。<br><strong>模糊编辑（如 80% 相似度）的风险：</strong> 极易把补丁打到长得相似的另一段代码上，引入隐蔽 Bug。<br><strong>本项目折中方案（<code>tools/replacements.py</code>）：</strong> ① 统一 CRLF 兼容（纯 CRLF 文件自动把模型 LF 转 CRLF，混合换行严格原样）；② <strong>L1 逐字节精确匹配</strong>（必须唯一）；③ <strong>L2 行尾空白归一化</strong>（容忍模型漏写行尾空格/tab，仍要求唯一）；④ <strong>L3 公共缩进平移</strong>（仅限 &gt;=2 行、禁止 Tab 混用、每行缩进差 <code>delta</code> 必须完全一致，并把 <code>new_text</code> 同等平移，仍要求唯一）；⑤ 任意层级命中 &gt;=2 处直接报 <code>EDIT_TEXT_AMBIGUOUS</code>，多个编辑重叠报 <code>EDIT_TEXT_OVERLAP</code>；⑥ 成功后返回 <code>&lt;= 2 KiB</code> 的 <code>diff_preview</code>，省去模型再 <code>read_file</code> 复核！"
    },
    {
      title: "数据驱动迭代案例：从 SWE-bench 28 题反推的 Search 归一化（commit f680581）",
      body: "在 28 题配对评测中，离线归因脚本暴露出一个惊人现象：关闭思考的 <code>deepseek-flash</code> 在强类型工具上触发了 <strong>26 次 <code>INVALID_TOOL_ARGUMENTS</code></strong>，其中单单 <code>search</code> 就占了 <strong>13 次（整整一半！）</strong>——模型习惯传 <code>pattern</code>（受 ripgrep/Claude 工具训练惯性影响）、空字符串 <code>path: \"\"</code>、在 <code>mode='definition'</code> 里传 <code>def foo():</code>、或者把 <code>limit</code> 写到 200。于是我们在 <code>_normalize_search_arguments()</code> 里对这 4 类零歧义参数做了静默归一化，同时在 <code>validation_feedback()</code> 保留结构化中文纠错。"
    },
    {
      title: "多语言 Repo Map：为什么用入度排序 + UTF-8 字节保守计 Token？",
      body: "查看 <code>tools/repo_map.py</code>：对 Python 用标准库 <code>ast.parse</code> 精准提取类/函数完整签名（含 <code>ast.unparse(decl.args)</code> 与返回类型），对 JS/TS/Go/Rust/Java 优先用 <code>tree-sitter</code>、缺失时平滑回退到声明正则；然后解析跨文件 <code>import</code> 构建依赖图，按 <code>(-inbound[n], depth, name)</code>（<strong>被引用次数最多的核心模块优先</strong>）截断输出到 <code>max_tokens</code> 字节内！在 8 题消融实验 <code>lite-upgrade-31</code> 中，<code>repo_map</code> 命中 4/8、<code>diagnostics</code> 命中 7/8，直接助力解出 <code>pylint-7228</code> 且总 Token 下降 23.6%！"
    },
    {
      title: "Python 跨文件符号搜索（definition / references）",
      body: "<code>tools/python_symbols.py</code> 与 <code>runtime/symbol_search_worker.py</code> 支持在沙箱内解析 Python AST 符号定义与导入别名追踪（如 <code>from a.b import foo as bar</code>，搜 <code>a.b.foo</code> 的引用能精准追踪到 <code>bar()</code> 调用处），减少文本 grep 的海量噪音。"
    },
    {
      title: "无 .git 下的只读 workspace_diff 自检 + 200 行读页 + v7 提示词收紧（f22880b / 91bf78e / e65f3fe）",
      body: "<strong>痛点：</strong> 出于安全与防评测作弊，容器快照排除了 <code>.git</code>，模型交卷前无法跑 <code>git status / git diff</code>，导致偶发残留临时调试脚本或误建重名测试文件撞毁官方测试套件；同时旧 <code>read_file</code> 默认仅 80 行/6 KiB（<code>compact</code> 更砍到 32 行），逼模型用 <code>sed -n</code> 绕路。<br><strong>双面协同架构：</strong><br>1. <strong><code>read_file</code> 默认页扩至 200 行 / 16 KiB（<code>tools/file_pages.py</code>）：</strong> 一次读取就能看清完整函数/类上下文，10 题实测直接让 <code>run_command</code> 绕路调用减少 <strong>-21.3%</strong>。<br>2. <strong><code>workspace_diff</code> 控制面基线对比（<code>tools/workspace_diff.py</code> + <code>runtime/workspace_diff_worker.py</code>）：</strong> 零镜像重打、不暴露 <code>.git</code>！控制面把冻结基线的 <code>{path: [size, sha256]}</code> 喂给容器内联 Worker（用 <code>O_DIRECTORY | O_NOFOLLOW</code> 安全遍历 <code>/workspace</code> 并过滤 <code>__pycache__/.pyc</code>），容器只回传变更/新增文件的有界内容（<code>DIFF/1</code> 帧，上限 3 MiB），控制面再用本地基线 blob 算出精确 <code>modified_files / added_files / deleted_files</code> 与截断保护的 unified diff！归入只读工具，支持 <code>plan_only / ask_writes</code> 直接放行并加入并行只读批次。<br>3. <strong>v7 静态 Prompt 收紧（<code>e65f3fe</code>）：</strong> 引导交卷前调 <code>workspace_diff</code> 核对改动、删除临时调试脚本、运行对应模块现有回归测试而非仅跑 ad-hoc 脚本；实测 <code>lite-pi-budget-10-balanced</code> 中主动调用 <code>workspace_diff</code> 的 5 题 <strong>5/5 全部通过</strong>，且 <code>raw == filtered</code>。"
    }
  ],
  codeWalkthroughs: [
    {
      file: "src/coding_harness/tools/replacements.py",
      lines: "L48-L105",
      title: "三层严格唯一匹配核心算法（whitespace_normalized → indent_adjusted）",
      code: `for mode in ("whitespace_normalized", "indent_adjusted"):
    if mode == "indent_adjusted" and len(needle) < 2:
        break  # 单行代码禁止缩进平移，防止误匹配！
    hit = None
    for pos in range(len(source) - len(needle) + 1):
        delta = None
        for j, (expected, eol) in enumerate(wanted):
            actual, ending = rows[pos + j]
            if eol and eol != ending:
                break
            if mode == "whitespace_normalized":
                if actual != expected:
                    break
            elif actual or expected:
                left, right = actual.lstrip(b" "), expected.lstrip(b" ")
                shift = (len(actual) - len(left)) - (len(expected) - len(right))
                if left != right or b"\\t" in left[:1] or delta not in (None, shift):
                    break
                delta = shift
        else:
            adjusted = shift_indent(new, delta) if mode == "indent_adjusted" else new
            if hit is not None:
                raise ReplacementError("EDIT_TEXT_AMBIGUOUS", f"Edit {index}: multiple matching locations")
            hit = (offsets[pos], stop, adjusted, mode)
    if hit is not None:
        return hit`,
      notes: [
        "<strong>为什么单行禁止 <code>indent_adjusted</code>？</strong> 像 <code>return None</code> 这种单行语句如果允许任意缩进匹配，极易错配到完全不同的函数作用域；要求 &gt;=2 行才能构成可靠上下文锚点。",
        "<strong>为什么检查 <code>b'\\t' in left[:1]</code>？</strong> Tab 宽度不定，禁止对 Tab 缩进做空格平移，避免破坏 Makefile/Tab 风格代码。",
        "<strong>为什么绝不跳过第二处匹配检查？</strong> 即使找到 <code>hit</code> 仍继续扫完全文，只要发现第二处立刻抛 <code>EDIT_TEXT_AMBIGUOUS</code>，保证“宁报错不错改”。"
      ]
    },
    {
      file: "src/coding_harness/tools/schema.py",
      lines: "L296-L318",
      title: "SWE-bench 实测反哺的 Search 参数归一化",
      code: `_DEF_QUERY_RE = re.compile(
    r"^\\s*(?:async\\s+def|def|class)\\s+([A-Za-z_][A-Za-z0-9_.]*)\\s*(?:\\(\\s*\\))?\\s*:?\\s*$"
)

def _normalize_search_arguments(arguments: dict[str, JsonValue]) -> dict[str, JsonValue]:
    cleaned = dict(arguments)
    if "query" not in cleaned and isinstance(cleaned.get("pattern"), str):
        cleaned["query"] = cleaned.pop("pattern")      # 兼容 ripgrep 惯性字段名
    if cleaned.get("path") == "":
        cleaned["path"] = "."                          # 空路径归为项目根目录
    query = cleaned.get("query")
    if cleaned.get("mode") == "definition" and isinstance(query, str):
        if match := _DEF_QUERY_RE.match(query):
            cleaned["query"] = match.group(1)          # "def foo():" -> "foo"
    if type(limit := cleaned.get("limit")) is int and limit > 100:
        cleaned["limit"] = 100                         # 超限平滑钳制而非整次报错
    if type(ctx := cleaned.get("context_lines")) is int and ctx > 20:
        cleaned["context_lines"] = 20
    return cleaned`,
      notes: [
        "<strong>注意 <code>type(limit) is int</code> 而不是 <code>isinstance(limit, int)</code>！</strong> Python 中 <code>bool</code> 是 <code>int</code> 的子类（<code>isinstance(True, int) == True</code>），用 <code>type(x) is int</code> 可防止把布尔值错当成整数归一化！整个代码库多处都坚守了这个严格类型习惯。",
        "<strong>面试讲故事极佳素材：</strong> 展示你是如何“跑基准 → 写归因脚本发现 search 占 50% 参数错误 → 精准归一化修复 → 在后续 50 题 2,314 次调用中将 search 参数错误压到仅 1 次”的完整数据闭环！"
      ]
    },
    {
      file: "src/coding_harness/runtime/workspace_diff_worker.py & tools/workspace_diff.py",
      lines: "workspace_diff_worker.py L140-L240",
      title: "无 .git 双面协同 workspace_diff（容器扫哈希 + 控制面算 Unified Diff）",
      code: `# 1. 宿主机控制面：把冻结基线快照的 {path: [size, sha256]} 喂给容器 stdin（不暴露 .git）
def diff_input_payload(request: ExecutionRequest, snapshot_dir: Path) -> bytes:
    snapshot = load_snapshot(snapshot_dir)
    baseline = {e.path: [e.size, e.content_hash] for e in snapshot.files}
    return json.dumps({"request": request.model_dump(mode="json"), "baseline": baseline}).encode()

# 2. 容器内联 Worker：dir_fd + O_NOFOLLOW 安全遍历 /workspace，跳过 __pycache__/.pyc
#    仅对 (size, sha256) 与 baseline 不同的文件 base64 回传（上限 3 MiB），输出 "DIFF/1 {...}"

# 3. 宿主机控制面：读本地基线 blob，计算有界 unified diff（默认 16 KiB，上限 32 KiB）
data, truncated = build_workspace_diff(
    baseline_hashes, current_hashes, read_baseline, read_current,
    paths=params.paths, max_bytes=params.max_bytes,
)`,
      notes: [
        "<strong>为什么不在容器里保留 .git 来跑 <code>git diff</code>？</strong> 因为 .git 既可能泄露凭据/钩子，也会在 SWE-bench 评测中泄露历史 commit；把基线快照留在控制面，由容器只回传变更文件字节，既守住防泄漏底线又零镜像重打成本！",
        "<strong>为什么 <code>workspace_diff</code> 可以直接放进 <code>PARALLEL_READ_TOOLS</code>？</strong> 全程零写入（仅只读遍历 `/workspace` 与只读基线 blob），因此 <code>plan_only / ask_writes</code> 均直接 <code>ALLOW</code> 且可与 <code>read_file / search</code> 同轮真并发！"
      ]
    }
  ],
  simulatorId: "sim-ch04",
  qas: [
    {
      id: "ch04-q1",
      level: "超级高频",
      question: "Coding Agent 的文件编辑工具（edit_file）你是怎么设计的？全量重写、行号替换、Unified Diff 还是 Search/Replace？各自优缺点是什么？",
      answer: [
        "<strong>四种方案对比与我们的选择：</strong>",
        "1. <strong>全量重写（update）：</strong> 耗输出 Token 极大、长文件易被截断或“懒惰省略（# ... rest of code）”；我们仅保留作为显式全文件重写备选。",
        "2. <strong>行号替换 / Unified Diff：</strong> LLM 极其不擅长数精确行号与计算 hunk header（<code>@@ -42,7 +42,9 @@</code>），失败率高。",
        "3. <strong>Search/Replace（本项目主力 <code>operation='replace'</code>）：</strong> 最贴合 LLM 的局部上下文补全能力。但纯逐字节匹配容易因为模型多/少打一个行尾空格或缩进差 2 格失败。",
        "4. <strong>我们的三层严格唯一匹配 + 乐观锁 + 即时 Diff 反馈：</strong> L1 逐字节 → L2 去行尾空白 → L3 多行公共缩进平移，每层都强制全局唯一（否则报 <code>EDIT_TEXT_AMBIGUOUS</code>），支持单次批量非重叠多处修改，绑定 <code>expected_hash</code> 乐观锁，且成功后立即返回 &lt;=2 KiB <code>diff_preview</code> + PostToolUse 语法检查！"
      ],
      evidence: "tools/replacements.py · tools/schema.py (L168-L225) · tools/hooks.py",
      followups: [
        "<strong>面试官追问：模型老是忘记传 <code>expected_hash</code> 怎么办？</strong><br>答：<code>executor.py:296-308</code> 做了智能体验优化：如果模型之前已经成功 <code>read_file</code> 或 <code>edit_file</code> 过该文件，Gateway 自动从 SQLite <code>latest_file_hash</code> 填入 <code>expected_hash</code> 传给沙箱 Worker 校验；但如果模型从未读过该文件就盲目修改，直接抛出 <code>EDIT_REQUIRES_READ</code> 强制先读后改！"
      ]
    },
    {
      id: "ch04-q2",
      level: "高频必问",
      question: "什么是 Agent 的 3 阶段 Hook 生命周期？你在项目里是怎么落地 PreToolUse、PostToolUse 和 StopHook 的？",
      answer: [
        "借鉴生产级 Harness 的事件驱动拦截设计，我们在 <code>tools/hooks.py</code> 实现了完整 3 阶段 Hook：",
        "1. <strong>PreToolUseHook：</strong> 在 Policy 通过之后、容器启动之前执行，可返回 <code>allow / deny / warn</code>（warn 会附在最终工具结果的 <code>hook_warnings</code> 中提示模型）。",
        "2. <strong>PostToolUseHook：</strong> <code>edit_file</code> 成功后立即触发——<code>PythonSyntaxHook</code> 在沙箱内用 <code>compile(source, path, 'exec', dont_inherit=True)</code> 零执行编译检查 Python 语法（支持 <code>.py/.pyi</code> 及带 python shebang 的无后缀脚本），<code>RuffDiagnosticHook</code> 可选跑 Ruff 静态诊断，直接把错误行号挂回本次 <code>tool_result</code>。",
        "3. <strong>StopHook：</strong> 模型输出 <code>StopReason.END</code> 交卷前触发 <code>UnresolvedSyntaxStopHook</code>，回扫 SQLite <code>attempts</code>，若还有编辑过的 Python 文件处于语法失败未修复状态，且未达最大重试次数（2次）与预算上限，则注入 <code>Runtime verification</code> 驳回交卷强制修复！"
      ],
      evidence: "tools/hooks.py · core/loop.py (L374-L426) · runtime/docker_runner.py (L40-L78)",
      followups: [
        "<strong>面试官追问：为什么 PostToolUse 的语法检查也要放进 Docker 容器里跑，而不是在宿主机 Python 直接 <code>compile()</code>？</strong><br>答：两个原因！① <strong>安全底线</strong>：宿主机绝不直接接触不可信工作区文件字节，且防止不同版本 Python 解析器差异；② <strong>Python 版本一致</strong>：容器内通过 <code>${HARNESS_PROJECT_BIN}python -I -S -B</code> 使用项目环境对应的 Python 版本编译（比如项目是 3.10 而宿主机是 3.12），且 <code>-I -S -B</code> 隔离站点包不写 <code>.pyc</code>！"
      ]
    },
    {
      id: "ch04-q3",
      level: "高分亮点",
      question: "工具越多越好吗？你在 SWE-bench 评测中遇到过“工具过多导致弱模型/非思考模型变差”的现象吗？怎么解决的？",
      answer: [
        "<strong>绝对不是越多越好——我们有非常扎实的一手实测对比数据！</strong>",
        "在 28 题 SWE-bench Lite 关闭思考模式（<code>deepseek-flash</code>）的配对评测中：极简工具的 <code>pi 1.5.2</code>（只有 <code>bash + edit</code>）总 Token 仅 12.4M，而我们 7 个强类型工具产生了 26 次 <code>INVALID_TOOL_ARGUMENTS</code>（其中 <code>search</code> 占 13 次）。",
        "但一旦<strong>开启思考模式（8 题消融 <code>lite-upgrade-31</code>）</strong>，结构化工具优势立刻爆发：解决率从关闭思考的 3/8（37.5%）飙升至 <strong>5/8（62.5%）</strong>，并发只读达 58 批（+38.1%），<code>repo_map</code> 命中 4/8、<code>diagnostics</code> 命中 7/8，净新增解出 <code>pylint-7228</code> 且单题 Token 反而降低 23.6%！",
        "<strong>工程对策：</strong> ① 对高频误用参数（如 <code>search</code> 的 <code>pattern</code> 别名、<code>def foo</code> 前缀、空 <code>path</code>）做确定性归一化降低非思考模型摩擦；② 外部 MCP 工具超过阈值自动切换 <code>search_tools</code> 延迟按需加载，不撑爆工具 Schema 上下文。"
      ],
      evidence: "README.md (L41-L60) · tools/schema.py (L301-L318) · mcp/registry.py (L91-L137)",
      followups: [
        "<strong>面试官追问：既然 <code>bash</code> 万能，为什么还要专门做 <code>read_file / search / edit_file / repo_map</code>？</strong><br>答：因为 <code>bash</code> 无法做细粒度只读并发（不知道一条 shell 命令有没有副作用）、无法挂 <code>ask_writes</code> 审批与 <code>plan_only</code> 只读策略、无法做编辑后精确语法 Hook 和 <code>content_hash</code> 乐观锁、也无法做有界分页与 OTLP 细粒度审计。"
      ]
    },
    {
      id: "ch04-q4",
      level: "代码细节",
      question: "你的 <code>repo_map</code> 是怎么实现跨语言且在超大仓库下不撑爆 Token 的？",
      answer: [
        "1. <strong>分级解析策略：</strong> Python 直接用标准库 <code>ast.parse</code> 提取类/方法签名（含参数与返回类型注解）；JS/TS/Go/Rust/Java 优先动态加载 <code>tree-sitter</code> 解析器（<code>@lru_cache</code> 复用），若容器镜像未装 tree-sitter 则无缝回退到正则声明提取，保证零依赖也能工作。",
        "2. <strong>入度依赖排序（PageRank 轻量化替代）：</strong> 提取各文件 <code>import/from/require</code> 建立文件别名表，统计每个文件被其他文件引用的入度 <code>inbound[n]</code>，按 <code>(-inbound[n], 路径深度, 文件名)</code> 排序，把核心接口模块排在最前面。",
        "3. <strong>多层硬边界防 OOM：</strong> 单文件超 256 KiB、总扫描超 8 MiB、文件数超 1024 自动截断并标 <code>partial=True</code>；最终按 <code>max_tokens</code> UTF-8 字节预算逐行填入输出。"
      ],
      evidence: "tools/repo_map.py (L42-L159)",
      followups: [
        "<strong>面试官追问：为什么不用完整 PageRank 而用入度 <code>inbound</code>？</strong><br>答：在静态 AST/正则导入图里，一跳入度 + 路径浅度已经能极好地突出核心公共模块，计算复杂度 O(V+E)、毫秒级完成且完全确定性，无需迭代收敛开销。"
      ]
    },
    {
      id: "ch04-q5",
      level: "架构设计",
      question: "你们为了安全和防作弊把容器里的 <code>.git</code> 排除了，那 Agent 交卷前怎么检查自己改了哪些文件、有没有漏删临时调试脚本？",
      answer: [
        "我们专门设计了<strong>不依赖 <code>.git</code> 的只读工具 <code>workspace_diff</code>（commit <code>91bf78e</code>）</strong>：",
        "1. <strong>控制面持有不可变基线：</strong> 导入快照时控制面已保存 <code>manifest.json</code> 和内容寻址 <code>blobs/</code>；调用 <code>workspace_diff</code> 时把 <code>{path: [size, sha256]}</code> 喂给容器内联 Worker。",
        "2. <strong>容器侧轻量增量回传：</strong> Worker 用 <code>O_DIRECTORY | O_NOFOLLOW</code> 遍历 <code>/workspace</code>（跳过 <code>__pycache__/.pyc</code> 与软链），只对哈希变化或新增的文件传回字节（上限 3 MiB），由控制面拼接 <code>modified_files / added_files / deleted_files</code> 和 ≤16 KiB 的 unified diff。",
        "3. <strong>与 v7 Prompt 闭环：</strong> 引导模型交卷前调用 <code>workspace_diff</code> 清理临时文件、确认仅保留预期改动；在 28 题平衡版实测中 16/28 题主动调用（12/16 Raw 通过），10 题消融中调用的 5 题 <strong>5/5 全部通过</strong> 且 0 临时文件污染！"
      ],
      evidence: "tools/workspace_diff.py · runtime/workspace_diff_worker.py · git commits 91bf78e & e65f3fe",
      followups: []
    }
  ],
  quiz: [
    {
      q: "在 tools/replacements.py 的三层匹配逻辑中，以下哪种情况会被直接拒绝并报错？",
      options: [
        "纯 CRLF 换行的文件里，模型传入了 LF 换行的 old_text 且唯一匹配",
        "3 行代码块在原文件中整体多缩进了 4 个空格，且全文只有这一处匹配",
        "1 行代码（如 return x）在原文件中多缩进了 4 个空格，试图触发 indent_adjusted",
        "多行代码末尾多了一个空格，触发 whitespace_normalized 且唯一匹配"
      ],
      answer: 2,
      explain: "见 tools/replacements.py:49：if mode == 'indent_adjusted' and len(needle) < 2: break。单行禁止缩进平移以防误改无关作用域。"
    },
    {
      q: "PostToolUse 的 PythonSyntaxHook 在校验编辑后的 Python 文件时，采用什么方式避免执行恶意代码？",
      options: [
        "使用 importlib.import_module() 导入检查",
        "在容器内使用 python -I -S -B 调用 compile(source, path, 'exec', dont_inherit=True)",
        "在宿主机调用 exec() 运行",
        "使用正则表达式匹配 def 和 class"
      ],
      answer: 1,
      explain: "见 tools/hooks.py:57 与 runtime/docker_runner.py:40-78：compile() 只做词法/语法树编译绝不执行字节码，且在隔离容器内用项目对应版本 Python 运行。"
    }
  ]
});
