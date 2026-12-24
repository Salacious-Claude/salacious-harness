import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';

// Provider on/off switches in #quota-pop. The module loads through a data: URL (as in mc_header_test.mjs) on a small DOM
// stub; HX.feedRequest, the console's backend channel, is a fake and fetch throws, so nothing reaches a network.
const src=await readFile(new URL('./mc_header.js',import.meta.url),'utf8');
const {mount}=await import('data:text/javascript;base64,'+Buffer.from(src).toString('base64'));
globalThis.fetch=()=>{throw new Error('network call in a test');};

let failed=0;
async function check(name,fn){
  try{await fn();console.log('PASS '+name);}
  catch(e){failed++;console.log('FAIL '+name);console.log(e&&e.stack||e);}
}
const settle=()=>new Promise(r=>setImmediate(r));

class StubEl{
  constructor(tag){
    this.tagName=tag.toUpperCase();this.id='';this.dataset={};this.style={};this.hidden=false;this.disabled=false;
    this.title='';this.textContent='';this.parentNode=null;this.children=[];this.listeners=[];
    this._attrs=new Map();this._classes=new Set();
    this.classList={
      add:c=>this._classes.add(c),remove:c=>this._classes.delete(c),contains:c=>this._classes.has(c),
      toggle:(c,on)=>{if(on)this._classes.add(c);else this._classes.delete(c);return !!on;},
    };
  }
  get className(){return [...this._classes].join(' ');}
  set className(v){this._classes=new Set(String(v||'').split(/\s+/).filter(Boolean));}
  setAttribute(k,v){this._attrs.set(k,String(v));}
  getAttribute(k){return this._attrs.has(k)?this._attrs.get(k):null;}
  appendChild(c){c.parentNode=this;this.children.push(c);return c;}
  contains(n){for(let c=n;c;c=c.parentNode)if(c===this)return true;return false;}
  all(pred){return this.children.flatMap(c=>[...(pred(c)?[c]:[]),...c.all(pred)]);}
  querySelector(){return null;}
  addEventListener(type,fn){this.listeners.push({type,fn});}
  // Like a browser: a disabled button gets no click.
  click(){if(!this.disabled)for(const l of this.listeners)if(l.type==='click')l.fn({type:'click',target:this,stopPropagation(){}});}
}

// Mount the header with a backend that reports SWITCHES and answers a POST with POST(body).
async function setup(switches,post=()=>({ok:true})){
  const body=new StubEl('body'),header=new StubEl('header'),gauges=new StubEl('div');
  gauges.id='gauges';header.appendChild(gauges);body.appendChild(header);
  const intervals=[],docListeners=[],requests=[];
  globalThis.document={
    hidden:false,
    createElement:tag=>new StubEl(tag),
    getElementById:id=>body.all(n=>n.id===id)[0]||null,
    querySelector:sel=>sel==='header.glass'?header:null,
    addEventListener:(type,fn)=>docListeners.push({type,fn}),
  };
  globalThis.window={addEventListener(){},setInterval:fn=>{intervals.push(fn);return 0;}};
  mount({
    feedRequest:async(type,fields)=>{
      requests.push({type,...structuredClone(fields)});
      if(fields.method==='GET'&&fields.path==='/api/providers/switches')return {type:'api',result:structuredClone(switches)};
      if(fields.method==='POST'&&fields.path==='/api/provider/switch')return {type:'api',result:post(fields.body)};
      throw new Error('unexpected request '+JSON.stringify(fields));
    },
  });
  await settle();
  const pop=document.getElementById('quota-pop');
  const entry=name=>pop.all(n=>n.dataset.provider===name)[0];
  const switchesIn=el=>el.all(n=>n.getAttribute('role')==='switch');
  return {pop,entry,switchesIn,requests,
    sw:name=>switchesIn(entry(name))[0],
    state:name=>switchesIn(entry(name))[0].getAttribute('aria-checked'),
    posts:()=>requests.filter(r=>r.method!=='GET'),
    error:()=>pop.all(n=>n.getAttribute('role')==='alert')[0],
    trigger:document.getElementById('quota-trigger'),
    poll:()=>intervals.forEach(fn=>fn()),
    frame:type=>docListeners.filter(l=>l.type==='hx:frame').forEach(l=>l.fn({detail:{type}}))};
}
const ALL_ON={codex:{on:true},gemini:{on:true},gemini_free:{on:true}};

async function test_quota_switch_rendered_for_switchable_providers(){
  const h=await setup(ALL_ON);
  for(const name of ['codex','gemini','gemini_free']){
    assert.ok(h.entry(name),name+' entry');
    assert.equal(h.switchesIn(h.entry(name)).length,1,name+' has one switch');
  }
  const meters=name=>h.entry(name).all(n=>n.classList.contains('gauge')).map(n=>n.dataset.key);
  assert.deepEqual(meters('codex'),['codex5h','codexwk']);
  assert.deepEqual(meters('gemini'),['geminipro5h','geminiprowk']);
  assert.deepEqual(meters('gemini_free'),['geminilite','geminiflash']);
}
await check('test_quota_switch_rendered_for_switchable_providers',test_quota_switch_rendered_for_switchable_providers);

async function test_quota_no_switch_for_claude(){
  // Even a backend that reports claude gets no claude switch.
  const h=await setup({...ALL_ON,claude:{on:true}});
  assert.ok(h.entry('claude'),'claude entry');
  assert.equal(h.switchesIn(h.entry('claude')).length,0);
  assert.equal(h.switchesIn(h.pop).length,3,'no switch outside the three switchable providers');
}
await check('test_quota_no_switch_for_claude',test_quota_no_switch_for_claude);

async function test_quota_switch_shows_current_state(){
  const h=await setup({codex:{on:false},gemini:{on:true},gemini_free:{on:false}});
  assert.deepEqual(['codex','gemini','gemini_free'].map(h.state),['false','true','false']);
  assert.deepEqual(['codex','gemini','gemini_free'].map(n=>h.sw(n).textContent),['Off','On','Off']);
}
await check('test_quota_switch_shows_current_state',test_quota_switch_shows_current_state);

async function test_quota_switch_posts_only_on_click(){
  let reply=()=>({ok:true});
  const state=structuredClone(ALL_ON);
  const h=await setup(state,body=>reply(body));
  h.frame('limits');h.trigger.click();
  assert.equal(h.pop.hidden,false,'popover open');
  h.poll();await settle();
  assert.deepEqual(h.posts(),[],'render, frame, open and poll send no POST');

  h.sw('codex').click();await settle();
  assert.deepEqual(h.posts(),[{type:'api',method:'POST',path:'/api/provider/switch',body:{name:'codex',on:false}}]);
  assert.equal(h.state('codex'),'false','ok true shows the new state');
  assert.equal(h.error().hidden,true);

  // ok false, then a failed request: the previous state stays and the error text is shown.
  for(const [name,fail,text] of [
    ['gemini',()=>({ok:false,error:'hx timed out'}),'hx timed out'],
    ['gemini_free',()=>{throw new Error('feed request timed out');},'feed request timed out'],
  ]){
    reply=fail;
    h.sw(name).click();await settle();
    assert.equal(h.state(name),'true',name+' keeps its state');
    assert.equal(h.error().hidden,false);
    assert.equal(h.error().textContent,text);
  }
  assert.deepEqual(h.posts().map(r=>r.body),[{name:'codex',on:false},{name:'gemini',on:false},{name:'gemini_free',on:false}],'one POST per click');
}
await check('test_quota_switch_posts_only_on_click',test_quota_switch_posts_only_on_click);

if(failed){console.log(failed+' mc_quota_switch test(s) failed');process.exit(1);}
console.log('all mc_quota_switch tests passed');
