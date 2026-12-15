'use strict';

const $ = selector => document.querySelector(selector);
const format = new Intl.NumberFormat('zh-CN');
const drafts = new Map();
const signatures = new Map();
let state = null;
let tab = 'chat';
let followChat = true;
let patchRead = null;
let confirmation = null;
let working = false;
let attached = false;
let pendingInstruction = null;

function el(tag, cls = '', text = '') {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== '') node.textContent = text;
  return node;
}

function button(label, cls, click) {
  const node = el('button', cls, label);
  node.type = 'button';
  node.addEventListener('click', click);
  return node;
}

function message(node, text) {
  node.textContent = text || '';
  node.hidden = !text;
}

function changed(key, value) {
  const stamp = JSON.stringify(value);
  if (signatures.get(key) === stamp) return false;
  signatures.set(key, stamp);
  return true;
}

// Interpret a small set of text formatting tokens. No HTML, URLs or executable markup.
function inline(node, source) {
  let end = 0;
  for (const match of source.matchAll(/(\x60[^\x60\n]{1,2048}\x60|\*\*[^*\n]{1,2048}\*\*)/g)) {
    node.append(source.slice(end,match.index));
    const bold = match[0].startsWith('**');
    const n = bold ? 2 : 1;
    node.append(el(bold ? 'strong' : 'code','',match[0].slice(n,-n)));
    end = match.index + match[0].length;
  }
  node.append(source.slice(end));
}

function markdown(source) {
  const fragment = document.createDocumentFragment();
  let paragraph = [], code = null, list = null;
  function flush() {
    if (paragraph.length) {
      const p = el('p'); inline(p,paragraph.join('\n')); fragment.append(p);
      paragraph = [];
    }
  }
  for (const line of source.split(/\r?\n/)) {
    if (/^\s{0,3}\x60{3,}/.test(line)) {
      flush(); list = null;
      if (code === null) code = [];
      else { fragment.append(el('pre','',code.join('\n'))); code = null; }
      continue;
    }
    if (code !== null) { code.push(line); continue; }
    const heading = line.match(/^(#{1,6})\s+(.+)/);
    const item = line.match(/^\s*(?:(\d+)[.)]|[-*])\s+(.+)/);
    if (heading) {
      flush(); list = null;
      const h = el('h' + Math.min(heading[1].length + 2,6)); inline(h,heading[2]); fragment.append(h);
    } else if (item) {
      flush();
      const tag = item[1] ? 'ol' : 'ul';
      if (!list || list.localName !== tag) {
        list = el(tag);
        if (tag === 'ol') list.start = Number(item[1]);
        fragment.append(list);
      }
      const li = el('li'); inline(li,item[2]); list.append(li);
    } else if (!line.trim()) { flush(); list = null; }
    else { list = null; paragraph.push(line); }
  }
  flush();
  if (code !== null) fragment.append(el('pre','',code.join('\n')));
  return fragment;
}

function pane(name) {
  $('.app-frame').dataset.pane = name;
  document.querySelectorAll('button[data-pane]').forEach(b => b.setAttribute('aria-pressed', b.dataset.pane === name));
}

const narrowScreen = matchMedia('(max-width:900px)');
const panels = {compactSidebar:false, hideTrace:false};
let savingPanels = Promise.resolve();

function renderPanels() {
  document.body.classList.toggle('compact-sidebar',panels.compactSidebar);
  document.body.classList.toggle('trace-hidden',panels.hideTrace);
  for (const [id,hidden,name,shortcut] of [
    ['#sidebar-toggle',panels.compactSidebar,'侧栏','Ctrl+B'],
    ['#trace-toggle',panels.hideTrace,'执行轨迹','Ctrl+Shift+L'],
  ]) {
    const control = $(id);
    const label = (hidden ? '展开' : '收起') + name;
    control.setAttribute('aria-expanded',String(!hidden));
    control.setAttribute('aria-label',label);
    control.title = label + ' (' + shortcut + ')';
  }
}

function togglePanel(key) {
  const side = key === 'compactSidebar';
  if (narrowScreen.matches) {
    const target = side ? 'side' : 'trace';
    pane($('.app-frame').dataset.pane === target ? 'center' : target);
    return;
  }
  if (!state) return;
  const value = !panels[key];
  if (side && value) searchHistory(false);
  panels[key] = value;
  renderPanels();
  // Persist clicks in order without blocking the composer or ongoing tool calls.
  savingPanels = savingPanels.then(() => request('set_panel',{key,value})).catch(error => {
    message($('#problem'),'布局仅在当前窗口生效。' + error.message);
  });
}

function searchHistory(open) {
  if (open) {
    if (narrowScreen.matches) pane('side');
    else if (panels.compactSidebar) togglePanel('compactSidebar');
  }
  $('#history-search').hidden = !open;
  $('#find-session').setAttribute('aria-expanded',String(open));
  const input = $('#search-input');
  if (open) { input.focus(); input.select(); }
  else if (input.value) { input.value = ''; renderHistory(); }
}

async function request(name, payload = {}) {
  const result = await window.pywebview.api.action(name, payload);
  if (!result?.ok) throw Error(result?.error || '操作未完成，请重试。');
  return result;
}

async function refresh() {
  const next = await window.pywebview.api.state(state?.revision ?? -1);
  if (!next || next.unchanged || (state && next.revision < state.revision)) return;
  const previous = state;
  state = next;
  if (!previous) {
    Object.assign(panels,state.layout);
    renderPanels();
  }
  if (!previous || previous.sessionId !== state.sessionId) {
    tab = 'chat';
    followChat = true;
    if (!previous?.control || previous.control.id !== state.control?.id) {
      $('#message').value = drafts.get(state.sessionId ?? '') || '';
    }
    $('#view').scrollTop = 0;
    signatures.clear();
  }
  if (previous?.runId !== state.runId ||
      (patchRead?.hash && state.patch?.hash && state.patch.hash !== patchRead.hash)) patchRead = null;
  if (next.dependency && previous?.dependency?.request !== next.dependency.request) selectTab('chat');
  render();
}

async function mutate(name, payload = {}, after) {
  if (working) return false;
  working = true;
  message($('#problem'),'');
  controls();
  try {
    await request(name,payload);
    await refresh();
    if (after) after();
    return true;
  } catch (error) { message($('#problem'),String(error.message || error)); return false; }
  finally { working = false; controls(); }
}

function controls() {
  const busy = !state || state.busy || working;
  const steering = !!state?.control?.canSteer;
  $('#send').disabled = working || (busy && !steering) || !$('#message').value.trim();
  const sendLabel = steering ? '补充指令' : '发送';
  $('#send').setAttribute('aria-label',sendLabel);
  $('#send').title = sendLabel + ' (Enter)';
  $('label[for="message"]').textContent = steering ? '补充当前任务' : '继续对话';
  $('#message').placeholder = steering ? '补充要求，下一轮生效…' :
    state?.project ? (state.sessionId ? '继续对话' : '输入任务') + '，输入 $ 选择技能…' : '输入任务，或提出问题…';
  $('#stop').hidden = !state?.control;
  $('#stop').disabled = working || !!state?.control?.stopping;
  $('#stop').textContent = state?.control?.stopping ? '正在停止…' : '停止运行';
  $('#project').disabled = busy || !!state?.sessionId;
  $('#project').title = state?.sessionId ? '新建对话后可选择其他项目' : '选择本地项目目录';
  $('#new').disabled = busy;
  $('#trash-open').disabled = busy;
  $('#turn').disabled = busy;
  $('#environment-open').disabled = $('#environment-notice').disabled = busy || !state?.project;
  $('#environment-open').title = state?.project ? '项目环境' : '请先选择项目目录';
  $('#experience-open').disabled = !state;
  projectSkills.sync();
  $('#settings-open').disabled = busy;
  $('#mode-open').disabled = busy;
  $('#model-open').disabled = busy;
  if ($('#choose-folder')) $('#choose-folder').disabled = $('#project').disabled;
  document.querySelectorAll('.session,#delete,#reexport,#apply').forEach(b => { b.disabled = busy; });
}

function selectTab(name) {
  tab = name;
  if (name === 'chat') followChat = true;
  document.querySelectorAll('button[data-tab]').forEach(b => b.setAttribute('aria-pressed',b.dataset.tab === name));
  signatures.delete('view');
  renderView(true);
  pane('center');
  if (name === 'result' && state?.acceptance) {
    request('refresh_result',{id:state.runId}).then(refresh).catch(error => message($('#problem'),error.message));
  }
}

function fileRows(patch) {
  const fragment = document.createDocumentFragment();
  for (const file of patch.files) {
    const row = el('div','file');
    const operation = {create:'新增',update:'修改',delete:'删除'}[file.operation] || file.operation;
    row.append(el('span','op',operation), el('code','',file.path), el('small','',format.format(file.size)+' B'));
    fragment.append(row);
  }
  return fragment;
}

function chat() {
  const content = document.createDocumentFragment();
  for (const [index,msg] of state.messages.entries()) {
    const user = msg.role === 'user';
    const entry = el('article',user ? 'user-message' : 'answer');
    const head = el('div',user ? 'row' : 'by');
    if (!user) {
      const mark = el('img','mark small-mark'); mark.src='agent.svg'; mark.alt=''; head.append(mark);
    }
    head.append(el('strong','',user ? '你' : 'Coding Agent'));
    if (!user && state.live && index === state.messages.length - 1) {
      const status = el('small');
      status.id = 'live-status';
      status.setAttribute('role','status');
      head.append(status);
      const body = el('div','live-text');
      body.id = 'live-text';
      entry.append(head,body);
    } else {
      if (msg.status) head.append(el('small','',msg.status));
      if (msg.origin) {
        head.append(button('记住这条','remember',() => {
          const selection = window.getSelection();
          const excerpt = selection && entry.contains(selection.anchorNode) && entry.contains(selection.focusNode)
            ? selection.toString().trim() : '';
          openRuleDialog(msg, excerpt);
        }));
      }
      entry.append(head,user ? el('p','',msg.text) : markdown(msg.text || '…'));
    }
    content.append(entry);
  }
  if (!state.messages.length) {
    const welcome = el('section','welcome');
    const mark = el('img','mark'); mark.src='agent.svg'; mark.alt='';
    welcome.append(mark,el('h2','',state.project ? '今天想做什么？' : '从一个项目开始'));
    if (state.project) {
      const tasks = el('div','starters');
      for (const [label,prompt] of [
        ['了解项目','帮我梳理项目结构，说明主要入口和运行方式。'],
        ['排查问题','帮我排查以下问题，先定位原因再给出修复建议。\n'],
        ['检查改动','检查当前项目中的改动，指出可能的回归和缺少的测试。'],
      ]) {
        tasks.append(button(label,'',() => {
          const input = $('#message');
          input.setRangeText(prompt,input.selectionStart,input.selectionEnd,'end');
          input.dispatchEvent(new Event('input'));
          input.focus();
        }));
      }
      welcome.append(tasks);
    } else {
      const pick = button('选择项目目录','send',() => $('#project').click());
      pick.id = 'choose-folder';
      welcome.append(pick);
    }
    content.append(welcome);
  }
  if (state.visuals?.length) {
    const frames=state.visuals;
    const preview=button('查看画面','visual-open',()=>showVisual(frames.length-1));
    preview.append(el('small','',frames.length+' 张   ›'));
    content.append(preview);
  }
  if (state.dependency) {
    const {name, check, request, kind, manager, files, packages, warning} = state.dependency;
    const id = state.runId;
    const card = el('article','patch-card');
    const localImage = kind === 'environment' && manager === 'image';
    if (kind === 'environment') {
      const title = localImage ? '确认使用本机镜像' : '确认构建项目环境';
      card.append(el('strong','',name ? title+' · '+name : title));
      if (check) card.append(el('p','',check));
      if (files?.length) card.append(el('p','muted','环境文件 · '+files.join('、')));
      if (packages?.length) card.append(el('p','env-packages','依赖 · '+packages.join('、')));
      if (warning) card.append(el('p','',warning));
      const action = localImage
        ? '直接使用指定的本机镜像，不联网，不构建。请确认你信任该镜像。'
        : '构建器将联网安装依赖。';
      card.append(el('p','muted',action+'切换容器会重启 Shell 和后台进程，保留源码和未应用的补丁。跳过后使用基础环境继续。'));
    } else if (kind === 'explicit') {
      card.append(el('strong','','模型申请安装依赖 · '+name));
      if (packages?.length) card.append(el('p','env-packages','依赖 · '+packages.join('、')));
      card.append(el('p','','用途 · '+check),el('p','muted',
        '确认后，构建器会联网为沙箱安装依赖。切换容器会保留工作区文件，原 Shell 和后台进程需重新启动。不会安装到 Windows。'));
    } else {
      card.append(el('strong','','验证需要安装依赖'),el('p','',check),el('p','muted','安装 '+name+' 后将保留当前工作区并继续。之后的任务可复用此镜像。'));
    }
    const actions = el('div','patch-actions');
    for (const [label,choice] of [['跳过','skip'],[localImage ? '使用并继续' : '安装并继续','install']]) {
      actions.append(button(label,choice === 'install' ? 'send' : '',() => mutate('dependency',{id,request,choice})));
    }
    card.append(actions); content.append(card);
  }
  if (state.exported || state.acceptance) {
    const card = el('article','patch-card');
    const title = el('div','row');
    title.append(el('strong','',state.acceptance ? '本次验收' : '变更摘要'));
    if (state.acceptance) title.append(el('small','',state.acceptance.files_label));
    else if (state.patch) title.append(el('small','',state.patch.summary));
    card.append(title);
    if (state.acceptance) {
      card.append(el('p','muted',checkSummary(state.acceptance)),
        button('查看验收结果','review',() => selectTab('result')));
    } else if (state.patch) card.append(fileRows(state.patch));
    if (state.exported) {
      const review = button('查看补丁 →','review',() => selectTab('patch')); review.id='review';
      card.append(review);
    }
    content.append(card);
  }
  return content;
}

function diffText(text) {
  const pre = el('pre');
  // Group adjacent additions/deletions. Large exports stay selectable without a DOM node per line.
  let kind = null, lines = [];
  function flush() {
    if (lines.length) pre.append(kind ? el('span',kind,lines.join('')) : document.createTextNode(lines.join('')));
    lines = [];
  }
  for (const line of text.match(/[^\n]*\n|[^\n]+$/g) || []) {
    const next = line.startsWith('+') ? 'plus' : line.startsWith('-') ? 'minus' : '';
    if (next !== kind) { flush(); kind = next; }
    lines.push(line);
  }
  flush();
  return pre;
}

async function loadPatch() {
  const id = state.runId;
  if (!id || !state.exported || patchRead?.id === id) return;
  const pending = {id, text:null, hash:null, error:''};
  patchRead = pending;
  try {
    const result = await request('load_patch',{id});
    pending.text = result.diff;
    pending.hash = result.hash;
    await refresh();
  } catch (error) { pending.error = error.message || String(error); }
  if (patchRead === pending && tab === 'patch') { signatures.delete('view'); renderView(); }
}

function patches() {
  const content = document.createDocumentFragment();
  content.append(el('h2','','文件变更'));
  const patch = state.patch;
  if (!state.exported) content.append(el('p','empty','当前提交尚无已导出的补丁。'));
  else {
    if (patch) {
      content.append(el('p','muted',patch.summary),fileRows(patch));
      if (patch.warning) content.append(el('p','patch-warning',patch.warning));
    }
    const delivery = state.acceptance?.delivery_check;
    if (delivery && ['failed','unavailable'].includes(delivery.status)) {
      content.append(el('p','patch-warning',[delivery.summary,...delivery.details].join('\n')));
    }
    if (patchRead?.error) {
      content.append(el('p','empty',patchRead.error), button('重新读取','',() => { patchRead=null; renderView(true); }));
    } else if (typeof patchRead?.text === 'string') {
      if (patchRead.text) {
        const details = el('details','diff');
        details.open = true;
        details.append(el('summary','','统一差异'),diffText(patchRead.text)); content.append(details);
      }
    } else content.append(el('p','empty','正在核验补丁…'));
  }
  const actions = el('div','patch-actions');
  if (state.canReexport) {
    const reexport = button('重新导出补丁','',() => mutate('reexport',{id:state.runId},() => {
      patchRead=null; renderView(true);
    })); reexport.id='reexport'; actions.append(reexport);
  }
  if (patch?.available && typeof patchRead?.text === 'string' && patchRead.hash === patch.hash) {
    const apply = button('应用到原项目','send',() => {
      const id = state.runId, hash = patchRead.hash;
      const note = patch.status === 'COMPLETED' ? '' : '\n此次任务未完成，请核对部分变更。';
      confirmAction('应用到原项目？',patch.project+'\n'+patch.summary+note,'确认应用',() => mutate('apply',{id,hash}));
    }); apply.id='apply'; actions.append(apply);
  }
  content.append(actions);
  if (state.exported && !patchRead) queueMicrotask(loadPatch);
  return content;
}

function checkSummary(report) {
  if (report.simulated) return '模拟运行';
  const delivery = report.delivery_check?.summary;
  const checks = report.checks.filter(c => !c.superseded);
  const passed = checks.filter(c => c.status === '通过' && !c.before_edit).length;
  const project = checks.length ? '最近一次项目检查通过 '+passed+' / '+checks.length+' 项' :
    report.grades.length ? '独立评分 '+report.grades.at(-1) : '';
  return [delivery,project].filter(Boolean).join(' · ') || '没有项目检查记录';
}

function evidenceGroup(label, populate) {
  const group = el('details','evidence-group');
  group.append(el('summary','',label));
  group.addEventListener('toggle',() => {
    if (group.open && group.childElementCount === 1) populate(group);
  });
  return group;
}

function commandEvidence(check) {
  const rid = state.runId;
  const line = el('article','evidence-check');
  const status = [check.status, check.exit_code == null ? '无退出码' : '退出码 '+check.exit_code];
  if (check.superseded) status.push('后续已重试');
  if (check.before_edit) status.push('编辑前');
  if (check.check) line.append(el('strong','',check.check));
  line.append(el('p','',status.join(' · ')), el('code','',check.command),el('small','muted','目录 '+check.cwd));
  if (check.reason) line.append(el('p','',check.reason));
  const group = evidenceGroup('查看工具记录',async target => {
    const out = el('pre','result-text','读取中…'); target.append(out);
    try { out.textContent = (await request('detail',{id:rid,key:check.tool_call_id})).text; }
    catch (error) { out.textContent = error.message; }
  });
  line.append(group);
  return line;
}

function acceptanceView() {
  const content = document.createDocumentFragment();
  const report = state.acceptance;
  if (report) {
    const section = el('section','acceptance');
    section.append(el('h2','','验收结果'),el('p','',report.files_label+' · '+checkSummary(report)));
    for (const detail of report.delivery_check?.details || []) {
      section.append(el('p','patch-warning',detail));
    }
    if (report.files.length) section.append(evidenceGroup('文件清单',group => {
      for (const [op,path] of report.files) {
        const row = el('div','file');
        row.append(el('span','op',({create:'新增',update:'修改',delete:'删除'})[op]),el('code','',path)); group.append(row);
      }
    }));
    if (state.exported) section.append(button('查看实际差异','review',() => selectTab('patch')));
    if (report.grades.length) {
      section.append(el('h3','','独立评分'));
      for (const grade of report.grades) section.append(el('p','',grade));
    }
    if (report.checks.length) {
      section.append(el('h3','','项目检查'));
      for (const check of report.checks) section.append(commandEvidence(check));
    }
    if (report.other_commands.length) section.append(evidenceGroup('其他命令（'+report.other_commands.length+'）',group => {
      for (const command of report.other_commands) group.append(commandEvidence(command));
    }));
    if (report.unverified.length || report.reported) section.append(el('h3','','未验证项'));
    for (const item of report.unverified) section.append(el('p','',item));
    if (report.reported) section.append(el('small','muted','模型在最终答复中列出'),el('p','result-text',report.reported));
    if (!report.unverified.length && !report.reported && !report.delivery_check) {
      section.append(el('p','muted','已记录的检查均已通过。其他要求尚未逐项核对。'));
    }
    section.append(evidenceGroup('对照本次用户要求',group => {
      for (const text of report.requirements) group.append(el('p','result-text',text));
    }));
    content.append(section);
  }
  if (state.runId) content.append(runAnalysis(state.runId));
  content.append(el('h2','',report ? '运行记录' : '执行结果'),el('pre','result-text',state.result || '当前提交还没有执行结果。'));
  return content;
}

function runAnalysis(id) {
  const section=el('section','run-analysis');
  const out=el('div'); out.setAttribute('aria-live','polite');
  const load=button('查看运行分析','review',async () => {
    load.disabled=true; out.textContent='正在读取本次提交…';
    try {
      const {report:r}=await request('run_report',{id});
      if (!section.isConnected || state.runId!==id) return;
      const m=r.metrics;
      const cost=r.costUsd===null ? '未记录金额' : '$'+r.costUsd+'（已计价 '+r.priced+'/'+r.requests+' 次请求）';
      out.replaceChildren(el('p','', '活动 '+m.active_seconds+' 秒 · 并行读批次 '+m.parallel_read_batches+' · 编辑成功 '+m.edit_succeeded+'/'+m.edit_calls),
        el('p','',r.cacheReceipts ? '缓存命中 '+r.cacheHit+'，未命中 '+r.cacheMiss+' tokens（'+r.cacheReceipts+'/'+r.requests+' 次请求报告缓存）' : '没有缓存用量回执'),
        el('p','','按配置价格计算：'+cost+(r.limitUsd ? ' · 上限 $'+r.limitUsd : '')),
        el('p','','编码轨迹特征（非验收结论）：'+m.attribution+(m.signals.length ? ' · '+m.signals.join('；') : '')));
      const tools=Object.entries(m.tool_counts || {});
      if (tools.length) out.append(evidenceGroup('工具调用明细',group=>{
        for (const [name,count] of tools) group.append(el('p','',name+' × '+count));
      }));
      if (r.effective) out.prepend(el('p','','本次实际配置：v'+r.effective.version+' · '+r.effective.format+' · '+r.effective.policy));
      if (r.plan) {
        const list=el('ol');
        const labels={pending:'待执行',in_progress:'进行中',completed:'已完成',blocked:'受阻'};
        for (const step of r.plan.steps) list.append(el('li','',labels[step.status]+' · '+step.title));
        out.append(el('h3','','本次提交的最新计划'),list);
        if (r.plan.explanation) out.append(el('p','',r.plan.explanation));
      }
    } catch (error) {out.textContent=error.message;}
    finally {load.disabled=false;}
  });
  const trace=button('查看脱敏 OTLP JSON','review',async () => {
    trace.disabled=true; const pre=el('pre');
    try {const v=await request('run_trace_json',{id}); pre.textContent=JSON.stringify(v.trace,null,2);}
    catch(error){pre.textContent=error.message;}
    finally {trace.disabled=false;}
    if(section.isConnected && state.runId===id) out.replaceChildren(pre);
  });
  const save=button('导出 OTLP JSON…','review',async () => {
    save.disabled=true;
    try {
      const reply=await request('save_run_trace',{id});
      if (reply.saved && section.isConnected && state.runId===id) out.textContent='轨迹 JSON 已保存。';
    } catch(error){out.textContent=error.message;}
    finally {save.disabled=false;}
  });
  section.append(load,trace,save,out); return section;
}
function renderView(force = false) {
  if (!state) return;
  const data = tab === 'chat' ? [state.messages,state.project,state.exported,state.patch,state.dependency,state.visuals,state.acceptance?.files_label,state.acceptance?.checks.length,!!state.live] :
    tab === 'patch' ? [state.exported,state.canReexport,state.patch,patchRead?.error,typeof patchRead?.text] : [state.result,state.acceptance];
  const rebuild = changed('view',[state.sessionId,state.runId,tab,data]) || force;
  const live = tab === 'chat' && state.live;
  const suggestionChanged = tab === 'chat' && changed('rule-suggestion',state.ruleSuggestion || null);
  if (!rebuild && !live && !suggestionChanged) return;
  const view = $('#view');
  const atEnd = view.scrollHeight - view.scrollTop - view.clientHeight < 12;
  const oldTop = view.scrollTop;
  if (rebuild) {
    if (tab === 'chat') view.replaceChildren(chat());
    else if (tab === 'patch') view.replaceChildren(patches());
    else view.replaceChildren(acceptanceView());
  }
  if (tab === 'chat' && (rebuild || suggestionChanged)) {
    $('#rule-suggestion')?.remove();
    if (state.ruleSuggestion) view.append(ruleSuggestionCard(state.ruleSuggestion));
  }
  if (live) {
    const tool = state.steps.find(s => s.parent === live.turn && s.status === '已开始');
    const phase = {waiting:'等待模型响应',thinking:'模型正在思考',text:'正在回复',
      tool:'正在准备调用 '+live.tool,received:'本轮输出已接收'};
    const status = tool ? '正在执行 '+tool.title : phase[live.phase];
    if ($('#live-status').textContent !== status) $('#live-status').textContent = status;
    const text = (live.clipped ? '…\n' : '') + live.text;
    if ($('#live-text').textContent !== text) $('#live-text').textContent = text;
  }
  view.scrollTop = tab === 'chat' && (atEnd || followChat) ? view.scrollHeight : force ? 0 : oldTop;
  if (tab === 'chat') followChat = false;
  controls();
}

function renderHistory() {
  const query = $('#search-input').value.trim().toLowerCase();
  if (!state || !changed('history',[state.sessions,state.sessionId,query])) return;
  const list = $('#sessions');
  const focusedId = document.activeElement?.dataset.sessionId;
  let focusedRow = null;
  const nodes = document.createDocumentFragment();
  const sessions = state.sessions.filter(s => !query ||
    [s.title,s.preview].some(text => text?.toLowerCase().includes(query)));
  $('#session-count').textContent = sessions.length || '';
  if (!sessions.length) nodes.append(el('p','empty',query ? '没有匹配的会话' : '暂无会话'));
  for (const session of sessions) {
    const row = el('div','session-row');
    const choose = button(session.title,'session',() => mutate('open',{id:session.id},() => {
      searchHistory(false);
      pane('center');
      $('#message').focus({preventScroll:true});
    }));
    choose.dataset.sessionId = session.id;
    choose.title = session.preview && session.preview !== session.title
      ? session.title + '\n' + session.preview : session.title;
    const selected = state.sessionId === session.id;
    choose.setAttribute('aria-current',selected);
    if (session.id === focusedId) focusedRow = choose;
    row.append(choose);
    if (selected) {
      const remove = button('','icon-button',() => {
        confirmAction('移入回收站？','「'+session.title+'」及其全部提交将在回收站保留 7 天。到期前可恢复，之后自动清理。','移入回收站',
          () => mutate('delete',{id:session.id}));
      });
      remove.id = 'delete'; remove.title = '移入回收站'; remove.setAttribute('aria-label',remove.title);
      remove.append($('#delete-icon').content.cloneNode(true));
      row.append(remove);
    }
    nodes.append(row);
  }
  list.replaceChildren(nodes);
  focusedRow?.focus({preventScroll:true});
  controls();
}

let traceRun = null;
let timeline = null;
let usagePanel = null;
const traceRows = new Map();

function traceDetail(step, isChild, hasChildren) {
  const group = el('details',isChild ? 'tool trace-leaf' : 'step');
  group.dataset.key = step.key;
  const header = el('summary'), title = el('span'), status = el('small','status');
  header.append(title,status); group.append(header);
  // A model turn can contain a very long context. Keep tools directly accessible beneath it.
  const disclosure = hasChildren ? el('details','tool') : group;
  if (hasChildren) {
    disclosure.append(el('summary','',isChild ? '查看详情' : '模型上下文')); group.append(disclosure);
  }
  const text = el('pre','trace-text'); disclosure.append(text);
  if (['browser','view_image'].includes(step.title)) {
    const preview=button('查看画面','visual-open',()=>showVisual(state.visuals.findIndex(f=>f.call===step.key)));
    preview.hidden=!state.visuals?.some(f=>f.call===step.key);
    group.insertBefore(preview,hasChildren?disclosure:text);
  }
  const row = {group,title,status,disclosure,text,loaded:false,generation:0};
  const id = state.runId;
  row.load = async () => {
    if (!disclosure.open || row.loaded || state.runId !== id) return;
    row.loaded = true;
    const generation = ++row.generation;
    text.textContent = '正在读取…';
    try {
      const result = await request('detail',{id,key:step.key});
      if (row.generation === generation) text.textContent = result.text || '没有附加详情。';
    } catch (error) {
      if (row.generation === generation) { text.textContent = error.message || String(error); row.loaded = false; }
    }
  };
  disclosure.addEventListener('toggle',row.load);
  row.hasChildren = hasChildren;
  return row;
}

function renderTrace() {
  const body = $('#traceBody');
  if (!changed('trace',[state.runId,state.steps,state.usage])) return;
  const newRun = traceRun !== state.runId || !timeline;
  if (newRun) {
    traceRun = state.runId;
    traceRows.clear();
    timeline = el('div','timeline'); usagePanel = el('div','context');
    const summary = el('p','run-meta'); summary.id = 'run-meta';
    body.replaceChildren(summary,el('h3','','调用明细'),timeline,usagePanel);
  }
  if (!state.runId) {
    body.replaceChildren(el('p','empty','提交任务后将在这里显示执行轨迹。'));
    timeline = null; return;
  }
  const usage = state.usage || {};
  $('#run-meta').textContent = (usage.turns ?? 0)+' 轮 · '+(usage.calls ?? 0)+' 次工具调用';
  const parentIds = new Set(state.steps.map(s => s.parent).filter(Boolean));
  const keys = new Set(state.steps.map(s => s.key));
  const lastParent = state.steps.findLast(s => !s.parent && parentIds.has(s.key));
  const firstDisplay = newRun || traceRows.size === 0;
  for (const [key,row] of traceRows) {
    if (!keys.has(key)) { row.group.remove(); traceRows.delete(key); }
  }
  for (const step of state.steps) {
    const hasChildren = parentIds.has(step.key);
    let row = traceRows.get(step.key);
    if (!row || hasChildren !== row.hasChildren) {
      const old = row;
      row = traceDetail(step,!!step.parent,hasChildren);
      traceRows.set(step.key,row);
      if (old) old.group.replaceWith(row.group);
      else (traceRows.get(step.parent)?.group || timeline).append(row.group);
      row.group.open = old?.group.open ?? (firstDisplay && step === lastParent);
    }
    const frameButton=row.group.querySelector(':scope > .visual-open');
    if (frameButton) frameButton.hidden=!state.visuals?.some(f=>f.call===step.key);
    if (row.title.textContent !== step.title) row.title.textContent = step.title;
    if (row.status.textContent !== step.status) {
      row.status.textContent = step.status;
      row.group.classList.toggle('failed', /失败|拒绝|超限|超时|异常|未完成/.test(step.status));
      row.loaded = false; row.load();
    }
  }
  if (newRun || changed('usage',usage)) {
    usagePanel.replaceChildren(el('h3','','上下文与预算'));
    function setting(label,value) {
      const row = el('div','setting'); row.append(el('span','',label),el('code','',value)); usagePanel.append(row);
    }
    if (usage.limit > 0) setting('预算占用',format.format(usage.accounted)+' / '+format.format(usage.limit));
    if (usage.breakdown) {
      const b = usage.breakdown;
      setting('提供方已确认',format.format(b.confirmed));
      setting('进行中预留',format.format(b.pending));
      setting('未确认占用（缺 '+b.missing_receipts+' 份完整回执）',format.format(b.uncertain));
    }
    if (usage.limit > 0) {
      const meter = el('meter'); meter.min = 0; meter.max = usage.limit; meter.value = usage.accounted;
      meter.setAttribute('aria-label','累计预算使用量'); usagePanel.append(meter);
    }
    if (usage.maxTurns) setting('模型轮数',usage.turns+' / '+usage.maxTurns);
    if (usage.maxCalls) setting('工具调用',usage.calls+' / '+usage.maxCalls);
    if (usage.strategy) setting('当前策略设置',usage.strategy);
  }
}

function render() {
  $('#title').textContent = state.title || '新对话'; $('#title').title = state.title;
  $('#folder').textContent = state.project?.split(/[\\/]/).filter(Boolean).pop() || state.project || '选择项目';
  $('#folder').title = state.project || '';
  if ($('#traceStatus').textContent !== state.status) $('#traceStatus').textContent = state.status;
  $('.run-state').dataset.phase = state.busy ? 'active' :
    /失败|超限|超时|未完成|上限|中断|拒绝/.test(state.status) ? 'error' : state.status === '已完成' ? 'done' : 'idle';
  $('#count').textContent = state.patch ? state.patch.files.length : '';
  $('#model-name').textContent = state.settings.model;
  $('#model-open').title = '选择模型 · ' + state.settings.model;
  $('#study-model').textContent = state.settings.model;
  $('#mode-name').textContent = state.settings.mode;
  message($('#notice'),state.notice);
  message($('#environment-notice'),state.environmentNotice ? state.environmentNotice+' · 查看项目环境' : '');
  message($('#progress-hint'),state.progressHint);
  document.querySelectorAll('button[data-tab]').forEach(b => b.setAttribute('aria-pressed',b.dataset.tab === tab));
  if (changed('turns',state.turns)) {
    $('#turn').replaceChildren(...state.turns.map((row,i)=>new Option('第 '+(state.turns.length-i)+' 次 · '+row.title,row.id)));
  }
  $('#turn-selector').hidden = state.turns.length < 2;
  $('#turn').value = state.runId || '';
  renderHistory(); renderView(); renderTrace(); controls();
}

function confirmAction(title,body,confirm,callback) {
  confirmation = callback;
  $('#confirmation-title').textContent = title; $('#confirmation-body').textContent = body; $('#confirm').textContent = confirm;
  $('#approval').returnValue = 'cancel'; $('#approval').showModal();
}

(() => {
  const dialog = $('#trash'), list = $('#trash-items'), reload = $('#trash-refresh');
  const status = $('#trash-status'), error = $('#trash-error');
  const date = new Intl.DateTimeFormat('zh-CN',{dateStyle:'medium',timeStyle:'short'});
  let pending = false, timer;

  function remaining(ms) {
    if (ms >= 86400000) return '剩余 ' + Math.ceil(ms / 86400000) + ' 天';
    if (ms >= 3600000) return '剩余 ' + Math.ceil(ms / 3600000) + ' 小时';
    return '剩余 ' + Math.ceil(ms / 60000) + ' 分钟';
  }

  function render(trash) {
    const nodes = document.createDocumentFragment();
    const ticks = [];
    for (const item of trash.items) {
      const row = el('li'), info = el('div','trash-info'), actions = el('div','trash-actions');
      const title = el('strong','',item.title), meta = el('small');
      title.title = item.title;
      const deadline = Date.parse(item.expiresAt);
      const detail = date.format(Date.parse(item.deletedAt)) + ' 移入 · ' + item.runs + ' 次提交';
      meta.title = '到期时间 ' + date.format(deadline);
      info.append(title,meta);
      const restore = button('恢复','trash-restore',() => update('trash_restore',item));
      const purge = button(item.purging ? '重试清理' : '彻底删除','trash-purge',() => {
        confirmAction('彻底删除这个会话？','「'+item.title+'」\n'+detail+
          '\n\n将清理该会话的全部对话、轨迹、补丁、快照和专属沙箱资源。未应用的改动将丢失。\n\n此操作无法撤销，不会修改原项目或其他会话。','彻底删除',
          () => update('trash_purge',item));
      });
      ticks.push(() => {
        const ms = deadline - Date.now();
        const expired = item.expired || ms <= 0;
        restore.hidden = item.purging || expired;
        meta.classList.toggle('trash-warning',restore.hidden || ms < 86400000);
        meta.textContent = detail + ' · ' + (item.purging ? '清理未完成' : expired ? '已到期' : remaining(ms));
      });
      actions.append(restore,purge);
      row.append(info,actions);
      nodes.append(row);
    }
    if (!trash.items.length) nodes.append(el('li','empty','回收站为空'));
    $('#trash-count').textContent = trash.items.length || '';
    const tick = () => ticks.forEach(fn => fn());
    tick();
    if (dialog.open && ticks.length) timer = setInterval(tick,30000);
    list.replaceChildren(nodes);
    message(status,trash.notice);
  }

  async function update(name = 'trash_list', item) {
    if (pending) return;
    pending = reload.disabled = true;
    clearInterval(timer);
    list.setAttribute('aria-busy','true');
    list.querySelectorAll('button').forEach(b => { b.disabled = true; });
    message(error,'');
    message(status,name === 'trash_purge' ? '正在核对并清理会话资源…' :
      item ? '正在恢复会话…' : '正在读取回收站…');
    try {
      const {trash} = await request(name,item ? {id:item.id,deletedAt:item.deletedAt} : {});
      if (name === 'trash_purge') drafts.delete(item.id);
      if (name === 'trash_restore') {
        await refresh();
        if (dialog.open) {
          dialog.close();
          searchHistory(false);
          selectTab('chat');
          $('#message').focus();
        }
      } else render(trash);
    } catch (e) {
      // A purge can have started before Docker became unavailable. Never offer a stale restore.
      list.replaceChildren();
      $('#trash-count').textContent = '';
      message(status,'');
      if (item) {
        try { render((await request('trash_list')).trash); }
        catch { message(status,'请刷新回收站以核对最新状态。'); }
      }
      message(error,e.message || '操作未完成，请刷新重试。');
    } finally {
      list.setAttribute('aria-busy','false');
      pending = reload.disabled = false;
    }
  }

  $('#trash-open').addEventListener('click',() => {
    dialog.showModal();
    update();
  });
  $('#trash-close').addEventListener('click',() => dialog.close());
  dialog.addEventListener('close',() => clearInterval(timer));
  reload.addEventListener('click',() => update());
})();

// The manager and composer share the effective catalog. Only imports choose a destination.
const projectSkills = (() => {
  const dialog = $('#skills'), list = $('#skills-list'), status = $('#skills-status');
  const input = $('#message'), picker = $('#skill-picker'), options = $('#skill-options');
  const feedback = $('#skill-feedback'), skipped = $('#skills-skipped');
  const local = $('#skills-scope-project'), global = $('#skills-scope-global');
  const context = () => ({project:state.project,session:state.sessionId});
  const current = ctx => ctx.project === state.project && ctx.session === state.sessionId;
  const ready = () => state?.project && !state.busy && !working;
  const source = item => item.scope === 'global' ? '全局' : item.shadows_global ? '当前项目优先' : '当前项目';
  const destination = () => global.checked ? 'global' : 'project';
  const canImport = scope => !state.busy && !working && (scope === 'global' || !!state.project);
  let manager, pending = false, menu;

  function sync() {
    $('#skills-open').disabled = !state || working;
    if (menu && (!ready() || !current(menu))) dismiss();
    if (!dialog.open) return;
    if (!current(manager)) { dialog.close(); return; }
    $('#skills-refresh').disabled = pending;
    global.disabled = pending || state.busy || working;
    local.disabled = global.disabled || !state.project;
    $('#skills-file').disabled = $('#skills-folder').disabled = pending || !canImport(destination());
    for (const item of list.querySelectorAll('button')) item.disabled = pending || !ready();
    message($('#skills-note'),[state.busy ? '任务运行中，可查看技能。结束后可导入或插入技能。' : '',
      manager.notice].filter(Boolean).join('\n'));
  }
  function showCatalog(skills) {
    manager.notice = skills.notice;
    $('#skill-count').textContent = format.format(skills.items.length);
    $('#skills-empty').hidden = !!skills.items.length;
    list.replaceChildren(...skills.items.map(item => {
      const row = el('li'), content = el('div');
      const name = el('strong','','$'+item.name);
      name.title = item.path;
      content.append(name,el('small','skill-source',source(item)));
      if (!item.implicit) content.append(el('small','','仅点名'));
      content.append(el('p','muted',item.description));
      const insert = button('插入','',()=>{
        if (!ready() || !current(manager)) return;
        dialog.close();
        selectTab('chat');
        complete(item);
      });
      insert.setAttribute('aria-label','插入 $'+item.name);
      row.append(content,insert);
      return row;
    }));
    skipped.hidden = !skills.skipped.length;
    skipped.querySelector('summary').textContent = '已跳过 '+skills.skipped.length+' 个技能';
    skipped.querySelector('ul').replaceChildren(...skills.skipped.map(item =>
      el('li','',source(item)+' · '+item.name+' · '+item.reason)));
  }
  async function action(operation, data = {}) {
    if (pending || !dialog.open || !current(manager) || (operation !== 'list' && !canImport(data.scope))) return;
    const ctx = manager;
    pending = true;
    sync();
    message($('#skills-error'),'');
    message(status,{list:'正在读取技能…',choose:'请选择要导入的技能…',import:'正在导入…'}[operation]);
    try {
      const result = await request('skills',{operation,project:ctx.project,session:ctx.session,...data});
      if (!dialog.open || manager !== ctx || !current(ctx)) return;
      if (result.skills) showCatalog(result.skills);
      message(status,'');
      if (result.imported) {
        const where = result.scope === 'global' ? '全局技能库' : '当前项目';
        const active = result.skills?.items.find(item=>item.name === result.imported);
        let tip = state.project ? '点击「插入」即可使用。' : '选择项目后即可使用。';
        if (!active) tip = '请查看技能列表中的提示。';
        else if (active.shadows_global && result.scope === 'global') tip = '本项目将优先使用同名的项目技能。';
        message(status,'已将 $'+result.imported+' 导入'+where+'。'+tip);
      }
      if (result.preview && !result.cancelled) {
        const p = result.preview;
        if (p.scope !== data.scope) throw Error('导入范围已变化，请重新选择技能。');
        const shared = p.scope === 'global';
        const warnings = [];
        if (shared && p.alias_conflict) warnings.push('当前项目占用了 .global-skills 路径，全局技能仅可在其他项目使用。');
        else if (p.shadowed) warnings.push('本项目将优先使用同名的项目技能。');
        confirmAction('导入 $'+p.name+'？',[
          p.description,'',p.implicit ? '允许按任务自动匹配' : '仅点名调用',
          '导入范围　'+(shared ? '所有项目' : '仅当前项目'),
          '来源　'+p.source,'目标　'+p.destination,
          format.format(p.count)+' 个文件，共 '+format.format(p.bytes)+' 字节','',
          shared ? '确认后保存到本机全局技能库，不写入原项目。' : '确认后直接写入原项目，不经过补丁审批。',
          ...warnings,
          '技能可能包含脚本，请仅导入可信来源。'
        ].join('\n'),'确认导入',()=>{ if (manager === ctx) action('import',{token:p.token,scope:p.scope}); });
      }
    } catch (error) {
      if (manager !== ctx || !dialog.open) return;
      message(status,'');
      message($('#skills-error'),error.message || '技能操作失败，请刷新重试。');
    } finally {
      if (manager === ctx) { pending = false; sync(); }
    }
  }
  $('#skills-open').addEventListener('click',()=>{
    dismiss();
    manager = context();
    if (state.project) local.checked = true;
    else global.checked = true;
    pending = false;
    list.replaceChildren();
    skipped.hidden = $('#skills-empty').hidden = true;
    skipped.open = false;
    $('#skill-count').textContent = '';
    message($('#skills-error'),'');
    message(status,'');
    $('#skills-project').textContent = state.project || '尚未选择项目。可先管理全局技能，选择项目后再插入。';
    dialog.showModal();
    dialog.scrollTop = 0;
    sync();
    action('list');
  });
  $('#skills-scope').addEventListener('change',sync);
  $('#skills-close').addEventListener('click',()=>dialog.close());
  $('#skills-refresh').addEventListener('click',()=>action('list'));
  for (const kind of ['file','folder']) {
    $('#skills-'+kind).addEventListener('click',()=>action('choose',{kind,scope:destination()}));
  }

  // Only replace the token under the cursor. Keep other mentions and selected draft text intact.
  function mention() {
    const {value,selectionStart:start,selectionEnd:end} = input;
    if (start !== end) return null;
    const match = /(?:^|[^a-zA-Z0-9_$])\$([a-z0-9-]*)$/.exec(value.slice(0,start));
    if (!match) return null;
    return {prefix:match[1],start:start-match[1].length-1,end:end+/^[a-zA-Z0-9_-]*/.exec(value.slice(end))[0].length};
  }
  function dismiss() {
    menu = null;
    picker.hidden = true;
    options.replaceChildren();
    input.removeAttribute('aria-activedescendant');
  }
  function complete(item) {
    const {start,end} = mention() || {start:input.selectionStart,end:input.selectionEnd};
    const before = /[a-zA-Z0-9_$]/.test(input.value[start-1] || '') ? ' ' : '';
    const after = /\s/.test(input.value[end] || '') ? '' : ' ';
    dismiss();
    input.focus();
    input.setRangeText(before+'$'+item.name+after,start,end,'end');
    if (!after) input.setSelectionRange(input.selectionEnd+1,input.selectionEnd+1);
    input.dispatchEvent(new Event('input',{bubbles:true}));
  }
  function highlight(index) {
    options.children[menu.index]?.setAttribute('aria-selected','false');
    menu.index = index;
    const row = options.children[index];
    row.setAttribute('aria-selected','true');
    input.setAttribute('aria-activedescendant',row.id);
    row.scrollIntoView({block:'nearest'});
  }
  function filter() {
    const token = mention();
    if (!token || !current(menu) || !ready()) return dismiss();
    input.removeAttribute('aria-activedescendant');
    menu.matches = menu.items.filter(item=>item.name.startsWith(token.prefix));
    options.replaceChildren(...menu.matches.map((item,index)=>{
      const row = el('div');
      row.id = 'skill-option-'+index;
      row.setAttribute('role','option');
      row.setAttribute('aria-selected','false');
      const name = el('div','skill-name');
      name.append(el('strong','','$'+item.name),el('small','',source(item)));
      row.append(name,el('span','muted',item.description));
      row.addEventListener('mousemove',()=>{ if (menu && menu.index !== index) highlight(index); });
      row.addEventListener('click',()=>{ if (menu && current(menu) && ready()) complete(item); });
      return row;
    }));
    if (menu.matches.length) {
      feedback.textContent = menu.matches.length+' 个技能 · ↑ ↓ 选择 · Enter 插入 · Esc 关闭';
      highlight(0);
    } else {
      feedback.textContent = menu.items.length ? '没有匹配的技能' : menu.notice || '在侧栏「技能」中导入技能';
    }
  }
  async function suggest(event) {
    if (!ready() || event.isComposing || document.activeElement !== input || !mention()) return dismiss();
    if (menu && current(menu)) {
      if (menu.items) filter();
      return;
    }
    const ctx = menu = {...context(),loading:true};
    picker.hidden = false;
    feedback.textContent = '正在读取技能…';
    try {
      const result = await request('skills',{operation:'list',project:ctx.project,session:ctx.session});
      if (menu !== ctx) return;
      menu.items = result.skills.items;
      menu.notice = result.skills.notice;
      filter();
    } catch (error) {
      if (menu === ctx) feedback.textContent = error.message || '请在侧栏「技能」中查看技能。';
    } finally {
      ctx.loading = false;
    }
  }
  for (const name of ['input','click','compositionend']) input.addEventListener(name,suggest);
  input.addEventListener('keyup',event=>{
    if (['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) suggest(event);
  });
  input.addEventListener('blur',dismiss);
  picker.addEventListener('mousedown',event=>event.preventDefault());
  input.addEventListener('keydown',event=>{
    if (!menu || event.isComposing || event.keyCode === 229 || event.shiftKey) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      dismiss();
    } else if (menu.matches?.length && ['ArrowUp','ArrowDown','Enter','Tab'].includes(event.key)) {
      event.preventDefault();
      if (event.key === 'Enter' || event.key === 'Tab') return complete(menu.matches[menu.index]);
      const count = menu.matches.length;
      highlight((menu.index+(event.key === 'ArrowDown' ? 1 : -1)+count)%count);
    } else if (event.key === 'Enter' && menu.loading) {
      event.preventDefault();
    }
  });
  return {sync};
})();

// Automatic learning is managed independently of saved rules and the active job.
(() => {
  const dialog = $('#experience'), controls = $('#exp-controls');
  const enabled = $('#exp-enabled'), allowed = $('#exp-allowed'), list = $('#exp-list');
  const skillList = $('#exp-skill-list'), workflows = $('#exp-workflows'), records = $('#exp-records');
  const status = $('#exp-status'), error = $('#exp-error'), reload = $('#exp-refresh');
  let context, current, serial = 0;

  function showSkills(visible) {
    workflows.setAttribute('aria-pressed',String(visible));
    records.setAttribute('aria-pressed',String(!visible));
    $('#exp-observations').hidden = visible;
    $('#exp-skills').hidden = !visible;
  }
  workflows.addEventListener('click',()=>showSkills(true));
  records.addEventListener('click',()=>showSkills(false));

  function verificationCounts({uses, passed = 0, detected = 0, invalid = 0}) {
    const scope = uses > 32 ? '最近 32 次引用' : '引用';
    if (!passed && !detected && !invalid) return scope+'后暂无可核对的同命令复验记录。';
    return scope+'后复验同一命令 · 通过 '+format.format(passed)+' 次 · 发现失败用例 '+
      format.format(detected)+' 次 · 用法错误或未找到测试 '+format.format(invalid)+' 次';
  }
  function entry(item) {
    const row = el('li'), details = el('details');
    const summary = el('summary','',item.summary);
    const info = el('p','muted',[item.kind,item.status,'重要性 '+item.score+' / 100',
      '引用 '+format.format(item.uses)+' 次'].filter(Boolean).join(' · '));
    const created = new Date(item.created);
    const when = Number.isNaN(created.getTime()) ? item.created : created.toLocaleString('zh-CN');
    details.append(summary);
    if (item.reflection) details.append(el('p','exp-reflection',item.reflection));
    details.append(info);
    if (item.passed != null && item.uses) details.append(el('p','muted',verificationCounts(item)));
    details.append(el('p','muted',when),el('code','','来源 '+item.source));
    const forget = button('忘记','',()=>confirmAction('忘记这条经验？',
      item.summary+'\n\n关联的提炼技能及其版本也会移除。','确认忘记',()=>perform('forget',{id:item.id})));
    forget.setAttribute('aria-label','忘记经验 '+item.summary);
    row.append(details,forget);
    return row;
  }
  function skillRow(skill) {
    const row = el('li'), names = {pending:'待确认',active:'已启用',archived:'已归档',rejected:'未采纳'};
    const active = skill.versions.find(v=>v.status === 'active');
    const title = (skill.cwd && skill.cwd !== '.' ? skill.cwd+' · ' : '')+(skill.command || skill.name);
    row.append(el('h4','',title));
    for (const v of [...skill.versions].sort((a,b)=>b.version-a.version)) {
      const details = el('details'), sources = el('details','exp-sources');
      const label = 'v'+v.version, target = {id:skill.id,revision:v.version};
      details.dataset.status = v.status;
      details.append(el('summary','',label+' · '+names[v.status]+' · 引用 '+format.format(v.uses)+' 次'),
        el('pre','',v.markdown));
      if (v.uses) details.append(el('p','muted',verificationCounts(v)));
      sources.append(el('summary','muted','来源任务 '+v.sources.length+' 次'),
        el('code','',v.sources.join('\n')));
      details.append(sources);
      const actions = el('div','dialog-actions');
      function action(operation,verb,text) {
        const activating = operation === 'activate_skill';
        const btn = button(verb,activating ? 'send' : '',()=>confirmAction(
          verb+'技能 '+label+'？',context.project+'\n'+title+'\n\n'+text,'确认'+verb,
          ()=>perform(operation,target)));
        btn.disabled = activating && !current.active;
        btn.setAttribute('aria-label',verb+' '+skill.name+' '+label);
        actions.append(btn);
      }
      if (v.status === 'active') action('disable_skill','停用','此版本将归档，之后可以恢复。');
      if (v.status === 'pending') action('reject_skill','拒绝','此版本将保留供查看，不能再启用。');
      if (v.status === 'pending' || v.status === 'archived') {
        action('activate_skill',v.status === 'pending' ? '启用' : '恢复',
          (active ? '当前启用的 v'+active.version+' 将归档。' : '')+
          '相关任务可将此版本的技能内容发给所选模型。只在当前项目生效，不写入仓库。');
      }
      if (actions.childElementCount) details.append(actions);
      row.append(details);
    }
    return row;
  }
  function present(info, operation) {
    current = info;
    enabled.checked = info.enabled;
    allowed.checked = info.project_enabled;
    $('#exp-scope').hidden = $('#exp-history').hidden = !info.has_project;
    $('#exp-state').dataset.active = String(info.active);
    $('#exp-state').textContent = !info.enabled ? '总开关已关闭，所有项目暂停记录和引用。'
      : !info.has_project ? '总开关已开启，选择项目后可单独调整。'
      : info.active ? '当前项目已开启自动记忆。' : '当前项目已暂停记录和引用。';
    const items = info.has_project ? info.items : [];
    const skills = info.has_project ? info.skills || [] : [];
    const awaitingReview = skill => skill.versions.some(v=>v.status === 'pending');
    const pending = skills.filter(awaitingReview);
    $('#exp-count').textContent = format.format(items.length);
    $('#exp-empty').hidden = items.length > 0;
    $('#exp-clear').hidden = !items.length && !skills.length;
    $('#exp-skill-count').textContent = pending.length ? pending.length+' 待确认' : format.format(skills.length);
    $('#exp-skills-empty').hidden = skills.length > 0;
    $('#exp-skills-paused').hidden = info.active;
    list.replaceChildren(...items.map(entry));
    skillList.replaceChildren(...pending.concat(skills.filter(skill=>!awaitingReview(skill))).map(skillRow));
    const done = {configure:'设置已保存。',forget:'已忘记这条经验。',clear:'已清空项目经验和提炼的技能。',
      activate_skill:'已启用所选技能版本。',disable_skill:'已停用并归档。',reject_skill:'已拒绝候选版本。'};
    message(status,[done[operation],info.notice].filter(Boolean).join(' '));
  }
  function sameContext() {
    return context.project === state.project && context.session === state.sessionId;
  }
  async function perform(operation, changes = {}) {
    if (!dialog.open || reload.disabled) return;
    if (operation === 'inspect') {
      if (!context || !sameContext()) showSkills(false);
      context = {project:state.project,session:state.sessionId};
      $('#exp-project').textContent = context.project || '尚未选择项目';
      current = null;
      controls.hidden = true;
      list.replaceChildren();
      skillList.replaceChildren();
    }
    const token = ++serial;
    controls.disabled = reload.disabled = true;
    message(error,'');
    message(status,operation === 'inspect' ? '正在读取项目经验…' : '正在保存…');
    try {
      if (!sameContext()) throw Error('当前会话或项目已切换，请刷新。');
      const payload = {...context,operation,...changes};
      if (current) payload.version = current.version;
      const result = await request('experience',payload);
      if (token !== serial) return;
      if (!sameContext()) throw Error('当前会话或项目已切换，请刷新。');
      present(result.experience,operation);
      controls.hidden = controls.disabled = false;
    } catch (err) {
      if (token !== serial) return;
      if (current) {
        enabled.checked = current.enabled;
        allowed.checked = current.project_enabled;
      }
      if (!sameContext()) controls.hidden = true;
      message(status,'');
      message(error,err.message || '未能读取项目经验，请刷新。');
    } finally {
      if (token === serial) reload.disabled = false;
    }
  }
  const configure = () => perform('configure',{enabled:enabled.checked,project_enabled:allowed.checked});
  enabled.addEventListener('change',configure);
  allowed.addEventListener('change',configure);
  $('#exp-clear').addEventListener('click',()=>confirmAction(
    '清空当前项目的经验和提炼的技能？',context.project+'\n将删除 '+current.items.length+' 条经验、'+
    (current.skills?.length || 0)+' 个提炼的技能及全部版本，无法撤销。其他项目、对话和手动规则会保留。',
    '确认清空',()=>perform('clear')));
  $('#experience-open').addEventListener('click',()=>{
    reload.disabled = false;
    dialog.showModal();
    dialog.scrollTop = 0;
    showSkills(false);
    perform('inspect');
  });
  reload.addEventListener('click',()=>perform('inspect'));
  $('#exp-close').addEventListener('click',()=>dialog.close());
  dialog.addEventListener('close',()=>{
    if (dialog.open) return;
    serial++;
    current = null;
    list.replaceChildren();
    skillList.replaceChildren();
    reload.disabled = false;
  });
})();

// Build and sync are separate approvals, bound to the inspected project and dependency files.
(() => {
  const dialog = $('#environment'), mode = $('#env-mode'), image = $('#env-image'), file = $('#env-dockerfile');
  const help = {
    auto:'根据项目清单和锁文件准备依赖。首次构建需确认联网，任务沙箱保持离线。',
    base:'只使用基础镜像中的工具和依赖。',
    image:'请输入兼容 Coding Agent 的本机镜像完整 ID。仅使用你信任的镜像。',
    dockerfile:'填写项目内的相对路径。请用 FROM {{BASE_IMAGE}}，只允许受限的 apt-get、pip 安装和环境变量。',
    devcontainer:'读取 .devcontainer/devcontainer.json 或 .devcontainer.json。仅支持本机固定镜像或受限 Dockerfile，不能使用挂载或生命周期命令。',
  };
  const progress = {
    inspect:'正在扫描项目依赖…', save:'正在校验配置…', build:'正在构建环境，首次下载可能需要几分钟…',
    clean:'正在清理当前项目的环境缓存…', host_sync:'正在为 Windows 创建本地隔离环境…',
  };
  let context, plan, pending = false;

  function options() {
    return {mode:mode.value,custom_image:mode.value==='image' ? image.value.trim() : '',
      dockerfile:mode.value==='dockerfile' ? file.value.trim() : 'Dockerfile'};
  }
  function updateOptions() {
    const values = options();
    const dirty = !plan || values.mode !== plan.mode ||
      (values.mode === 'image' && values.custom_image !== plan.custom_image) ||
      (values.mode === 'dockerfile' && values.dockerfile !== plan.dockerfile);
    image.closest('label').hidden = values.mode !== 'image';
    file.closest('label').hidden = values.mode !== 'dockerfile';
    $('#env-help').textContent = help[values.mode];
    $('#env-scan').textContent = plan && dirty ? '撤销修改' : '重新扫描';
    $('#env-save').disabled = !dirty;
    $('#env-save').hidden = !dirty;
    $('#env-details').hidden = dirty || !plan?.key;
    $('#env-host').hidden = dirty;
  }
  function present(info) {
    plan = info;
    mode.value = info.mode;
    image.value = info.custom_image || '';
    file.value = info.dockerfile || 'Dockerfile';
    updateOptions();
    const buildable = !['image','base'].includes(info.kind) && info.mode !== 'image';
    const unavailable = !!(info.docker_notice || info.error);
    const status = unavailable ? '缓存未检查' : info.cached
      ? (buildable ? '已缓存' : '已就绪') : (buildable ? '待构建' : '不可用');
    $('#env-cache').textContent = info.size > 0 ? status+' · '+format.format(Math.ceil(info.size/1048576))+' MiB' : status;
    const summary = $('#env-summary');
    summary.replaceChildren();
    const row = (label,value) => {
      if (value) summary.append(el('dt','muted',label),el('dd','',value));
    };
    row('来源',info.source);
    row('运行环境',[info.kind,info.runtime].filter(Boolean).join(' · '));
    row('构建文件',info.files?.join('、'));
    if (buildable && info.kind !== 'dockerfile') row('依赖版本',info.locked ? '已锁定' : '未完全锁定');
    row('环境指纹',info.key?.slice(0,16));
    const packages = $('#env-packages');
    packages.hidden = !info.packages?.length;
    packages.querySelector('div').textContent = info.packages?.join('、') || '';
    message($('#env-warning'),info.warning);
    message($('#env-docker-notice'),info.docker_notice);
    $('#env-build').hidden = !buildable || unavailable;
    $('#env-build').textContent = info.cached ? '重新构建' : '构建环境';
    $('#env-clean').hidden = !buildable || !info.cached || unavailable;
    presentHost(info);
    message($('#env-error'),info.error);
  }
  function presentHost(info) {
    const ready = info.host_path && !info.host_key;
    const npm = info.kind === 'npm';
    $('#env-host-help').textContent = info.host_command
      ? '仅使用已写回原项目的依赖文件，在项目外安装。保留现有 .venv 和 node_modules。'
      : '支持已写回的 uv、仅含 wheel 的 requirements.txt 和 npm 锁定依赖。请先安装对应工具。';
    message($('#env-host-command'),ready ? '' : info.host_command);
    $('#env-path').closest('label').hidden = !info.host_path;
    $('#env-path-label').textContent = info.host_key ? '将安装到' : '本地环境路径';
    $('#env-path').value = info.host_path || '';
    $('#env-entry').closest('label').hidden = !ready;
    $('#env-entry-label').textContent = npm ? '模块目录' : 'Python 解释器';
    $('#env-entry').value = ready ? info.host_path + (npm ? '\\node_modules' : '\\.venv\\Scripts\\python.exe') : '';
    const usage = npm
      ? '模块安装在项目外，不会被原项目自动加载。安装脚本和命令行入口已禁用。'
      : '在编辑器中选择这个 Python 解释器，或在终端用它运行项目脚本。';
    message($('#env-usage'),ready ? usage : '');
    $('#env-sync').hidden = !(info.host_command && info.host_key);
  }
  async function perform(operation) {
    if (pending || !dialog.open) return;
    if (context.project !== state.project || context.session !== state.sessionId) {
      message($('#env-error'),'当前项目或会话已切换，请重新打开项目环境。');
      return;
    }
    const payload = {...context,operation,...options(),
      key:(operation === 'host_sync' ? plan?.host_key : plan?.key) || ''};
    if (operation === 'build') payload.rebuild = !!plan.cached;
    pending = true;
    $('#env-controls').disabled = $('#env-close').disabled = true;
    message($('#env-error'),'');
    message($('#env-status'),progress[operation]);
    try {
      const {environment} = await request('environment',payload);
      present(environment);
      message($('#env-status'),environment.message || (environment.error || operation==='inspect' ? '' : '操作完成。'));
    } catch (error) {
      message($('#env-status'),'');
      message($('#env-error'),error.message || String(error));
    } finally {
      pending = false;
      $('#env-controls').disabled = $('#env-close').disabled = false;
    }
  }
  function open() {
    context = {project:state.project,session:state.sessionId};
    plan = null;
    $('#env-project').textContent = context.project;
    mode.value = 'auto'; file.value = 'Dockerfile'; image.value = '';
    $('#env-packages').open = false;
    updateOptions();
    dialog.showModal();
    dialog.scrollTop = 0;
    perform('inspect');
  }
  $('#environment-open').addEventListener('click',open);
  $('#environment-notice').addEventListener('click',open);
  dialog.addEventListener('cancel',event=>{ if (pending) event.preventDefault(); });
  $('#env-close').addEventListener('click',()=>dialog.close());
  mode.addEventListener('change',updateOptions);
  image.addEventListener('input',updateOptions);
  file.addEventListener('input',updateOptions);
  $('#env-path').addEventListener('click',event=>event.target.select());
  $('#env-entry').addEventListener('click',event=>event.target.select());
  $('#env-save').addEventListener('click',()=>perform('save'));
  $('#env-scan').addEventListener('click',()=>perform('inspect'));
  $('#env-build').addEventListener('click',()=>{
    const title = plan.cached ? '重新构建项目环境？' : '构建项目环境？';
    const action = plan.kind === 'dockerfile'
      ? ['构建器将联网执行以下安装指令，请确认已审阅。',plan.recipe].filter(Boolean).join('\n')
      : '构建器将根据以上文件联网安装依赖。';
    confirmAction(title,[context.project,plan.files?.join('、'),action,'任务沙箱保持离线。'].filter(Boolean).join('\n'),
      '确认构建',()=>perform('build'));
  });
  $('#env-clean').addEventListener('click',()=>confirmAction('清理当前环境缓存？',
    context.project+'\n仅移除当前项目环境的缓存标记。下次需要时将重新构建。','清理缓存',()=>perform('clean')));
  $('#env-sync').addEventListener('click',()=>confirmAction('在 Windows 上安装依赖？',
    [context.project,plan.host_command,plan.host_path,'将使用原项目已保存的依赖清单联网安装到独立的本地环境。此操作与沙箱构建、补丁写回分开确认。'].filter(Boolean).join('\n'),
    '确认本地安装',()=>perform('host_sync')));
})();

let viewGeneration=0;
async function showVisual(index) {
  const frames=state.visuals || [], current=frames[index], rid=state.runId;
  if (!current) return;
  const token=++viewGeneration, dialog=$('#visual-view'), stage=$('#visual-stage');
  dialog.dataset.index=String(index);
  $('#visual-title').textContent=current.path+' · '+(index+1)+' / '+frames.length;
  $('#visual-frames').replaceChildren(...frames.map((item,i)=>{
    const tab=button((i+1)+(item.ms!=null?' · '+item.ms+' ms':''),'',()=>showVisual(i));
    tab.setAttribute('aria-pressed',String(i===index));return tab;
  }));
  $('#visual-report').textContent=current.review || '仅本机预览 · 未发送给视觉模型';
  stage.textContent='读取画面…';
  if (!dialog.open) dialog.showModal();
  $('#visual-frames [aria-pressed=true]').scrollIntoView({block:'nearest',inline:'nearest'});
  try {
    const reply=await request('visual_frame',{id:rid,ref:current.ref});
    if (token!==viewGeneration || rid!==state.runId || !dialog.open) return;
    const image=el('img'); image.alt=current.path;
    image.onerror=()=>{if(token===viewGeneration) stage.textContent='无法显示图片。';};
    image.src=reply.image; stage.replaceChildren(image);
  } catch (error) { if(token===viewGeneration) stage.textContent=error.message; }
}
$('#visual-close').onclick=()=>$('#visual-view').close();
$('#visual-view').onclose=()=>{viewGeneration++;$('#visual-stage').replaceChildren();};
$('#visual-size').onclick=()=>{
  const full=$('#visual-stage').classList.toggle('full');
  $('#visual-size').textContent=full?'适应窗口':'原始大小';
};
$('#visual-view').addEventListener('keydown',e=>{
  if (e.key==='ArrowLeft' || e.key==='ArrowRight') {
    e.preventDefault(); showVisual(Number(e.currentTarget.dataset.index)+(e.key==='ArrowRight'?1:-1));
  }
});
const fields = {
  model:'模型', effort:'思考强度', strategy:'上下文策略', mode:'写回审批',
  total:'任务总预算（tokens）', input:'单轮输入上限', output:'单轮输出上限',
  max_model_turns:'最多模型轮数', max_tool_calls:'最多工具调用次数',
  connect_timeout_seconds:'连接超时（秒）', read_timeout_seconds:'流式读取等待（秒）'
};
function harnessFields(values,panels) {
  let nodes=panels.execution;
  function field(key,label,type,options,help) {
    const row = el('label','',label);
    const input = el(type === 'select' || type === 'textarea' ? type : 'input');
    input.name = 'h_'+key;
    if (type === 'select') for (const [value,text] of options) input.add(new Option(text,value));
    else if (type !== 'textarea') input.type=type;
    if (type === 'checkbox') input.checked=values[key];
    else {
      input.value=values[key] ?? '';
      if (type === 'number') {input.min='1';input.max=String(options);input.step='1';input.required=true;}
    }
    if (type === 'textarea') {
      input.rows=6; input.spellcheck=false; input.maxLength=32768;
      input.placeholder='[mcp_servers.learn]\ntransport = "streamable_http"\nurl = "https://learn.microsoft.com/api/mcp"\nread_only = true';
    }
    row.append(input); nodes.append(row);
    if (help) row.append(el('small','pref-help',help));
    if (type==='checkbox') input.setAttribute('role','switch');
    return input;
  }
  field('prompt_version','系统提示词','select',[['8','v8'],['7','v7'],['6','v6']]);
  const resultFormat=field('result_format','工具返回内容','select',[['balanced','均衡'],['lean','按需展开 (lean)'],['compact','精简'],['full','完整']],
    '搭配 v8 使用「按需展开」时，首次读文件最多预览 4 KiB，同批合计最多 6 KiB。模型可按需续读。');
  field('plan_mode','任务规划','select',[['off','关闭'],['track','跟踪计划，可执行'],['readonly','只读规划']]);
  const readOnlyHint=el('p','pref-note','只读规划已暂停浏览器与图片工具。');
  nodes.append(readOnlyHint);
  nodes=panels.tools;
  nodes.append(el('h3','','画面与交互'));
  field('browser','浏览器','checkbox',null,'在离线 Chromium 中操作网页、查看报错、截取动画多帧。');
  field('view_image','查看图片','checkbox',null,'读取项目中的 PNG 和 JPEG，保留可回看的预览。');
  nodes.append(el('h3','','代码与协作'));
  field('code_intelligence','代码地图、诊断和差异自检','checkbox');
  field('read_only_ptc','只读 PTC','checkbox',null,
    '一次模型调用即可组合搜索与代码片段读取，不执行任意脚本。');
  field('investigation','只读并行调查助手','checkbox');
  field('subagents','角色助手（可委派实现）','checkbox');
  field('max_delegations','最多角色委派次数','number',16);
  nodes.append(el('h3','','沙箱'));
  field('persistent_shell','持久 Bash 会话','checkbox');
  field('background_processes','后台进程工具','checkbox');
  field('request_dependency','主动申请依赖','checkbox',null,
    '安装前需确认。关闭后仍会检测项目清单和验证时缺少的依赖。');
  nodes=panels.execution;
  nodes.append(el('h3','','上下文与检查'));
  field('prompt_caching','Anthropic 提示词缓存','checkbox');
  field('observation_masking','压缩时折叠旧工具输出','checkbox');
  field('ruff_diagnostics','编辑后追加 Ruff 诊断','checkbox');
  field('unresolved_syntax_stop','交付前阻止未解决的语法错误','checkbox');
  nodes=panels.limits;
  field('max_parallel_reads','单批并行读取数','number',16);
  field('command_timeout_seconds','单条命令超时（秒）','number',300);
  field('max_active_seconds','任务活动时限（秒）','number',86400);
  field('max_cost_usd','金额上限（美元）','text',null,'可留空。设置上限需在「MCP 与定价」配置模型价格。');
  nodes=panels.vision;
  field('vision_mode','图片处理方式','select',[['off','仅本机预览'],['main','交给主模型'],['separate','单独的视觉模型']]);
  const disclosure=el('p','pref-note');
  nodes.append(disclosure);
  field('max_reviews','每次任务最多分析次数','number',20,'与主模型共享轮数和 token 预算。按次分析，历史中只保留文字结论和图片引用。');
  const separate=el('div','review-connection');
  nodes.append(separate); nodes=separate;
  nodes.append(el('h3','','视觉服务'));
  const source=field('vision_connection','已保存的连接','select',[]);
  const refreshSources=id=>{
    source.replaceChildren(new Option('选择连接…',''));
    for(const c of state.savedConnections || []) source.add(new Option(c.name+' · '+c.base_url,c.id));
    source.value=id||'';
  };
  refreshSources(values.vision_connection);
  const create=el('details','vision-create');
  create.append(el('summary','','添加视觉连接'));
  const url=el('input'),key=el('input'),status=el('small');
  url.type='url'; url.placeholder='https://example.com/v1'; url.spellcheck=false;
  key.type='password';key.autocomplete='new-password';key.placeholder='远程服务必填';
  for (const [caption,control] of [['Base URL',url],['API Key',key]]) {
    const label=el('label','',caption);label.append(control);create.append(label);
  }
  const save=button('保存并选用连接','pref-add',async()=>{
    if (!url.value.trim() || !url.reportValidity()) {url.focus();return;}
    save.disabled=true;
    try {
      const reply=await request('save_connection',{name:'',base_url:url.value.trim(),api_key:key.value,connection_id:'',clear_key:false});
      key.value='';await refresh();refreshSources(reply.connection.id);
      url.value='';status.textContent='';create.open=false;
    } catch(e){status.textContent=e.message;}
    finally{save.disabled=false;}
  });
  status.setAttribute('role','status'); create.append(save,status); nodes.append(create);
  field('vision_protocol','API 协议','select',[['openai_compatible','OpenAI Chat Completions'],['anthropic','Anthropic Messages']]);
  const model=field('vision_model','视觉模型 ID','text');
  model.placeholder='填写支持图像输入的模型 ID';model.maxLength=256;
  nodes=panels.advanced;
  const extra=field('extra_toml','高级配置（TOML）','textarea',null,'可直接填写 HTTP 服务的 url。支持 [pricing]、[vision_pricing] 和 mcp_eager_tool_limit。认证令牌请用 bearer_token_env 指定环境变量名。');
  const example=button('填入 Microsoft Learn 示例','quiet',()=>{
    if (extra.value.trim()) return;
    extra.value=extra.placeholder;
    extra.dispatchEvent(new Event('input'));
    extra.focus();
  });
  const toggleExample=()=>{example.hidden=Boolean(extra.value.trim());};
  toggleExample(); extra.addEventListener('input',toggleExample); nodes.append(example);
  example.id='mcp-example';
  const form=$('#settings-form'), f=form.elements;
  const jump=(page,key,title,at)=>{
    const row=button(title,'pref-jump',()=>openPreferences(key));
    row.dataset.open=key;
    const note=el('small');
    row.append(note,el('span','','›'));
    if (at) page.insertBefore(row,at); else page.append(row);
    return note;
  };
  const count=jump(panels.execution,'tools','可选工具',panels.execution.firstChild);
  const quick=jump(panels.main,'tools','可选工具');
  const visual=jump(panels.tools,'vision','视觉分析',panels.tools.querySelectorAll('h3')[1]);
  const quickVision=jump(panels.main,'vision','视觉分析');
  const sync=()=>{
    const active=f.h_browser.checked || f.h_view_image.checked;
    const mode=f.h_vision_mode.value;
    const shouldSend=active && mode!=='off' && f.h_plan_mode.value!=='readonly';
    readOnlyHint.hidden=f.h_plan_mode.value!=='readonly' || !active;
    resultFormat.nextElementSibling.hidden=resultFormat.value!=='lean';
    f.h_prompt_caching.closest('label').hidden=f.protocol?.value!=='anthropic';
    count.textContent=quick.textContent=panels.tools.querySelectorAll('input:checked').length+' 项开启';
    visual.textContent=quickVision.textContent=!active ? '图片工具未开启' :
      f.h_plan_mode.value==='readonly'?'只读规划已暂停':f.h_vision_mode.selectedOptions[0].text;
    f.h_max_delegations.closest('label').hidden=!f.h_subagents.checked;
    f.h_max_reviews.closest('label').hidden=mode==='off';
    separate.hidden=mode!=='separate';
    url.disabled=key.disabled=separate.hidden;
    source.required=model.required=shouldSend && mode==='separate';
    disclosure.textContent=(!active?'请先在「可选工具」中开启浏览器或查看图片。':'')+
      (mode==='off'?'截图只保存在本机，模型仅收到页面诊断和图片信息。':
       '每次调用会把图片和检查问题发送到'+(mode==='main'?'当前主模型，请确认它支持图片输入。':'下方选择的服务。')+'请避免打开含有敏感信息的页面。');
  };
  form.onchange=sync;
  return { sync, refreshSources:()=>refreshSources(source.value) };
}
const prefTitles={main:'模型与审批',execution:'Harness 执行设置',limits:'预算与超时',
  advanced:'MCP 与定价',tools:'可选工具',vision:'视觉分析'};
let prefTrail=[];
function openPreferences(key,back=false) {
  const panel=$('#fields');
  if (key==='tools' || key==='vision') {
    if (!back) prefTrail.push(panel.dataset.current || 'main');
  } else prefTrail=[];
  panel.dataset.current=key;
  for(const page of panel.children) page.hidden=page.dataset.page!==key;
  for(const item of $('#preferences-nav').querySelectorAll('button')) {
    item.setAttribute('aria-current',String(item.dataset.pref===(prefTrail[0] || key)));
  }
  $('#pref-title').textContent=prefTitles[key];
  $('#pref-back').hidden=!prefTrail.length;
  panel.scrollTop=0;
  if ($('#settings').open) $('#pref-title').focus();
}
$('#preferences-nav').onclick=e=>{
  const item=e.target.closest('[data-pref]');
  if (item) openPreferences(item.dataset.pref);
};
$('#pref-back').onclick=()=>openPreferences(prefTrail.pop() || 'main',true);
$('#pref-close').onclick=()=>$('#settings').close();
$('#settings').addEventListener('cancel',e=>{
  if (prefTrail.length) {e.preventDefault();$('#pref-back').click();}
});
$('#settings-form').addEventListener('invalid',e=>{
  const page=e.target.closest('[data-page]');
  if (page?.hidden) openPreferences(page.dataset.page);
  const group=e.target.closest('details');if (group) group.open=true;
},true);
function settings(focusMode = false) {
  const panels={};
  for (const key of Object.keys(prefTitles)) {
    const page=el('section','pref-page');page.dataset.page=key;
    page.setAttribute('aria-label',prefTitles[key]);panels[key]=page;
  }
  $('#fields').replaceChildren(...Object.values(panels));
  panels.main.append(el('h3','','对话'));
  panels.limits.append(el('h3','','Token 与轮数'));
  for (const item of $('#preferences-nav').querySelectorAll('button')) {
    item.hidden=!state.harness && ['advanced','execution'].includes(item.dataset.pref);
  }
  let nodes=panels.main;
  for (const [name,label] of Object.entries(fields)) {
    if(name==='total') nodes=panels.limits;
    if(name==='connect_timeout_seconds') nodes.append(el('h3','','请求与执行'));
    if(name==='mode') nodes.append(el('h3','','原项目'));
    const row = el('label','',label);
    const options = state.choices[name];
    const field = el(options ? 'select' : 'input');
    if (options) {
      field.append(...options.map(v=>new Option(v,v)));
      if (name === 'model') field.add(new Option('添加自定义模型…','__new__'));
    }
    else { field.type='number'; field.min='1'; field.step='1'; field.required=true; }
    if (name.endsWith('_timeout_seconds')) field.max='300';
    field.name=name; field.value=state.settings[name]; row.append(field); nodes.append(row);
  }
  if (state.requestTimeoutSeconds) {
    nodes.append(el('p','run-meta','流式读取按两次收包之间的等待计时。单次请求总时限为 '+state.requestTimeoutSeconds+' 秒。'));
  }
  let harness;
  if (state.harness) {
    panels.main.append(el('h3','','工具'));
    harness=harnessFields(state.harness,panels);
  }
  openPreferences('main');
  const form = $('#settings-form');
  const f = form.elements;
  function connectionFields(switched) {
    form.querySelector('.connection-details')?.remove();
    const pick = f.model.value;
    const profile = (state.modelProfiles || []).find(p => p.name === pick);
    const custom = profile || pick === '__new__';
    f.effort.closest('label').hidden = !!custom;
    if (switched) {
      const limits = profile || (custom ? {input:16384,output:4096} : state.builtinLimits || state.settings);
      f.input.value = limits.input; f.output.value = limits.output;
    }
    if (!custom) {harness?.sync();return;}
    const connection=el('details','connection-details');
    connection.open=!profile;
    connection.append(el('summary','',profile?'连接与模型参数':'新建模型连接'),
      $('#model-connection-template').content.cloneNode(true));
    f.model.closest('label').after(connection);
    f.profileName.value = profile?.name || ''; f.profileName.readOnly = !!profile;
    f.baseUrl.value = profile?.base_url || ''; f.modelId.value = profile?.model_id || '';
    f.windowTokens.value = profile?.window || 32768;
    f.outputField.value = profile?.output_field || 'max_tokens';
    f.streamUsage.checked = profile?.stream_usage ?? true;
    f.protocol.value=profile?.protocol || 'openai_compatible';
    function syncProtocol() {
      const native=f.protocol.value === 'anthropic';
      harness?.sync();
      f.outputField.disabled=native; f.streamUsage.disabled=native;
      if (native) { f.outputField.value='max_tokens'; f.streamUsage.checked=true; }
    }
    syncProtocol(); f.protocol.addEventListener('change',syncProtocol);
    const group = f.savedConnection.closest('fieldset');
    const status = group.querySelector('.connection-status');
    function listConnections(id) {
      f.savedConnection.replaceChildren(new Option('手动填写',''));
      for (const c of state.savedConnections || []) {
        f.savedConnection.add(new Option(c.name+' · '+c.base_url,c.id));
      }
      f.savedConnection.value = id || '';
    }
    listConnections(profile?.connection_id);
    function keyState() {
      const source = (state.savedConnections || []).find(c => c.id === f.savedConnection.value);
      f.apiKey.placeholder = source?.has_key ? '已保存，留空沿用' : '远程服务必填';
      f.clearKey.closest('label').hidden = !source?.has_key;
      if (!source?.has_key) f.clearKey.checked = false;
    }
    f.savedConnection.addEventListener('change',()=>{
      const source = (state.savedConnections || []).find(c => c.id === f.savedConnection.value);
      f.baseUrl.value = source?.base_url || '';
      f.apiKey.value = ''; f.clearKey.checked = false;
      status.textContent = ''; keyState();
    });
    f.baseUrl.addEventListener('input',()=>{
      const source = (state.savedConnections || []).find(c => c.id === f.savedConnection.value);
      if (source && f.baseUrl.value.trim().replace(/\/+$/,'') !== source.base_url) {
        f.savedConnection.value = ''; f.apiKey.value = '';
      }
      status.textContent = ''; keyState();
    });
    keyState();
    f.saveConnection.addEventListener('click',async ()=>{
      if (!f.baseUrl.reportValidity()) return;
      const payload = {name:f.profileName.value, base_url:f.baseUrl.value, api_key:f.apiKey.value,
        clear_key:f.clearKey.checked, connection_id:f.savedConnection.value};
      group.disabled = true; status.textContent = '正在保存…';
      message($('#settings-error'),'');
      try {
        const result = await request('save_connection',payload);
        await refresh();
        if (!group.isConnected) return;
        listConnections(result.connection.id);
        harness?.refreshSources();
        f.apiKey.value = ''; f.clearKey.checked = false; keyState();
        status.textContent = '连接已保存，可在其他模型中选择。';
      } catch (error) {
        if (group.isConnected) status.textContent = error.message || '保存失败，请重试。';
      } finally { group.disabled = false; }
    });
    if (switched && !profile) f.profileName.focus();
  }
  f.model.addEventListener('change',()=>connectionFields(true));
  connectionFields(false);
  message($('#settings-error'),''); $('#settings').showModal();
  if (focusMode) $('#fields [name=mode]').focus();
}
$('#settings-open').addEventListener('click',()=>settings());
$('#mode-open').addEventListener('click',()=>settings(true));
$('#model-open').addEventListener('click',()=>{ settings(); $('#fields [name=model]').focus(); });
$('#settings-cancel').addEventListener('click',()=>$('#settings').close());
$('#settings').addEventListener('close',event=>{
  if (!event.currentTarget.open) $('#fields').replaceChildren();
});
$('#settings-form').addEventListener('submit',async event=>{
  event.preventDefault();
  const submit = event.submitter;
  if (!submit || submit.disabled) return;
  const f = event.currentTarget.elements;
  const pending=$('.vision-create');
  if (pending && !pending.closest('.review-connection').hidden &&
    [...pending.querySelectorAll('input')].some(n=>n.value)) {
    if (pending.closest('[data-page]').hidden) openPreferences('vision');
    pending.open=true;
    message($('#settings-error'),'请先保存视觉连接，或清空新连接的输入。');
    return;
  }
  if (f.savedConnection?.closest('fieldset').disabled) return;
  const submittedModel = f.model;
  const values = Object.fromEntries(Object.keys(fields).map(key =>
    [key,state.choices[key] ? f[key].value : Number(f[key].value)]));
  if (state.harness) {
    values.harness = {};
    for (const key of Object.keys(state.harness)) {
      const input=f['h_'+key];
      if (!input) continue;
      values.harness[key]=input.type==='checkbox' ? input.checked :
        input.type==='number' || key==='prompt_version' ? Number(input.value) :
        key==='max_cost_usd' ? input.value.trim() || null : input.value;
    }
  }
  if (f.profileName) values.custom = {
    protocol:f.protocol.value,
    name:f.profileName.value,base_url:f.baseUrl.value,model_id:f.modelId.value,
    window:Number(f.windowTokens.value),output_field:f.outputField.value,stream_usage:f.streamUsage.checked,
    api_key:f.apiKey.value,clear_key:f.clearKey.checked,connection_id:f.savedConnection.value
  };
  submit.disabled=true;
  try {
    await request('settings',values); await refresh();
    if (submittedModel === f.model && $('#settings').open) $('#settings').close();
  }
  catch (error) { message($('#settings-error'),error.message || String(error)); }
  finally { submit.disabled=false; }
});
$('#approval form').addEventListener('submit',event=>{
  event.preventDefault();
  const callback = confirmation;
  confirmation = null;
  $('#approval').close();
  if (event.submitter?.value === 'confirm' && callback) callback();
});
$('#approval').addEventListener('cancel',()=>{ confirmation = null; });
document.querySelectorAll('button[data-tab]').forEach(b=>b.addEventListener('click',()=>selectTab(b.dataset.tab)));
document.querySelectorAll('button[data-pane]').forEach(b=>b.addEventListener('click',()=>pane(b.dataset.pane)));
$('#sidebar-toggle').addEventListener('click',()=>togglePanel('compactSidebar'));
$('#trace-toggle').addEventListener('click',()=>togglePanel('hideTrace'));
$('#trace-close').addEventListener('click',()=>{
  togglePanel('hideTrace');
  $(narrowScreen.matches ? 'button[data-pane=center]' : '#trace-toggle').focus();
});
$('#find-session').addEventListener('click',()=>searchHistory(!$('#history-search').offsetWidth));
$('#search-close').addEventListener('click',()=>{ searchHistory(false); $('#find-session').focus(); });
$('#search-input').addEventListener('input',renderHistory);
$('#search-input').addEventListener('keydown',event=>{
  if (event.key === 'Enter' && !event.isComposing) $('#sessions .session')?.click();
});
document.addEventListener('keydown',event=>{
  if (event.isComposing || event.altKey || event.metaKey || $('dialog[open]') || document.body.classList.contains('studying')) return;
  if (event.key === 'Escape' && !$('#history-search').hidden && $('#sidebar').contains(event.target)) {
    event.preventDefault();
    $('#search-close').click();
  }
  if (!event.ctrlKey) return;
  const shortcut = (event.shiftKey ? 'shift+' : '') + event.key.toLowerCase();
  if (!['b','k','shift+l'].includes(shortcut)) return;
  event.preventDefault();
  if (event.repeat) return;
  if (shortcut === 'k') searchHistory(true);
  else togglePanel(shortcut === 'b' ? 'compactSidebar' : 'hideTrace');
});
$('#turn').addEventListener('change',event=>mutate('turn',{id:event.target.value}));
$('#new').addEventListener('click',()=>mutate('new',{},()=>{searchHistory(false); selectTab('chat'); $('#message').focus();}));
$('#project').addEventListener('click',()=>mutate('choose_project',{},()=>$('#message').focus()));
$('#stop').addEventListener('click',()=>mutate('stop',{control:state.control.id}));
$('#message').addEventListener('input',event=>{drafts.set(state?.sessionId ?? '',event.target.value); controls();});
$('#message').addEventListener('keydown',event=>{
  if (!event.defaultPrevented && event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    if (!$('#send').disabled) $('#form').requestSubmit();
  }
});
$('#form').addEventListener('submit',async event=>{
  event.preventDefault();
  const text = $('#message').value.trim(), key = state?.sessionId ?? '';
  if (!state || $('#send').disabled) return;
  const steering = state.busy && state.control?.canSteer;
  if (steering && (pendingInstruction?.control !== state.control.id || pendingInstruction.text !== text)) {
    pendingInstruction = {control:state.control.id, text, nonce:crypto.randomUUID().replaceAll('-','')};
  }
  await mutate(steering ? 'steer' : 'send',steering ? pendingInstruction : {text},()=>{
    if (steering) pendingInstruction = null;
    if ($('#message').value.trim() !== text) return;
    drafts.delete(key);
    $('#message').value=''; selectTab('chat'); $('#message').focus();
  });
});

function syncTitlebar() {
  const contrast = matchMedia('(forced-colors: active)');
  function applyTheme() {
    const style = getComputedStyle(document.documentElement);
    const colors = ['--rail', '--ink', '--line'].map(token =>
      contrast.matches ? null : style.getPropertyValue(token).trim());
    window.pywebview.api.titlebar(...colors).catch(error => console.warn('标题栏配色更新失败', error));
  }
  matchMedia('(prefers-color-scheme: dark)').addEventListener('change', applyTheme);
  contrast.addEventListener('change', applyTheme);
  applyTheme();
}

async function connect() {
  if (attached || !window.pywebview?.api) return;
  attached = true;
  syncTitlebar();
  let connectionError = '';
  async function poll() {
    try {
      await refresh();
      if (connectionError && $('#problem').textContent === connectionError) message($('#problem'),'');
      connectionError = '';
    } catch (error) {
      connectionError = '读取桌面状态失败。'+(error.message || error);
      message($('#problem'),connectionError);
    }
    window.setTimeout(poll,state?.busy ? 300 : 700);
  }
  poll();
}
window.addEventListener('pywebviewready',connect);
controls();
connect();
window.setTimeout(()=>{
  if (!attached) $('#view').replaceChildren(el('p','empty','未连接到桌面运行环境。请从 Coding Agent 桌面入口打开。'));
},10000);
