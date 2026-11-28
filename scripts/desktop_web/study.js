'use strict';

(() => {
  let notebook, busy = false, reading = null, askToken = null;
  const draft = new Map();
  const get = id => document.getElementById(id);
  const unit = kind => ['pdf','pptx'].includes(kind) ? '页' : '段';

  async function api(name, data = {}) {
    const reply = await window.pywebview.api.study(name,data);
    if (!reply.ok) throw Error(reply.error);
    return reply.data;
  }
  function feedback(text) {
    const target = get('papers').open ? 'paper-status' : 'study-status';
    get(target).textContent = text;
  }
  async function perform(label, action) {
    if (busy) return;
    busy = true;
    const controls = [...document.querySelectorAll('#study button,#study select,#papers button,#reader button,#study-back')]
      .filter(b => !b.disabled);
    controls.forEach(b => b.disabled = true);
    feedback(label);
    try { await action(); feedback(''); }
    catch (error) { feedback(error.message || String(error)); }
    finally {
      busy = false;
      controls.forEach(b => b.disabled = false);
      if (reading) pageControls();
    }
  }
  function show(on) {
    document.body.classList.toggle('studying',on);
    get('study').hidden = !on;
    document.querySelector('.study-crumb').hidden = !on;
    get('study-back').hidden = !on;
    document.querySelector('.skip').href = on ? '#book-title' : '#conversation';
  }
  get('study-open').onclick = () => {
    show(true);
    perform('正在打开笔记本…',async () => render(await api('open',{book:notebook?.book})));
  };
  get('study-back').onclick = () => { show(false); get('study-open').focus(); };
  get('book-create').onsubmit = e => {
    e.preventDefault();
    perform('创建中…',async () => {
      render(await api('create',{title:get('book-name').value}));
      get('book-name').value = '';
    });
  };
  function formatAnswer(text) {
    const result = document.createDocumentFragment();
    const lines = text.split(/\r?\n/);
    const cells = line => line.trim().replace(/^\||\|$/g,'').split('|').map(s=>s.trim());
    let prose = [], fenced = false;
    for (let i=0;i<lines.length;i++) {
      if (/^\s*\x60{3}/.test(lines[i])) fenced = !fenced;
      if (!fenced && lines[i].includes('|') && lines[i+1]?.includes('|') &&
          cells(lines[i+1]).every(s => /^:?-{3,}:?$/.test(s))) {
        result.append(markdown(prose.join('\n'))); prose = [];
        const wrap=el('div','study-table'), table=el('table');
        const row = (line,tag) => {
          const tr=el('tr');
          for (const cell of cells(line)) { const td=el(tag); inline(td,cell); tr.append(td); }
          table.append(tr);
        };
        row(lines[i],'th'); i++;
        while (i+1<lines.length && lines[i+1].includes('|')) row(lines[++i],'td');
        wrap.append(table); result.append(wrap);
      } else prose.push(lines[i]);
    }
    result.append(markdown(prose.join('\n')));
    return result;
  }
  function render(next) {
    const previous = notebook?.book;
    notebook = next;
    const book = notebook.books.find(b=>b.id===notebook.book);
    get('book-title').textContent = book?.title || '创建第一本学习笔记本';
    for (const id of ['lesson-options','library','lesson-form']) get(id).hidden = !book;
    get('book-list').replaceChildren(...notebook.books.map(b=>{
      const node = button(b.title,'',()=>perform('打开中…',async()=>render(await api('open',{book:b.id}))));
      node.setAttribute('aria-current',String(b.id===book?.id)); return node;
    }));
    if (previous !== notebook.book) get('lesson-question').value = draft.get(notebook.book) || '';
    if (!book) { get('lessons').replaceChildren(); return; }
    get('teach-mode').replaceChildren(...notebook.modes.map(m=>new Option(m,m,false,m===book.mode)));
    const selected = previous===book.id ? get('teach-source').value : '';
    get('teach-source').replaceChildren(new Option('全部资料',''),...notebook.sources.map(s=>new Option(s.title,s.id)));
    if (notebook.sources.some(s=>String(s.id)===selected)) get('teach-source').value=selected;
    get('study-sources').replaceChildren(...notebook.sources.map(s=>{
      const node=button(s.title,'source-row',()=>read(s.id,1));
      node.append(el('small','',(s.origin || s.kind.toUpperCase())+' · '+s.pages+' '+unit(s.kind)+(s.searchable?'':' · 仅预览，无文字层')));
      return node;
    }));
    const lessons = get('lessons');
    lessons.replaceChildren();
    if (!notebook.lessons.length) lessons.append(el('p','muted',notebook.sources.length ?
      '输入学习目标，开始第一课。' : '上传一份资料，或从 arXiv 加入论文，即可开始学习。'));
    for (const turn of notebook.lessons) {
      const card=el('article','answer'); card.append(el('small','',turn.mode),el('h2','',turn.question),formatAnswer(turn.answer));
      const actions=el('div','lesson-actions');
      if (!turn.refs.length) card.append(el('small','muted','本次回答没有标注可核对的资料片段。'));
      for (const ref of turn.refs) actions.append(button('['+ref.n+'] '+ref.title+' · 第 '+ref.page+' '+unit(ref.kind),'',()=>read(ref.source,ref.page,ref.excerpt)));
      actions.append(button('存为来源','',()=>perform('正在保存…',async()=>render(await api('keep',{book:book.id,lesson:turn.id})))),
        button('导出 Markdown','',()=>perform('导出中…',async()=>{await api('export',{book:book.id,lesson:turn.id});})));
      card.append(actions); lessons.append(card);
    }
    if (previous!==book.id) lessons.scrollTop=lessons.scrollHeight;
  }
  get('teach-mode').onchange = () => perform('保存教学方式…',async()=>{
    const old=notebook.books.find(b=>b.id===notebook.book).mode;
    try { render(await api('mode',{book:notebook.book,mode:get('teach-mode').value})); }
    catch (e) { get('teach-mode').value=old; throw e; }
  });
  get('source-upload').onclick = () => perform('正在导入并建立索引…',async()=>render(await api('upload',{book:notebook.book})));
  get('papers-open').onclick = () => {
    get('paper-status').textContent=''; get('paper-results').replaceChildren();
    get('papers').showModal(); get('paper-query').focus();
  };
  get('papers-close').onclick = () => get('papers').close();
  get('papers').addEventListener('cancel',e=>{if (busy) e.preventDefault();});
  get('paper-form').onsubmit = e => {
    e.preventDefault();
    const type=e.submitter?.value || 'search', query=get('paper-query').value.trim();
    perform(type==='direct'?'正在下载并建立索引…':'正在查找论文…',async()=>{
      if (type==='direct') {
        render(await api('import',{book:notebook.book,id:query})); get('papers').close(); return;
      }
      const {papers}=await api(type,{query});
      const list=get('paper-results'); list.replaceChildren();
      if (!papers.length) list.append(el('p','muted','未找到论文，可以改用英文关键词或直接输入编号。'));
      for (const p of papers) {
        const row=el('article'), details=el('details');
        details.append(el('summary','','摘要'),el('p','',p.abstract));
        const add=button('加入资料库','',()=>perform('正在下载并建立索引…',async()=>{
          render(await api('import',{book:notebook.book,id:p.id,title:p.title}));
          add.replaceWith(el('small','muted','已加入'));
        }));
        row.append(el('h3','',p.title),el('small','',p.id+' · '+p.author),details);
        if (p.reason) row.append(el('p','',p.reason));
        row.append(notebook.sources.some(s=>s.origin==='arXiv:'+p.id)?el('small','muted','已加入'):add);
        list.append(row);
      }
    });
  };
  function pageControls() {
    get('page-prev').disabled=reading.page<=1; get('page-next').disabled=reading.page>=reading.pages;
  }
  function read(source,page,excerpt='') {
    perform('正在读取资料…',async()=>{
      const data=await api('read',{book:notebook.book,source,page});
      reading={source,page,pages:data.pages};
      get('reader-title').textContent=data.title;
      get('page-count').textContent=page+' / '+data.pages+' '+unit(data.kind);
      get('page-prev').textContent='上一'+unit(data.kind); get('page-next').textContent='下一'+unit(data.kind);
      const node=data.image?el('img'):el('pre','',data.text || '此页无可提取的文字。');
      if (data.image) { node.src='data:image/png;base64,'+data.image; node.alt=data.title+' 第 '+page+' 页'; }
      get('page-body').replaceChildren(node);
      message(get('passage'),excerpt);
      if (!get('reader').open) get('reader').showModal();
      get('reader').scrollTop=0;
    });
  }
  get('page-prev').onclick=()=>read(reading.source,reading.page-1);
  get('page-next').onclick=()=>read(reading.source,reading.page+1);
  get('reader-close').onclick=()=>get('reader').close();
  get('reader').addEventListener('close',()=>{reading=null; get('page-body').replaceChildren();});
  get('lesson-question').oninput=()=>draft.set(notebook.book,get('lesson-question').value);
  get('lesson-form').onsubmit=e=>{
    e.preventDefault();
    const question=get('lesson-question').value.trim();
    if (!question) return;
    perform('正在检索资料并生成回复…',async()=>{
      const card=el('article','answer'), body=el('div'); body.id='lesson-preview';
      card.append(el('h2','',question),body); const lessons=get('lessons'); lessons.append(card);
      lessons.scrollTop=lessons.scrollHeight;
      const token={}; askToken=token;
      async function preview() {
        try {
          const {text}=await api('progress');
          if (token!==askToken) return;
          const follow=lessons.scrollHeight-lessons.clientHeight-lessons.scrollTop<24;
          body.textContent=text;
          if (follow) lessons.scrollTop=lessons.scrollHeight;
        } catch { /* The actual request reports its own errors. */ }
        if (token===askToken) setTimeout(preview,350);
      }
      const source=Number(get('teach-source').value) || null;
      try {
        const result=api('ask',{book:notebook.book,question,source});
        setTimeout(()=>{if (token===askToken) preview();},400);
        const next=await result;
        if (get('lesson-question').value.trim()===question) { get('lesson-question').value=''; draft.delete(notebook.book); }
        render(next); lessons.scrollTop=lessons.scrollHeight;
      } finally { askToken=null; card.remove(); }
    });
  };
})();
