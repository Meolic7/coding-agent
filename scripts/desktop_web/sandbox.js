'use strict';

(() => {
  const dialog = $('#sandbox'), confirm = $('#sandbox-confirm');
  const items = $('#sandbox-items'), auto = $('#sandbox-auto'), all = $('#sandbox-all');
  const review = $('#sandbox-review'), clear = $('#sandbox-clear'), refresh = $('#sandbox-refresh');
  const kind = $('#sandbox-kind'), filter = $('#sandbox-filter'), search = $('#sandbox-search');
  const status = $('#sandbox-status'), error = $('#sandbox-error');
  const labels = {container:'容器', volume:'工作卷', image:'镜像', cache:'构建缓存'};
  const selected = new Set();
  let snapshot = null, visible = [], pending = false, reviewed = null;

  function bytes(n) {
    if (!Number.isFinite(n) || n < 0) return '未知';
    const units = ['B','KB','MB','GB','TB'];
    let i = 0;
    while (n >= 1000 && i < units.length-1) { n /= 1000; i++; }
    return n.toLocaleString('zh-CN',{maximumFractionDigits:2}) + ' ' + units[i];
  }

  function estimate(rows, prefix = '已选') {
    const known = rows.filter(item => item.size != null);
    const size = bytes(known.reduce((sum,item) => sum + item.size,0));
    const missing = rows.length - known.length;
    if (!rows.length) return '尚未选择资源';
    const total = prefix + ' ' + rows.length + ' 项';
    return total + (known.length ? ' · 预计释放 ' + size : '') + (missing ? ' · ' + missing + ' 项大小未知' : '');
  }

  function eligible(item) {
    return item.eligible === true && ['container','volume'].includes(item.kind);
  }

  function selection() {
    return snapshot.items.filter(item => selected.has(item.key));
  }

  function sync() {
    const available = visible.filter(eligible);
    const checked = available.filter(item => selected.has(item.key)).length;
    all.checked = checked > 0 && checked === available.length;
    all.indeterminate = checked > 0 && checked < available.length;
    all.disabled = !available.length;
    clear.hidden = !selected.size;
    review.disabled = pending || !selected.size;
    const hidden = selected.size - checked;
    $('#sandbox-estimate').textContent = estimate(selection()) + (hidden ? ' · 含筛选外 ' + hidden + ' 项' : '');
  }

  function render() {
    const term = search.value.trim().toLowerCase();
    visible = snapshot.items.filter(item =>
      (!kind.value || item.kind === kind.value) &&
      (!filter.value || eligible(item) === (filter.value === 'eligible')) &&
      (!term || [item.name,item.group,item.reason,item.state].some(s => s.toLowerCase().includes(term)))
    );
    $('#sandbox-matches').textContent = visible.length + ' 项';
    const rows = document.createDocumentFragment();
    for (const item of visible) {
      const row = el('li'), label = el('label');
      const check = el('input');
      check.type = 'checkbox';
      check.disabled = !eligible(item);
      check.checked = selected.has(item.key);
      check.addEventListener('change',() => {
        if (check.checked) selected.add(item.key);
        else selected.delete(item.key);
        sync();
      });
      const main = el('span');
      main.append(el('code','',item.name),el('small','',labels[item.kind] + ' · ' + item.group + ' · ' + item.state));
      const policy = el('span');
      const decision = eligible(item) ? '可清理' : item.kind === 'image' ? '仅查看' : '受保护';
      policy.append(el('strong',eligible(item) ? 'sandbox-ready' : '',decision),el('small','',item.reason));
      label.append(check,main,policy,el('span','sandbox-size',bytes(item.size)));
      row.append(label);
      rows.append(row);
    }
    if (!visible.length) rows.append(el('li','sandbox-empty',
      snapshot.items.length ? '没有匹配的资源，请调整筛选条件。' : '尚未发现本应用的沙箱资源。'));
    items.replaceChildren(rows);
    items.scrollTop = 0;
    sync();
  }

  function setBusy(busy) {
    pending = busy;
    refresh.disabled = auto.disabled = busy;
    $('#sandbox-body').setAttribute('aria-busy',String(busy));
    review.disabled = busy || !selected.size;
  }

  async function scan(plan = null) {
    if (pending) return;
    setBusy(true);
    $('#sandbox-progress').hidden = false;
    $('#sandbox-body').hidden = $('#sandbox footer').hidden = true;
    dialog.scrollTop = 0;
    selected.clear();
    snapshot = null;
    message(error,'');
    let outcome = '', issue = '';
    if (plan) {
      message(status,'正在重新核对并清理所选资源…');
      try {
        const result = await request('sandbox_clean',plan);
        outcome = result.message || '已清理 ' + result.removed + ' 项，跳过 ' + result.skipped + ' 项。';
      } catch (e) {
        issue = e.message || '清理未完成，请核对资源状态。';
      }
    }
    message(status,'正在读取 Docker 资源…');
    try {
      const {sandbox} = await request('sandbox_scan');
      snapshot = sandbox;
      auto.checked = sandbox.auto;
      $('#sandbox-totals').replaceChildren(...sandbox.totals.map(total => {
        const group = el('div'), name = el('dt','',labels[total.kind]);
        name.append(el('small','',format.format(total.count)));
        group.append(name,el('dd','',bytes(total.size)));
        return group;
      }));
      const offline = !sandbox.token;
      $('#sandbox-usage').hidden = $('#sandbox-totals').hidden = !sandbox.totals.length;
      $('#sandbox-body').classList.toggle('offline',offline);
      $('#sandbox-resources').hidden = offline;
      const candidates = sandbox.items.filter(eligible);
      $('#sandbox-count').textContent = sandbox.items.length + ' 项 · ' +
        (candidates.length ? estimate(candidates,'可清理') : '暂无可清理项');
      message($('#sandbox-notice'),sandbox.notice || (offline ? 'Docker 暂不可用，请启动 Docker Desktop 后刷新。' : ''));
      render();
      $('#sandbox-body').hidden = false;
      $('#sandbox footer').hidden = offline;
    } catch (e) {
      issue = [issue,e.message || '读取失败，请刷新重试。'].filter(Boolean).join('\n');
    } finally {
      $('#sandbox-progress').hidden = true;
      setBusy(false);
      message(status,outcome);
      message(error,issue);
    }
  }

  $('#sandbox-open').addEventListener('click',() => {
    dialog.showModal();
    if (pending) return;
    kind.value = filter.value = search.value = '';
    scan();
  });
  $('#sandbox-close').addEventListener('click',() => dialog.close());
  refresh.addEventListener('click',() => scan());
  auto.addEventListener('change',async () => {
    setBusy(true);
    message(status,'正在保存清理设置…');
    message(error,'');
    try {
      const result = await request('sandbox_auto',{enabled:auto.checked});
      auto.checked = result.auto;
      message(status,auto.checked ? '已开启启动时重试清理。' : '已关闭启动时重试，新任务仍会在导出核验后清理。');
    } catch (e) {
      auto.checked = !auto.checked;
      message(status,'');
      message(error,e.message || '未能保存清理设置。');
    } finally {
      setBusy(false);
    }
  });
  kind.addEventListener('change',render);
  filter.addEventListener('change',render);
  search.addEventListener('input',render);
  all.addEventListener('change',() => {
    items.querySelectorAll('input:enabled').forEach(check => { check.checked = all.checked; });
    for (const item of visible.filter(eligible)) {
      if (all.checked) selected.add(item.key);
      else selected.delete(item.key);
    }
    sync();
  });
  clear.addEventListener('click',() => {
    selected.clear();
    items.querySelectorAll('input:checked').forEach(check => { check.checked = false; });
    sync();
  });
  review.addEventListener('click',() => {
    if (pending || !selected.size) return;
    const rows = selection();
    reviewed = {token:snapshot.token,keys:rows.map(item => item.key)};
    $('#sandbox-plan').replaceChildren(...rows.map(item => {
      const row = el('li');
      row.append(el('code','',item.name),el('small','',labels[item.kind] + ' · ' + item.group + ' · ' + bytes(item.size)));
      return row;
    }));
    $('#sandbox-summary').textContent = estimate(rows);
    confirm.returnValue = '';
    confirm.showModal();
    $('#sandbox-plan').scrollTop = 0;
  });
  confirm.addEventListener('close',() => {
    if (confirm.returnValue === 'confirm' && reviewed) scan(reviewed);
    reviewed = null;
  });
})();
