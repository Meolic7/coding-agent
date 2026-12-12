'use strict';

// Keep the page image and its selectable text in one coordinate system, even during a re-render.
function pdfSheet(data) {
  const sheet=el('div','pdf-sheet'), image=el('img');
  image.alt=data.title+' 第 '+data.page+' 页';
  image.draggable=false;
  image.src='data:image/png;base64,'+data.image;
  sheet.append(image);
  if (!data.imageWidth || !data.imageHeight) return sheet;
  sheet.style.aspectRatio=data.imageWidth+'/'+data.imageHeight;
  if (!data.textLayer?.length) return sheet;
  const layer=el('div','pdf-text');
  const ctx=document.createElement('canvas').getContext('2d');
  ctx.font='100px Arial, sans-serif';
  for (const run of data.textLayer) {
    const text=run.text.replaceAll('\x02','');
    if (!text || run.w<=0 || run.h<=0) continue;
    const span=el('span','',text), angle=run.rotation || 0;
    const vertical=angle===90 || angle===270;
    const width=run.w, height=run.h*data.imageHeight/data.imageWidth;
    // cqw is a percentage of the sheet width. Measure only once per line at a fixed size.
    const size=vertical ? width : height;
    const length=vertical ? height : width;
    const scale=100*length/(size*Math.max(1,ctx.measureText(text).width));
    span.style.left=100*(run.x+([90,180].includes(angle)?run.w:0))+'%';
    span.style.top=100*(run.y+([180,270].includes(angle)?run.h:0))+'%';
    span.style.fontSize=100*size+'cqw';
    span.style.transform='rotate('+angle+'deg) scaleX('+scale+')';
    layer.append(span);
  }
  sheet.append(layer);
  return sheet;
}

// Use the same whitespace rules as Python. PDFium may insert U+0002 at a soft line break.
const studyCompact=text=>text.replace(/[\p{White_Space}\x1c-\x1f\x02]/gu,'');

// Index a displayed page once, even when it contains many saved translations.
// Source offsets count Unicode code points, while DOM ranges use UTF-16 units.
// Both the PDF layer and the plain text view must match after removing layout whitespace.
function passageRanges(pane,page) {
  const ranges=new Map();
  const passages=[...(page.translations || [])];
  if (page.excerpt) passages.push(page);
  if (!passages.length) return ranges;

  const content=studyCompact(pane.textContent);
  const positions=new Map();
  let point=0, units=0, chars=0;
  for (const item of passages) if (Number.isInteger(item.start)) positions.set(item.start,null);
  if (positions.size) {
    const last=Math.max(...positions.keys());
    for (const ch of page.text) {
      if (point>last) break;
      if (positions.has(point)) positions.set(point,{units,chars});
      if (studyCompact(ch)) { units+=ch.length; chars++; }
      point++;
    }
  }
  const edges=[];
  for (const item of passages) {
    const needle=studyCompact(item.excerpt);
    if (!needle) continue;
    const position=positions.get(item.start);
    let start=position?.units;
    if (!Number.isInteger(item.start)) {
      start=content.indexOf(needle);
      if (start<0 || content.indexOf(needle,start+1)!==-1) continue;
    }
    if (start==null || !content.startsWith(needle,start)) continue;
    const range=document.createRange();
    edges.push({index:start,range,end:false},{index:start+needle.length-1,range,end:true});
    ranges.set(item,{range,offset:position?.chars});
  }
  edges.sort((a,b)=>a.index-b.index);
  const walker=document.createTreeWalker(pane,NodeFilter.SHOW_TEXT);
  let index=0, edge=0;
  for (let node=walker.nextNode();node && edge<edges.length;node=walker.nextNode()) {
    const text=node.data, length=studyCompact(text).length;
    if (index+length<=edges[edge].index) { index+=length; continue; }
    for (let i=0;i<text.length && edge<edges.length;i++) {
      if (!studyCompact(text[i])) continue;
      while (edge<edges.length && edges[edge].index===index) {
        const {range,end}=edges[edge++];
        if (end) range.setEnd(node,i+1);
        else range.setStart(node,i);
      }
      index++;
    }
  }
  return ranges;
}
function studyReader({get,api,unit,currentBook,isBusy,quote,popover,translate}) {
  const pane=get('page-body'), menu=get('selection-menu'), rail=get('reader');
  const notes=new Map(), zoomBySource=new Map(), textViews=new Set(), lastPages=new Map();
  const steps=[50,75,100,125,150,200,250,300];
  let reading=null, version=0, rasterTimer, rasterBusy=false, selected=null, menuAnchor;
  let marks=[];
  const compact=()=>matchMedia('(max-width:900px)').matches;
  const pageKey=p=>[p.book,p.source,p.page].join('/');
  const zoom=source=>zoomBySource.get(source) || 100;
  const textMode=()=>reading?.image && textViews.has(reading.source) && !!reading.text.trim();
  const pageWidth=source=>Math.min(4096,Math.ceil(pane.clientWidth*zoom(source)/100*devicePixelRatio));
  function focusMode(on) {
    popover.close();
    get('study').classList.toggle('reader-wide',on);
    get('reader-focus').setAttribute('aria-pressed',String(on));
    get('reader-focus').querySelector('span').textContent=on?'退出专注':'专注阅读';
  }
  get('reader-focus').onclick=()=>focusMode(!get('study').classList.contains('reader-wide'));
  function previewTab(result,reveal=false) {
    closeMenu(); popover.close();
    get('source-preview').hidden=result; get('output-preview').hidden=!result;
    get('source-tab').setAttribute('aria-pressed',String(!result));
    get('output-tab').setAttribute('aria-pressed',String(result));
    if (reveal && compact()) rail.scrollIntoView();
    if (!result) queueRaster();
  }
  get('source-tab').onclick=()=>previewTab(false);
  get('output-tab').onclick=()=>previewTab(true);
  function queueRaster() {
    clearTimeout(rasterTimer);
    rasterTimer=setTimeout(refreshRaster,180);
  }
  async function refreshRaster() {
    const page=reading;
    if (!page?.image || textMode() || rasterBusy) return;
    const width=pageWidth(page.source);
    if (!width || width===page.pixelWidth) return;
    rasterBusy=true;
    try {
      const data=await api('read',{book:page.book,source:page.source,page:page.page,pixelWidth:width});
      if (page===reading && !textMode() && width===pageWidth(page.source)) {
        // Swapping the entire subtree would clear a selection, the reading position and notes.
        const img=pane.querySelector('img');
        if (img && data.image) {
          page.image=data.image;
          img.src='data:image/png;base64,'+data.image;
          page.pixelWidth=width;
          message(get('zoom-error'),'');
        }
      }
    } catch(error) {
      if (page===reading) message(get('zoom-error'),'高清预览暂不可用，保留当前清晰度。'+error.message);
    } finally {
      rasterBusy=false;
      if (page!==reading || width!==pageWidth(page.source)) queueRaster();
    }
  }
  function displayZoom() {
    const value=zoom(reading.source);
    pane.style.setProperty('--pdf-width',value+'%');
    get('zoom-level').value=value+'%';
    get('zoom-out').disabled=textMode() || value===steps[0];
    get('zoom-in').disabled=textMode() || value===steps.at(-1);
    get('zoom-fit').disabled=!!textMode();
  }
  function changeZoom(step) {
    if (!reading?.image || textMode()) return;
    const old=zoom(reading.source);
    const value=step ? steps[steps.indexOf(old)+step] : 100;
    if (!value) return;
    popover.close();
    const sheet=pane.querySelector('.pdf-sheet');
    const centerY=(pane.scrollTop+pane.clientHeight/2)/Math.max(1,sheet.offsetHeight);
    const centerX=old<=100 ? .5 : (pane.scrollLeft+pane.clientWidth/2)/Math.max(1,sheet.offsetWidth);
    zoomBySource.set(reading.source,value);
    displayZoom();
    pane.scrollTop=centerY*sheet.offsetHeight-pane.clientHeight/2;
    pane.scrollLeft=centerX*sheet.offsetWidth-pane.clientWidth/2;
    queueRaster();
  }
  get('zoom-out').onclick=()=>changeZoom(-1);
  get('zoom-in').onclick=()=>changeZoom(1);
  get('zoom-fit').onclick=()=>changeZoom(0);
  new ResizeObserver(queueRaster).observe(pane);
  window.addEventListener('resize',queueRaster);
  function showNote(open) {
    get('annotation').hidden=!open;
    get('note-toggle').setAttribute('aria-expanded',String(open));
  }
  get('note-toggle').onclick=()=>{
    showNote(get('annotation').hidden);
    if (!get('annotation').hidden) get('page-note').focus();
  };
  get('page-note').oninput=()=>{
    if (!reading) return;
    notes.set(pageKey(reading),get('page-note').value);
    get('note-status').textContent='草稿';
    get('note-toggle').classList.add('has-note');
  };
  get('annotation').onsubmit=async e=>{
    e.preventDefault();
    if (!reading || get('annotation').querySelector('button').disabled) return;
    const current=reading, {book,source,page}=current, note=get('page-note').value;
    const key=pageKey(current), save=get('annotation').querySelector('button');
    save.disabled=true;
    try {
      await api('annotate',{book,source,page,note});
      if (notes.get(key)===note) notes.delete(key);
      if (reading===current && get('page-note').value===note) {
        get('note-status').textContent='已保存';
        get('note-toggle').classList.toggle('has-note',!!note);
      }
    } catch(error) { if (reading===current) get('note-status').textContent=error.message; }
    finally { save.disabled=false; }
  };
  function setMarks(page,ranges) {
    marks=[];
    CSS.highlights?.delete('study-translated');
    for (const item of page.translations || []) {
      const location=ranges.get(item);
      if (location) marks.push({item,...location});
    }
    // Nested selections are valid. Offer the most specific translation under the pointer.
    marks.sort((a,b)=>(a.item.end-a.item.start)-(b.item.end-b.item.start));
    if (marks.length && CSS.highlights && window.Highlight) {
      const highlight=new Highlight(...marks.map(m=>m.range));
      highlight.priority=-1;
      CSS.highlights.set('study-translated',highlight);
    }
    if (marks.length) get('selection-tip').textContent='悬停查看译文 · 选中文字后右键操作';
  }
  function translationInfo(item,cached) {
    return {
      label:cached?'中文译文 · 本地缓存':'中文译文 · 已保存',
      detail:reading.title+' · 第 '+item.page+' '+unit(reading.kind),
      text:item.answer,
    };
  }
  async function translatePassage(item) {
    const {book,source,page,text,offset}=item;
    popover.show(item,item.anchor,{label:'选段翻译',text:'正在翻译…'},true);
    try {
      const {translation,cached}=await api('selection',{book,source,page,text,offset,action:'translate'});
      // A late result may populate the cache, but must not change a different page or reopen a dismissed popup.
      if (!reading || pageKey(reading)!==pageKey(item)) return;
      reading.translations=(reading.translations || []).filter(t=>
        t.start!==translation.start || t.end!==translation.end);
      reading.translations.push(translation);
      setMarks(reading,passageRanges(pane,reading));
      popover.update(item,translationInfo(translation,cached));
    } catch (error) {
      popover.update(item,{label:'翻译失败',text:error.message+' 请重新选择原文后重试。',error:true});
    }
  }
  pane.addEventListener('pointermove',event=>{
    if (!marks.length || event.buttons || !menu.hidden || event.pointerType==='touch') return;
    const {clientX:x,clientY:y}=event;
    // Use the current line rectangles, not the range's bounding box, which includes
    // unselected words on the first and last lines. Rectangles follow zoom and scroll.
    for (const {range,item} of marks) {
      if (!range.intersectsNode(event.target)) continue;
      for (const rect of range.getClientRects()) {
        if (x>=rect.left && x<=rect.right && y>=rect.top && y<=rect.bottom) {
          popover.hover(item,{left:x,top:rect.top,bottom:rect.bottom},translationInfo(item,true));
          return;
        }
      }
    }
    popover.leave();
  });
  pane.addEventListener('pointerleave',()=>popover.leave());
  function showCitation(page,range) {
    const passage=get('passage');
    CSS.highlights?.delete('notebook-citation');
    message(passage,page.excerpt);
    if (!page.excerpt) return;
    if (range && CSS.highlights && window.Highlight) {
      CSS.highlights.set('notebook-citation',new Highlight(range));
      passage.textContent='已定位到引用原文';
    }
    passage.append(button('关闭','',()=>{
      page.excerpt='';
      CSS.highlights?.delete('notebook-citation');
      message(passage,'');
    }));
    if (range) {
      const rect=range.getClientRects()[0], box=pane.getBoundingClientRect();
      if (!rect) return;
      pane.scrollTop+=rect.top-box.top-pane.clientHeight*.25;
      pane.scrollLeft+=rect.left-box.left-pane.clientWidth*.1;
    }
  }
  function drawPage() {
    const page=reading, pdf=!!page.image, plain=!!textMode();
    closeMenu(); popover.close();
    const extractable=!!page.text.trim(), selectable=extractable && (!pdf || plain || page.textLayer?.length);
    get('pdf-zoom').hidden=!pdf;
    if (pdf) {
      displayZoom();
      get('text-mode').disabled=!extractable;
      get('text-mode').textContent=plain?'返回原图':'文字视图';
      get('text-mode').setAttribute('aria-pressed',String(plain));
    }
    get('selection-open').hidden=!selectable;
    get('selection-tip').textContent=selectable ? '选中文字后右键翻译或提问'
      : extractable ? '切换到文字视图后可选段' : '本页没有可提取的文字';
    pane.replaceChildren(pdf && !plain ? pdfSheet(page) : el('pre','',page.text || '本页没有可提取的文字。'));
    pane.scrollTo(0,0);
    const ranges=passageRanges(pane,page);
    setMarks(page,ranges);
    showCitation(page,ranges.get(page)?.range);
    queueRaster();
  }
  get('text-mode').onclick=()=>{
    if (!reading?.image) return;
    const source=reading.source;
    const ratio=pane.scrollTop/Math.max(1,pane.scrollHeight-pane.clientHeight);
    if (textMode()) textViews.delete(source); else textViews.add(source);
    drawPage();
    if (!reading.excerpt) pane.scrollTop=ratio*(pane.scrollHeight-pane.clientHeight);
  };
  function reset() {
    version++; reading=null; marks=[];
    CSS.highlights?.delete('study-translated');
    CSS.highlights?.delete('notebook-citation');
    focusMode(false);
    previewTab(false);
    get('reader-title').textContent='资料原文';
    pane.textContent='选择资料即可预览。';
    pane.removeAttribute('aria-busy');
    get('pdf-zoom').hidden=get('paging').hidden=get('reading-actions').hidden=true;
    showNote(false);
    message(get('passage'),''); message(get('zoom-error'),'');
  }
  async function read(source,page,excerpt='',start) {
    const token=++version, book=currentBook();
    page=page || lastPages.get(source) || 1;
    previewTab(false,!!reading || !!excerpt);
    const width=pageWidth(source) || 1024;
    pane.setAttribute('aria-busy','true');
    if (!reading) pane.textContent='正在加载…';
    message(get('zoom-error'),'');
    try {
      const data=await api('read',{book,source,page,pixelWidth:width});
      if (token!==version) return;
      const same=reading?.source===source;
      reading={...data,source,book,page,pixelWidth:width,excerpt,start};
      lastPages.set(source,page);
      get('paging').hidden=get('reading-actions').hidden=false;
      const pageUnit=unit(data.kind);
      for (const btn of get('paging').querySelectorAll('[data-offset]')) {
        const offset=Number(btn.dataset.offset);
        btn.disabled=offset<0 ? page<=1 : page>=data.pages;
        btn.title=(offset<0?'后退':'前进')+Math.abs(offset)+pageUnit;
        btn.setAttribute('aria-label',btn.title);
      }
      const key=pageKey(reading);
      if (!same) showNote(false);
      get('page-note').value=notes.get(key) ?? data.note ?? '';
      get('note-status').textContent=notes.has(key)?'草稿':'';
      get('note-toggle').classList.toggle('has-note',!!get('page-note').value || notes.has(key));
      for (const node of get('study-sources').children) node.setAttribute('aria-current',String(Number(node.dataset.source)===source));
      get('reader-title').textContent=data.title;
      get('reader-title').title=data.title;
      get('page-number').max=data.pages;
      get('page-number').value=page;
      get('page-number').setAttribute('aria-label',pageUnit==='页'?'页码':'段号');
      get('page-count').textContent='/ '+data.pages+' '+pageUnit;
      drawPage();
    } catch(error) {
      if (token!==version) return;
      if (!reading) pane.textContent='预览加载失败。';
      else get('page-number').value=reading.page;
      const status=get('zoom-error');
      message(status,error.message);
      status.append(button('重试','',()=>read(source,page,excerpt,start)));
    } finally { if (token===version) pane.removeAttribute('aria-busy'); }
  }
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
  function closeMenu() {
    menu.hidden=true;
    selected=null;
  }
  function showMenu(e) {
    const selection=window.getSelection();
    if (!reading || !selection?.rangeCount || selection.isCollapsed ||
        !pane.contains(selection.anchorNode) || !pane.contains(selection.focusNode)) {
      if (e.type==='click') get('selection-tip').textContent='请先在当前页选中文字';
      return;
    }
    e.preventDefault();
    popover.close();
    const text=selection.toString().replaceAll('\x02','').trim();
    if (!text) return;
    const {book,source,page,title,kind}=reading;
    const range=selection.getRangeAt(0), prefix=document.createRange();
    prefix.selectNodeContents(pane);
    prefix.setEnd(range.startContainer,range.startOffset);
    const offset=Array.from(studyCompact(prefix.toString())).length;
    const cached=marks.find(m=>m.offset===offset && studyCompact(m.item.excerpt)===studyCompact(text));
    selected={book,source,page,title,kind,text,offset,cached};
    const count=Array.from(text).length;
    const warning=count>4000 ? '请将选段缩短至 4000 字以内' : isBusy() ? '请等待本次操作完成' : '';
    get('selection-info').textContent=warning || '第 '+page+' '+unit(kind)+' · 已选 '+count+' 字';
    get('selection-ask').disabled=!!warning;
    get('selection-translate').disabled=!cached && !!warning;
    get('selection-translate').lastChild.textContent=cached?'查看译文':'翻译为中文';
    menuAnchor=[pane.scrollLeft,pane.scrollTop,rail.scrollTop,window.scrollY];
    menu.hidden=false;
    const rect=selection.getRangeAt(0).getBoundingClientRect();
    const pointer=e.type==='contextmenu' && (e.clientX || e.clientY);
    const x=pointer?e.clientX:rect.left;
    // Keep the selected sentence visible. For a tall selection, stay near the clicked line.
    const line=pointer && rect.height>innerHeight*.32
      ? [...range.getClientRects()].find(r=>r.top<=e.clientY && e.clientY<=r.bottom) : rect;
    selected.anchor={left:x,top:line?.top ?? e.clientY,bottom:line?.bottom ?? e.clientY};
    const below=rect.bottom+6, above=rect.top-menu.offsetHeight-6;
    const y=below+menu.offsetHeight<innerHeight-8 ? below :
      above>=8 ? above : (pointer ? e.clientY+6 : below);
    const clamp=(v,size,total)=>Math.max(8,Math.min(v,total-size-8))+'px';
    menu.style.left=clamp(x,menu.offsetWidth,innerWidth);
    menu.style.top=clamp(y,menu.offsetHeight,innerHeight);
    if (!pointer) menu.querySelector('button:enabled').focus({preventScroll:true});
  }
  pane.addEventListener('contextmenu',showMenu);
  get('selection-open').onmousedown=e=>e.preventDefault();
  get('selection-open').onclick=showMenu;
  menu.onmousedown=e=>e.preventDefault();
  document.addEventListener('pointerdown',e=>{
    if (!menu.hidden && !menu.contains(e.target)) closeMenu();
  },true);
  document.addEventListener('keydown',e=>{
    if (get('study').hidden || document.querySelector('dialog[open]')) return;
    if (e.key==='Escape' && !menu.hidden) {
      closeMenu(); pane.focus({preventScroll:true}); e.preventDefault();
    } else if (e.key==='Escape') focusMode(false);
    else if (e.key==='ContextMenu' || (e.key==='F10' && e.shiftKey)) showMenu(e);
    else if (!menu.hidden && ['ArrowDown','ArrowUp'].includes(e.key)) {
      const options=[...menu.querySelectorAll('button:enabled')];
      const i=options.indexOf(document.activeElement);
      options[(i+(e.key==='ArrowDown'?1:-1)+options.length)%options.length].focus();
      e.preventDefault();
    } else if (e.key==='Tab' && !menu.hidden) closeMenu();
  });
  window.addEventListener('blur',closeMenu);
  window.addEventListener('resize',()=>{
    if (compact()) focusMode(false);
    closeMenu();
  });
  document.addEventListener('scroll',()=>{
    // A queued zoom/fit scroll event can arrive just after a user opens the menu.
    if (menu.hidden) return;
    const position=[pane.scrollLeft,pane.scrollTop,rail.scrollTop,window.scrollY];
    if (position.some((value,i)=>value!==menuAnchor[i])) closeMenu();
  },true);
  function useSelection(action) {
    const item=selected;
    closeMenu();
    if (!item) return;
    if (action==='translate') {
      if (item.cached) popover.show(item,item.anchor,translationInfo(item.cached.item,true),true);
      else if (!isBusy()) translate(()=>translatePassage(item));
    } else if (!isBusy()) {
      focusMode(false);
      quote(item);
    }
  }
  get('selection-ask').onclick=()=>useSelection('ask');
  get('selection-translate').onclick=()=>useSelection('translate');
  get('selection-copy').onclick=async()=>{
    const text=selected?.text;
    closeMenu();
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      get('selection-tip').textContent='原文已复制';
    } catch { get('selection-tip').textContent='请按 Ctrl+C 复制所选原文'; }
  };
  return {read,reset,previewTab,closeMenu,get source(){return reading?.source;}};
}
