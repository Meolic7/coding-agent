'use strict';

(() => {
  let notebook, busy = false, reading = null, askToken = null;
  let readVersion = 0, output = '';
  const notes = new Map();
  const zoomBySource = new Map();
  const zoomSteps = [50,75,100,125,150,200,250,300];
  let rasterTimer, rasterBusy = false;
  const draft = new Map();
  const get = id => document.getElementById(id);
  const unit = kind => ['pdf','pptx'].includes(kind) ? '页' : '段';
  const divider=get('preview-divider');
  function resizePreview(value) {
    const width=Math.min(49,Math.max(27,Math.round(value)));
    get('study').style.setProperty('--preview-width',width+'%');
    divider.setAttribute('aria-valuenow',String(width));
  }
  divider.onpointerdown=e=>{divider.setPointerCapture(e.pointerId);};
  divider.onpointermove=e=>{
    if (!divider.hasPointerCapture(e.pointerId)) return;
    const rect=get('study').getBoundingClientRect();
    resizePreview(100*(rect.right-e.clientX)/rect.width);
  };
  divider.onkeydown=e=>{
    if (!['ArrowLeft','ArrowRight'].includes(e.key)) return;
    e.preventDefault(); resizePreview(Number(divider.getAttribute('aria-valuenow'))+(e.key==='ArrowLeft'?2:-2));
  };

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
    const controls = [...document.querySelectorAll('#study button,#study select,#papers button,#study-back')]
      .filter(b => !b.disabled && !b.closest('#reader') && !b.matches('.source-row,.preview-link'));
    controls.forEach(b => b.disabled = true);
    feedback(label);
    try { await action(); feedback(''); }
    catch (error) { feedback(error.message || String(error)); }
    finally {
      busy = false;
      controls.forEach(b => b.disabled = false);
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
    const added = next.sources.find(s=>previous===next.book && !notebook?.sources.some(old=>old.id===s.id));
    notebook = next;
    get('study-retrieval').textContent = next.retrieval === 'hybrid' ? '本地混合检索。' : '本地关键词检索。';
    const book = notebook.books.find(b=>b.id===notebook.book);
    get('book-title').textContent = book?.title || '创建第一本学习笔记本';
    for (const id of ['lesson-options','library','lesson-form']) get(id).hidden = !book;
    get('book-list').replaceChildren(...notebook.books.map(b=>{
      const node = button(b.title,'',()=>perform('打开中…',async()=>render(await api('open',{book:b.id}))));
      node.setAttribute('aria-current',String(b.id===book?.id)); return node;
    }));
    if (previous !== notebook.book) {
      get('lesson-question').value = draft.get(notebook.book) || '';
      readVersion++; reading=null;
      get('reader-title').textContent='资料原文'; get('page-body').textContent='选择资料即可预览。';
      get('pdf-zoom').hidden=get('paging').hidden=get('annotation').hidden=true; message(get('passage'),'');
      setOutput(''); previewTab(false);
    }
    if (!book) { get('lessons').replaceChildren(); return; }
    get('study-chunking').value=book.chunking;
    get('teach-mode').replaceChildren(...[['教学',notebook.modes],['科研',notebook.research]].map(([label,modes])=>{
      const group=el('optgroup'); group.label=label;
      group.append(...modes.map(m=>new Option(m,m,false,m===book.mode))); return group;
    }));
    const compare=book.mode==='跨论文比较';
    get('compare-list').hidden=!compare; get('source-choice').hidden=compare;
    const checked=previous===book.id ? [...get('compare-list').querySelectorAll(':checked')].map(n=>Number(n.value)) : [];
    get('compare-list').replaceChildren(el('legend','','对照文献（选 2 至 8 篇）'));
    for (const s of notebook.sources.filter(s=>s.searchable)) {
      const label=el('label'), box=el('input'); box.type='checkbox'; box.value=s.id; box.checked=checked.includes(s.id);
      label.append(box,' '+s.title); get('compare-list').append(label);
    }
    const hints={'跨论文比较':'希望对比哪些方法、指标或结论？','单篇精读':'想深入理解哪项方法或结论？','实验规划':'描述你的研究问题、可用数据或实验条件…'};
    get('question-label').textContent=hints[book.mode]?'研究问题':'向家教提问';
    get('lesson-question').placeholder=hints[book.mode] || '输入学习目标或问题…';
    const selected = previous===book.id ? get('teach-source').value : '';
    get('teach-source').replaceChildren(new Option('全部资料',''),...notebook.sources.map(s=>new Option(s.title,s.id)));
    if (notebook.sources.some(s=>String(s.id)===selected)) get('teach-source').value=selected;
    if (book.mode==='单篇精读' && !get('teach-source').value && notebook.sources.length) get('teach-source').value=String(reading?.source || notebook.sources[0].id);
    get('study-sources').replaceChildren(...notebook.sources.map(s=>{
      const node=button(s.title,'source-row',()=>{
        if (book.mode==='单篇精读') get('teach-source').value=String(s.id);
        read(s.id,1); if (matchMedia('(max-width:900px)').matches) get('reader').scrollIntoView();
      });
      node.dataset.source=s.id; node.setAttribute('aria-current',String(reading?.source===s.id));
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
      for (const ref of turn.refs) {
        const section=ref.section?.length ? ' · '+ref.section.join(' › ') : '';
        actions.append(button('['+ref.n+'] '+ref.title+' · 第 '+ref.page+' '+unit(ref.kind)+section,'preview-link',()=>read(ref.source,ref.page,ref.excerpt)));
      }
      actions.append(button('预览输出','preview-link',()=>{setOutput(turn.answer); previewTab(true,true);}));
      actions.append(button('存为来源','',()=>perform('正在保存…',async()=>render(await api('keep',{book:book.id,lesson:turn.id})))),
        button('导出 Markdown','',()=>perform('导出中…',async()=>{await api('export',{book:book.id,lesson:turn.id});})));
      card.append(actions); lessons.append(card);
    }
    if (previous!==book.id) lessons.scrollTop=lessons.scrollHeight;
    if (previous!==book.id || !output) setOutput(notebook.lessons.at(-1)?.answer || '');
    if (added || (!reading && notebook.sources.length)) read((added || notebook.sources[0]).id,1);
  }
  get('study-chunking').onchange = () => perform('正在重建本笔记本的资料索引…',async()=>{
    const box=get('study-chunking'), value=box.value;
    box.value=notebook.books.find(b=>b.id===notebook.book).chunking;
    render(await api('chunking',{book:notebook.book,chunking:value}));
  });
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
  function previewTab(result, reveal=false) {
    get('source-preview').hidden=result; get('output-preview').hidden=!result;
    get('source-tab').setAttribute('aria-pressed',String(!result));
    get('output-tab').setAttribute('aria-pressed',String(result));
    get('reader').scrollTop=0;
    if (reveal && matchMedia('(max-width:900px)').matches) get('reader').scrollIntoView();
  }
  function setOutput(text) {
    output=text;
    get('output-preview').replaceChildren(text ? formatAnswer(text) : el('p','muted','生成的内容会在这里实时排版。'));
  }
  get('source-tab').onclick=()=>previewTab(false);
  get('output-tab').onclick=()=>previewTab(true);
  function pixelWidth(source) {
    const width=get('page-body').clientWidth;
    return Math.min(4096, Math.ceil(width * (zoomBySource.get(source) || 100) / 100 * window.devicePixelRatio));
  }
  function queueRaster() {
    clearTimeout(rasterTimer);
    rasterTimer=setTimeout(refreshRaster,160);
  }
  async function refreshRaster() {
    const page=reading;
    if (!page?.pdf || rasterBusy) return;
    const width=pixelWidth(page.source);
    if (!width || width===page.pixelWidth) return;
    rasterBusy=true;
    try {
      const data=await api('read',{book:notebook.book,source:page.source,page:page.page,pixelWidth:width});
      if (page===reading && width===pixelWidth(page.source)) {
        get('page-body').querySelector('img').src='data:image/png;base64,'+data.image;
        get('zoom-error').textContent='';
        page.pixelWidth=width;
      }
    } catch(error) { if (page===reading) get('zoom-error').textContent=error.message; }
    finally {
      rasterBusy=false;
      if (page!==reading || width!==pixelWidth(page.source)) queueRaster();
    }
  }
  function displayZoom(source) {
    const zoom=zoomBySource.get(source) || 100;
    get('page-body').style.setProperty('--pdf-width',zoom+'%');
    get('zoom-level').value=zoom+'%';
    get('zoom-out').disabled=zoom===zoomSteps[0];
    get('zoom-in').disabled=zoom===zoomSteps.at(-1);
  }
  function changeZoom(step) {
    if (!reading?.pdf) return;
    const old=zoomBySource.get(reading.source) || 100;
    const zoom=step ? zoomSteps[zoomSteps.indexOf(old)+step] : 100;
    if (!zoom) return;
    const pane=get('page-body');
    const centerY=(pane.scrollTop+pane.clientHeight/2)/Math.max(1,pane.scrollHeight);
    const centerX=(pane.scrollLeft+pane.clientWidth/2)/Math.max(1,pane.scrollWidth);
    zoomBySource.set(reading.source,zoom);
    displayZoom(reading.source);
    pane.scrollTop=centerY*pane.scrollHeight-pane.clientHeight/2;
    pane.scrollLeft=centerX*pane.scrollWidth-pane.clientWidth/2;
    queueRaster();
  }
  get('zoom-out').onclick=()=>changeZoom(-1);
  get('zoom-in').onclick=()=>changeZoom(1);
  get('zoom-fit').onclick=()=>changeZoom(0);
  new ResizeObserver(queueRaster).observe(get('page-body'));
  async function read(source,page,excerpt='') {
    const version=++readVersion;
    previewTab(false,!!excerpt);
    reading=null;
    get('pdf-zoom').hidden=get('paging').hidden=get('annotation').hidden=true;
    get('page-body').textContent='正在加载…'; message(get('passage'),'');
    get('reader-title').textContent=notebook.sources.find(s=>s.id===source)?.title || '资料原文';
    try {
      const width=pixelWidth(source) || 1024;
      const data=await api('read',{book:notebook.book,source,page,pixelWidth:width});
      if (version!==readVersion) return;
      reading={source,page,pages:data.pages,pdf:!!data.image,pixelWidth:width};
      get('paging').hidden=get('annotation').hidden=false;
      const pageUnit=unit(data.kind);
      for (const btn of get('paging').querySelectorAll('[data-offset]')) {
        const offset=Number(btn.dataset.offset);
        btn.disabled=offset<0 ? page<=1 : page>=data.pages;
        btn.title=(offset<0?'后退':'前进')+Math.abs(offset)+pageUnit;
        btn.setAttribute('aria-label',btn.title);
      }
      const key=source+'/'+page;
      get('page-note').value=notes.get(key) ?? data.note ?? '';
      get('note-status').textContent=notes.has(key)?'草稿':'';
      for (const node of get('study-sources').children) node.setAttribute('aria-current',String(Number(node.dataset.source)===source));
      get('reader-title').textContent=data.title;
      get('page-number').max=data.pages;
      get('page-number').value=page;
      get('page-number').setAttribute('aria-label',pageUnit==='页'?'页码':'段号');
      get('page-count').textContent='/ '+data.pages+' '+pageUnit;
      const node=data.image?el('img'):el('pre','',data.text || '此页无可提取的文字。');
      if (data.image) {
        displayZoom(source); get('pdf-zoom').hidden=false; get('zoom-error').textContent='';
        node.src='data:image/png;base64,'+data.image; node.alt=data.title+' 第 '+page+' 页';
      }
      get('page-body').replaceChildren(node);
      get('page-body').scrollTo(0,0);
      message(get('passage'),excerpt);
    } catch (error) { if (version===readVersion) get('page-body').textContent=error.message; }
  }
  get('teach-source').onchange=()=>{if (get('teach-source').value) read(Number(get('teach-source').value),1);};
  get('page-note').oninput=()=>{if (reading) { notes.set(reading.source+'/'+reading.page,get('page-note').value); get('note-status').textContent='草稿'; }};
  get('annotation').onsubmit=async e=>{
    e.preventDefault(); if (!reading) return;
    const version=readVersion, {source,page}=reading, note=get('page-note').value;
    const key=source+'/'+page;
    try {
      await api('annotate',{book:notebook.book,source,page,note});
      if (notes.get(key)===note) notes.delete(key);
      if (version===readVersion && get('page-note').value===note) get('note-status').textContent='已保存';
    } catch(error) { if (version===readVersion) get('note-status').textContent=error.message; }
  };
  get('paging').onsubmit=e=>{
    e.preventDefault();
    if (reading && get('paging').reportValidity()) read(reading.source,get('page-number').valueAsNumber);
  };
  for (const btn of get('paging').querySelectorAll('[data-offset]')) {
    btn.onclick=()=>{
      if (!reading) return;
      const target=Math.max(1,Math.min(reading.pages,reading.page+Number(btn.dataset.offset)));
      read(reading.source,target);
    };
  }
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
      const priorOutput=output; setOutput(''); previewTab(true);
      async function preview() {
        try {
          const {text}=await api('progress');
          if (token!==askToken) return;
          const follow=lessons.scrollHeight-lessons.clientHeight-lessons.scrollTop<24;
          body.textContent=text;
          if (text!==output) setOutput(text);
          if (follow) lessons.scrollTop=lessons.scrollHeight;
        } catch { /* The actual request reports its own errors. */ }
        if (token===askToken) setTimeout(preview,350);
      }
      const source=Number(get('teach-source').value) || null;
      try {
        const sources=[...get('compare-list').querySelectorAll(':checked')].map(n=>Number(n.value));
        const result=api('ask',{book:notebook.book,question,source,sources});
        setTimeout(()=>{if (token===askToken) preview();},400);
        const next=await result;
        if (get('lesson-question').value.trim()===question) { get('lesson-question').value=''; draft.delete(notebook.book); }
        render(next); setOutput(next.lessons.at(-1).answer); lessons.scrollTop=lessons.scrollHeight;
      } catch (error) { setOutput(priorOutput); throw error;
      } finally { askToken=null; card.remove(); }
    });
  };
})();
