'use strict';

(() => {
  let notebook, busy = false, askToken = null, output = {text:'',refs:[]};
  const draft = new Map(), quotes = new Map();
  const get = id => document.getElementById(id);
  const unit = kind => ['pdf','pptx'].includes(kind) ? '页' : '段';
  const popover=studyPopover(get);
  const reader=studyReader({
    get,api,unit,currentBook:()=>notebook.book,isBusy:()=>busy,
    quote:item=>{ setQuote(item); get('lesson-question').focus(); },
    popover,translate:action=>perform('',action),
  });
  const {read,previewTab}=reader;
  const divider=get('preview-divider');
  function resizePreview(value) {
    const width=Math.min(56,Math.max(27,Math.round(value)));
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
    reader.closeMenu();
    popover.close();
    const controls = [...document.querySelectorAll('#study button,#study select,#papers button,#study-back')]
      .filter(b => !b.disabled && !b.closest('#reader,#selection-menu,#study-popover') && !b.matches('.source-row,.preview-link,.study-citation'));
    controls.forEach(b => b.disabled = true);
    get('paper-query').readOnly=true;
    feedback(label);
    try { await action(); feedback(''); }
    catch (error) { feedback(error.message || String(error)); }
    finally {
      busy = false;
      controls.forEach(b => b.disabled = false);
      get('paper-query').readOnly=false;
    }
  }
  function show(on) {
    popover.close();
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
  get('study-back').onclick = () => { reader.closeMenu(); show(false); get('study-open').focus(); };
  get('book-create').onsubmit = e => {
    e.preventDefault();
    perform('创建中…',async () => {
      render(await api('create',{title:get('book-name').value}));
      get('book-name').value = '';
    });
  };
  function citationButton(ref,full=false) {
    const page='第 '+ref.page+' '+unit(ref.kind);
    const detail=ref.title+(ref.section?.length?' · '+ref.section.join(' › '):'');
    const marker='['+ref.n+']';
    const node=button(full ? marker+' '+detail+' · '+page : marker,
      full?'preview-link':'study-citation',()=>{
        popover.close();
        read(ref.source,ref.page,ref.excerpt,ref.start);
      });
    const info={label:'引用 '+marker+' · '+page,detail,text:ref.excerpt};
    node.setAttribute('aria-label','查看引用 '+ref.n+'，'+ref.title+'，'+page);
    node.onpointerenter=()=>popover.hover(node,node.getBoundingClientRect(),info,140);
    node.onpointerleave=()=>popover.leave(node);
    node.onfocus=()=>popover.hover(node,node.getBoundingClientRect(),info,0);
    node.onblur=()=>popover.leave(node);
    return node;
  }
  function linkCitations(fragment,refs) {
    if (!refs.length) return;
    const byNumber=new Map(refs.map(ref=>[ref.n,ref]));
    const walker=document.createTreeWalker(fragment,NodeFilter.SHOW_TEXT);
    const nodes=[];
    for (let node=walker.nextNode();node;node=walker.nextNode()) {
      if (node.data.includes('[') && !node.parentElement?.closest('pre,code')) nodes.push(node);
    }
    for (const node of nodes) {
      const parts=[];
      let end=0;
      for (const match of node.data.matchAll(/\[(\d{1,4})\](?!\()/g)) {
        const ref=byNumber.get(Number(match[1]));
        if (!ref) continue;
        parts.push(node.data.slice(end,match.index),citationButton(ref));
        end=match.index+match[0].length;
      }
      if (parts.length) node.replaceWith(...parts,node.data.slice(end));
    }
  }
  function formatAnswer(text,refs) {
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
    linkCitations(result,refs);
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
      reader.reset();
      setOutput('');
      get('paper-query').value='';
      clearPapers();
      setQuote(quotes.get(notebook.book));
    }
    if (!book) {
      get('lessons').replaceChildren(el('p','study-empty','在左侧输入学习主题，创建笔记本后就能查找论文或上传资料。'));
      return;
    }
    get('source-count').textContent=notebook.sources.length+' 份';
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
    if (book.mode==='单篇精读' && !get('teach-source').value && notebook.sources.length) get('teach-source').value=String(reader.source || notebook.sources[0].id);
    get('study-sources').replaceChildren(...notebook.sources.map(s=>{
      const node=button(s.title,'source-row',()=>{
        if (book.mode==='单篇精读') get('teach-source').value=String(s.id);
        read(s.id);
      });
      node.dataset.source=s.id; node.setAttribute('aria-current',String(reader.source===s.id));
      node.append(el('small','',(s.origin || s.kind.toUpperCase())+' · '+s.pages+' '+unit(s.kind)+(s.searchable?'':' · 仅预览，无文字层')));
      return node;
    }));
    const lessons = get('lessons');
    lessons.replaceChildren();
    if (!notebook.lessons.length) lessons.append(el('p','muted',notebook.sources.length ?
      '输入学习目标，开始第一课。' : '上传一份资料，或从 arXiv 加入论文，即可开始学习。'));
    for (const turn of notebook.lessons) {
      const card=el('article','answer');
      card.append(el('small','',turn.mode),el('h2','',turn.question));
      const citation=turn.refs.find(r=>r.selected);
      if (citation) card.append(el('blockquote','selected-passage',citation.excerpt));
      card.append(formatAnswer(turn.answer,turn.refs));
      const actions=el('div','lesson-actions');
      if (!turn.refs.length) card.append(el('small','muted','本次回答没有标注可核对的资料片段。'));
      for (const ref of turn.refs) actions.append(citationButton(ref,true));
      actions.append(button('预览输出','preview-link',()=>{setOutput(turn.answer,turn.refs); previewTab(true,true);}));
      actions.append(button('存为来源','',()=>perform('正在保存…',async()=>render(await api('keep',{book:book.id,lesson:turn.id})))),
        button('导出 Markdown','',()=>perform('导出中…',async()=>{await api('export',{book:book.id,lesson:turn.id});})));
      card.append(actions); lessons.append(card);
    }
    if (previous!==book.id) lessons.scrollTop=lessons.scrollHeight;
    const last=notebook.lessons.at(-1);
    if (previous!==book.id || !output.text) setOutput(last?.answer || '',last?.refs);
    if (added || (!reader.source && notebook.sources.length)) read((added || notebook.sources[0]).id);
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
  function clearPapers() {
    get('paper-results').replaceChildren();
    get('paper-summary').hidden=true;
    get('paper-status').textContent='';
  }
  get('papers-open').onclick = () => {
    get('papers').showModal();
    get('paper-query').focus();
  };
  get('papers-close').onclick = () => get('papers').close();
  get('papers').addEventListener('cancel',e=>{if (busy) e.preventDefault();});
  for (const option of get('paper-examples').children) {
    option.onclick=()=>{
      clearPapers();
      get('paper-query').value=option.textContent;
      get('paper-query').focus();
    };
  }
  function showPapers({papers,plan,notice}) {
    const summary=get('paper-summary'), list=get('paper-results');
    summary.replaceChildren();
    const info=[plan?.query,plan?.order,plan?.organization].filter(Boolean);
    summary.append(el('strong','',papers.length+' 篇'),el('span','',info.join(' · ')));
    if (notice) summary.append(el('p','',notice));
    summary.hidden=false;
    if (!papers.length) list.append(el('p','muted','未找到符合条件的论文。试试放宽时间或机构要求，或改用英文关键词。'));
    for (const p of papers) {
      const row=el('article'), details=el('details');
      const meta=[p.published ? '首次提交 '+p.published : '', 'arXiv '+p.id].filter(Boolean);
      row.append(el('small','',meta.join('   ·   ')),el('h3','',p.title));
      if (p.author) row.append(el('div','paper-authors',p.author));
      if (p.affiliations || plan?.organization) {
        row.append(el('div','paper-authors','作者单位 · '+(p.affiliations || '未提供，请核对原文')));
      }
      if (p.reason) row.append(el('p','paper-reason',p.reason));
      details.append(el('summary','','摘要'),el('p','',p.abstract || '未提供摘要'));
      const add=button('加入资料库','',()=>perform('正在下载并建立索引…',async()=>{
        render(await api('import',{book:notebook.book,id:p.id,title:p.title}));
        add.replaceWith(el('small','imported','已加入'));
      }));
      const footer=el('div','paper-actions');
      footer.append(details,notebook.sources.some(s=>s.origin==='arXiv:'+p.id)?el('small','imported','已加入'):add);
      row.append(footer); list.append(row);
    }
    list.scrollTop=0;
  }
  get('paper-query').addEventListener('input',clearPapers);
  get('paper-query').onkeydown=e=>{
    if (e.key==='Enter' && !e.isComposing && !e.shiftKey) {
      e.preventDefault();
      const type=e.ctrlKey?'recommend':'search';
      get('paper-form').querySelector('button[value='+type+']').click();
    }
  };
  get('paper-form').onsubmit = e => {
    e.preventDefault();
    const type=e.submitter?.value || 'search', query=get('paper-query').value.trim();
    if (!query) { get('paper-status').textContent='请输入研究主题、要求或论文编号。'; return; }
    const status={direct:'正在下载并建立索引…',search:'正在检索 arXiv…',recommend:'正在解析要求、查询 arXiv 并筛选论文…'};
    perform(status[type],async()=>{
      if (type==='direct') {
        render(await api('import',{book:notebook.book,id:query})); clearPapers(); get('papers').close(); return;
      }
      const result=await api(type,{query,book:notebook.book});
      clearPapers();
      showPapers(result);
    });
  };
  function setOutput(text,refs=[]) {
    output={text,refs};
    get('output-preview').replaceChildren(text ? formatAnswer(text,refs) : el('p','muted','生成的内容会在这里实时排版。'));
  }
  get('teach-source').onchange=()=>{if (get('teach-source').value) read(Number(get('teach-source').value));};
  function setQuote(item) {
    if (item) quotes.set(notebook.book,item);
    else quotes.delete(notebook.book);
    get('lesson-quote').hidden=!item;
    get('quote-source').textContent=item ? item.title+' · 第 '+item.page+' '+unit(item.kind) : '';
    get('quote-text').textContent=item?.text || '';
    get('study-disclosure').textContent=item ? '仅将选段和问题发送给 ' : '问题、近期对话和相关片段将发送给 ';
    get('study-retrieval').hidden=!!item;
  }
  get('quote-clear').onclick=()=>{ setQuote(null); get('lesson-question').focus(); };
  get('lesson-question').oninput=()=>draft.set(notebook.book,get('lesson-question').value);
  get('lesson-form').onsubmit=e=>{
    e.preventDefault();
    const question=get('lesson-question').value.trim();
    if (question) sendLesson(question,quotes.get(notebook.book));
  };
  function sendLesson(question,item) {
    const status=item?'正在解读选段…':'正在检索资料并生成回复…';
    return perform(status,async()=>{
      const card=el('article','answer'), body=el('div'); body.id='lesson-preview';
      card.append(el('h2','',question));
      if (item) card.append(el('blockquote','selected-passage',item.text));
      card.append(body);
      const lessons=get('lessons'); lessons.append(card);
      lessons.scrollTop=lessons.scrollHeight;
      if (item && matchMedia('(max-width:900px)').matches) lessons.scrollIntoView({block:'center'});
      const token={}; askToken=token;
      const priorOutput=output; setOutput('');
      if (!item) previewTab(true);
      async function preview() {
        try {
          const {text}=await api('progress');
          if (token!==askToken) return;
          const follow=lessons.scrollHeight-lessons.clientHeight-lessons.scrollTop<24;
          body.textContent=text;
          if (text!==output.text) setOutput(text);
          if (follow) lessons.scrollTop=lessons.scrollHeight;
        } catch { /* The actual request reports its own errors. */ }
        if (token===askToken) setTimeout(preview,350);
      }
      try {
        const source=Number(get('teach-source').value) || null;
        const sources=[...get('compare-list').querySelectorAll(':checked')].map(n=>Number(n.value));
        const result=item ? api('selection',{
          book:item.book, source:item.source, page:item.page, text:item.text, offset:item.offset,
          action:'ask', question,
        }) : api('ask',{book:notebook.book,question,source,sources});
        setTimeout(()=>{if (token===askToken) preview();},400);
        const next=await result;
        if (get('lesson-question').value.trim()===question) {
          get('lesson-question').value=''; draft.delete(notebook.book); setQuote(null);
        }
        const follow=lessons.scrollHeight-lessons.clientHeight-lessons.scrollTop<24;
        render(next);
        const last=next.lessons.at(-1);
        setOutput(last.answer,last.refs);
        if (follow) lessons.scrollTop=lessons.scrollHeight;
      } catch (error) { setOutput(priorOutput.text,priorOutput.refs); throw error;
      } finally { askToken=null; card.remove(); }
    });
  }
})();
