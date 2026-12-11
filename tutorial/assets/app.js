/* Main Interactive Learning & Mock Interview Engine */
(function () {
  const STORAGE_KEY = "coding_agent_tutorial_state_v1";
  const chapters = window.TUTORIAL_CHAPTERS || [];

  const defaultState = {
    theme: "dark",
    view: "overview", // overview | mock | cheatsheet | chapter:<id>
    chapterTabs: {},  // { ch01: 'arch' | 'code' | 'lab' | 'qa' | 'quiz' }
    qaStatus: {},     // { 'ch01-q1': 'mastered' | 'review' }
    quizAnswers: {},  // { 'ch01-0': 1 }
    notes: {},        // { ch01: '...' }
    mockFilter: "all"
  };

  let state = loadState();
  let mockQueue = [];
  let mockIndex = 0;
  let mockRevealed = false;
  let mockTimer = null;
  let mockSeconds = 0;

  function loadState() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      return raw ? { ...defaultState, ...JSON.parse(raw) } : { ...defaultState };
    } catch {
      return { ...defaultState };
    }
  }

  function saveState() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch { /* ignore */ }
  }

  function allQAs() {
    return chapters.flatMap(ch => ch.qas.map(q => ({ ...q, chapterId: ch.id, chapterNum: ch.num, chapterTitle: ch.shortTitle })));
  }

  function allQuizzes() {
    return chapters.flatMap(ch => (ch.quiz || []).map((qz, i) => ({ ...qz, key: `${ch.id}-${i}` })));
  }

  function esc(str) {
    return String(str).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function applyTheme() {
    document.documentElement.setAttribute("data-theme", state.theme);
  }

  function updateProgressUI() {
    const qas = allQAs();
    const mastered = qas.filter(q => state.qaStatus[q.id] === "mastered").length;
    const pct = qas.length ? Math.round((mastered / qas.length) * 100) : 0;
    document.getElementById("globalProgressText").textContent = `${pct}%`;
    document.getElementById("globalProgressFill").style.width = `${pct}%`;
    document.getElementById("masteredCount").textContent = `${mastered} / ${qas.length} 面试题已掌握`;
    document.getElementById("mockCountPill").textContent = String(qas.length);

    const quizzes = allQuizzes();
    const correctQuiz = quizzes.filter(q => state.quizAnswers[q.key] === q.answer).length;
    document.getElementById("quizScoreSummary").textContent = `自测 ${correctQuiz}/${quizzes.length}`;

    renderSidebarChapters();
  }

  function renderSidebarChapters() {
    const list = document.getElementById("chapterNavList");
    list.innerHTML = chapters.map(ch => {
      const active = state.view === `chapter:${ch.id}` ? "active" : "";
      const done = ch.qas.filter(q => state.qaStatus[q.id] === "mastered").length;
      const allDone = done === ch.qas.length && ch.qas.length > 0;
      return `
        <button class="nav-item ${active}" data-view="chapter:${ch.id}">
          <span class="nav-icon" style="font-family:var(--font-mono);font-weight:700;color:var(--accent)">${ch.num}</span>
          <span class="nav-text">${esc(ch.shortTitle)}</span>
          <span class="nav-pill ${allDone ? "done" : ""}">${done}/${ch.qas.length}</span>
        </button>
      `;
    }).join("");

    list.querySelectorAll(".nav-item").forEach(btn => {
      btn.addEventListener("click", () => navigate(btn.dataset.view));
    });
  }

  function setNavActive() {
    document.querySelectorAll(".sidebar .nav-item").forEach(el => {
      el.classList.toggle("active", el.dataset.view === state.view);
    });
  }

  function stopMockTimer() {
    if (mockTimer) { clearInterval(mockTimer); mockTimer = null; }
  }

  function navigate(view, opts = {}) {
    stopMockTimer();
    state.view = view;
    saveState();
    setNavActive();
    document.getElementById("sidebar").classList.remove("open");

    if (view === "overview") renderOverview();
    else if (view === "mock") renderMockView();
    else if (view === "cheatsheet") renderCheatsheet();
    else if (view.startsWith("chapter:")) {
      const chId = view.slice("chapter:".length);
      if (opts.tab) state.chapterTabs[chId] = opts.tab;
      renderChapter(chId, opts.focusQaId);
    }
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  /* ==================== OVERVIEW ==================== */
  function renderOverview() {
    document.getElementById("breadcrumb").textContent = "全景总览 / 面试开场白与章节地图";
    document.getElementById("chapterMasteryChip").textContent = `共 ${chapters.length} 章 · ${allQAs().length} 道高频面试题`;

    const root = document.getElementById("contentRoot");
    root.innerHTML = `
      <section class="hero">
        <div class="hero-meta">
          <span class="tag cyan">Coding Agent Harness</span>
          <span class="tag green">50 题 SWE-bench 42% / 44% 反超 pi</span>
          <span class="tag indigo">KV Cache 96.62% · 总成本 $1.70</span>
          <span class="tag amber">SQLite Schema 7 + Docker 零信任沙箱</span>
        </div>
        <h1>Coding Agent 项目深度教学 &amp; 面试通关手册</h1>
        <p>基于本仓库 <code>src/coding_harness</code> 真实源码与实测数据拆解为 8 大核心章节。每章配备<strong>可点击交互架构图、源码精读、可动手玩机制模拟器、面试官高频连环追问、以及知识自测</strong>。</p>
        <div class="pitch-box">
          <div class="pitch-label">🎤 面试 90 秒黄金项目自我介绍（可直接背诵 · STAR 结构）</div>
          <p style="margin:0;font-size:14px">
            「我从零工程化构建了一套面向可控性与可复现评测的 <strong>Python Coding Agent Harness</strong>（CLI + Windows 桌面端），重点攻克了生产级 Coding Agent 的四个核心痛点：<br>
            <strong>1）执行面安全与事务韧性：</strong>控制面与 Docker 沙箱强解耦，目标代码绝不在宿主机运行，所有读写/持久 Shell/后台进程均在 <code>--network=none / --read-only / UID 10001</code> 命名卷内运行，用内核 <code>SO_PEERCRED + PPID==0</code> 防伪造控制指令，以 SQLite Schema 7 作为唯一事实源支持崩溃协调、并发抖动只读重试与 WAL 级宿主机原子回写/回滚；<br>
            <strong>2）现代 Harness 能力与 KV Cache 治理：</strong>落地连续只读真并发、显式 Plan Mode、三阶段 Hook、MCP 延迟加载与隔离卷角色化 Subagent；配合 <strong>Pinned-Prefix + 65% 滞回水位 + 压缩边界 Masking + <code>balanced</code> 尾偏压缩</strong>，50 题 SWE-bench Lite 实测 KV Cache 命中率稳定在 <strong>96.62%</strong>（反超 <code>pi 1.5.2</code> 的 95.85%）；<br>
            <strong>3）轨迹归因驱动的四步受控消融：</strong>编写离线轨迹归因器定位小页读文件、无 <code>.git</code> 缺自检与 17 KiB 日志撑爆预算三大根因，依次落地 200 行读页、控制面基线 <code>workspace_diff</code> 自检与 <code>balanced</code> 4 KiB 尾偏命令截断；10 题消融从 <strong>2/10 升至 6/10</strong>（Cache Miss -23.7%），28 题从 35.7% 跃升至 <strong>53.6% Raw / 57.1% Flt</strong>；<br>
            <strong>4）SWE-bench Lite 50 题双边实测：</strong>在跨五仓 50 道未见题目上与 <code>pi 1.5.2</code> 同预算对照并经官方 SWE-bench 5.0.2 评分，达成 <strong>42.0% Raw / 44.0% Flt（21/50、22/50）</strong>，净胜 <code>pi</code> +4.0 pp 且五仓全面追平或领先，总成本仅 <strong>$1.70</strong>；8 题开思考消融达 <strong>62.5%（5/8）</strong>。」
          </p>
        </div>
      </section>

      <div class="grid-4" style="margin-bottom:20px">
        <div class="kpi-card">
          <div class="kpi-val">21 / 50</div>
          <div class="kpi-label">SWE-bench 50 题 (42% / 44% flt)</div>
          <div class="kpi-sub">反超 pi 1.5.2 (+4.0 pp) · $1.70</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-val">96.62%</div>
          <div class="kpi-label">50 题平均 KV Cache 命中率</div>
          <div class="kpi-sub">高于 pi 1.5.2 (95.85%)</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-val">2→6 / 10</div>
          <div class="kpi-label">10 题四步受控消融跃升</div>
          <div class="kpi-sub">balanced 模式 Miss -23.7%</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-val">5 / 8</div>
          <div class="kpi-label">开思考消融 (62.5%) · 52/52 集成</div>
          <div class="kpi-sub">local10 10/10 · 残留容器 = 0</div>
        </div>
      </div>

      <div class="card">
        <h2>🧭 推荐复习路线（点击任意章节开始）</h2>
        <div class="grid-2">
          ${chapters.map(ch => {
            const done = ch.qas.filter(q => state.qaStatus[q.id] === "mastered").length;
            return `
              <div class="chapter-grid-card" data-open-ch="${ch.id}">
                <div style="display:flex;justify-content:space-between;align-items:center">
                  <span class="tag cyan">第 ${ch.num} 章</span>
                  <span style="font-size:12px;color:var(--amber);font-weight:600">${ch.freq}</span>
                </div>
                <div style="font-size:16px;font-weight:700">${esc(ch.title)}</div>
                <div style="font-size:13px;color:var(--text-muted)">${esc(ch.summary)}</div>
                <div style="margin-top:auto;display:flex;justify-content:space-between;align-items:center;padding-top:8px;border-top:1px dashed var(--border);font-size:12px">
                  <span class="tag indigo">${ch.difficulty}</span>
                  <span style="color:var(--green);font-weight:600">已掌握 ${done}/${ch.qas.length} 题 →</span>
                </div>
              </div>
            `;
          }).join("")}
        </div>
      </div>
    `;

    root.querySelectorAll("[data-open-ch]").forEach(el => {
      el.addEventListener("click", () => navigate(`chapter:${el.dataset.openCh}`));
    });
  }

  /* ==================== CHAPTER VIEW ==================== */
  function renderChapter(chId, focusQaId) {
    const idx = chapters.findIndex(c => c.id === chId);
    const ch = chapters[idx];
    if (!ch) return renderOverview();

    const activeTab = state.chapterTabs[chId] || "arch";
    const done = ch.qas.filter(q => state.qaStatus[q.id] === "mastered").length;
    document.getElementById("breadcrumb").textContent = `第 ${ch.num} 章 / ${ch.title}`;
    document.getElementById("chapterMasteryChip").textContent = `本章掌握 ${done}/${ch.qas.length}`;

    const root = document.getElementById("contentRoot");
    root.innerHTML = `
      <section class="hero">
        <div class="hero-meta">
          <span class="tag cyan">第 ${ch.num} 章</span>
          <span class="tag amber">${ch.freq}</span>
          <span class="tag indigo">${ch.difficulty}</span>
        </div>
        <h1>${esc(ch.title)}</h1>
        <p>${esc(ch.summary)}</p>
        <div class="pitch-box">
          <div class="pitch-label">🎯 本章面试一句话定调</div>
          <div style="font-size:14px">${esc(ch.pitch)}</div>
        </div>
      </section>

      <div class="section-tabs" id="chapterTabs">
        <button class="tab-btn ${activeTab === "arch" ? "active" : ""}" data-tab="arch">1. 交互架构图 &amp; 核心机制</button>
        <button class="tab-btn ${activeTab === "code" ? "active" : ""}" data-tab="code">2. 源码精读 (${ch.codeWalkthroughs.length})</button>
        <button class="tab-btn ${activeTab === "lab" ? "active" : ""}" data-tab="lab">3. 动手实验室 ⚡</button>
        <button class="tab-btn ${activeTab === "qa" ? "active" : ""}" data-tab="qa">4. 面试官深挖题库 (${ch.qas.length})</button>
        <button class="tab-btn ${activeTab === "quiz" ? "active" : ""}" data-tab="quiz">5. 随堂自测 &amp; 笔记</button>
      </div>

      <div id="tabBody"></div>

      <div class="chapter-footer-nav">
        ${idx > 0 ? `<button class="ghost-btn" id="prevChBtn" style="flex:0 1 auto">← 上一章：${esc(chapters[idx - 1].shortTitle)}</button>` : "<span></span>"}
        ${idx < chapters.length - 1 ? `<button class="primary-btn" id="nextChBtn">下一章：${esc(chapters[idx + 1].shortTitle)} →</button>` : `<button class="primary-btn" id="finishAllBtn">进入模拟面试抽卡模式 ⚡</button>`}
      </div>
    `;

    root.querySelectorAll("#chapterTabs .tab-btn").forEach(btn => {
      btn.addEventListener("click", () => {
        state.chapterTabs[chId] = btn.dataset.tab;
        saveState();
        renderChapter(chId);
      });
    });

    const prev = root.querySelector("#prevChBtn");
    if (prev) prev.addEventListener("click", () => navigate(`chapter:${chapters[idx - 1].id}`));
    const next = root.querySelector("#nextChBtn");
    if (next) next.addEventListener("click", () => navigate(`chapter:${chapters[idx + 1].id}`));
    const fin = root.querySelector("#finishAllBtn");
    if (fin) fin.addEventListener("click", () => navigate("mock"));

    const body = document.getElementById("tabBody");
    if (activeTab === "arch") renderArchTab(body, ch);
    else if (activeTab === "code") renderCodeTab(body, ch);
    else if (activeTab === "lab") renderLabTab(body, ch);
    else if (activeTab === "qa") renderQATab(body, ch, focusQaId);
    else if (activeTab === "quiz") renderQuizTab(body, ch);
  }

  function renderArchTab(container, ch) {
    const diag = ch.diagram;
    let selectedId = diag.nodes[0].id;

    function buildSvg() {
      const nodeMap = Object.fromEntries(diag.nodes.map(n => [n.id, n]));
      const edgesSvg = diag.edges.map(([aId, bId]) => {
        const a = nodeMap[aId], b = nodeMap[bId];
        if (!a || !b) return "";
        const ax = a.x + a.w / 2, ay = a.y + a.h / 2;
        const bx = b.x + b.w / 2, by = b.y + b.h / 2;
        return `<line x1="${ax}" y1="${ay}" x2="${bx}" y2="${by}" stroke="rgba(148,163,184,0.45)" stroke-width="2" marker-end="url(#arrow)" />`;
      }).join("");

      const nodesSvg = diag.nodes.map(n => {
        const lines = (n.sub || "").split("\n");
        return `
          <g class="diag-node ${n.id === selectedId ? "selected" : ""}" data-node="${n.id}">
            <rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="10" fill="var(--bg-card)" stroke="${n.color}" stroke-width="1.8" />
            <text x="${n.x + n.w / 2}" y="${n.y + 23}" text-anchor="middle" fill="var(--text)" font-size="12.5" font-weight="700">${esc(n.label)}</text>
            ${lines.map((ln, i) => `<text x="${n.x + n.w / 2}" y="${n.y + 40 + i * 14}" text-anchor="middle" fill="var(--text-muted)" font-size="10.5">${esc(ln)}</text>`).join("")}
          </g>
        `;
      }).join("");

      const maxY = Math.max(...diag.nodes.map(n => n.y + n.h)) + 26;
      const maxX = Math.max(...diag.nodes.map(n => n.x + n.w)) + 24;
      return `
        <svg class="diagram-svg" viewBox="0 0 ${Math.max(820, maxX)} ${Math.max(190, maxY)}">
          <defs>
            <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 0 1 L 10 5 L 0 9 z" fill="rgba(148,163,184,0.7)"></path>
            </marker>
          </defs>
          ${edgesSvg}
          ${nodesSvg}
        </svg>
      `;
    }

    function drawDiagram() {
      const sel = diag.nodes.find(n => n.id === selectedId) || diag.nodes[0];
      const box = container.querySelector("#diagBox");
      box.innerHTML = `
        <div class="diagram-wrap">${buildSvg()}</div>
        <div class="diag-inspector">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">
            <strong style="font-size:15px;color:var(--accent)">📌 ${esc(sel.label)}</strong>
            <code>${esc(sel.detail.files)}</code>
          </div>
          <p style="margin:8px 0 6px;font-size:13.5px"><strong>核心职责：</strong>${esc(sel.detail.role)}</p>
          <p style="margin:0;font-size:13.5px;color:var(--amber)"><strong>🔥 面试高频追问点：</strong>${esc(sel.detail.interviewPoint)}</p>
        </div>
      `;
      box.querySelectorAll(".diag-node").forEach(el => {
        el.addEventListener("click", () => { selectedId = el.dataset.node; drawDiagram(); });
      });
    }

    container.innerHTML = `
      <div class="card">
        <h2>🗺️ ${esc(diag.title)}</h2>
        <div id="diagBox"></div>
      </div>
      <div class="card">
        <h2>📘 本章核心机制精讲</h2>
        ${ch.coreConcepts.map((c, i) => `
          <div style="padding:${i === 0 ? "0 0 14px" : "14px 0"};border-bottom:${i === ch.coreConcepts.length - 1 ? "none" : "1px solid var(--border)"}">
            <h3 style="margin-top:0;color:var(--accent)">${i + 1}. ${esc(c.title)}</h3>
            <div style="font-size:14px;color:var(--text-soft)">${c.body}</div>
          </div>
        `).join("")}
      </div>
    `;
    drawDiagram();
  }

  function renderCodeTab(container, ch) {
    container.innerHTML = ch.codeWalkthroughs.map(cw => `
      <div class="code-card">
        <div class="code-header">
          <div>
            <strong>${esc(cw.title)}</strong>
          </div>
          <span class="code-path">${esc(cw.file)} · ${esc(cw.lines)}</span>
        </div>
        <pre class="code-pre"><code>${esc(cw.code)}</code></pre>
        <div class="code-notes">
          <strong style="color:var(--green)">💡 面试官最爱抠的源码细节：</strong>
          <ul>${cw.notes.map(n => `<li>${n}</li>`).join("")}</ul>
        </div>
      </div>
    `).join("");
  }

  function renderLabTab(container, ch) {
    const mount = window.TUTORIAL_SIMULATORS && window.TUTORIAL_SIMULATORS[ch.simulatorId];
    if (mount) mount(container);
    else container.innerHTML = `<div class="card">暂无模拟器</div>`;
  }

  function renderQATab(container, ch, focusQaId) {
    container.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;flex-wrap:wrap;gap:8px">
        <span style="font-size:13.5px;color:var(--text-muted)">点击问题展开标准高分回答、源码佐证与面试官二连追问，可随时标记掌握度。</span>
        <button class="ghost-btn" id="toggleAllQa" style="flex:0 0 auto">全部展开 / 收起</button>
      </div>
      <div id="qaList">
        ${ch.qas.map((qa, i) => {
          const st = state.qaStatus[qa.id] || "";
          const open = focusQaId ? qa.id === focusQaId : i === 0;
          return `
            <article class="qa-card ${st === "mastered" ? "mastered" : ""}" id="card-${qa.id}">
              <div class="qa-head" data-toggle-qa="${qa.id}">
                <div>
                  <div class="qa-badges">
                    <span class="tag ${qa.level.includes("超级") || qa.level.includes("必问") ? "red" : qa.level.includes("压轴") || qa.level.includes("高分") ? "amber" : "cyan"}">${esc(qa.level)}</span>
                    ${st === "mastered" ? '<span class="tag green">✓ 已掌握</span>' : st === "review" ? '<span class="tag amber">⚑ 需再复习</span>' : ""}
                  </div>
                  <div class="qa-q">Q${i + 1}: ${esc(qa.question)}</div>
                </div>
                <span style="font-size:18px;color:var(--text-muted)" data-chevron="${qa.id}">${open ? "▾" : "▸"}</span>
              </div>
              <div class="qa-body ${open ? "" : "hidden"}" data-body="${qa.id}">
                <div class="qa-section-title">✅ 高分结构化回答</div>
                <div style="font-size:14px;display:grid;gap:7px">
                  ${qa.answer.map(p => `<div>${p}</div>`).join("")}
                </div>
                <div class="qa-section-title">📂 源码硬核佐证</div>
                <div><code>${esc(qa.evidence)}</code></div>
                ${qa.followups && qa.followups.length ? `
                  <div class="qa-followup">
                    <div style="font-weight:700;color:var(--amber);margin-bottom:6px">⚡ 面试官连环深挖追问</div>
                    ${qa.followups.map(f => `<div style="margin-bottom:8px">${f}</div>`).join("")}
                  </div>
                ` : ""}
                <div class="qa-actions">
                  <button class="status-btn ${st === "mastered" ? "active-mastered" : ""}" data-mark="${qa.id}" data-val="mastered">✓ 标记已掌握</button>
                  <button class="status-btn ${st === "review" ? "active-review" : ""}" data-mark="${qa.id}" data-val="review">⚑ 标为需复习</button>
                </div>
              </div>
            </article>
          `;
        }).join("")}
      </div>
    `;

    let allExpanded = false;
    container.querySelector("#toggleAllQa").addEventListener("click", () => {
      allExpanded = !allExpanded;
      container.querySelectorAll("[data-body]").forEach(el => el.classList.toggle("hidden", !allExpanded));
      container.querySelectorAll("[data-chevron]").forEach(el => el.textContent = allExpanded ? "▾" : "▸");
    });

    container.querySelectorAll("[data-toggle-qa]").forEach(head => {
      head.addEventListener("click", () => {
        const id = head.dataset.toggleQa;
        const body = container.querySelector(`[data-body="${id}"]`);
        const chev = container.querySelector(`[data-chevron="${id}"]`);
        const hidden = body.classList.toggle("hidden");
        chev.textContent = hidden ? "▸" : "▾";
      });
    });

    container.querySelectorAll("[data-mark]").forEach(btn => {
      btn.addEventListener("click", () => {
        const id = btn.dataset.mark, val = btn.dataset.val;
        state.qaStatus[id] = state.qaStatus[id] === val ? "" : val;
        saveState();
        updateProgressUI();
        renderChapter(ch.id, id);
      });
    });

    if (focusQaId) {
      const target = document.getElementById(`card-${focusQaId}`);
      if (target) setTimeout(() => target.scrollIntoView({ behavior: "smooth", block: "center" }), 60);
    }
  }

  function renderQuizTab(container, ch) {
    const quizzes = ch.quiz || [];
    container.innerHTML = `
      <div class="card">
        <h2>📝 本章随堂自测</h2>
        ${quizzes.map((qz, qi) => {
          const key = `${ch.id}-${qi}`;
          const chosen = state.quizAnswers[key];
          const answered = chosen !== undefined;
          return `
            <div class="quiz-card">
              <div style="font-weight:700;font-size:15px">题 ${qi + 1}：${esc(qz.q)}</div>
              <div>
                ${qz.options.map((opt, oi) => {
                  let cls = "";
                  if (answered) {
                    if (oi === qz.answer) cls = "correct";
                    else if (oi === chosen) cls = "wrong";
                  }
                  return `<button class="quiz-option ${cls}" data-qkey="${key}" data-oi="${oi}">${String.fromCharCode(65 + oi)}. ${esc(opt)}</button>`;
                }).join("")}
              </div>
              ${answered ? `<div class="quiz-explain"><strong>${chosen === qz.answer ? "✅ 回答正确！" : "❌ 再看看源码细节："}</strong> ${esc(qz.explain)}</div>` : ""}
            </div>
          `;
        }).join("")}
      </div>

      <div class="card">
        <h2>📓 我的本章面试笔记（自动保存至浏览器本地）</h2>
        <textarea class="note-area" id="chNoteArea" placeholder="写下你想重点背诵的话术、容易卡壳的点，或准备延伸讲的经历...">${esc(state.notes[ch.id] || "")}</textarea>
      </div>
    `;

    container.querySelectorAll("[data-qkey]").forEach(btn => {
      btn.addEventListener("click", () => {
        state.quizAnswers[btn.dataset.qkey] = Number(btn.dataset.oi);
        saveState();
        updateProgressUI();
        renderQuizTab(container, ch);
      });
    });

    container.querySelector("#chNoteArea").addEventListener("input", e => {
      state.notes[ch.id] = e.target.value;
      saveState();
    });
  }

  /* ==================== MOCK INTERVIEW MODE ==================== */
  function buildMockQueue(filter) {
    let pool = allQAs();
    if (filter === "unmastered") pool = pool.filter(q => state.qaStatus[q.id] !== "mastered");
    else if (filter === "review") pool = pool.filter(q => state.qaStatus[q.id] === "review");
    else if (filter === "hard") pool = pool.filter(q => q.level.includes("压轴") || q.level.includes("超级") || q.level.includes("必问"));
    if (!pool.length) pool = allQAs();
    // Fisher-Yates shuffle
    for (let i = pool.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [pool[i], pool[j]] = [pool[j], pool[i]];
    }
    return pool;
  }

  function renderMockView() {
    document.getElementById("breadcrumb").textContent = "模拟面试抽卡模式 / 实战限时自测";
    document.getElementById("chapterMasteryChip").textContent = "限时思考 · 翻转核对要点";

    if (!mockQueue.length) {
      mockQueue = buildMockQueue(state.mockFilter);
      mockIndex = 0;
      mockRevealed = false;
    }
    const card = mockQueue[mockIndex % mockQueue.length];
    stopMockTimer();
    mockSeconds = 0;

    const root = document.getElementById("contentRoot");
    root.innerHTML = `
      <section class="hero">
        <div class="hero-meta">
          <span class="tag cyan">⚡ 模拟面试模式</span>
          <span class="tag indigo">题目 ${mockIndex + 1} / ${mockQueue.length}</span>
          <span class="timer-pill" id="mockTimerPill">⏱ 00:00</span>
        </div>
        <h1>面试官随机提问 · 先口述再翻转核对</h1>
        <div class="sim-controls" style="margin:12px 0 0">
          ${[
            ["all", "全部题库"],
            ["unmastered", "只抽未掌握"],
            ["review", "只抽需复习"],
            ["hard", "只抽必问/压轴"]
          ].map(([k, lbl]) => `<button class="status-btn ${state.mockFilter === k ? "active-mastered" : ""}" data-mfilter="${k}">${lbl}</button>`).join("")}
          <button class="ghost-btn" id="reshuffleBtn" style="flex:0 0 auto">🔀 重新洗牌</button>
        </div>
      </section>

      <div class="flashcard">
        <div class="qa-badges" style="margin-bottom:10px">
          <span class="tag cyan">第 ${card.chapterNum} 章 · ${esc(card.chapterTitle)}</span>
          <span class="tag red">${esc(card.level)}</span>
          ${state.qaStatus[card.id] === "mastered" ? '<span class="tag green">✓ 已掌握</span>' : ""}
        </div>
        <h2 style="margin:0 0 18px;font-size:21px;line-height:1.45">${esc(card.question)}</h2>

        ${!mockRevealed ? `
          <div style="padding:26px;text-align:center;border:1px dashed var(--border-strong);border-radius:10px;background:var(--bg-elev)">
            <p style="color:var(--text-muted);margin:0 0 14px">试着用 60~90 秒口述你的回答（结论先行 → 架构/源码细节 → 实测数据/边界条件）</p>
            <button class="primary-btn" id="revealBtn">👁️ 翻转查看高分参考答案与追问</button>
          </div>
        ` : `
          <div style="border-top:1px solid var(--border);padding-top:16px">
            <div class="qa-section-title">✅ 高分结构化回答</div>
            <div style="font-size:14.5px;display:grid;gap:8px">${card.answer.map(p => `<div>${p}</div>`).join("")}</div>
            <div class="qa-section-title">📂 源码佐证</div>
            <div><code>${esc(card.evidence)}</code></div>
            ${card.followups && card.followups.length ? `
              <div class="qa-followup">
                <div style="font-weight:700;color:var(--amber);margin-bottom:6px">⚡ 面试官可能继续追问</div>
                ${card.followups.map(f => `<div style="margin-bottom:8px">${f}</div>`).join("")}
              </div>
            ` : ""}
            <div class="qa-actions">
              <button class="primary-btn" id="mockGood">✓ 答得不错（标为已掌握 &amp; 下一题）</button>
              <button class="status-btn active-review" id="mockAgain">⚑ 卡壳了（标为需复习 &amp; 下一题）</button>
              <button class="ghost-btn" id="mockGotoCh" style="flex:0 0 auto">跳到原章节精读 →</button>
            </div>
          </div>
        `}
      </div>
    `;

    mockTimer = setInterval(() => {
      mockSeconds++;
      const el = document.getElementById("mockTimerPill");
      if (el) {
        const m = String(Math.floor(mockSeconds / 60)).padStart(2, "0");
        const s = String(mockSeconds % 60).padStart(2, "0");
        el.textContent = `⏱ ${m}:${s}`;
      }
    }, 1000);

    root.querySelectorAll("[data-mfilter]").forEach(btn => {
      btn.addEventListener("click", () => {
        state.mockFilter = btn.dataset.mfilter;
        saveState();
        mockQueue = buildMockQueue(state.mockFilter);
        mockIndex = 0;
        mockRevealed = false;
        renderMockView();
      });
    });

    root.querySelector("#reshuffleBtn").addEventListener("click", () => {
      mockQueue = buildMockQueue(state.mockFilter);
      mockIndex = 0;
      mockRevealed = false;
      renderMockView();
    });

    const rev = root.querySelector("#revealBtn");
    if (rev) rev.addEventListener("click", () => { mockRevealed = true; renderMockView(); });

    const good = root.querySelector("#mockGood");
    if (good) good.addEventListener("click", () => {
      state.qaStatus[card.id] = "mastered";
      saveState(); updateProgressUI();
      mockIndex = (mockIndex + 1) % mockQueue.length;
      mockRevealed = false;
      renderMockView();
    });

    const again = root.querySelector("#mockAgain");
    if (again) again.addEventListener("click", () => {
      state.qaStatus[card.id] = "review";
      saveState(); updateProgressUI();
      mockIndex = (mockIndex + 1) % mockQueue.length;
      mockRevealed = false;
      renderMockView();
    });

    const goto = root.querySelector("#mockGotoCh");
    if (goto) goto.addEventListener("click", () => navigate(`chapter:${card.chapterId}`, { tab: "qa", focusQaId: card.id }));
  }

  /* ==================== CHEATSHEET VIEW ==================== */
  function renderCheatsheet() {
    document.getElementById("breadcrumb").textContent = "高频数字 & 面试避坑速查表";
    document.getElementById("chapterMasteryChip").textContent = "考前 5 分钟速览";
    const root = document.getElementById("contentRoot");
    root.innerHTML = `
      <section class="hero">
        <div class="hero-meta"><span class="tag amber">考前 5 分钟速记</span><span class="tag green">100% 源自仓库实测</span></div>
        <h1>高频关键数字、退出码与面试避坑速查表</h1>
        <p>面试中随口报出精确数字、源码文件名和反直觉工程细节，最容易瞬间拉高技术信任度。</p>
      </section>

      <div class="card">
        <h2>📈 必须记住的 8 组硬核实测数字</h2>
        <table class="data-table">
          <thead><tr><th>指标项</th><th>实测数据</th><th>面试怎么用这句话加分</th></tr></thead>
          <tbody>
            <tr><td>SWE-bench 50 题配对总成绩</td><td><strong>21/50 (42.0%) Raw · 22/50 (44.0%) Flt</strong></td><td>同预算反超 <code>pi 1.5.2</code> (19/50 · 20/50) <strong>+4.0 pp</strong>，五仓全部追平或领先，总费用仅 <strong>$1.70</strong></td></tr>
            <tr><td>SWE-bench 50 题 KV Cache 命中率</td><td><strong>96.62%</strong>（反超 pi 的 95.85%）</td><td>证明 Pinned-Prefix + 65% 水位 + <code>balanced</code> 压缩有效</td></tr>
            <tr><td>28 题纵向演进 &amp; 10 题单变量消融</td><td><strong>10/28 → 15/28 (53.6%)</strong> · <strong>2/10 → 6/10</strong></td><td><code>read_file</code> 200行 + <code>workspace_diff</code> + <code>balanced</code>（Miss -23.7%）闭环实证</td></tr>
            <tr><td>8 题思考模式消融解决率</td><td><strong>5/8 (62.5%)</strong>，0 故障</td><td>对比 <code>pi</code> 2/8 (25%) 与关思考 3/8，证明结构化工具在推理模型下的高增益</td></tr>
            <tr><td><code>search</code> 参数归一化前后对比</td><td>28 题 <strong>13 次</strong> → 50 题 <strong>仅 1 次</strong></td><td>引出轨迹归因发现痛点并落地 <code>_normalize_search_arguments</code> 的数据闭环</td></tr>
            <tr><td>Windows Docker 集成验收</td><td><strong>52 passed, 0 failed</strong>，残留=0</td><td>真容器执行、持久 Shell、<code>workspace_diff</code>、子代理克隆卷清理与抖动重试全部验证通过</td></tr>
            <tr><td>local10 首次作答成绩</td><td><strong>10/10 (20/20 测试)</strong>，约 <strong>¥0.0381</strong></td><td>配合 30 项原始/参考/空候选对照证明评分器无假阳性</td></tr>
            <tr><td>系统核心阈值常量</td><td>读页 <strong>200行/16KiB</strong> · 命令 <strong>1+3KiB</strong> · 压缩 <strong>65%</strong> · StopHook <strong>≤2次</strong></td><td>展示你对代码每一行边界常量的把控</td></tr>
          </tbody>
        </table>
      </div>

      <div class="card">
        <h2>⚠️ 面试最容易被挖坑的 8 个反直觉工程细节</h2>
        <table class="data-table">
          <thead><tr><th>面试官陷阱问题</th><th>满分反转回答（本仓库真实实现）</th></tr></thead>
          <tbody>
            <tr><td>“为什么不直接每轮把老工具输出替换成摘要？”</td><td>每轮改中间历史会破坏字节前缀，导致 KV Cache 全量失效！必须只在压缩边界做 Observation Masking 并重新 Pin 前缀。</td></tr>
            <tr><td>“为什么 <code>balanced</code> 截断命令输出用 1 KiB 头 + 3 KiB 尾而不是对半？”</td><td>pytest/unittest 真正的 AssertionError、最内层 Traceback 和汇总永远在尾部，尾偏截断既省 4 倍 Token 又保住诊断信息，且落盘 <code>read_stdout_preview</code> 支持按需回读。</td></tr>
            <tr><td>“排除 <code>.git</code> 后模型怎么知道自己改了哪些文件？”</td><td>新增只读 <code>workspace_diff</code>：容器内联 Worker 对比控制面传入的基线 <code>(size, sha256)</code> 仅回传变更文件字节，控制面用本地冻结快照算 unified diff，零 <code>.git</code> 暴露且零镜像重打。</td></tr>
            <tr><td>“为什么 edit_file 不直接用模糊匹配（比如 80% 相似度）？”</td><td>模糊猜测极易改错相似代码段；我们用 L1 精确 → L2 去行尾空白 → L3 多行（&gt;=2行、无Tab）统一缩进平移，且每层强制全局唯一，命中 ≥2 处立刻 <code>EDIT_TEXT_AMBIGUOUS</code>。</td></tr>
            <tr><td>“并发 Docker 抖动超时了能直接自动重试吗？”</td><td><strong>只能重试纯只读操作！</strong> 我们只在未取消时对 <code>_inspect</code> 和命令前 <code>before</code> 校验做 1 次重试；<code>after</code> 阶段与写命令超时绝不重试，必须标 <code>RECOVERY_REQUIRED</code> 防止副作用重放。</td></tr>
            <tr><td>“持久 Bash 容器里怎么防恶意代码连上控制 Socket？”</td><td>PID 1 用 <code>SO_PEERCRED</code> 取内核 PID，用 <code>.rsplit(')',1)</code> 解析 <code>/proc/{pid}/stat</code> 核对 <code>PPID == 0</code>（仅宿主机 <code>docker exec</code> 满足），客户端反验服务端 <code>PID == 1</code>。</td></tr>
            <tr><td>“Anthropic 的 input_tokens 直接拿来算总输入对吗？”</td><td>错！Anthropic 的 <code>input_tokens</code> 不含缓存读写，必须加总 <code>input_tokens + cache_read + cache_creation</code> 才与 OpenAI <code>prompt_tokens</code> 对齐。</td></tr>
            <tr><td>“50 题你们比 pi 多花了 Token，是不是说明架构太重？”</td><td>主动拆解 trade-off：8 个强类型工具 + 充分验证（均 37.2 vs 32.3 轮）带来更高 Token，但 96.62% KV 命中让单题仅 $0.034，换取了 +4.0 pp 解决率、更高补丁洁净度与强安全边界。</td></tr>
          </tbody>
        </table>
      </div>

      <div class="card">
        <h2>🔢 CLI 退出码契约速查</h2>
        <div class="grid-3">
          <div class="kpi-card"><div class="kpi-val" style="color:var(--green)">0</div><div class="kpi-label">COMPLETED 正常完成</div></div>
          <div class="kpi-card"><div class="kpi-val" style="color:var(--amber)">2 / 4</div><div class="kpi-label">2=参数错误 · 4=预检/环境受阻</div></div>
          <div class="kpi-card"><div class="kpi-val" style="color:var(--indigo)">5</div><div class="kpi-label">BUDGET_EXCEEDED 预算耗尽</div></div>
          <div class="kpi-card"><div class="kpi-val" style="color:var(--red)">6</div><div class="kpi-label">待协调 / RECOVERY_REQUIRED / CANCEL_PENDING</div></div>
          <div class="kpi-card"><div class="kpi-val" style="color:var(--red)">7</div><div class="kpi-label">模型协议失败或准备失败</div></div>
          <div class="kpi-card"><div class="kpi-val" style="color:var(--text-muted)">130</div><div class="kpi-label">已确认 CANCELLED</div></div>
        </div>
      </div>
    `;
  }

  /* ==================== GLOBAL SEARCH ==================== */
  function setupSearch() {
    const input = document.getElementById("globalSearch");
    const box = document.getElementById("searchResults");

    input.addEventListener("input", () => {
      const q = input.value.trim().toLowerCase();
      if (!q) { box.classList.add("hidden"); box.innerHTML = ""; return; }
      const hits = [];
      for (const ch of chapters) {
        if ((ch.title + ch.summary + ch.pitch).toLowerCase().includes(q)) {
          hits.push({ tag: `第 ${ch.num} 章`, title: ch.title, action: () => navigate(`chapter:${ch.id}`, { tab: "arch" }) });
        }
        for (const qa of ch.qas) {
          const hay = (qa.question + " " + qa.answer.join(" ") + " " + qa.evidence).toLowerCase();
          if (hay.includes(q)) {
            hits.push({ tag: `面试题 · 第 ${ch.num} 章`, title: qa.question, action: () => navigate(`chapter:${ch.id}`, { tab: "qa", focusQaId: qa.id }) });
          }
        }
      }
      if (!hits.length) {
        box.innerHTML = `<div class="search-hit" style="color:var(--text-muted)">未找到匹配 “${esc(q)}” 的考点</div>`;
      } else {
        box.innerHTML = hits.slice(0, 12).map((h, i) => `
          <div class="search-hit" data-hit="${i}">
            <div class="search-hit-tag">${esc(h.tag)}</div>
            <div class="search-hit-title">${esc(h.title)}</div>
          </div>
        `).join("");
        box.querySelectorAll("[data-hit]").forEach(el => {
          el.addEventListener("click", () => {
            hits[Number(el.dataset.hit)].action();
            box.classList.add("hidden");
            input.value = "";
          });
        });
      }
      box.classList.remove("hidden");
    });

    document.addEventListener("click", e => {
      if (!e.target.closest(".search-box")) box.classList.add("hidden");
    });
  }

  /* ==================== BOOTSTRAP ==================== */
  function init() {
    applyTheme();
    updateProgressUI();
    setupSearch();

    document.querySelectorAll(".sidebar .nav-section:first-of-type .nav-item").forEach(btn => {
      btn.addEventListener("click", () => navigate(btn.dataset.view));
    });

    document.getElementById("jumpMockBtn").addEventListener("click", () => navigate("mock"));
    document.getElementById("menuToggle").addEventListener("click", () => {
      document.getElementById("sidebar").classList.toggle("open");
    });

    document.getElementById("themeToggle").addEventListener("click", () => {
      state.theme = state.theme === "dark" ? "light" : "dark";
      saveState();
      applyTheme();
    });

    document.getElementById("resetProgressBtn").addEventListener("click", () => {
      if (confirm("确定重置所有已掌握面试题、自测分数和本地笔记吗？")) {
        state = { ...defaultState, theme: state.theme };
        saveState();
        updateProgressUI();
        navigate("overview");
      }
    });

    navigate(state.view || "overview");
  }

  document.addEventListener("DOMContentLoaded", init);
})();
