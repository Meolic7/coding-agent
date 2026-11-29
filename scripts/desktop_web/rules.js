'use strict';

let ruleEditor = null;

function ruleSuggestionCard(suggestion) {
  const session = state.sessionId;
  const card = el('article','patch-card');
  card.id = 'rule-suggestion';
  card.setAttribute('aria-labelledby','rule-suggestion-title');
  const title = el('strong','','要记住这条偏好吗？');
  title.id = 'rule-suggestion-title';
  const actions = el('div','patch-actions');
  actions.append(
    button('忽略','',() => mutate('dismiss_rule_suggestion',{id:suggestion.id,session})),
    button('选择保存范围…','send',() => openRuleDialog(suggestion,suggestion.text,suggestion.id))
  );
  card.append(title,el('p','suggestion-text',suggestion.text),actions);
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
    ruleEditor = {binding, msg, excerpt, suggestionId, draft:excerpt || msg?.text || '', ...result, saving:false};
    const target = $('#rule-target');
    target.replaceChildren(new Option('新增一条规则',''));
    for (const rule of result.rules) {
      const label = rule.scope === 'global' ? '所有项目' : '仅当前项目';
      target.add(new Option(label + ' · ' + rule.text.replace(/\s+/g,' ').slice(0,60),rule.id));
    }
    target.value = existing?.id || (!msg && result.rules[0]?.id) || '';
    $('#rules-title').textContent = suggestionId ? '确认提炼的偏好' : msg ? '记住这条' : '已记住的规则';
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
  return ruleEditor.rules.find(rule => rule.id === $('#rule-target').value);
}

function selectRule() {
  const rule = selectedRule();
  const {msg, draft, excerpt, canProject} = ruleEditor;
  $('#rule-scope').value = rule?.scope || (canProject ? 'project' : 'global');
  $('#rule-text').value = rule && (!msg || (!excerpt && msg.origin === rule.origin)) ? rule.text : draft;
  $('#rule-forget').hidden = !rule || !!ruleEditor.suggestionId;
  $('#rule-save').textContent = rule ? '更新规则' : '保存规则';
  message($('#rules-error'),'');
  ruleLength();
}

function ruleLength() {
  const length = Array.from($('#rule-text').value.trim()).length;
  const limit = ruleEditor.maxChars;
  $('#rule-count').textContent = length > limit ? '请精简至 '+limit+' 字以内（当前 '+length+' 字）' : length+' / '+limit+' 字';
  $('#rule-count').classList.toggle('over-limit',length > limit);
  $('#rule-save').disabled = !length || length > limit || ruleEditor.saving;
}

async function submitRule(forget = false) {
  const editor = ruleEditor;
  if (!editor || editor.saving) return;
  const rule = selectedRule();
  const payload = {...editor.binding, ruleId:rule?.id || '', version:rule?.version || 0};
  if (!forget) Object.assign(payload, {
    text:$('#rule-text').value.trim(), scope:$('#rule-scope').value, origin:editor.msg?.origin || ''
  });
  if (editor.suggestionId) payload.suggestionId = editor.suggestionId;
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
$('#rule-text').addEventListener('input',ruleLength);
$('#rule-target').addEventListener('change',selectRule);
$('#rules-form').addEventListener('submit',event=>{ event.preventDefault(); submitRule(); });
$('#rule-forget').addEventListener('click',()=>{
  const rule = selectedRule();
  if (rule) confirmAction('忘记这条规则？',rule.text,'忘记规则',()=>submitRule(true));
});
