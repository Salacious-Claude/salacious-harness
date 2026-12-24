import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
const uri=src=>'data:text/javascript;base64,'+Buffer.from(src).toString('base64');
const read=name=>readFile(new URL(name,import.meta.url),'utf8');
const source=await read('./mc_session_input.js');
const IMPORT="import('./mc_review.js')";
assert.ok(source.includes(IMPORT),'mount resolves its ask collaborator dynamically');
// A data: module cannot resolve a relative path, so mount() gets a fake collaborator as a data: URL.
const fakeReview=uri('export const queueFeeds=request=>(type,data)=>request(type,data);');
const I=await import(uri(source.replace(IMPORT,`import('${fakeReview}')`)));
assert.match(await read('./mc_review.js'),/^export function queueFeeds\(request\)/m,'the collaborator is really exported');

const FLIPS=['permission','question','menu','trust','login'];
const settle=async()=>{for(let i=0;i<20;i++)await Promise.resolve();};

// Fake HX: sessionView has only the published API, and records every setMode call.
function fakeHX(mode='view'){
  const fns=[],modes=[];
  const HX={current:'s-one',session(){return this.current;},sessionView:{
    mode:()=>mode,setMode:(next,options)=>{modes.push([next,options]);mode=next;},
    slot:{children:[],append(...list){this.children.push(...list);}},
    onReply:fn=>{fns.push(fn);return ()=>{};}}};
  return {HX,fns,modes,choose:next=>{mode=next;},reply:wait=>{for(const fn of fns)fn({wait});}};
}
function setup(answer={ok:true}){
  const fake=fakeHX(),calls=[];
  const ask=async(kind,payload)=>{calls.push({kind,payload});if(answer instanceof Error)throw answer;return answer;};
  return {...fake,calls,input:I.createInput(fake.HX,{ask})};
}
// Plain objects stand in for the four elements mount() creates.
async function mounted(answer={ok:true}){
  const fake=fakeHX(),calls=[],listeners=new Map();
  fake.HX.feedRequest=async(kind,payload)=>{calls.push({kind,payload});return answer;};
  globalThis.document={createElement:tag=>{const n={tag,value:'',setAttribute(){},addEventListener(k,fn){listeners.set(tag+':'+k,fn);}};return n;}};
  try{await I.mount(fake.HX);}finally{delete globalThis.document;}
  const one=cls=>fake.HX.sessionView.slot.children.find(n=>n.className===cls);
  return {...fake,calls,listeners,box:one('mc-si-text'),button:one('mc-si-send'),badge:one('mc-si-unknown'),refusal:one('mc-si-refusal')};
}

let failed=0;
async function block(name,fn){
  try{await fn();console.log('PASS '+name);}catch(e){failed++;console.error('FAIL '+name,e);}
}

await block('next_mode_flips_on_wait_and_back_only_when_auto',async()=>{
  const {input}=setup();
  assert.deepEqual(Object.keys(input).sort(),['canSend','nextMode','send']);
  for(const wait of FLIPS){
    assert.deepEqual(input.nextMode({mode:'view',auto:false,wait}),{mode:'terminal',auto:true},wait);
    assert.deepEqual(input.nextMode({mode:'terminal',auto:true,wait}),{mode:'terminal',auto:true},wait);
  }
  for(const wait of ['input','busy']){
    assert.deepEqual(input.nextMode({mode:'terminal',auto:true,wait}),{mode:'view',auto:false},wait);
    assert.deepEqual(input.nextMode({mode:'view',auto:false,wait}),{mode:'view',auto:false},wait);
  }
  for(const wait of [...FLIPS,'input','busy','unknown'])
    assert.deepEqual(input.nextMode({mode:'terminal',auto:false,wait}),{mode:'terminal',auto:false},'manual Terminal stays on '+wait);
  const given=Object.freeze({mode:'view',auto:false,wait:'menu'});input.nextMode(given);

  // mount applies it, once per change, through setMode.
  const m=await mounted();assert.equal(m.fns.length,1,'one onReply callback');
  m.reply('permission');m.reply('question');assert.deepEqual(m.modes,[['terminal',{auto:true}]]);
  m.reply('busy');assert.deepEqual(m.modes.slice(1),[['view',{auto:false}]]);
  m.choose('terminal');m.reply('permission');m.reply('input');
  assert.equal(m.modes.length,2,'a manual Terminal is never reverted');
});

await block('send_refused_unless_wait_is_input',async()=>{
  const {input,reply,calls,HX}=setup();
  assert.deepEqual(await input.send('early'),{ok:false,reason:'wait',wait:'unknown'},'no reply seen yet');
  for(const wait of [...FLIPS,'busy','unknown','other',undefined]){
    assert.equal(input.canSend(wait),false,String(wait));
    reply(wait);const result=await input.send('hello');
    assert.equal(result.ok,false);assert.equal(result.reason,'wait');
  }
  assert.equal(calls.length,0,'ask is not called on a refusal');

  reply('input');assert.equal(input.canSend('input'),true);
  assert.deepEqual(await input.send('hello\nthere'),{ok:true});
  assert.equal(calls.length,1);assert.equal(calls[0].kind,'aug_send');
  assert.deepEqual(Object.keys(calls[0].payload).sort(),['client_id','text']);
  assert.equal(calls[0].payload.text,'hello\nthere');
  assert.ok(typeof calls[0].payload.client_id==='string'&&calls[0].payload.client_id);
  await input.send('again');assert.notEqual(calls[1].payload.client_id,calls[0].payload.client_id);
  HX.current='s-two';assert.equal((await input.send('hello')).reason,'wait','a wait of another session does not count');
  assert.equal(calls.length,2);

  for(const [answer,reason] of [[{ok:false,reason:'wait'},'wait'],[{type:'error',message:'bad pane'},'bad pane'],[Error('offline'),'offline']]){
    const s=setup(answer);s.reply('input');const result=await s.input.send('x');
    assert.equal(result.ok,false);assert.equal(result.reason,reason);assert.equal(s.calls.length,1);
  }

  // mount: the refusal is shown as text and the draft is kept; a delivered text is cleared.
  const m=await mounted({ok:false,reason:'wait'});m.reply('input');m.box.value='draft';
  m.listeners.get('button:click')();await settle();
  assert.equal(m.calls[0].kind,'aug_send');assert.equal(m.calls[0].payload.text,'draft');
  assert.equal(m.refusal.textContent,'Not sent: wait');assert.equal(m.refusal.hidden,false);assert.equal(m.box.value,'draft');
  const ok=await mounted();ok.reply('input');ok.box.value='draft';
  ok.listeners.get('button:click')();await settle();
  assert.equal(ok.calls.length,1);assert.equal(ok.box.value,'');assert.equal(ok.refusal.hidden,true);
});

await block('unknown_blocks_input_without_flip',async()=>{
  const {input,reply,calls}=setup();
  for(const mode of ['view','terminal'])for(const auto of [true,false])for(const wait of ['unknown','other',undefined])
    assert.deepEqual(input.nextMode({mode,auto,wait}),{mode,auto});
  assert.equal(input.canSend('unknown'),false);
  reply('unknown');assert.equal((await input.send('x')).ok,false);assert.equal(calls.length,0);

  const m=await mounted();
  assert.equal(m.box.disabled,true,'blocked before the first reply');assert.equal(m.button.disabled,true);
  m.reply('input');assert.equal(m.box.disabled,false);assert.equal(m.button.disabled,false);assert.equal(m.badge.hidden,true);
  m.reply('unknown');assert.equal(m.box.disabled,true);assert.equal(m.button.disabled,true);
  assert.equal(m.badge.hidden,false);assert.equal(m.badge.textContent,'state unknown');
  assert.deepEqual(m.modes,[],'no flip');
  m.reply('busy');assert.equal(m.badge.hidden,true);assert.equal(m.box.disabled,true);
});

if(failed){console.error(failed+' failed');process.exit(1);}
