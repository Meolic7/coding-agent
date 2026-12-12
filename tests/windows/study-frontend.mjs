// Imported by desktop-frontend.mjs. All papers, pages and replies are local test data.
import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';

function installStudyFixture() {
  const source = {id:11,kind:'pdf',title:'Attention and Learning',pages:2,searchable:1};
  const pageTexts=['Attention models learn weights.','Note: Weights sum to one. End.'];
  const translations=[];
  const snapshot = {
    book:7,books:[{id:7,title:'注意力机制',mode:'互动家教',chunking:'fixed'}],
    sources:[source],lessons:[],retrieval:'bm25',modes:['互动家教'],research:['单篇精读'],
  };
  window.studyCalls = [];
  window.pywebview.api.study = async (name, payload) => {
    window.studyCalls.push({name,...payload});
    if (name === 'recommend') return {ok:true,data:{
      plan:{query:'attention mechanisms',order:'最新优先',organization:'大型企业'},
      notice:'部分候选未提供机构信息。',
      papers:[{id:'2611.00123',title:'Efficient Attention',published:'2026-11-12',
        affiliations:'Example Research',author:'A. Researcher',reason:'提供了推理耗时对比。',
        abstract:'The score is <b>bounded</b>.'}],
    }};
    if (name === 'read') {
      const text = pageTexts[payload.page-1];
      const canvas = document.createElement('canvas');
      canvas.width = 800;
      canvas.height = 1000;
      const ctx = canvas.getContext('2d');
      ctx.fillStyle = 'white';
      ctx.fillRect(0,0,800,1000);
      ctx.fillStyle = 'black';
      ctx.font = '32px Georgia';
      ctx.fillText(text,80,130);
      return {ok:true,data:{...source,text,note:'',image:canvas.toDataURL().split(',')[1],
        translations:structuredClone(translations.filter(t=>t.page===payload.page)),
        imageWidth:800,imageHeight:1000,textLayer:[{text,x:.1,y:.1,w:ctx.measureText(text).width/800,h:.04}]}};
    }
    if (name === 'progress') return {ok:true,data:{text:''}};
    if (name === 'selection') {
      const start=pageTexts[payload.page-1].indexOf(payload.text);
      const anchor={source:source.id,page:payload.page,start,end:start+payload.text.length,excerpt:payload.text};
      if (payload.action === 'translate') {
        const translation={...anchor,answer:'权重之和为一。'};
        translations.push(translation);
        return {ok:true,data:{translation:structuredClone(translation),cached:false}};
      }
      if (payload.action !== 'ask') return {ok:false,error:'Unexpected selection action'};
      snapshot.lessons.push({
        id:snapshot.lessons.length+1,question:payload.question,mode:'选段问答',
        answer:'注意力模型学习权重。[1] 无对应证据 [99]，脚注示例 `[1]`。\n\n```text\n[1]\n```',
        refs:[{n:1,title:source.title,kind:'pdf',selected:true,...anchor}],
      });
    } else if (name !== 'open') return {ok:false,error:'Unexpected study action: '+name};
    return {ok:true,data:structuredClone(snapshot)};
  };
}

function selectPassage(selector, phrase) {
  const element = document.querySelector(selector);
  const node = element.firstChild;
  const offset = node.data.indexOf(phrase);
  const range = document.createRange();
  range.setStart(node,offset);
  range.setEnd(node,offset+phrase.length);
  const selection = getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
  const rect = range.getBoundingClientRect();
  element.dispatchEvent(new MouseEvent('contextmenu',{
    button:2,bubbles:true,cancelable:true,clientX:rect.x+2,clientY:rect.y+2,
  }));
}

export async function testStudyNotebook({ evaluate, eventually, click, visible, resize, send, screenshotDirectory }) {
  const wait = selector => eventually(() => visible(selector), selector);
  const fill = (selector, value) => evaluate(`{
    const input = document.querySelector(${JSON.stringify(selector)});
    input.value = ${JSON.stringify(value)};
    input.dispatchEvent(new Event('input',{bubbles:true}));
  }`);
  async function capture(name) {
    if (!screenshotDirectory) return;
    const {data} = await send('Page.captureScreenshot',{format:'png'});
    await writeFile(path.join(screenshotDirectory,name+'.png'),Buffer.from(data,'base64'));
  }
  async function select(selector, phrase) {
    await wait(selector);
    await evaluate('('+selectPassage+')('+JSON.stringify(selector)+','+JSON.stringify(phrase)+')');
    await wait('#selection-menu');
  }
  async function pointAt(selector, text=false) {
    const point=await evaluate(`(()=>{
      const target=document.querySelector(${JSON.stringify(selector)});
      const range=document.createRange();
      range.selectNodeContents(target);
      const rect=${text} ? range.getClientRects()[0] : target.getBoundingClientRect();
      return {x:rect.left+rect.width/2,y:rect.top+rect.height/2};
    })()`);
    await send('Input.dispatchMouseEvent',{type:'mouseMoved',...point});
    return point;
  }
  async function press(selector) {
    const point=await pointAt(selector);
    for (const type of ['mousePressed','mouseReleased']) {
      await send('Input.dispatchMouseEvent',{type,...point,button:'left',buttons:type==='mousePressed'?1:0,clickCount:1});
    }
  }
  async function popup(text) {
    await eventually(()=>evaluate(`(()=>{
      const p=document.querySelector('#study-popover');
      return !!p?.getBoundingClientRect().height && p.innerText.includes(${JSON.stringify(text)});
    })()`),'popover with '+text);
    assert.ok(await evaluate(`(()=>{
      const r=document.querySelector('#study-popover').getBoundingClientRect();
      return r.top>=0 && r.left>=0 && r.bottom<=innerHeight && r.right<=innerWidth;
    })()`),'popover fits the viewport');
  }
  async function dismiss() {
    for (const type of ['keyDown','keyUp']) {
      await send('Input.dispatchKeyEvent',{type,key:'Escape',code:'Escape',windowsVirtualKeyCode:27});
    }
    await eventually(async()=>!await visible('#study-popover'),'Escape dismisses popover');
  }
  const lessonState=()=>evaluate(`['#lessons','#output-preview'].map(s=>document.querySelector(s).textContent)`);

  await evaluate('('+installStudyFixture+')()');
  await click('#study-open');
  const line = '#page-body .pdf-text span';
  await wait(line);
  await click('#papers-open');
  const query = '想读最新的大公司出的论文';
  await fill('#paper-query', query);
  await click('#paper-form button[value=recommend]');
  await wait('#paper-results article');
  const discovery = await evaluate("studyCalls.find(c=>c.name==='recommend')");
  assert.equal(discovery.book,7);
  assert.equal(discovery.query,query);
  const results = await evaluate("document.querySelector('#papers').innerText");
  for (const item of ['attention mechanisms','2026-11-12','Example Research','推理耗时','部分候选']) {
    assert.ok(results.includes(item),'missing search information: '+item);
  }
  assert.ok(!await evaluate("!!document.querySelector('#paper-results b')"),'abstract markup is inert');
  await capture('desktop-study-search');
  await click('#papers-close');

  const lineWidth = () => evaluate("document.querySelector('#page-body .pdf-text span').getBoundingClientRect().width");
  const before = await lineWidth();
  assert.ok(before > 0);
  await click('#zoom-in');
  await eventually(async () => await lineWidth() > before*1.1, 'PDF text follows zoom');
  await click('#zoom-fit');
  await eventually(async () => Math.abs(await lineWidth()-before)<2, 'fit restores text size');
  // Exercise the actual browser hit testing and native selection before the exact-range assertions.
  await evaluate("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))");
  const {left,right,y}=await evaluate(`(()=>{
    const rect=document.querySelector('${line}').getBoundingClientRect();
    return {left:rect.left+1,right:rect.right-1,y:rect.top+rect.height/2};
  })()`);
  const mouse=(type,x,button='left',buttons=0)=>send('Input.dispatchMouseEvent',{
    type,x,y,button,buttons,clickCount:type==='mouseMoved'?0:1,
  });
  await mouse('mousePressed',left,'left',1);
  await mouse('mouseMoved',left+10,'left',1);
  await mouse('mouseMoved',right,'left',1);
  await mouse('mouseReleased',right);
  assert.match(await evaluate('getSelection().toString()'), /ttention models learn weight/);
  await mouse('mousePressed',left+12,'right',2);
  await mouse('mouseReleased',left+12,'right');
  await wait('#selection-menu');
  assert.ok(await evaluate("document.querySelector('#selection-menu').getBoundingClientRect().top>=getSelection().getRangeAt(0).getBoundingClientRect().bottom"));
  await evaluate("document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}))");
  assert.ok(!await visible('#selection-menu'));
  await select(line,'Attention models');
  await capture('desktop-study-selection');
  await click('#selection-ask');
  await wait('#lesson-quote');
  assert.ok(await evaluate("document.querySelector('#lesson-quote').innerText.includes('Attention models')"));
  assert.ok(!await evaluate("studyCalls.some(c=>c.name==='selection')"),'ask lets the user edit before sending');
  await fill('#lesson-question','怎么理解？');
  await click('#lesson-form button.send');
  await eventually(() => evaluate("document.querySelector('#lessons').innerText.includes('学习权重')"), 'selection answer');
  assert.ok(await visible('#source-preview') && !await visible('#lesson-quote'));
  const ask = await evaluate("studyCalls.find(c=>c.name==='selection')");
  assert.deepEqual([ask.book,ask.source,ask.page,ask.text,ask.action,ask.question],
    [7,11,1,'Attention models','ask','怎么理解？']);
  const citation='#lessons button.study-citation:not(.lesson-actions *)';
  assert.equal(await evaluate(`document.querySelectorAll('${citation}').length`),1,
    'only the supported citation in prose becomes interactive, never unknown or code references');
  assert.ok(!await evaluate("!!document.querySelector('#lessons code .study-citation, #lessons pre .study-citation')"));
  assert.ok(await visible('#lessons .lesson-actions .preview-link'),'footer source link retained');

  await click('#paging [data-offset="1"]');
  await eventually(() => evaluate("document.querySelector('#page-body').textContent.includes('Weights sum')"), 'second page');
  await click('#text-mode');
  await fill('#lesson-question','保留草稿');
  const previous=await lessonState();
  await click('#reader-focus');
  await select('#page-body pre','Weights sum to one.');
  await press('#selection-translate');
  await popup('权重之和为一。');
  await capture('desktop-study-translation');
  assert.ok(await evaluate("document.querySelector('#study-popover').getBoundingClientRect().top>=getSelection().getRangeAt(0).getBoundingClientRect().bottom"),'short selections stay visible');
  const translation = await evaluate("studyCalls.filter(c=>c.name==='selection').at(-1)");
  assert.deepEqual([translation.book,translation.source,translation.page,translation.text,translation.action],
    [7,11,2,'Weights sum to one.','translate']);
  assert.equal(await evaluate("document.querySelector('#lesson-question').value"),'保留草稿');
  assert.deepEqual(await lessonState(),previous,'translation does not alter the chat or output');
  assert.ok(await visible('#source-preview') && !await visible('#selection-menu'));
  await dismiss();
  assert.ok(!await visible('.lesson-pane'),'translation and Escape keep focused reading active');
  await evaluate('getSelection().removeAllRanges()');
  await pointAt('#reader-title');
  await pointAt('#page-body pre',true);
  await popup('权重之和为一。');
  await dismiss();
  await select('#page-body pre','Weights sum to one.');
  assert.match(await evaluate("document.querySelector('#selection-translate').textContent"),/查看译文/);
  await click('#selection-translate');
  await popup('权重之和为一。');
  await dismiss();
  await click('#reader-focus');

  await evaluate(`document.querySelector('${citation}').focus()`);
  await popup('Attention models');
  await dismiss();
  await evaluate(`document.querySelector('${citation}').blur()`);
  await pointAt(citation);
  await popup('Attention models');
  await capture('desktop-study-evidence');
  assert.equal(await evaluate("document.querySelector('#page-number').value"),'2','hover only previews evidence');
  await press(citation);
  await eventually(()=>evaluate("CSS.highlights.get('notebook-citation')?.size===1"),'inline citation navigates to quoted words');
  assert.equal(await evaluate("document.querySelector('#page-number').value"),'1');
  assert.ok(!await visible('#study-popover'));
  assert.equal(await evaluate("[...CSS.highlights.get('notebook-citation')][0].toString()"),'Attention models');
  await click('#text-mode');
  assert.equal(await evaluate("[...CSS.highlights.get('notebook-citation')][0].toString()"),'Attention models');
  await click('#passage button');
  assert.ok(!await visible('#passage') && !await evaluate("CSS.highlights.has('notebook-citation')"));
  await click('#paging [data-offset="1"]');
  await eventually(()=>evaluate("document.querySelector('#page-number').value==='2'"),'return to translated page');
  await pointAt(line,true);
  await popup('权重之和为一。');
  await dismiss();
  await pointAt('#reader-title');
  await click('#text-mode');
  await pointAt('#page-body pre',true);
  await popup('权重之和为一。');
  await dismiss();
  assert.equal(await evaluate("studyCalls.filter(c=>c.name==='selection' && c.action==='translate').length"),1,
    'hovering cached passages in either layout never issues a translation request');
  assert.deepEqual(await lessonState(),previous);
  await click('#output-tab');
  await pointAt('#output-preview button.study-citation');
  await popup('Attention models');
  await press('#output-preview button.study-citation');
  await eventually(()=>evaluate("CSS.highlights.get('notebook-citation')?.size===1"),'output citation navigates');
  assert.ok(await visible('#source-preview'));
  await click('#passage button');
  await pointAt('#lessons .lesson-actions .preview-link');
  await popup('Attention models');
  await click('#lessons .lesson-actions .preview-link');
  await eventually(()=>evaluate("CSS.highlights.get('notebook-citation')?.size===1"),'footer citation still navigates');
  await click('#reader-focus');
  assert.ok(!await visible('.book-rail') && !await visible('.lesson-pane') && await visible('#page-body'));
  await resize(500,680,1.25);
  await eventually(()=>visible('.lesson-pane'),'resizing out of focus mode keeps the chat accessible');
  assert.ok(await evaluate('document.documentElement.scrollWidth<=document.documentElement.clientWidth'), 'narrow notebook fits viewport');
  await resize(1340,820);
  await click('#study-back');
  assert.ok(await visible('#message') && !await visible('#study'));
  console.log('Study discovery, PDF zoom, evidence, and cached translation hovers passed.');
}
