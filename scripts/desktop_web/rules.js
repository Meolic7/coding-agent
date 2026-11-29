'use strict';

let ruleEditor = null;
const ruleScope = scope => scope === 'global' ? '所有项目' : '仅当前项目';

function oldRuleText(rule, note = '') {
  const body = el('span','suggestion-text');
  body.append(el('small','',[ruleScope(rule.scope),note].filter(Boolean).join(' · ')),document.createTextNode(rule.text));
  return body;
}

function ruleSuggestionCard(suggestion) {
  const session = state.sessionId;
  const conflicts = suggestion.conflicts || [];
  const card = el('article','patch-card');
  card.id = 'rule-suggestion';
  card.setAttribute('aria-labelledby','rule-suggestion-title');
  const title = el('strong','',conflicts.length ? '用这条新偏好替换旧规则？' : '要记住这条偏好吗？');
  title.id = 'rule-suggestion-title';
  const actions = el('div','patch-actions');
  actions.append(
    button('忽略','',() => mutate('dismiss_rule_suggestion',{id:suggestion.id,session})),
    button(conflicts.length ? '查看并替换…' : '选择保存范围…','send',() => openRuleDialog(suggestion,suggestion.text,suggestion.id))
  );
  card.append(title,el('p','suggestion-text',suggestion.text));
  if (conflicts.length) {
    const details = el('details','matched-rules');
    details.open = conflicts.length === 1;
    const list = el('ul');
    for (const rule of conflicts) {
      const item = el('li');
      item.append(oldRuleText(rule));
      list.append(item);
    }
    details.append(el('summary','',`可能冲突的旧规则（${conflicts.length}）`),list);
    card.append(details);
  }
  card.append(actions);
  return card;
}

async function openRuleDialog(msg = null, excerpt = '', suggestionId = null) {
  if (!state || $('#rules').open) return;
  const binding = {session:state.sessionId, project:state.project};
  try {
    const result = await request('list_rules',binding);
    if (binding.session !== state.sessionId || binding.project !== state.project || $('#rules').open) return;
    if (suggestionId && suggestionId !== state.ruleSuggestion?.id) return;
    const existing = msg && result.rules.find(rule => rule.origin === msg.origin);
    const conflicts = (suggestionId && msg?.conflicts || []).map(snapshot => ({
      ...snapshot, stale:!result.rules.some(rule => rule.id === snapshot.id && rule.version === snapshot.version)
    }));
    ruleEditor = {binding, msg, excerpt, suggestionId, conflicts, draft:excerpt || msg?.text || '', ...result, saving:false};
    const target = $('#rule-target');
    target.replaceChildren(new Option('新增一条规则',''));
    const others = result.rules.filter(rule => !conflicts.some(match => match.id === rule.id));
    for (const rule of [...conflicts,...others]) {
      const label = ruleScope(rule.scope) + (rule.stale ? ' · 匹配已过期' : '');
      target.add(new Option(label + ' · ' + rule.text.replace(/\s+/g,' ').slice(0,60),rule.id));
    }
    target.value = conflicts[0]?.id || existing?.id || (!msg && result.rules[0]?.id) || '';
    $('#rules-title').textContent = conflicts.length ? '确认替换旧规则' : suggestionId ? '确认提炼的偏好' : msg ? '记住这条' : '已记住的规则';
    $('#rule-target-label').textContent = msg ? '新增或替换已有规则' : '选择规则';
    $('#rule-scope option[value=project]').disabled = !result.canProject;
    selectRule();
    $('#rules').showModal();
    (msg ? $('#rule-text') : target).focus();
  } catch (error) {
    message($('#problem'),error.message || String(error));
  }
}

function selectedRule() {
  const key = $('#rule-target').value;
  return ruleEditor.conflicts.find(match => match.id === key) || ruleEditor.rules.find(rule => rule.id === key);
}

function renderConflicts(primary) {
  const {conflicts} = ruleEditor;
  const list = $('#rule-conflict-list');
  list.replaceChildren();
  $('#rule-conflicts').hidden = !conflicts.length;
  for (const old of conflicts) {
    const matched = conflicts.includes(primary);
    const main = old === primary;
    const label = el('label','conflict-choice');
    const box = el('input');
    box.type = 'checkbox';
    box.value = old.id;
    box.disabled = !matched || primary.stale || main || old.stale;
    box.checked = matched && !primary.stale && !old.stale && old.scope === primary.scope;
    const note = old.stale ? '已变更或移除' : main ? '主要替换项' : matched ? '可一并替换' : '';
    label.append(box,oldRuleText(old,note));
    list.append(label);
  }
}

function checkedExtras(rule) {
  const keys = new Set(Array.from(document.querySelectorAll('#rule-conflict-list input:checked:not(:disabled)'), box => box.value));
  return ruleEditor.conflicts.filter(old => old.id !== rule?.id && keys.has(old.id));
}

function updateRuleImpact() {
  const rule = selectedRule();
  const {conflicts} = ruleEditor;
  const selected = rule ? [rule,...checkedExtras(rule)] : [];
  const hasGlobal = selected.some(old => old.scope === 'global');
  const scope = $('#rule-scope').value;
  let info = '';
  if (conflicts.length && !rule?.stale) {
    info = rule ? `确认后将用新内容替换 ${selected.length} 条旧规则。` : '将另存为一条新规则，已有规则会继续生效。';
    if (hasGlobal && scope === 'project') {
      info += '所选全局旧规则会从其他项目移除。若想让其他项目保留原规则，可选「新增一条规则」。';
    } else if (scope === 'global') {
      info += '新内容会影响所有项目。';
    }
  }
  message($('#rule-impact'),info);
}

function selectRule() {
  const rule = selectedRule();
  const {msg, draft, excerpt, canProject} = ruleEditor;
  $('#rule-scope').value = rule?.scope || (canProject ? 'project' : 'global');
  $('#rule-text').value = rule && (!msg || (!excerpt && msg.origin === rule.origin)) ? rule.text : draft;
  $('#rule-forget').hidden = !rule || !!ruleEditor.suggestionId;
  $('#rule-save').textContent = rule && ruleEditor.conflicts.length ? '确认替换' : rule ? '更新规则' : '保存规则';
  renderConflicts(rule);
  updateRuleImpact();
  message($('#rules-error'),rule?.stale ? '这条旧规则已变更或移除。请关闭确认框，忽略这条建议，再发送一次改口要求以重新匹配。' : '');
  ruleLength();
}

function ruleLength() {
  const length = Array.from($('#rule-text').value.trim()).length;
  const limit = ruleEditor.maxChars;
  $('#rule-count').textContent = length > limit ? '请精简至 '+limit+' 字以内（当前 '+length+' 字）' : length+' / '+limit+' 字';
  $('#rule-count').classList.toggle('over-limit',length > limit);
  $('#rule-save').disabled = !length || length > limit || !!selectedRule()?.stale || ruleEditor.saving;
}

async function submitRule(forget = false) {
  const editor = ruleEditor;
  if (!editor || editor.saving) return;
  const rule = selectedRule();
  if (rule?.stale) return;
  const payload = {...editor.binding, ruleId:rule?.id || '', version:rule?.version || 0};
  if (!forget) Object.assign(payload, {
    text:$('#rule-text').value.trim(), scope:$('#rule-scope').value, origin:editor.msg?.origin || ''
  });
  if (editor.suggestionId) payload.suggestionId = editor.suggestionId;
  if (editor.conflicts.length) payload.replaceConflicts = checkedExtras(rule).map(({id,version}) => ({id,version}));
  editor.saving = true;
  $('#rule-forget').disabled = true;
  ruleLength();
  try {
    await request(forget ? 'forget_rule' : 'save_rule',payload);
    if (ruleEditor === editor && $('#rules').open) $('#rules').close();
    await refresh();
  } catch (error) {
    if (ruleEditor === editor) message($('#rules-error'),error.message || String(error));
  } finally {
    editor.saving = false;
    $('#rule-forget').disabled = false;
    if (ruleEditor === editor) ruleLength();
  }
}

$('#rules-open').addEventListener('click',()=>openRuleDialog());
$('#rules-cancel').addEventListener('click',()=>$('#rules').close());
$('#rules').addEventListener('close',()=>{ if (!$('#rules').open) ruleEditor = null; });
$('#rule-text').addEventListener('input',()=>{
  if (ruleEditor?.suggestionId) ruleEditor.draft = $('#rule-text').value;
  ruleLength();
});
$('#rule-scope').addEventListener('change',updateRuleImpact);
$('#rule-conflict-list').addEventListener('change',updateRuleImpact);
$('#rule-target').addEventListener('change',selectRule);
$('#rules-form').addEventListener('submit',event=>{ event.preventDefault(); submitRule(); });
$('#rule-forget').addEventListener('click',()=>{
  const rule = selectedRule();
  if (rule) confirmAction('忘记这条规则？',rule.text,'忘记规则',()=>submitRule(true));
});
