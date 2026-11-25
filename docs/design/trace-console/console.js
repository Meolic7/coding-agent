// All preview state is local to this page. No file access or model requests.
const $ = selector => document.querySelector(selector);
const copy = id => document.getElementById(id).content.cloneNode(true);
const sessions = [
  { title: '修复 CSV 空行导入', example: 'patch', messages: [], draft: '', tab: 'chat', applied: false },
  { title: '定位 CSV 表头读取', example: 'retry', messages: [], draft: '', tab: 'chat' }
];
let current = sessions[0];

function showPane(pane) {
  $('.app-frame').dataset.pane = pane;
  for (const button of document.querySelectorAll('.mobile button')) {
    button.setAttribute('aria-pressed', button.dataset.pane === pane);
  }
}

function paragraph(text, className) {
  const p = document.createElement('p');
  p.className = className;
  p.textContent = text;
  return p;
}

function renderView(tab) {
  current.tab = tab;
  const view = $('#view');
  for (const button of document.querySelectorAll('[data-tab]')) {
    button.setAttribute('aria-pressed', button.dataset.tab === tab);
  }
  view.replaceChildren();
  if (current.example === 'patch') view.append(copy(tab));
  if (current.example === 'retry') {
    if (tab === 'chat') view.append(copy('retryChat'));
    else view.append(paragraph(tab === 'patch' ? '这次代码调查没有产生文件变更。' : '已定位表头读取位置，详情见对话。', 'muted'));
  }
  if (tab === 'chat') {
    if (!current.example && !current.messages.length) view.append(paragraph('输入任务，开始这段对话。', 'empty'));
    for (const message of current.messages) {
      view.append(paragraph(message, 'user-message'), paragraph('消息已加入预览会话。', 'muted'));
    }
  } else if (!current.example) {
    view.append(paragraph(tab === 'patch' ? '当前会话还没有补丁。' : '当前会话还没有执行结果。', 'empty'));
  } else if (tab === 'patch' && current.applied) {
    $('#apply').disabled = true;
    $('#apply').textContent = '已模拟写回';
  }
  view.scrollTop = 0;
}

function renderHistory() {
  const list = $('#sessions');
  list.replaceChildren();
  for (const session of sessions) {
    const button = document.createElement('button');
    button.className = 'session';
    button.textContent = session.title;
    button.setAttribute('aria-current', current === session);
    button.addEventListener('click', () => openSession(session));
    list.append(button);
  }
}

function openSession(session) {
  current = session;
  $('#title').textContent = session.title;
  $('#count').textContent = session.example === 'patch' ? '2' : '0';
  $('#traceStatus').textContent = session.example ? '已完成' : '待运行';
  const trace = session.example === 'retry' ? 'retryTrace' : 'trace';
  $('#traceBody').replaceChildren(session.example ? copy(trace) : paragraph('执行后将在这里显示每轮的工具调用。', 'empty'));
  $('#message').value = session.draft;
  renderHistory();
  renderView(session.tab);
  showPane('center');
}

$('#new').addEventListener('click', () => {
  const session = {title:'新对话', messages:[], draft:'', tab:'chat'};
  sessions.unshift(session);
  openSession(session);
  $('#message').focus();
});
$('#message').addEventListener('input', event => { current.draft = event.target.value; });
$('#message').addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    $('#form').requestSubmit();
  }
});
$('#form').addEventListener('submit', event => {
  event.preventDefault();
  const message = $('#message').value.trim();
  if (!message) return;
  if (!current.example && !current.messages.length) {
    current.title = Array.from(message).slice(0,18).join('');
    $('#title').textContent = current.title;
    renderHistory();
  }
  current.messages.push(message);
  current.draft = '';
  $('#message').value = '';
  renderView('chat');
  $('#view').scrollTop = $('#view').scrollHeight;
  $('#message').focus();
});
document.addEventListener('click', event => {
  const button = event.target.closest('button');
  if (!button) return;
  if (button.dataset.tab || button.dataset.view) renderView(button.dataset.tab || button.dataset.view);
  if (button.dataset.pane) showPane(button.dataset.pane);
  if (button.id === 'apply') {
    $('#approval').returnValue = 'cancel';
    $('#approval').showModal();
  }
});
$('#approval').addEventListener('close', () => {
  if ($('#approval').returnValue === 'apply') {
    current.applied = true;
    renderView('patch');
  }
});
openSession(current);
