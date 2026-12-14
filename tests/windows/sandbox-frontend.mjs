import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';

function mockSandbox() {
  const action = window.pywebview.api.action;
  const dashboard = window.sandboxMock = {
    token:'original',auto:false,notice:'镜像可能共享存储层，仅供查看。',
    totals:[
      {kind:'container',count:13,size:3613000},{kind:'volume',count:492,size:4410000000},
      {kind:'image',count:90,size:67060000000},{kind:'cache',count:250,size:null},
    ],
    items:[
      {key:'scorer',kind:'container',name:'sweb.eval.pytest-dev__pytest-5413',state:'已退出',size:685000,
        group:'SWE-bench',reason:'评分已结束，容器已停止',eligible:true},
      {key:'old',kind:'volume',name:'harness-run_95c7f1c4b887416cb65902bdff98e457',state:'已完成',size:84000000,
        group:'桌面任务',reason:'补丁已完整导出，续聊无需旧卷',eligible:true},
      {key:'protected',kind:'volume',name:'harness-run_f7dbb29017ea4d0a92491c2dd65fe16d',state:'已完成',size:3100000,
        group:'桌面任务',reason:'补丁或快照不完整，保留工作卷',eligible:false},
      {key:'busy',kind:'container',name:'harness-attempt_'+'b'.repeat(32),state:'运行中',size:null,
        group:'桌面任务',reason:'任务仍在执行',eligible:false},
      {key:'image',kind:'image',name:'swebench/sweb.eval.x86_64.pytest-dev_1776_pytest-5413:latest',
        group:'SWE-bench',state:'已缓存',size:3800000000,reason:'只读 <img src=x>',eligible:false},
    ],
  };
  window.sandboxCalls = [];
  window.pywebview.api.action = async (name,payload) => {
    if (!name.startsWith('sandbox_')) return action(name,payload);
    window.sandboxCalls.push({name,payload});
    if (window.sandboxError) {
      const error = window.sandboxError;
      window.sandboxError = '';
      return {ok:false,error};
    }
    if (window.holdSandbox && name === 'sandbox_scan') await new Promise(resolve => {window.resumeSandbox = resolve;});
    if (name === 'sandbox_auto') return {ok:true,auto:dashboard.auto=payload.enabled};
    if (name === 'sandbox_clean') {
      dashboard.token = 'updated';
      dashboard.items = dashboard.items.filter(item => item.key !== 'scorer');
      return {ok:true,removed:1,skipped:1,message:'已清理 1 项，跳过 1 项。'};
    }
    return {ok:true,sandbox:structuredClone(dashboard)};
  };
  window.unmockSandbox = () => { window.pywebview.api.action = action; };
}

export async function testSandbox({evaluate,eventually,click,visible,resize,send,screenshotDirectory}) {
  const shot = async name => {
    if (!screenshotDirectory) return;
    const {data} = await send('Page.captureScreenshot',{format:'png'});
    await writeFile(path.join(screenshotDirectory,'desktop-sandbox'+name+'.png'),Buffer.from(data,'base64'));
  };
  const field = (id,value,event='change') => evaluate(`(() => {
    const control = document.getElementById('sandbox-' + ${JSON.stringify(id)});
    control.value = ${JSON.stringify(value)};
    control.dispatchEvent(new Event('${event}'));
  })()`);
  await evaluate('(' + mockSandbox + ')()');
  assert.ok(await visible('#sandbox-open'),'sandbox is reachable in compact sidebar');
  await evaluate('window.holdSandbox = true');
  await click('#sandbox-open');
  assert.ok(await visible('#sandbox-progress'));
  await click('#sandbox-close');
  await click('#sandbox-open');
  assert.equal(await evaluate('sandboxCalls.length'),1,'opening during a pending scan does not resubmit');
  await evaluate('holdSandbox=false; resumeSandbox()');
  await eventually(()=>visible('#sandbox-body'),'sandbox inventory');
  assert.equal(await evaluate("document.querySelectorAll('#sandbox-items input:enabled').length"),2);
  assert.ok(await evaluate("!document.querySelector('#sandbox-items img') && document.querySelector('#sandbox-totals').textContent.includes('未知')"));
  assert.ok(await evaluate("document.querySelector('#sandbox-review').disabled"));
  await click('#sandbox-auto');
  assert.ok(await evaluate('sandboxMock.auto'));
  await evaluate("window.sandboxError = '保存失败'");
  await click('#sandbox-auto');
  assert.ok(await evaluate("document.querySelector('#sandbox-auto').checked && sandboxMock.auto"));
  await click('#sandbox-refresh');
  await eventually(()=>visible('#sandbox-body'),'sandbox refreshed');
  await field('kind','container');
  await click('#sandbox-all');
  await field('kind','volume');
  await field('search','不完整','input');
  assert.ok(await evaluate("document.querySelector('#sandbox-all').disabled && document.querySelectorAll('#sandbox-items li').length===1"));
  await field('search','','input');
  await click('#sandbox-all');
  await field('kind','');
  await shot('');
  await field('filter','protected');
  assert.ok(await evaluate("document.querySelector('#sandbox-all').disabled"));
  assert.match(await evaluate("document.querySelector('#sandbox-estimate').textContent"),/含筛选外 2 项/);
  await click('#sandbox-review');
  assert.equal(await evaluate("document.querySelectorAll('#sandbox-plan li').length"),2,'review includes hidden selections');
  assert.equal(await evaluate("document.activeElement.value"),'cancel');
  await shot('-review');
  await click('#sandbox-confirm button[value=cancel]');
  assert.ok(!await evaluate("sandboxCalls.some(call=>call.name==='sandbox_clean')"));
  await click('#sandbox-review');
  await click('#sandbox-delete');
  await eventually(()=>evaluate("document.querySelector('#sandbox-status').textContent.includes('跳过 1 项')"),'partial cleanup result');
  assert.deepEqual(await evaluate("sandboxCalls.filter(call=>call.name==='sandbox_clean').map(call=>call.payload)"),
    [{token:'original',keys:['scorer','old']}]);
  await field('filter','');
  assert.ok(await evaluate("!document.querySelector('#sandbox-items').textContent.includes('sweb.eval.pytest-dev__') && document.querySelector('#sandbox-review').disabled"));
  await resize(375,650,1.25);
  await click('#sandbox-all');
  await evaluate("document.getElementById('sandbox-items').scrollIntoView({block:'center'})");
  assert.ok(await evaluate("['sandbox','sandbox-items'].every(id=>{const e=document.getElementById(id);return e.scrollWidth<=e.clientWidth})"));
  await shot('-narrow');
  await click('#sandbox-clear');
  assert.ok(await evaluate("document.querySelector('#sandbox-review').disabled"));
  await evaluate("Object.assign(sandboxMock,{token:'',totals:[],items:[],notice:'Docker 未启动'})");
  await click('#sandbox-refresh');
  await eventually(()=>visible('#sandbox-auto'),'auto settings still available offline');
  assert.ok(!await visible('#sandbox-review') && !await visible('#sandbox-totals'));
  await click('#sandbox-auto');
  assert.ok(!await evaluate('sandboxMock.auto'),'automatic cleanup disabled with Docker offline');
  await evaluate("window.sandboxError = 'Docker 暂不可用'");
  await click('#sandbox-refresh');
  await eventually(()=>visible('#sandbox-error'),'offline retry');
  assert.ok(!await visible('#sandbox-review'));
  await evaluate("Object.assign(sandboxMock,{token:'reconnected',notice:''})");
  await click('#sandbox-refresh');
  await eventually(()=>visible('.sandbox-empty'),'empty after retry');
  await evaluate(`sandboxMock.items = Array.from({length:492},(_,id)=>({
    name:'harness-run_'+id,key:'v'+id,kind:'volume',size:null,eligible:id%2===0,
    reason:id%2 ? '受保护' : '评测已结束',group:'SWE-bench',state:'已完成'
  }))`);
  await click('#sandbox-refresh');
  await eventually(()=>visible('#sandbox-items input'),'many data volumes');
  await click('#sandbox-all');
  await click('#sandbox-review');
  assert.equal(await evaluate("document.querySelectorAll('#sandbox-plan li').length"),246);
  await evaluate("window.sandboxError='清单已过期'");
  await click('#sandbox-delete');
  await eventually(()=>visible('#sandbox-error'),'stale plan rejected and inventory refreshed');
  assert.ok(await evaluate("document.querySelector('#sandbox-review').disabled"));
  await click('#sandbox-close');
  await resize(1340,820);
  await evaluate('unmockSandbox()');
  console.log('Sandbox inventory, filtering, confirmation, scoped cleanup and offline fallback passed.');
}
