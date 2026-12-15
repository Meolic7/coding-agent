// Run with Node 22+ and installed Edge. Pass a directory to save both screenshots.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { existsSync } from 'node:fs';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { testStudyNotebook } from './study-frontend.mjs';
import { testSandbox } from './sandbox-frontend.mjs';

const pageURL = new URL('../../scripts/desktop_web/index.html', import.meta.url).href;
const screenshotDirectory = process.argv[2];

// Installed onto this test target before navigation, never shipped in the desktop application.
function installFixture() {
  const project = 'D:\\Projects\\ledger-tools';
  const runId = 'local-render-test';
  const title = '修复 CSV 空行导入';
  const settings = {
    model: 'Flash', effort: '高', strategy: '工具证据摘要', mode: '手动审批',
    input: 200000, output: 100000, total: 1000000, max_model_turns: 60, max_tool_calls: 120,
    connect_timeout_seconds: 30, read_timeout_seconds: 90,
  };
  const state = {
    harness:{prompt_version:7,result_format:'balanced',plan_mode:'off',code_intelligence:true,investigation:true,subagents:false,max_delegations:4,prompt_caching:true,persistent_shell:false,background_processes:false,request_dependency:true,observation_masking:false,ruff_diagnostics:false,unresolved_syntax_stop:false,max_parallel_reads:8,command_timeout_seconds:60,max_active_seconds:360,max_cost_usd:null,extra_toml:''},
    layout: {compactSidebar:false,hideTrace:false},
    savedConnections: [],
    requestTimeoutSeconds: 180,
    revision: 1, sessions: [{ id: 'session-1', title }], sessionId: 'session-1', runId,
    title, project, busy: false, notice: '', status: '已完成', turns: [{ id: runId, title }, {id:'previous',title:'检查导入入口'}],
    messages: [
      { role: 'user', text: '导入 CSV 时跳过空行，再补一个回归测试。其他记录的处理方式保持原样。', origin:'task-source' },
      { role: 'assistant', text: '已过滤空白行，保留有效记录的原始顺序。**回归测试通过**。', status: '已完成', origin:'answer-source' },
    ],
    steps: [
      { key: 'm1', parent: '', title: '第 1 轮模型请求', status: '已结算' },
      { key: 'r1', parent: 'm1', title: 'read_file', status: '成功' },
      { key: 'delegation', parent: 'm1', title: '并行调查', status: '成功' },
      { key: 'helper', parent: 'delegation', title: '只读助手 · 检查导入入口', status: '已完成' },
      { key: 'lookup', parent: 'helper', title: 'search', status: '成功' },
      { key: 'm2', parent: '', title: '第 2 轮模型请求', status: '已结算' },
      { key: 'e2', parent: 'm2', title: 'edit_file', status: '失败' },
      { key: 'm3', parent: '', title: '第 3 轮模型请求', status: '已结算' },
      { key: 'e3', parent: 'm3', title: 'edit_file', status: '成功' },
    ],
    usage: { turns: 3, calls: 3, accounted: 8412, limit: 1000000, maxTurns: 60, maxCalls: 120, strategy: 'evidence_summary',
      breakdown: {confirmed:8000,pending:0,uncertain:412,missing_receipts:1} },
    result: '6 项测试通过。', exported: true, canReexport: false,
    acceptance: {
      files_label:'1 个文件变更',files:[['update','ledger/importer.py']],simulated:false,
      delivery_check:{status:'failed',summary:'Python 语法检查失败（1/1 个文件）',
        details:['ledger/importer.py:12　IndentationError: unexpected indent']},
      checks:[{tool_call_id:'check',command:'python -m pytest -q',cwd:'src',check:'导入 CSV',
        status:'通过',exit_code:0,reason:'',before_edit:false,superseded:false}],
      other_commands:[],grades:[],unverified:[],reported:'- 人工确认 Windows 文件选择器',
      requirements:['导入 CSV 时跳过空白行。'],
    },
    patch: { summary: '修改 1 个文件', files: [{ path: 'ledger/importer.py', operation: 'update', size: 483 }], available: true, hash: 'test-hash', project, status: 'COMPLETED' },
    settings, choices: { model: ['Flash'], effort: ['关闭', '高'], strategy: ['工具证据摘要'], mode: ['手动审批', '自动审批'] },
  };
  window.recordedActions = [];
  Object.assign(state.harness,{browser:false,view_image:false,vision_mode:'off',vision_model:'',
    vision_protocol:'openai_compatible',vision_connection:'',max_reviews:3});
  window.showVisuals = frames => {state.visuals=frames;state.revision++;};
  window.showSessions = sessions => { state.sessions = sessions; state.revision++; };
  const trash = [];
  window.expireTrash = () => { trash[0].expired = true; };
  const experience = {enabled:false,project_enabled:true,version:'v1',items:[
    {id:'case1',kind:'验证命令',status:'有效',created:'2026-01-02T08:12:00+08:00',score:89,uses:4,
      reflection:'下次修改后请复验。<img src=x>',passed:2,detected:1,invalid:0,
      summary:'运行 python -m pytest -q tests/test_importer.py 通过。',source:'run_'+'b'.repeat(32)},
    {id:'case2',kind:'失败经验',status:'已过期',created:'2026-01-01T08:12:00+08:00',score:28,uses:1,
      summary:'检查导入参数 <img src=x> 后重试。',source:'run_'+'c'.repeat(32)}
  ],skills:[
    {id:'test-flow',name:'learned-pytest-test-abcdef012345',command:'pytest -q',cwd:'src',
      versions:['active','pending'].map((status,i)=>({
      version:1+i,status,uses:i ? 0 : 37,passed:i ? 0 : 3,detected:i ? 0 : 1,invalid:i ? 0 : 2,
      sources:['run_'+'d'.repeat(32),'run_'+'e'.repeat(32)],
      markdown:'---\nname: learned-pytest-test-abcdef012345\ndescription: 复验测试\n---\n\n请执行 pytest <img src=x>。'
    }))}
  ]};
  window.invalidateExperience = () => { experience.version+='X'; };
  window.proposeNextVersion = () => {
    const versions = experience.skills[0].versions;
    versions.push({...versions.at(-1), status:'pending',version:versions.length+1});
    window.invalidateExperience();
  };
  window.setSession = id => {state.sessionId = id; state.revision++;};
  window.switchSkillProject = other => {state.project = other ? 'D:\\Projects\\second' : project; state.revision++;};
  const skill = (name,description,implicit,scope='project') => ({name,description,implicit,scope,path:'.agents/skills/'+name+'/SKILL.md'});
  const projectSkills = [skill('check-ui','验收页面交互和刷新后的状态',true),skill('check-types','检查类型和接口',false)];
  const globalSkills = [skill('check-ui','通用页面验收',true,'global')];
  const skillList = () => {
    const local = state.project === project ? projectSkills : [];
    if (window.globalPathConflict) return {items:local,skipped:[],notice:'当前项目已占用 .global-skills。'};
    const items = local.map(s=>({...s,shadows_global:globalSkills.some(g=>g.name===s.name)}))
      .concat(globalSkills.filter(g=>!local.some(s=>s.name===g.name)));
    const skipped = [{scope:'global',name:'outdated',reason:'缺少 YAML 文件头 <img src=x>'}];
    return structuredClone({items,skipped,notice:''});
  };
  let skillPreview;
  const environment = {
    mode:'auto',custom_image:'',dockerfile:'Dockerfile',kind:'uv',runtime:'3.12',cached:false,
    packages:['pytest','requests'],files:['pyproject.toml','uv.lock'],key:'sandbox-key',locked:true,
    source:'原项目 + 当前会话未应用的补丁',host_command:'',host_key:'',
  };
  window.showAppliedEnvironment = ({offline=false,kind='uv',ready=false}={}) => Object.assign(environment,{
    source:'原项目',kind,host_command:kind === 'npm' ? 'npm ci --ignore-scripts' : 'uv sync --locked',
    host_key:ready ? '' : 'original-project-key',host_path:'D:\\Env\\ledger-tools',
    docker_notice:offline ? 'Docker 暂不可用，请启动 Docker Desktop。' : '',
  });
  window.showEnvironmentRequest = (manager='uv') => {
    state.dependency = manager === 'image'
      ? {kind:'environment',manager,name:'sha256:'+'a'.repeat(64),request:'request-2',files:['.devcontainer.json']}
      : {kind:'environment',manager,name:'uv',check:'准备环境',request:'request-1',
      files:environment.files,packages:environment.packages,warning:'已检测到新的锁文件'};
    state.busy = true;
    state.revision++;
  };
  window.showExplicitRequest = () => {
    state.dependency = {kind:'explicit',name:'Python Playwright + Chromium、pytest',request:'request-3',
      packages:['playwright','pytest'],check:'打开 <img src=x> 检查布局'};
    state.busy = true;
    state.revision++;
  };
  let rules = [];
  window.seedRules = rows => {rules = structuredClone(rows);};
  window.showRuleSuggestion = suggestion => { state.ruleSuggestion = suggestion; state.revision++; };
  window.showProgress = live => {
    state.live = live; state.busy = !!live;
    state.control = live ? {id:'active-job',stopping:false,canSteer:true} : null;
    state.revision++;
  };
  window.pywebview = { api: {
    async titlebar(...colors) { window.captionColors = colors; },
    async state(revision = -1) {
      return revision === state.revision ? { revision, unchanged: true } : structuredClone(state);
    },
    async action(name, payload) {
      window.recordedActions.push({ name, payload });
      if (name === 'set_panel') state.layout[payload.key] = payload.value;
      if (name === 'new') Object.assign(state,{
        runId:null,sessionId:null,project:'',title:'新对话',turns:[],messages:[],steps:[],usage:null,
        status:'就绪',exported:false,patch:null,acceptance:null,notice:'',environmentNotice:'',
      });
      if (name === 'choose_project') state.project = project;
      if (name === 'skills') {
        const {operation,project,session,kind,token,scope} = payload;
        if (project !== state.project || session !== state.sessionId) return {ok:false,error:'会话已切换'};
        if (operation === 'list' && window.holdSkillList) await new Promise(resolve=>{window.releaseSkills=resolve;});
        if (operation === 'choose') {
          if (!['project','global'].includes(scope) || (!project && scope==='project')) return {ok:false,error:'无效范围'};
          const shared = scope === 'global';
          const item = !shared ? skill('check-import','导入后检查项目结构',false) :
            !project ? skill('explain-doc','解释文档',false,scope) :
            kind==='file' ? skill('check-types','全局类型检查',true,scope) :
            skill('quick-review','只读审查项目代码',false,scope);
          skillPreview = {item,token:'choose-'+scope+'-'+kind};
          return {ok:true,skills:skillList(),preview:{
            ...item,token:skillPreview.token,count:kind==='file' ? 1 : 3,bytes:2056,
            shadowed:skillList().items.some(s=>s.name===item.name),alias_conflict:!!window.globalPathConflict,
            source:'D:\\skills\\'+item.name,destination:(shared ? 'D:\\Global' : project)+'\\.agents\\skills\\'+item.name}};
        }
        if (operation === 'import') {
          if (skillPreview?.token !== token || scope !== skillPreview.item.scope) return {ok:false,error:'导入已失效'};
          const {item} = skillPreview;
          skillPreview = null;
          (scope==='global' ? globalSkills : projectSkills).push(item);
          return {ok:true,skills:skillList(),imported:item.name,scope};
        }
        return {ok:true,skills:skillList()};
      }
      if (name === 'experience') {
        const {operation,version,project,session,enabled,project_enabled,id,revision} = payload;
        if (project !== state.project || session !== state.sessionId) return {ok:false,error:'会话已切换'};
        if (operation !== 'inspect') {
          if (version !== experience.version) return {ok:false,error:'内容已更新，请刷新。'};
          if (operation === 'configure') Object.assign(experience,{enabled,project_enabled});
          if (operation === 'forget') experience.items = experience.items.filter(item=>item.id!==id);
          if (operation === 'clear') { experience.items = []; experience.skills = []; }
          if (operation.endsWith('_skill')) {
            const {versions} = experience.skills.find(item=>item.id===id);
            const target = versions.find(v=>v.version===revision);
            if (operation === 'activate_skill') {
              for (const v of versions) if (v.status==='active') v.status = 'archived';
              target.status = 'active';
            }
            if (operation === 'disable_skill') target.status = 'archived';
            if (operation === 'reject_skill') target.status = 'rejected';
          }
          experience.version += '1';
        }
        return {ok:true,experience:{...structuredClone(experience),has_project:!!project,
          active:!!project && experience.enabled && experience.project_enabled}};
      }
      if (name === 'environment') {
        if (payload.operation === 'save') {
          if (payload.mode === 'image' && !payload.custom_image.startsWith('sha256:')) return {ok:false,error:'无效的镜像 ID'};
          Object.assign(environment,{mode:payload.mode,custom_image:payload.custom_image,dockerfile:payload.dockerfile,
            kind:payload.mode === 'auto' ? 'uv' : payload.mode});
        }
        if (payload.operation === 'build') Object.assign(environment,{cached:true,size:4194304});
        if (payload.operation === 'clean') Object.assign(environment,{cached:false,size:0});
        if (payload.operation === 'host_sync') environment.host_key = '';
        return {ok:true,environment:structuredClone(environment)};
      }
      if (name === 'dependency') {
        state.dependency = null;
        state.busy = false;
      }
      if (name === 'run_report') return {ok:true,report:{metrics:{active_seconds:8,parallel_read_batches:2,edit_calls:1,edit_succeeded:1,signals:[],attribution:'completed_ungraded'},costUsd:null,cacheReceipts:0,effective:{version:7,format:'balanced',policy:'workspace'},plan:{steps:[{title:'读取仓库入口',status:'completed'}]}}};
      if (name === 'run_trace_json') return {ok:true,trace:{resourceSpans:[]}};
      if (name === 'save_connection') {
        const connection = {id:'fixture-connection',name:payload.name || '连接 1',
          base_url:payload.base_url,has_key:!!payload.api_key};
        state.savedConnections = [connection]; state.revision++;
        return {ok:true,connection};
      }
      if (name === 'open') {
        const session = state.sessions.find(row => row.id === payload.id);
        state.sessionId = session.id;
        state.title = session.title;
      }
      if (name === 'delete') {
        const [session] = state.sessions.splice(state.sessions.findIndex(row => row.id === payload.id),1);
        trash.unshift({...session,deletedAt:new Date().toISOString(),runs:2,purging:false,expired:false,
          expiresAt:new Date(Date.now()+7*86400000).toISOString()});
        state.sessionId = state.sessions[0]?.id || null;
      }
      if (name.startsWith('trash_')) {
        if (name !== 'trash_list') {
          const index = trash.findIndex(item => item.id === payload.id && item.deletedAt === payload.deletedAt);
          if (index === -1) return {ok:false,error:'会话已更改'};
          if (name === 'trash_purge' && !trash[index].purging) {
            trash[index].purging = true;
            return {ok:false,error:'Docker 暂不可用'};
          }
          const [session] = trash.splice(index,1);
          if (name === 'trash_restore') {
            state.sessions.unshift(session);
            state.sessionId = session.id;
            state.revision++;
          }
        }
        return {ok:true,trash:{items:structuredClone(trash),notice:''}};
      }
      if (name === 'list_rules') return {ok:true,rules:structuredClone(rules),canProject:true,maxChars:2048};
      if (name === 'save_rule') {
        if (payload.suggestionId) {
          if (payload.suggestionId !== state.ruleSuggestion?.id || payload.origin !== state.ruleSuggestion.origin) {
            return {ok:false,error:'偏好建议已失效'};
          }
          state.ruleSuggestion = null;
        }
        const rule = {id:payload.ruleId || 'rule-1',scope:payload.scope,text:payload.text,origin:payload.origin,version:payload.version+1};
        rules = [...rules.filter(r => r.id !== rule.id && !payload.replaceConflicts?.some(old => old.id === r.id)),rule];
      }
      if (name === 'forget_rule') rules = rules.filter(r=>r.id!==payload.ruleId);
      if (name === 'dismiss_rule_suggestion' && payload.id === state.ruleSuggestion?.id && payload.session === state.sessionId) {
        state.ruleSuggestion = null;
      }
      if (name === 'load_patch') return { ok: true, hash: 'test-hash', diff: '--- a/ledger/importer.py\n+++ b/ledger/importer.py\n+    if not row: continue\n' };
      if (name === 'detail') return { ok: true, text: payload.key === 'e2' ? '替换片段不匹配。' : 'ledger/importer.py' };
      if (name === 'visual_frame') return {ok:true,image:'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='};
      if (name === 'apply') {
        state.notice = '已写入 1 个文件。';
        state.environmentNotice = '依赖已变化';
        window.showAppliedEnvironment();
      }
      if (name === 'stop') { state.control.stopping = true; state.control.canSteer = false; }
      state.revision++;
      return { ok: true };
    },
  } };
  window.addEventListener('DOMContentLoaded', () => window.dispatchEvent(new Event('pywebviewready')));
}

async function eventually(check, label) {
  const deadline = Date.now() + 12000;
  while (Date.now() < deadline) {
    if (await check()) return;
    await sleep(80);
  }
  throw new Error('Timed out waiting for ' + label);
}

async function connect(url) {
  const ws = new WebSocket(url);
  await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
  const pending = new Map();
  let id = 0;
  ws.onmessage = ({ data }) => {
    const message = JSON.parse(data);
    if (pending.has(message.id)) {
      pending.get(message.id)(message);
      pending.delete(message.id);
    }
  };
  return async function send(method, params = {}) {
    const requestId = ++id;
    let timeout;
    try {
      const reply = new Promise((resolve, reject) => {
        pending.set(requestId, resolve);
        timeout = setTimeout(() => reject(Error('Timed out: ' + method)), 12000);
      });
      ws.send(JSON.stringify({ id: requestId, method, params }));
      const { result, error } = await reply;
      if (error) throw Error(error.message);
      return result;
    } finally {
      clearTimeout(timeout);
      pending.delete(requestId);
    }
  };
}

// Walk painted ancestors, since individual text nodes normally have transparent backgrounds.
function contrastOf(element) {
  function luminance(rgb) {
    const [r, g, b] = rgb.match(/[\d.]+/g).slice(0, 3).map(channel => {
      const value = Number(channel) / 255;
      return value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4;
    });
    return .2126 * r + .7152 * g + .0722 * b;
  }
  let painted = element;
  while (painted && getComputedStyle(painted).backgroundColor === 'rgba(0, 0, 0, 0)') painted = painted.parentElement;
  if (!painted) throw Error('No painted backdrop for ' + element.textContent);
  const foreground = luminance(getComputedStyle(element).color);
  const background = luminance(getComputedStyle(painted).backgroundColor);
  return { ratio: (Math.max(foreground, background) + .05) / (Math.min(foreground, background) + .05), background };
}

const executable = [process.env['ProgramFiles(x86)'], process.env.ProgramFiles, process.env.LOCALAPPDATA]
  .filter(Boolean).map(dir => path.join(dir, 'Microsoft/Edge/Application/msedge.exe')).find(existsSync);
assert.ok(executable, 'Microsoft Edge is required');
const profile = await mkdtemp(path.join(os.tmpdir(), 'coding-agent-render-'));
let browser;
try {
  spawn(executable, ['--headless=new', '--no-first-run', '--disable-background-networking', '--disable-extensions',
    '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank'], { windowsHide: true, stdio: 'ignore' }).unref();
  const activePort = path.join(profile, 'DevToolsActivePort');
  let port, browserPath;
  await eventually(async () => {
    try {
      [port, browserPath] = (await readFile(activePort, 'utf8')).trim().split(/\s+/);
      return /^\d+$/.test(port) && browserPath?.startsWith('/devtools/browser/');
    } catch (error) {
      if (['ENOENT','EBUSY','EPERM'].includes(error.code)) return false;
      throw error;
    }
  }, 'Edge debugger ready');
  const host = '127.0.0.1:' + port;
  browser = await connect('ws://' + host + browserPath);
  const pages = await (await fetch('http://' + host + '/json/list')).json();
  const send = await connect(pages.find(p => p.type === 'page').webSocketDebuggerUrl);
  async function evaluate(expression) {
    const { result, exceptionDetails } = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    if (exceptionDetails) throw Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
    return result.value;
  }
  const visible = selector => evaluate(`!!document.querySelector(${JSON.stringify(selector)})?.getBoundingClientRect().height`);
  const click = selector => evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
  const resize = (width, height, deviceScaleFactor = 1) => send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor, mobile: false });
  await resize(1440, 900);
  await send('Page.enable');
  await send('Page.addScriptToEvaluateOnNewDocument', { source: '(' + installFixture + ')()' });
  await send('Page.navigate', { url: pageURL });
  try {
    await eventually(() => evaluate("document.querySelector('#view')?.textContent.includes('已过滤空白行')"), 'live transcript');
  } catch (error) {
    console.error(await evaluate("({bridge:!!window.pywebview, location:location.href, problem:document.querySelector('#problem')?.textContent, view:document.querySelector('#view')?.textContent})"));
    throw error;
  }
  assert.ok(await evaluate("[...document.querySelectorAll('.answer strong')].some(el => el.textContent==='回归测试通过')"), 'assistant markdown renders as styled text');
  assert.ok(await evaluate("document.querySelector('#traceBody').textContent.includes('缺 1 份完整回执')"), 'unconfirmed budget visible beside confirmed usage');
  const shortcut = async (key,shift=false) => {
    const event = {key,code:'Key'+key.toUpperCase(),modifiers:shift ? 10 : 2,windowsVirtualKeyCode:key.toUpperCase().charCodeAt(0)};
    await send('Input.dispatchKeyEvent',{...event,type:'keyDown'});
    await send('Input.dispatchKeyEvent',{...event,type:'keyUp'});
  };
  const widthOfCenter = () => evaluate("document.querySelector('#conversation').clientWidth");
  const initialWidth = await widthOfCenter();
  await evaluate("document.querySelector('#message').value='保留草稿'; document.querySelector('#message').dispatchEvent(new Event('input'))");
  await click('#trace-close');
  const noTraceWidth = await widthOfCenter();
  assert.ok(noTraceWidth > initialWidth && !await visible('#inspector'));
  assert.ok(await visible('#turn') && await visible('#traceStatus'), 'history and status remain visible without the trace');
  await shortcut('b');
  assert.ok(await widthOfCenter() > noTraceWidth && !await visible('#sessions'), 'icon-only navigation releases space');
  assert.ok(await visible('#new') && await visible('#study-open') && await visible('#settings-open'));
  assert.ok(await visible('#skills-open'), 'skills remain available in compact navigation');
  const skillActions = () => evaluate("recordedActions.filter(a=>a.name==='skills').map(a=>a.payload)");
  await click('#skills-open');
  await eventually(() => visible('#skills-list button:enabled'),'project skills discovered');
  assert.ok(await evaluate("document.querySelector('#skills-scope-project').checked"));
  assert.equal(await evaluate("document.querySelectorAll('#skills-list li').length"),2,'project names shadow global duplicates');
  assert.match(await evaluate("document.querySelector('#skills-list li').textContent"),/当前项目优先/);
  assert.ok(!await evaluate("!!document.querySelector('#skills-skipped img')"), 'untrusted diagnostics are text');
  assert.match(await evaluate("document.querySelector('#skills-skipped li').textContent"),/全局/);
  assert.ok(await visible('#skills-skipped') && await visible('#skills-list small'));
  await click('#skills-file');
  await eventually(() => visible('#approval[open]'),'preview selected skill file');
  assert.equal((await skillActions()).at(-1).kind,'file');
  assert.equal((await skillActions()).at(-1).scope,'project');
  assert.match(await evaluate("document.querySelector('#confirmation-body').innerText"),/1 个文件/);
  assert.match(await evaluate("document.querySelector('#confirmation-body').innerText"),/直接写入原项目/);
  await click('#approval button[value=cancel]');
  assert.ok(!(await skillActions()).some(a=>a.operation==='import'));
  await click('#skills-folder');
  await eventually(() => visible('#approval[open]'),'preview packaged skill');
  assert.match(await evaluate("document.querySelector('#confirmation-body').innerText"),/3 个文件/);
  await click('#confirm');
  await eventually(() => visible('#skills-list li:nth-child(3) button:enabled'),'installed skill appeared');
  assert.deepEqual((await skillActions()).at(-1),{operation:'import',session:'session-1',
    project:'D:\\Projects\\ledger-tools',token:'choose-project-folder',scope:'project'});
  await click('#skills-scope-global');
  await click('#skills-file');
  await eventually(() => visible('#approval[open]'),'global name collision preview');
  assert.match(await evaluate("document.querySelector('#confirmation-body').innerText"),/优先使用同名的项目技能/);
  await click('#approval button[value=cancel]');
  await click('#skills-folder');
  await eventually(() => visible('#approval[open]'),'global folder preview');
  assert.equal((await skillActions()).at(-1).scope,'global');
  assert.match(await evaluate("document.querySelector('#confirmation-body').innerText"),/所有项目[\s\S]*全局技能库，不写入原项目/);
  // Even if the input changes underneath the modal, confirm the scope that was previewed.
  await evaluate("document.querySelector('#skills-scope-project').checked=true");
  await click('#confirm');
  await eventually(() => visible('#skills-list li:nth-child(4) button:enabled'),'global skill appeared');
  assert.deepEqual((await skillActions()).at(-1),{operation:'import',session:'session-1',
    project:'D:\\Projects\\ledger-tools',token:'choose-global-folder',scope:'global'});
  assert.match(await evaluate("document.querySelector('#skills-list li:nth-child(4)').textContent"),/全局/);
  await click('#skills-scope-global');
  if (screenshotDirectory) {
    await evaluate("Promise.all(document.getAnimations().map(a=>a.finished)).then(()=>true)");
    const {data} = await send('Page.captureScreenshot',{format:'png'});
    await writeFile(path.join(screenshotDirectory,'desktop-skills.png'),Buffer.from(data,'base64'));
  }
  await resize(375,650,1.25);
  assert.ok(await evaluate("document.querySelector('#skills').scrollWidth <= document.querySelector('#skills').clientWidth"));
  await click('#skills-list li:nth-child(3) button');
  const draft = () => evaluate("document.querySelector('#message').value");
  assert.equal(await draft(),'保留草稿$check-import ');
  assert.ok(await evaluate("document.activeElement.id==='message'"));
  await resize(1440,900);
  const editDraft = (text,offset=text.length)=>evaluate(`{
    const field=document.querySelector('#message');field.focus();field.value=${JSON.stringify(text)};
    field.setSelectionRange(${offset},${offset});field.dispatchEvent(new Event('input'));
  }`);
  const typeKey = async (key,windowsVirtualKeyCode)=>{
    for (const type of ['keyDown','keyUp']) await send('Input.dispatchKeyEvent',{type,key,code:key,windowsVirtualKeyCode});
  };
  await editDraft('用 $check-ui 检查页面，再用 $');
  await eventually(() => visible('#skill-options [aria-selected=true]'),'skill suggestions');
  assert.match(await evaluate("document.querySelector('#skill-options').textContent"),/当前项目优先[\s\S]*全局/);
  assert.ok(!await evaluate("!!document.querySelector('#skill-options img')"));
  if (screenshotDirectory) {
    const {data} = await send('Page.captureScreenshot',{format:'png'});
    await writeFile(path.join(screenshotDirectory,'desktop-skill-picker.png'),Buffer.from(data,'base64'));
  }
  await typeKey('ArrowDown',40);
  assert.equal(await evaluate("document.querySelector('#message').getAttribute('aria-activedescendant')"),'skill-option-1');
  await typeKey('ArrowUp',38);
  await typeKey('ArrowDown',40);
  await typeKey('Enter',13);
  assert.equal(await draft(),'用 $check-ui 检查页面，再用 $check-types ');
  assert.ok(!await visible('#skill-picker'));
  await editDraft('请用$check-u 后继续','请用$check-u'.length);
  await eventually(() => visible('#skill-options [aria-selected=true]'),'filtered names');
  assert.equal(await evaluate("document.querySelectorAll('#skill-options [role=option]').length"),1);
  await typeKey('Tab',9);
  assert.equal(await draft(),'请用$check-ui 后继续');
  assert.ok(!await visible('#skill-picker'));
  await editDraft('$check-');
  await eventually(() => visible('#skill-options [aria-selected=true]'),'IME test');
  await evaluate("document.querySelector('#message').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',isComposing:true}))");
  assert.equal(await draft(),'$check-');
  await typeKey('Escape',27);
  assert.ok(!await visible('#skill-picker'));
  await editDraft('$check-u');
  await eventually(() => visible('#skill-options [aria-selected=true]'),'click to complete');
  await click('#skill-options [role=option]');
  assert.equal(await draft(),'$check-ui ');
  assert.ok(!await evaluate("recordedActions.some(a=>a.name==='send')"),'picking a skill never submits a task');
  await editDraft('abc$check');
  assert.ok(!await visible('#skill-picker'));
  await evaluate("window.holdSkillList=true");
  await editDraft('请用$');
  await eventually(()=>evaluate("!!window.releaseSkills"),'skill suggestions pending');
  await typeKey('Enter',13);
  assert.ok(!await evaluate("recordedActions.some(a=>a.name==='send')"),'Enter does not submit during lookup');
  await evaluate("setSession('changed-while-loading');refresh()");
  await evaluate("window.holdSkillList=false; window.releaseSkills()");
  assert.ok(!await visible('#skill-picker'),'discard suggestions after session change');
  await evaluate("setSession('session-1');refresh()");
  await evaluate("switchSkillProject(true);refresh()");
  await editDraft('请用$qui');
  await eventually(() => visible('#skill-options [aria-selected=true]'),'global suggestions in another project');
  assert.match(await evaluate("document.querySelector('#skill-options').textContent"),/\$quick-review全局/);
  await typeKey('Tab',9);
  assert.equal(await draft(),'请用$quick-review ');
  await editDraft('$check');
  await eventually(() => visible('#skill-options [aria-selected=true]'),'global version resolves outside the original project');
  assert.equal(await evaluate("document.querySelectorAll('#skill-options [role=option]').length"),1);
  assert.match(await evaluate("document.querySelector('#skill-options').textContent"),/\$check-ui全局通用页面验收/);
  await typeKey('Escape',27);
  await click('#skills-open');
  await eventually(()=>visible('#skills-file:enabled'),'second project ready');
  assert.ok(await evaluate("document.querySelector('#skills-scope-project').checked"),'project defaults to local import');
  await evaluate("window.globalPathConflict = true");
  await click('#skills-refresh');
  await eventually(()=>visible('#skills-note'),'global reservation conflict');
  assert.match(await evaluate("document.querySelector('#skills-note').textContent"),/\.global-skills/);
  await click('#skills-scope-global');
  await click('#skills-file');
  await eventually(()=>visible('#approval[open]'),'blocked global lookup on current project');
  assert.match(await evaluate("document.querySelector('#confirmation-body').innerText"),/仅可在其他项目使用/);
  await click('#approval button[value=cancel]');
  await click('#skills-close');
  await editDraft('$');
  await eventually(()=>evaluate("document.querySelector('#skill-feedback').textContent.includes('.global-skills')"),'explain unavailable suggestions');
  await typeKey('Escape',27);
  await evaluate("window.globalPathConflict = false");
  await evaluate("switchSkillProject(false);refresh()");
  await editDraft('保留草稿');
  assert.ok(await visible('#experience-open'),'experience menu also available on compact sidebar');
  const experienceActions = () => evaluate("recordedActions.filter(a=>a.name==='experience').map(a=>a.payload)");
  await click('#experience-open');
  await eventually(() => visible('#exp-controls:enabled'),'experience loaded');
  assert.equal(await evaluate("document.querySelector('#exp-enabled').checked"),false);
  assert.equal(await evaluate("document.querySelector('#exp-allowed').checked"),true);
  assert.equal(await evaluate("document.querySelectorAll('#exp-list li').length"),2);
  assert.ok(!await evaluate("!!document.querySelector('#exp-list img')"),'experience renders plain text');
  await click('#exp-enabled');
  await eventually(() => visible('#exp-state[data-active=true]'),'global memory on');
  assert.deepEqual((await experienceActions()).at(-1),{operation:'configure',project:'D:\\Projects\\ledger-tools',
    session:'session-1',enabled:true,project_enabled:true,version:'v1'});
  await click('#exp-list summary');
  assert.match(await evaluate("document.querySelector('#exp-list .exp-reflection').innerText"),/下次修改后请复验。<img src=x>/);
  assert.match(await evaluate("document.querySelector('#exp-list').innerText"),/通过 2 次.*发现失败用例 1 次.*未找到测试 0 次/);
  assert.match(await evaluate("document.querySelector('#exp-list').innerText"),/89 \/ 100.*引用 4 次/);
  assert.match(await evaluate("document.querySelector('#exp-list').innerText"),/run_b{32}/);
  if (screenshotDirectory) {
    const {data} = await send('Page.captureScreenshot',{format:'png'});
    await writeFile(path.join(screenshotDirectory,'desktop-experience.png'),Buffer.from(data,'base64'));
  }
  const flow = status => '#exp-skill-list details[data-status='+status+']';
  const changeVersion = async (selector,operation,revision,expected) => {
    await click(selector);
    await click('#confirm');
    await eventually(() => visible(flow(expected)),operation+' resulted in '+expected);
    const call = (await experienceActions()).at(-1);
    assert.equal(call.id,'test-flow');
    assert.equal(call.operation,operation);
    assert.equal(call.revision,revision);
    assert.ok(call.version);
  };
  assert.match(await evaluate("document.querySelector('#exp-skill-count').textContent"),/1 待确认/);
  await click('#exp-workflows');
  assert.equal(await evaluate("document.querySelector('#exp-skill-list h4').innerText"),'src · pytest -q');
  await click(flow('pending')+' > summary');
  if (screenshotDirectory) {
    const {data} = await send('Page.captureScreenshot',{format:'png'});
    await writeFile(path.join(screenshotDirectory,'desktop-skill-versions.png'),Buffer.from(data,'base64'));
  }
  await click(flow('pending')+' .exp-sources summary');
  assert.match(await evaluate("document.querySelector('#exp-skill-list').innerText"),/run_e{32}/);
  assert.match(await evaluate("document.querySelector('#exp-skill-list pre').textContent"),/pytest <img src=x>/);
  assert.ok(!await visible('#exp-skill-list img'));
  await click(flow('pending')+' .send');
  assert.match(await evaluate("document.querySelector('#confirmation-body').innerText"),/v1 将归档/);
  await click('#approval button[value=cancel]');
  assert.ok(!(await experienceActions()).some(a=>a.operation==='activate_skill'));
  await changeVersion(flow('pending')+' .send','activate_skill',2,'archived');
  await click(flow('archived')+' > summary');
  assert.match(await evaluate("document.querySelector('#exp-skill-list').innerText"),/最近 32 次引用.*通过 3 次.*发现失败用例 1 次.*未找到测试 2 次/);
  await click(flow('archived')+' .send');
  await click('#confirm');
  await eventually(() => evaluate("document.querySelector('#exp-skill-list [data-status=active] > summary').textContent.startsWith('v1')"),'rollback to v1');
  assert.equal((await experienceActions()).at(-1).revision,1);
  await click('#exp-allowed');
  await eventually(() => visible('#exp-state[data-active=false]'),'project memory off');
  assert.equal((await experienceActions()).at(-1).project_enabled,false);
  assert.ok((await experienceActions()).at(-1).enabled);
  assert.ok(await visible('#exp-skills-paused'));
  await click(flow('archived')+' > summary');
  assert.ok(await visible(flow('archived')+' button:disabled'));
  await click(flow('active')+' > summary');
  await click(flow('active')+' button');
  await click('#confirm');
  await eventually(() => evaluate("document.querySelectorAll('#exp-skill-list [data-status=archived]').length===2"),'disable while paused');
  assert.equal((await experienceActions()).at(-1).operation,'disable_skill');
  await evaluate("proposeNextVersion()");
  await click('#exp-refresh');
  await eventually(() => visible(flow('pending')),'new candidate while paused');
  await click(flow('pending')+' > summary');
  assert.ok(await visible(flow('pending')+' button.send:disabled'));
  await changeVersion(flow('pending')+' button:not(.send)','reject_skill',3,'rejected');
  assert.ok(!await evaluate("!!document.querySelector('#exp-skill-list [data-status=rejected] button')"));
  await click('#exp-records');
  await evaluate("invalidateExperience()");
  await click('#exp-allowed');
  await eventually(() => visible('#exp-error'),'concurrent settings update');
  assert.ok(!await evaluate("document.querySelector('#exp-allowed').checked"),'failed update rolled back');
  await click('#exp-refresh');
  await eventually(() => visible('#exp-controls:enabled'),'experience refreshed');
  await click('#exp-list button');
  assert.match(await evaluate("document.querySelector('#confirmation-body').innerText"),/关联的提炼技能/);
  await click('#approval button[value=cancel]');
  assert.ok(!(await experienceActions()).some(a=>a.operation==='forget'));
  await click('#exp-list button');
  await click('#confirm');
  await eventually(() => evaluate("document.querySelectorAll('#exp-list li').length===1"),'forgot a single experience');
  assert.equal((await experienceActions()).at(-1).id,'case1');
  await resize(375,650,1.25);
  await click('#exp-workflows');
  await click(flow('archived')+' > summary');
  await click(flow('archived')+' .exp-sources summary');
  assert.ok(await evaluate("document.querySelector('#exp-skill-list').scrollWidth <= document.querySelector('#exp-skill-list').clientWidth"));
  await click('#exp-records');
  assert.ok(await evaluate("document.querySelector('#experience').scrollWidth <= document.querySelector('#experience').clientWidth"));
  await click('#exp-clear');
  assert.match(await evaluate("document.querySelector('#confirmation-body').innerText"),/1 个提炼的技能及全部版本/);
  await click('#approval button[value=cancel]');
  assert.ok(!(await experienceActions()).some(a=>a.operation==='clear'));
  await click('#exp-clear');
  await evaluate("setSession('different');refresh()");
  await click('#confirm');
  await eventually(() => visible('#exp-error'),'stale project rejected');
  assert.ok(!(await experienceActions()).some(a=>a.operation==='clear'));
  await evaluate("setSession('session-1');refresh()");
  await click('#exp-refresh');
  await eventually(() => visible('#exp-clear'),'experience readable after session switch');
  await click('#exp-clear');
  await click('#confirm');
  await eventually(() => visible('#exp-empty'),'cleared project experience');
  assert.equal((await experienceActions()).at(-1).operation,'clear');
  await click('#exp-workflows');
  assert.ok(await visible('#exp-skills-empty') && !await visible('#exp-clear'));
  await click('#exp-close');
  await resize(1440,900);
  assert.ok(await visible('#environment-open'));
  await click('#environment-open');
  await eventually(() => visible('#env-build'), 'inspect sandbox dependencies');
  assert.ok(await evaluate("document.querySelector('#env-summary').textContent.includes('uv.lock')"));
  assert.ok(await evaluate("document.querySelector('#env-summary').textContent.includes('未应用的补丁')"));
  assert.ok(!await visible('#env-sync'),'unapplied manifests cannot be installed on the host');
  await click('#env-packages summary');
  assert.ok(await evaluate("document.querySelector('#env-packages').innerText.includes('pytest')"));
  if (screenshotDirectory) {
    const { data } = await send('Page.captureScreenshot',{format:'png'});
    await writeFile(path.join(screenshotDirectory,'desktop-environment.png'),Buffer.from(data,'base64'));
  }
  const environmentActions = () => evaluate("recordedActions.filter(a=>a.name==='environment').map(a=>a.payload)");
  await click('#env-build');
  assert.ok(await evaluate("document.querySelector('#confirmation-body').textContent.includes('联网')"));
  await click('#approval button[value=cancel]');
  assert.deepEqual((await environmentActions()).map(a=>a.operation),['inspect']);
  await click('#env-build');
  await click('#confirm');
  await eventually(() => visible('#env-clean'),'cached project environment');
  assert.equal((await environmentActions()).at(-1).key,'sandbox-key');
  assert.match(await evaluate("document.querySelector('#env-cache').textContent"),/4 MiB/);
  await click('#env-build');
  await click('#confirm');
  assert.ok((await environmentActions()).at(-1).rebuild);
  await click('#env-clean');
  await click('#approval button[value=cancel]');
  assert.ok(!(await environmentActions()).some(a=>a.operation==='clean'));
  await click('#env-clean');
  await click('#confirm');
  await eventually(() => evaluate("document.querySelector('#env-clean').hidden"),'cleaned cache');
  await evaluate("showAppliedEnvironment({offline:true})");
  await click('#env-scan');
  await eventually(() => visible('#env-sync'),'host sync available after writeback with Docker offline');
  assert.ok(await visible('#env-details #env-docker-notice'));
  assert.ok(!await visible('#env-error') && !await visible('#env-build') && !await visible('#env-clean'));
  assert.equal(await evaluate("document.querySelector('#env-cache').textContent"),'缓存未检查');
  assert.equal(await evaluate("document.querySelector('#env-path-label').textContent"),'将安装到');
  assert.ok(!await visible('#env-entry') && !await visible('#env-usage'));
  await click('#env-sync');
  assert.match(await evaluate("document.querySelector('#confirmation-body').textContent"),/uv sync --locked/);
  await click('#approval button[value=cancel]');
  assert.ok(!(await environmentActions()).some(a=>a.operation==='host_sync'));
  await click('#env-sync');
  await click('#confirm');
  await eventually(() => evaluate("document.querySelector('#env-path-label').textContent === '本地环境路径'"),'isolated host environment path');
  assert.ok(await visible('#env-path') && !await visible('#env-sync'));
  assert.ok(await visible('#env-entry') && await visible('#env-usage') && !await visible('#env-host-command'));
  assert.equal(await evaluate("document.querySelector('#env-entry').value"),'D:\\Env\\ledger-tools\\.venv\\Scripts\\python.exe');
  assert.ok(await visible('#env-status') && !await visible('#env-error'));
  const sync = (await environmentActions()).at(-1);
  assert.equal(sync.key,'original-project-key');
  assert.equal(sync.session,'session-1');
  assert.ok(sync.project.endsWith('ledger-tools'));
  assert.ok(!('host_command' in sync),'host commands are always determined by the controller');
  await evaluate("showAppliedEnvironment({kind:'npm',ready:true})");
  await click('#env-scan');
  await eventually(() => evaluate("document.querySelector('#env-entry-label').textContent === '模块目录'"),'npm module location');
  assert.equal(await evaluate("document.querySelector('#env-entry').value"),'D:\\Env\\ledger-tools\\node_modules');
  assert.ok(!await visible('#env-docker-notice') && await visible('#env-build'));
  const chooseEnvironment = name => evaluate(`{const f=document.querySelector('#env-mode');f.value=${JSON.stringify(name)};f.dispatchEvent(new Event('change'));}`);
  await chooseEnvironment('image');
  assert.ok(await visible('#env-image') && !await visible('#env-build'));
  await click('#env-save');
  await eventually(() => visible('#env-error'),'invalid image error');
  await evaluate("document.querySelector('#env-image').value='sha256:'+'a'.repeat(64)");
  await click('#env-save');
  assert.equal((await environmentActions()).at(-1).custom_image,'sha256:'+'a'.repeat(64));
  assert.ok(!await visible('#env-build') && !await visible('#env-error'));
  await chooseEnvironment('dockerfile');
  assert.ok(await visible('#env-dockerfile'));
  await chooseEnvironment('devcontainer');
  assert.ok(await evaluate("document.querySelector('#env-help').textContent.includes('.devcontainer.json')"));
  await chooseEnvironment('base');
  await click('#env-save');
  assert.ok(!await visible('#env-build'));
  await chooseEnvironment('auto');
  await click('#env-save');
  await resize(375,650,1.25);
  await click('#env-scan');
  assert.ok(await evaluate("document.querySelector('#environment').scrollWidth <= document.querySelector('#environment').clientWidth"),'project environment fits narrow windows');
  await click('#env-close');
  await resize(1440,900);
  await shortcut('k');
  assert.ok(await visible('#sessions') && await evaluate("document.activeElement.id === 'search-input'"));
  await click('#search-close');
  await shortcut('l',true);
  assert.equal(await widthOfCenter(),initialWidth);
  assert.equal(await evaluate("document.querySelector('#message').value"),'保留草稿');
  await eventually(() => evaluate("recordedActions.filter(a => a.name==='set_panel').length === 4"), 'saved panel changes');
  assert.deepEqual(await evaluate("recordedActions.filter(a=>a.name==='set_panel').map(a=>a.payload)"), [
    {key:'hideTrace',value:true},{key:'compactSidebar',value:true},{key:'compactSidebar',value:false},{key:'hideTrace',value:false},
  ]);
  await evaluate("document.querySelector('#message').value=''; document.querySelector('#message').dispatchEvent(new Event('input'))");
  await click('#model-open');
  assert.equal(await evaluate("document.activeElement.name"), 'model');
  await click('#settings-cancel');
  await click('#mode-open');
  assert.equal(await evaluate("document.activeElement.name"), 'mode');
  await click('#settings-cancel');
  await click('#settings-open');
  await shortcut('b');
  assert.equal(await widthOfCenter(),initialWidth,'settings dialog does not leak keyboard shortcuts');
  assert.equal(await evaluate("document.querySelector('[name=connect_timeout_seconds]').value"), '30');
  assert.equal(await evaluate("document.querySelector('[name=read_timeout_seconds]').value"), '90');
  assert.match(await evaluate("document.querySelector('#fields').textContent"), /总时限为 180 秒/);
  const capturePreferences=async name=>{
    if(screenshotDirectory) {
      await new Promise(resolve=>setTimeout(resolve,180));
      const {data}=await send('Page.captureScreenshot',{format:'png'});
      await writeFile(path.join(screenshotDirectory,'settings-'+name+'.png'),Buffer.from(data,'base64'));
    }
  };
  assert.ok(!await visible('[name=h_browser]'));
  await capturePreferences('main');
  await resize(375,650,1.25);
  assert.ok(await evaluate("['#settings','#fields'].every(s=>{const e=document.querySelector(s);return e.scrollWidth<=e.clientWidth+1})"));
  await capturePreferences('narrow');
  await resize(1440,900);
  await click('[data-pref=execution]');
  assert.ok(!await visible('[name=h_prompt_caching]'));
  assert.ok(!await visible('[name=h_result_format] + small'));
  await capturePreferences('execution');
  await click('[data-page=execution] [data-open=tools]');
  assert.ok(await visible('[name=h_browser]'));
  await click('[name=h_browser]');
  await click('[name=h_view_image]');
  await capturePreferences('tools');
  await click('[data-page=tools] [data-open=vision]');
  assert.equal(await evaluate("document.querySelector('[name=h_vision_mode]').value"),'off');
  await evaluate("const settingChoice=document.querySelector('[name=h_vision_mode]');settingChoice.value='separate';settingChoice.dispatchEvent(new Event('change',{bubbles:true}))");
  assert.ok(await visible('[name=h_vision_model]'));
  await capturePreferences('vision');
  await click('.vision-create summary');
  await evaluate(`document.querySelector('.vision-create input[type=url]').value='https://images.test/v1';
    document.querySelector('.vision-create input[type=password]').value='fixture-image-only'`);
  await click('.vision-create .pref-add');
  await eventually(()=>evaluate("document.querySelector('[name=h_vision_connection]').value==='fixture-connection' && !document.querySelector('.vision-create input[type=password]').value"),'saved visual connection');
  await evaluate("document.querySelector('.vision-create input').value='invalid-url'");
  await evaluate("document.querySelector('[name=h_vision_mode]').value='main';document.querySelector('[name=h_vision_mode]').dispatchEvent(new Event('change',{bubbles:true}))");
  await click('#pref-back');
  assert.ok(await evaluate("document.querySelector('[name=h_request_dependency]').checked"));
  await click('[name=h_request_dependency]');
  await click('[data-pref=advanced]');
  await click('#mcp-example');
  assert.match(await evaluate("document.querySelector('[name=h_extra_toml]').value"), /url = "https:\/\/learn\.microsoft\.com\/api\/mcp"/);
  assert.ok(await evaluate("document.querySelector('#mcp-example').hidden"), 'example cannot replace existing TOML');
  assert.equal(await evaluate("document.querySelector('[name=h_result_format]').value"),'balanced');
  await evaluate("document.querySelector('[name=h_plan_mode]').value='readonly'; document.querySelector('[name=h_max_parallel_reads]').value='3'; document.querySelector('[name=read_timeout_seconds]').value='75'; document.querySelector('#settings-form .send').click()");
  await eventually(() => evaluate("recordedActions.some(a=>a.name==='settings' && a.payload.read_timeout_seconds===75 && a.payload.connect_timeout_seconds===30 && a.payload.harness.plan_mode===\'readonly\' && a.payload.harness.max_parallel_reads===3)"), 'saved timeout values');
  await eventually(() => evaluate("!document.querySelector('#settings').open"), 'settings closed');
  assert.ok(await evaluate("recordedActions.some(a=>a.name==='settings' && a.payload.harness.request_dependency===false)"));
  assert.ok(await evaluate("recordedActions.some(a=>a.name==='settings' && a.payload.harness.browser && a.payload.harness.view_image && a.payload.harness.vision_mode==='main')"));
  await click('#settings-open');
  await evaluate(`(() => {
    const f = document.querySelector('#settings-form').elements;
    f.model.value = '__new__'; f.model.dispatchEvent(new Event('change'));
    f.baseUrl.value = 'https://example.test/v1';
    f.apiKey.value = 'fixture-only';
  })()`);
  assert.equal(await evaluate("document.querySelector('[name=apiKey]').type"), 'password');
  assert.equal(await evaluate("document.querySelector('[name=input]').value"), '16384');
  await click('[name=saveConnection]');
  await eventually(() => evaluate("document.querySelector('[name=savedConnection]').value === 'fixture-connection' && !document.querySelector('[name=apiKey]').value"), 'standalone connection saved with no model');
  await click('#settings-cancel');
  await click('#settings-open');
  await evaluate(`(() => {
    const f = document.querySelector('#settings-form').elements;
    f.model.value = '__new__'; f.model.dispatchEvent(new Event('change'));
    f.savedConnection.value = 'fixture-connection'; f.savedConnection.dispatchEvent(new Event('change'));
    f.baseUrl.value = 'https://other.test/v1'; f.baseUrl.dispatchEvent(new Event('input'));
  })()`);
  assert.equal(await evaluate("document.querySelector('[name=savedConnection]').value"), '');
  await evaluate(`(() => {
    const f = document.querySelector('#settings-form').elements;
    f.savedConnection.value = 'fixture-connection'; f.savedConnection.dispatchEvent(new Event('change'));
    f.profileName.value = '测试模型'; f.modelId.value = 'vendor/chat';
  })()`);
  assert.equal(await evaluate("document.querySelector('[name=baseUrl]').value"), 'https://example.test/v1');
  await click('#settings-form .send');
  await eventually(() => evaluate("recordedActions.some(a=>a.name==='settings' && a.payload.custom?.model_id==='vendor/chat' && a.payload.custom.api_key==='' && a.payload.custom.connection_id==='fixture-connection')"), 'model reused saved connection');
  await eventually(() => evaluate("!document.querySelector('[name=apiKey]')"), 'password cleared');
  await evaluate("showVisuals([{path:'scene.html',ref:'one',ms:0},{path:'scene.html',ref:'two',ms:600,review:'发现错位'}])");
  await eventually(()=>visible('#view .visual-open'),'visual history');
  await click('#view .visual-open');
  await eventually(()=>evaluate("document.querySelector('#visual-stage img')?.naturalWidth===1"),'raster loaded');
  assert.match(await evaluate("document.querySelector('#visual-report').textContent"),/发现错位/);
  await click('#visual-frames button');
  await eventually(()=>evaluate("recordedActions.some(a=>a.name==='visual_frame' && a.payload.ref==='one')"),'first frame');
  await click('#visual-size');
  assert.ok(await visible('#visual-stage.full'));
  await click('#visual-close');
  await evaluate('showVisuals([]);showEnvironmentRequest()');
  await eventually(() => evaluate("document.querySelector('#view').innerText.includes('已检测到新的锁文件')"), 'in-run environment approval');
  assert.ok(await evaluate("document.querySelector('#environment-open').disabled"));
  assert.ok(await visible('#experience-open:enabled'),'experience switches remain available during tasks');
  await click('#experience-open');
  await eventually(() => visible('#exp-empty'),'manual forget survives reopen');
  assert.ok(await evaluate("!document.querySelector('#exp-allowed').checked"),'retained project opt-out');
  await click('#exp-allowed');
  await eventually(() => visible('#exp-state[data-active=true]'),'allow memory during task');
  await click('#exp-enabled');
  await eventually(() => visible('#exp-state[data-active=false]'),'disable memory during task');
  assert.equal((await experienceActions()).at(-1).enabled,false);
  await click('#exp-close');
  assert.match(await evaluate("document.querySelector('#view').innerText"),/联网安装/);
  assert.ok(!await evaluate("recordedActions.some(a=>a.name==='dependency')"));
  await click('.patch-card .patch-actions .send');
  await eventually(() => evaluate("recordedActions.some(a=>a.name==='dependency' && a.payload.request==='request-1' && a.payload.choice==='install') && !document.querySelector('#environment-open').disabled"),'approved in-run environment');
  await evaluate("showEnvironmentRequest('image')");
  await eventually(() => evaluate("document.querySelector('#view').innerText.includes('确认使用本机镜像')"),'local Dev Container image');
  assert.match(await evaluate("document.querySelector('#view').innerText"),/不联网，不构建/);
  assert.equal(await evaluate("document.querySelector('.patch-card .patch-actions .send').textContent"),'使用并继续');
  await click('.patch-card .patch-actions button:first-child');
  await eventually(() => evaluate("recordedActions.some(a=>a.name==='dependency' && a.payload.request==='request-2' && a.payload.choice==='skip') && !document.querySelector('#environment-open').disabled"),'skip local image');
  await evaluate("showExplicitRequest()");
  await eventually(() => evaluate("document.querySelector('#view').innerText.includes('模型申请安装依赖')"),'explicit dependency approval');
  const approvalText = await evaluate("document.querySelector('.patch-card').innerText");
  assert.match(approvalText,/Playwright \+ Chromium/);
  assert.match(approvalText,/playwright、pytest/);
  assert.match(approvalText,/打开 <img src=x> 检查布局/);
  assert.match(approvalText,/联网.*沙箱.*保留工作区.*重新启动.*Windows/);
  assert.ok(!await evaluate("document.querySelector('.patch-card img') || recordedActions.some(a=>a.payload?.request==='request-3')"));
  await click('.patch-card .patch-actions .send');
  await eventually(() => evaluate("recordedActions.some(a=>a.name==='dependency' && a.payload.request==='request-3' && a.payload.choice==='install') && !document.querySelector('#environment-open').disabled"),'approve explicit dependency request');
  const history = [
    {id:'session-1',title:'整理导入退款数据并检查空行导致的统计问题'.repeat(4),preview:'请用给出的 CSV 样本复现账单错误。'},
    {id:'session-2',title:'LongUnbrokenSessionTitle'.repeat(8)},
  ];
  await evaluate(`showSessions(${JSON.stringify(history)})`);
  await eventually(() => evaluate("document.querySelectorAll('#sessions .session').length === 2"), 'session titles');
  await click('#find-session');
  await send('Input.insertText',{text:'csv'});
  assert.equal(await evaluate("document.querySelectorAll('#sessions .session').length"),1,'case-insensitive search includes the first task');
  assert.ok(await visible('#delete'));
  await send('Input.insertText',{text:'不匹配'});
  assert.ok(!await visible('.session') && !await visible('#delete'));
  await send('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape',windowsVirtualKeyCode:27});
  assert.ok(!await visible('#search-input') && await visible('#sessions .session'));
  await click('#delete');
  assert.ok(await visible('#approval[open]'));
  assert.match(await evaluate("document.querySelector('#confirmation-body').textContent"),/7 天/);
  await click('#approval button[value="cancel"]');
  assert.ok(!await evaluate("recordedActions.some(a => a.name==='delete')"));
  await click('#delete');
  await click('#confirm');
  await eventually(()=>evaluate("document.querySelectorAll('.session').length===1 && !document.querySelector('#trash-open').disabled"),'move to trash');
  await click('#trash-open');
  await eventually(()=>visible('.trash-restore'),'restorable conversation');
  assert.match(await evaluate("document.querySelector('#trash-items').textContent"),/2 次提交 · 剩余 7 天/);
  await click('.trash-restore');
  await eventually(()=>evaluate("!document.querySelector('#trash').open && document.querySelector('.session[aria-current=true]')?.dataset.sessionId==='session-1' && document.activeElement.id==='message'"),'restore opens chat');
  for (const [width,height,scale] of [[1440,900,1],[1280,720,1.5],[1024,768,1.25],[901,650,1],[768,600,1],[375,812,1.5]]) {
    await resize(width,height,scale);
    if (width < 900) await click('button[data-pane="center"]');
    assert.ok(await evaluate("['.title','.compose-actions','.workspace-bar','.scroll'].every(s=>{const e=document.querySelector(s); return e.scrollWidth<=e.clientWidth+1;})"),'workspace controls fit at width '+width);
    if (width < 900) await click('button[data-pane="side"]');
    const metrics = await evaluate(`[...document.querySelectorAll('#sessions .session')].map(node => {
      const style = getComputedStyle(node);
      return {height:node.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom),
        line:parseFloat(style.lineHeight), truncated:node.scrollWidth > node.clientWidth,
        overflow:style.textOverflow, text:node.textContent, tooltip:node.title};
    })`);
    metrics.forEach((row,i) => {
      assert.ok(Math.abs(row.height - row.line) < 1, 'one visible line per session at width ' + width);
      assert.ok(row.truncated && row.overflow === 'ellipsis', 'long title ends in an ellipsis');
      assert.equal(row.text,history[i].title, 'button retains the full accessible name');
      assert.equal(row.tooltip,[history[i].title,history[i].preview].filter(Boolean).join('\n'));
    });
    assert.ok(await evaluate("document.querySelector('#sessions').scrollWidth <= document.querySelector('#sessions').clientWidth && document.documentElement.scrollWidth <= innerWidth"), 'session list fits the viewport');
  }
  await resize(1440,900);
  await evaluate("document.querySelectorAll('#sessions .session')[1].focus()");
  history[1].title = '提取退款批次摘要';
  await evaluate(`showSessions(${JSON.stringify(history)})`);
  await eventually(() => evaluate('document.activeElement.textContent === ' + JSON.stringify(history[1].title)), 'background title update keeps keyboard focus');
  const enter = {key:'Enter',code:'Enter',windowsVirtualKeyCode:13};
  await send('Input.dispatchKeyEvent',{...enter,type:'keyDown',text:'\r'});
  await send('Input.dispatchKeyEvent',{...enter,type:'keyUp'});
  await eventually(() => evaluate("document.querySelector('#sessions .session[aria-current=true]').dataset.sessionId === 'session-2'"), 'open a summarized session with Enter');
  await click('#delete');
  await click('#confirm');
  await eventually(()=>evaluate("document.querySelectorAll('.session').length===1 && !document.querySelector('#trash-open').disabled"),'second move to trash');
  await click('#trash-open');
  await eventually(()=>visible('.trash-purge'),'offer permanent removal');
  await resize(375,650,1.25);
  assert.ok(await evaluate("['trash','trash-items'].every(id=>{const e=document.getElementById(id);return e.scrollWidth<=e.clientWidth})"));
  await click('.trash-purge');
  assert.equal(await evaluate("document.activeElement.value"),'cancel');
  assert.match(await evaluate("document.querySelector('#confirmation-body').textContent"),/不.*原项目/);
  await click('#approval button[value=cancel]');
  assert.ok(!await evaluate("recordedActions.some(a=>a.name==='trash_purge')"));
  await evaluate('expireTrash()');
  await click('#trash-refresh');
  await eventually(()=>evaluate("document.querySelector('#trash-items').textContent.includes('已到期')"),'expired conversation');
  assert.ok(!await visible('.trash-restore'),'expired sessions are no longer restorable');
  await click('.trash-purge');
  await click('#confirm');
  await eventually(()=>visible('#trash-error'),'purge interruption');
  assert.ok(!await visible('.trash-restore'),'interrupted purge can only retry');
  assert.equal(await evaluate("document.querySelector('.trash-purge').textContent"),'重试清理');
  await click('.trash-purge');
  await click('#confirm');
  await eventually(()=>visible('#trash-items .empty'),'purge retry completed');
  console.log('Session trash, restore, expiry, confirmation and interrupted cleanup retry passed.');
  await click('#trash-close');
  await resize(1440,900);
  await evaluate("showSessions([{id:'session-1',title:'修复 CSV 空行导入'}])");
  await eventually(() => evaluate("document.querySelector('#sessions .session').title === '修复 CSV 空行导入'"), 'legacy session without preview');
  await click('#sessions .session');
  await eventually(() => evaluate("document.querySelector('#sessions .session[aria-current=true]')?.dataset.sessionId === 'session-1'"), 'restore selected session');
  assert.equal(await evaluate("document.activeElement.id"),'message','session opens ready to continue typing');
  await click('.user-message .remember');
  await eventually(() => visible('#rules[open]'), 'remember message dialog');
  assert.equal(await evaluate("document.querySelector('#rule-scope').value"), 'project');
  assert.ok(await evaluate("document.querySelector('#rule-text').value.includes('导入 CSV')"));
  await click('#rule-save');
  await eventually(() => evaluate("!document.querySelector('#rules').open && recordedActions.some(a=>a.name==='save_rule' && a.payload.origin==='task-source' && a.payload.scope==='project')"), 'remember for project');
  await click('.answer .remember');
  await eventually(() => visible('#rules[open]'), 'replace rule dialog');
  await evaluate("document.querySelector('#rule-target').value='rule-1'; document.querySelector('#rule-target').dispatchEvent(new Event('change'));");
  assert.ok(await evaluate("document.querySelector('#rule-text').value.includes('已过滤空白行')"), 'new message supplies replacement text');
  await evaluate("document.querySelector('#rule-scope').value='global'");
  await click('#rule-save');
  await eventually(() => evaluate("!document.querySelector('#rules').open && recordedActions.some(a=>a.name==='save_rule' && a.payload.ruleId==='rule-1' && a.payload.version===1 && a.payload.scope==='global')"), 'replace and move rule');
  await click('#rules-open');
  await eventually(() => visible('#rule-forget'), 'manage saved rules');
  assert.equal(await evaluate("document.querySelector('#rule-scope').value"), 'global');
  await click('#rule-forget');
  await click('#confirm');
  await eventually(() => evaluate("!document.querySelector('#rules').open && recordedActions.some(a=>a.name==='forget_rule' && a.payload.version===2)"), 'forget rule');
  await click('#traceBody [data-key="m2"]>summary');
  await click('#traceBody [data-key="e2"]>summary');
  await eventually(() => evaluate("document.querySelector('[data-key=e2] pre').textContent.includes('替换片段不匹配')"), 'failed tool details');
  await click('#trace-toggle');
  await click('#trace-toggle');
  assert.ok(await visible('[data-key=e2] pre'),'reopening the trace keeps nested tools expanded');
  for (const key of ['m1', 'delegation', 'helper', 'lookup']) {
    await click(`#traceBody [data-key="${key}"]>summary`);
  }
  await eventually(() => evaluate("document.querySelector('[data-key=delegation] [data-key=helper] [data-key=lookup] pre').textContent.includes('ledger/importer.py')"), 'nested read-only investigator evidence');
  assert.ok(await evaluate("[...document.styleSheets].some(sheet => sheet.href?.endsWith('/console.css')) && getComputedStyle(document.querySelector('.app-frame')).display==='grid'"), 'Swiss console stylesheet is loaded');
  for (const scheme of ['dark', 'light']) {
    await send('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-color-scheme', value: scheme }, { name: 'prefers-reduced-motion', value: 'reduce' }] });
    await evaluate('new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))');
    await eventually(() => evaluate("['--rail','--ink','--line'].every((token,i) => window.captionColors?.[i] === getComputedStyle(document.documentElement).getPropertyValue(token).trim())"), 'native title bar follows ' + scheme);
    assert.ok(await evaluate(`['.compose','.patch-card','.user-message p'].every(selector => {
      const style = getComputedStyle(document.querySelector(selector));
      return style.boxShadow === 'none' && parseFloat(style.borderTopLeftRadius) <= 4;
    })`), 'conversation uses flat surfaces');
    assert.ok(await evaluate(`['.session[aria-current=true]','.tabs [aria-pressed=true]'].every((selector,i) => {
      const style = getComputedStyle(document.querySelector(selector));
      return (i ? style.borderBottomColor : style.borderLeftColor) === style.color;
    })`), 'selected session and tab retain an ink rule');
    const textSelectors = '.session[aria-current=true],.tabs button,.remember,.review,.side-action,#mode-open';
    const controls = await evaluate(`[...document.querySelectorAll('${textSelectors}')].map(${contrastOf})`);
    for (const {ratio} of controls) assert.ok(ratio >= 4.5,`${scheme} control contrast ${ratio.toFixed(2)}`);
    const values = await evaluate(`[...document.querySelectorAll('.inspector summary,.inspector summary span,.inspector summary small')].filter(el => el.getBoundingClientRect().height && el.checkVisibility()).map(${contrastOf})`);
    assert.ok(values.length >= 2, 'trace rows are visible');
    for (const { ratio, background } of values) {
      assert.ok(ratio >= 4.5, `${scheme} trace contrast ${ratio.toFixed(2)}`);
      assert.equal(background < .5, scheme === 'dark', scheme + ' trace backdrop');
    }
    if (screenshotDirectory) {
      const { data } = await send('Page.captureScreenshot', { format: 'png' });
      await writeFile(path.join(screenshotDirectory, 'desktop-web-' + scheme + '.png'), Buffer.from(data, 'base64'));
    }
    console.log(scheme, 'trace contrast', Math.min(...values.map(v => v.ratio)).toFixed(2));
  }
  await send('Emulation.setEmulatedMedia', { features: [{ name: 'forced-colors', value: 'active' }] });
  await eventually(() => evaluate('window.captionColors?.length === 3 && captionColors.every(color => color === null)'), 'system title bar colors in high contrast');
  await send('Emulation.setEmulatedMedia', { features: [] });
  await click('[data-tab="patch"]');
  await eventually(() => evaluate("document.querySelector('#view').textContent.includes('if not row')"), 'patch contents');
  await click('#apply');
  await eventually(() => visible('#approval[open]'), 'approval dialog');
  await click('#approval button[value="cancel"]');
  await eventually(() => evaluate("!document.querySelector('#approval').open"), 'cancelled writeback');
  assert.ok(await evaluate("!recordedActions.some(a => a.name==='apply')"), 'cancel sends no writeback');
  await click('#apply');
  await eventually(() => visible('#approval[open]'), 'second approval dialog');
  await click('#confirm');
  try {
    await eventually(() => evaluate("recordedActions.some(a => a.name==='apply' && a.payload.id==='local-render-test' && a.payload.hash==='test-hash')"), 'approved patch on the bridge');
  } catch (error) {
    console.error(await evaluate("({actions:recordedActions, modal:document.querySelector('#approval').returnValue, problem:document.querySelector('#problem')?.textContent})"));
    throw error;
  }
  await eventually(() => visible('#environment-notice:enabled'),'host environment notice after writeback');
  await click('#environment-notice');
  await eventually(() => visible('#env-sync'),'host environment opened from notice');
  await click('#env-close');
  await resize(375, 812);
  await click('button[data-pane="trace"]');
  assert.ok(await visible('.inspector'), 'narrow-screen trace');
  assert.ok(await evaluate('document.documentElement.scrollWidth <= innerWidth'), 'no horizontal overflow');
  await click('#trace-close');
  assert.ok(!await visible('#inspector') && await visible('#conversation'), 'closing narrow trace returns to workspace');
  await click('[data-tab="chat"]');
  assert.ok(await visible('#message'), 'return to conversation');
  await evaluate("showProgress({turn:'m4',phase:'thinking',text:''})");
  await eventually(() => evaluate("document.querySelector('#live-status')?.textContent === '模型正在思考'"), 'thinking before text');
  await click('button[data-pane="side"]');
  await click('#skills-open');
  await eventually(()=>visible('#skills-list li'),'browse skills during task');
  assert.ok(await evaluate("[...document.querySelectorAll('#skills-list button,#skills-file,#skills-folder')].every(item=>item.disabled)"));
  await click('#skills-close');
  await click('button[data-pane="center"]');
  await editDraft('请用$');
  assert.ok(!await visible('#skill-picker'),'steering does not offer unsupported skills');
  await editDraft('');
  await evaluate("showProgress({turn:'m4',phase:'text',text:'第一段'})");
  await eventually(() => evaluate("document.querySelector('#live-text')?.textContent === '第一段'"), 'first text while busy');
  await evaluate("window.firstBody=document.querySelector('#live-text'); showProgress({turn:'m4',phase:'text',text:'第一段\\n第二段'})");
  await eventually(() => evaluate("firstBody === document.querySelector('#live-text') && firstBody.textContent.endsWith('第二段')"), 'update in place');
  await evaluate("showRuleSuggestion({id:'pref-1', origin:'task-source', text:'交付时说明测试结果。'})");
  await eventually(() => visible('#rule-suggestion'), 'pending preference in running chat');
  assert.ok(await evaluate("firstBody === document.querySelector('#live-text')"), 'suggestion preserves the live stream');
  assert.equal(await evaluate("recordedActions.filter(a=>a.payload.suggestionId).length"),0);
  await click('#rule-suggestion .send');
  await eventually(() => visible('#rules[open]'), 'preference review dialog');
  assert.equal(await evaluate("document.querySelector('#rule-text').value"), '交付时说明测试结果。');
  assert.equal(await evaluate("document.querySelector('#rule-scope').value"), 'project');
  await click('#rules-cancel');
  assert.ok(await visible('#rule-suggestion'), 'cancel keeps a pending proposal');
  assert.equal(await evaluate("recordedActions.filter(a=>a.payload.suggestionId).length"),0);
  await click('#rule-suggestion .send');
  await eventually(() => visible('#rules[open]'), 'reopen preference');
  await evaluate("document.querySelector('#rule-text').value='交付时附测试命令。'; document.querySelector('#rule-text').dispatchEvent(new Event('input')); document.querySelector('#rule-scope').value='global'");
  await click('#rule-save');
  await eventually(() => evaluate("!document.querySelector('#rule-suggestion') && recordedActions.some(a=>a.name==='save_rule' && a.payload.suggestionId==='pref-1' && a.payload.scope==='global' && a.payload.origin==='task-source' && a.payload.text==='交付时附测试命令。')"), 'save confirmed edited suggestion globally');
  await evaluate("showRuleSuggestion({id:'pref-2', origin:'answer-source', text:'使用编号列清单。'})");
  await eventually(() => visible('#rule-suggestion'), 'second suggestion');
  await click('#rule-suggestion button:first-child');
  await eventually(() => evaluate("!document.querySelector('#rule-suggestion') && recordedActions.some(a=>a.name==='dismiss_rule_suggestion' && a.payload.id==='pref-2' && a.payload.session==='session-1')"), 'dismiss without saving');
  assert.ok(await evaluate("!recordedActions.some(a=>a.name==='save_rule' && a.payload.suggestionId==='pref-2')"));
  const oldRules = [
    {id:'project-format',scope:'project',text:'交付时先给出完整表格。',version:2},
    {id:'project-summary',scope:'project',text:'总结一定要列成表格。',version:5},
    {id:'global-format',scope:'global',text:'默认用表格总结。',version:3},
  ];
  const suggestion = {id:'correction',origin:'new-preference',text:'交付时以一段简短文字总结。',conflicts:oldRules};
  async function openCorrection(rules, proposal) {
    await evaluate(`seedRules(${JSON.stringify(rules)}); showRuleSuggestion(${JSON.stringify(proposal)})`);
    await eventually(() => evaluate("document.querySelector('#rule-suggestion .send')?.textContent === '查看并替换…'"), 'matched replacement card');
    await click('#rule-suggestion .send');
    await eventually(() => visible('#rules[open]'), 'matched replacement dialog');
  }
  const selectValue = (selector,value) => evaluate(`{const field=document.querySelector(${JSON.stringify(selector)});field.value=${JSON.stringify(value)};field.dispatchEvent(new Event('change'));}`);
  const selectedIds = () => evaluate("Array.from(document.querySelectorAll('#rule-conflict-list input:checked'),box=>box.value)");
  const valueOf = id => evaluate(`document.querySelector(${JSON.stringify(id)}).value`);
  await openCorrection(oldRules,suggestion);
  assert.equal(await valueOf('#rule-target'),oldRules[0].id);
  assert.equal(await valueOf('#rule-text'),suggestion.text);
  assert.equal(await valueOf('#rule-scope'),'project');
  assert.deepEqual(await selectedIds(),oldRules.slice(0,2).map(rule=>rule.id));
  for (const rule of oldRules) assert.ok(await evaluate(`document.querySelector('#rule-conflict-list').innerText.includes(${JSON.stringify(rule.text)})`));
  await selectValue('#rule-target','');
  assert.deepEqual(await selectedIds(),[], 'new rule retains all existing rules');
  await selectValue('#rule-target','global-format');
  assert.equal(await valueOf('#rule-scope'),'global');
  assert.deepEqual(await selectedIds(),['global-format']);
  assert.ok(await evaluate("document.querySelector('#rule-impact').innerText.includes('所有项目')"));
  await selectValue('#rule-scope','project');
  assert.ok(await evaluate("document.querySelector('#rule-impact').innerText.includes('从其他项目移除')"));
  await click('#rule-conflict-list input[value="project-format"]');
  await click('#rule-save');
  await eventually(() => evaluate("!document.querySelector('#rule-suggestion')"), 'confirmed replacement');
  const replacement = await evaluate("recordedActions.find(a=>a.payload.suggestionId==='correction').payload");
  assert.equal(replacement.ruleId,'global-format');
  assert.equal(replacement.scope,'project');
  assert.equal(replacement.version,3);
  assert.deepEqual(replacement.replaceConflicts,[{id:'project-format',version:2}]);
  const old = oldRules[0];
  await openCorrection([{...old,version:old.version+1}],{...suggestion,id:'outdated',conflicts:[old]});
  assert.ok(await evaluate("document.querySelector('#rule-save').disabled && document.querySelector('#rules-error').innerText.includes('重新匹配')"));
  await click('#rules-cancel');
  await click('#rule-suggestion button:first-child');
  await eventually(() => evaluate("!document.querySelector('#rule-suggestion')"), 'dismiss stale suggestion');
  assert.ok(await evaluate("!recordedActions.some(a=>a.name==='save_rule' && a.payload.suggestionId==='outdated')"));
  const globalRule = oldRules[2];
  await openCorrection(oldRules,{...suggestion,id:'project-override',conflicts:[globalRule]});
  assert.equal(await valueOf('#rule-target'),globalRule.id,'single match chosen without a list search');
  assert.equal(await valueOf('#rule-scope'),'global');
  assert.ok(await evaluate("document.querySelector('#rule-impact').innerText.includes('所有项目')"));
  await selectValue('#rule-target','');
  assert.equal(await valueOf('#rule-scope'),'project');
  await click('#rule-save');
  await eventually(() => evaluate("!document.querySelector('#rule-suggestion')"), 'save selected project override');
  const override = await evaluate("recordedActions.find(a=>a.payload.suggestionId==='project-override').payload");
  assert.equal(override.ruleId,'');
  assert.equal(override.scope,'project');
  assert.deepEqual(override.replaceConflicts,[]);
  await evaluate("document.querySelector('#message').value='补充要求'; document.querySelector('#message').dispatchEvent(new Event('input'))");
  await click('#send');
  await eventually(() => evaluate("recordedActions.some(a => a.name==='steer' && a.payload.text==='补充要求' && a.payload.nonce.length===32)"), 'steer the current run');
  await click('#stop');
  await eventually(() => evaluate("document.querySelector('#stop').disabled && recordedActions.some(a => a.name==='stop' && a.payload.control==='active-job')"), 'stop the active job');
  await evaluate("showProgress(null)");
  await eventually(() => evaluate("!document.querySelector('#live-text') && document.querySelector('.answer strong') && !document.querySelector('#view').textContent.includes('第一段')"), 'final transcript replaces preview');
  await click('[data-tab="result"]');
  await click('.run-analysis button');
  await eventually(() => evaluate("document.querySelector('.run-analysis').textContent.includes('读取仓库入口')"),'selected run plan');
  await click('.run-analysis button:nth-of-type(2)');
  await eventually(() => evaluate("document.querySelector('.run-analysis').textContent.includes('resourceSpans')"),'local OTLP JSON');
  assert.ok(await visible('.acceptance'));
  for (const value of ['1 个文件变更','退出码 0','python -m pytest -q','目录 src','人工确认 Windows 文件选择器',
    'Python 语法检查失败','ledger/importer.py:12']) {
    assert.ok(await evaluate('document.querySelector(".acceptance").innerText.includes('+JSON.stringify(value)+')'),value);
  }
  await click('.acceptance .evidence-group summary');
  await eventually(() => evaluate('document.querySelector(".acceptance").innerText.includes("ledger/importer.py")'), 'actual changed file');
  await click('.acceptance .review');
  await eventually(() => visible('.diff'), 'diff from acceptance summary');
  assert.ok(await evaluate("document.querySelector('.patch-warning').textContent.includes('IndentationError')"));
  await resize(1340,820);
  await click('#new');
  await eventually(() => visible('#choose-folder'), 'new conversation with no project');
  await click('#skills-open');
  await eventually(()=>visible('#skills-file:enabled'),'global import available without a project');
  assert.ok(await evaluate("document.querySelector('#skills-scope-project').disabled && document.querySelector('#skills-scope-global').checked"));
  assert.equal(await evaluate("document.querySelectorAll('#skills-list li').length"),2);
  assert.ok(await evaluate("[...document.querySelectorAll('#skills-list button')].every(button=>button.disabled)"));
  await click('#skills-file');
  await eventually(()=>visible('#approval[open]'),'global preview without a project');
  assert.equal((await skillActions()).at(-1).scope,'global');
  await click('#confirm');
  await eventually(()=>visible('#skills-list li:nth-child(3)'),'global install without project');
  assert.deepEqual((await skillActions()).at(-1),{operation:'import',session:null,
    project:'',token:'choose-global-file',scope:'global'});
  assert.ok(await evaluate("[...document.querySelectorAll('#skills-list button')].every(button=>button.disabled)"));
  await click('#skills-close');
  assert.ok(await evaluate("document.querySelector('#environment-open').disabled"), 'environment requires a project');
  await click('#experience-open');
  await eventually(() => visible('#exp-controls:enabled'),'global controls without a project');
  assert.ok(!await visible('#exp-scope') && !await visible('#exp-history'));
  await click('#exp-enabled');
  await eventually(() => evaluate("document.querySelector('#exp-state').textContent.includes('选择项目')"),'global memory without project');
  assert.equal((await experienceActions()).at(-1).project,'');
  assert.equal((await experienceActions()).at(-1).session,null);
  await click('#exp-close');
  await click('#choose-folder');
  await eventually(() => visible('.starters button'), 'ready for first task');
  await click('#trace-toggle');
  assert.ok(!await visible('#inspector') && await visible('#sessions'));
  if (screenshotDirectory) {
    const { data } = await send('Page.captureScreenshot', {format:'png'});
    await writeFile(path.join(screenshotDirectory,'desktop-welcome.png'),Buffer.from(data,'base64'));
  }
  await click('#sidebar-toggle');
  await click('.starters button');
  assert.ok(await evaluate("document.activeElement.id === 'message' && document.querySelector('#message').value.includes('项目结构')"));
  assert.ok(!await evaluate("recordedActions.some(a=>a.name==='send')"),'starter adds an editable draft without sending');
  await resize(375,650,1.25);
  await click('button[data-pane=trace]');
  assert.ok(await visible('#inspector'),'compact desktop settings do not hide mobile trace');
  await click('button[data-pane=side]');
  assert.ok(await visible('#sessions'),'compact desktop settings do not hide mobile history');
  await resize(1340,820);
  assert.ok(!await visible('#inspector') && !await visible('#sessions') && await visible('#message'));
  console.log('Approval, layout, search and navigation passed.');
  await testSandbox({ evaluate, eventually, click, visible, resize, send, screenshotDirectory });
  await testStudyNotebook({ evaluate, eventually, click, visible, resize, send, screenshotDirectory });
} finally {
  if (browser) {
    await browser('Browser.close');
    assert.equal(path.dirname(path.resolve(profile)), path.resolve(os.tmpdir()));
    await rm(profile, { recursive: true, force: true, maxRetries: 12, retryDelay: 150 });
  }
}
