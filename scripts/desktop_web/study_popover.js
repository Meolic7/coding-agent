'use strict';

// The reader and the conversation share one floating surface. Only the request
// that opened an explicit translation can replace its loading message.
function studyPopover(get) {
  const box=get('study-popover'), body=get('popover-text');
  let active=null, pending=null, openTimer, closeTimer;

  function cancelOpen() {
    clearTimeout(openTimer);
    pending=null;
  }
  function keepOpen() {
    clearTimeout(closeTimer);
    closeTimer=null;
  }
  function close() {
    cancelOpen();
    keepOpen();
    if (active?.owner instanceof HTMLElement) active.owner.removeAttribute('aria-describedby');
    active=null;
    box.hidden=true;
    body.textContent='';
  }
  function position({left,top,bottom}) {
    const gap=9, width=box.offsetWidth, height=box.offsetHeight;
    const clamp=(n,min,max)=>Math.max(min,Math.min(n,max));
    const x=clamp(left-18,gap,innerWidth-width-gap);
    const below=innerHeight-bottom, above=top;
    const y=below>=height+2*gap || below>=above ? bottom+gap : top-height-gap;
    box.style.left=x+'px';
    box.style.top=clamp(y,gap,innerHeight-height-gap)+'px';
  }
  function update(owner,{label,text,detail='',error=false}) {
    if (active?.owner!==owner) return;
    get('popover-label').textContent=label;
    message(get('popover-detail'),detail);
    body.textContent=text;
    body.scrollTop=0;
    box.classList.toggle('popover-error',error);
    box.hidden=false;
    position(active.anchor);
  }
  function show(owner,anchor,info,sticky=false) {
    close();
    active={owner,anchor,sticky};
    if (owner instanceof HTMLElement) owner.setAttribute('aria-describedby',body.id);
    update(owner,info);
  }
  function hover(owner,anchor,info,delay=200) {
    keepOpen();
    if (active?.owner===owner) { cancelOpen(); return; }
    if (pending===owner) return;
    cancelOpen();
    if (!delay) { show(owner,anchor,info); return; }
    pending=owner;
    openTimer=setTimeout(()=>show(owner,anchor,info),delay);
  }
  function leave(owner) {
    if (!owner || pending===owner) cancelOpen();
    if (!active || closeTimer || active.sticky || (owner && owner!==active.owner)) return;
    // Allow the pointer to travel from a citation or a selected line into the scrollable excerpt.
    closeTimer=setTimeout(close,240);
  }
  box.onpointerenter=()=>{ keepOpen(); cancelOpen(); };
  box.onpointerleave=()=>leave();
  get('popover-close').onclick=close;
  window.addEventListener('blur',close);
  window.addEventListener('resize',close);
  document.addEventListener('pointerdown',e=>{
    if (!box.contains(e.target)) close();
  },true);
  document.addEventListener('scroll',e=>{
    if (!active && !pending) return;
    if (box.contains(e.target)) return;
    const owner=active?.owner || pending;
    const anchor=owner instanceof HTMLElement ? owner : get('page-body');
    if (!e.target.contains?.(anchor)) return;
    // Tab can scroll a citation into view before its focus event is dispatched.
    if (active && anchor===document.activeElement && owner===anchor) {
      const rect=anchor.getBoundingClientRect();
      if (rect.top===active.anchor.top && rect.left===active.anchor.left) return;
    }
    close();
  },true);
  document.addEventListener('keydown',e=>{
    if (e.key!=='Escape' || (!active && !pending)) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    close();
  },true);
  return {close,hover,leave,show,update};
}
