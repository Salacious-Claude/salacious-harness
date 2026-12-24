import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';

process.on('unhandledRejection',err=>{
  console.error('unhandledRejection:',err);
  process.exit(1);
});

const src=await readFile(new URL('./mc_route.js',import.meta.url),'utf8');
const R=await import('data:text/javascript;base64,'+Buffer.from(src).toString('base64'));

assert.ok(!/^\s*import\s/m.test(src),'mc_route.js has no static import');
for(const name of ['esc','fmtRunTime','runRows','graphModel','graphSvg','pickerModel','pickerHtml','shortReason','makeReq','render','load','mount']){
  assert.equal(typeof R[name],'function',`export ${name}`);
}
assert.equal(R.POLL_MS,5000,'export POLL_MS');

assert.equal(R.esc(null),'');
assert.equal(R.esc(undefined),'');
assert.equal(R.esc(`<a href="x">&'y'</a>`),'&lt;a href=&quot;x&quot;&gt;&amp;&#39;y&#39;&lt;/a&gt;');

function checkGraph(model,label){
  const svg=R.graphSvg(model);
  assert.ok(svg.startsWith('<svg'),`${label}: starts with <svg`);
  assert.ok(svg.endsWith('</svg>'),`${label}: ends with </svg>`);
  assert.match(svg,/width="\d+"/,`${label}: explicit width`);
  assert.match(svg,/height="\d+"/,`${label}: explicit height`);
  assert.match(svg,/viewBox="0 0 \d+ \d+"/,`${label}: explicit viewBox`);
  const ids=new Set(model.nodes.map(n=>n.id));
  for(const e of model.edges){
    assert.ok(ids.has(e.from),`${label}: edge from ${e.from} exists`);
    assert.ok(ids.has(e.to),`${label}: edge to ${e.to} exists`);
  }
  assert.equal((svg.match(/class="rt-edge"/g)||[]).length,model.edges.length,`${label}: edge path count`);
  assert.equal((svg.match(/data-node=/g)||[]).length,model.nodes.length,`${label}: node group count`);
  assert.ok(!/duration/i.test(svg),`${label}: no duration`);
  return svg;
}

const byId=m=>new Map(m.nodes.map(n=>[n.id,n]));

// (a) One-slice passing run.
const passRun={
  run:'run-pass-1',
  status:'applied',
  request:'add route pane',
  applied:true,
  decision:{lane:'standard',tag:'ui',needs_plan:true,why:'ui slice'},
  plan_slices:[{id:'s1',goal:'Build route view',files_owned:['mc_route.js'],depends_on:[]}],
  slices:[{slice_id:'s1',status:'pass',attempts:1,models:['gpt-5'],author:'gpt-5',judge:'claude-4',tests_status:'passed',defects:[]}],
  calls:[
    {agent:'router',model:'haiku',effort:'low',tokens:100},
    {agent:'brief_check',model:'haiku',effort:'low',tokens:150},
    {agent:'planner',model:'opus',effort:'high',tokens:400},
    {agent:'planner',model:'opus-2',effort:'max',tokens:200},
    {agent:'worker',model:'fallback-model',effort:'med',tokens:1000},
    {agent:'judge',model:'claude-4',effort:'med',tokens:500},
    {agent:'conductor',model:'sonnet',tokens:80},
  ],
  verdicts:[{slice:'s1',attempt:1,verdict:'pass',judge:'claude-4'}],
  evidence:['final.patch','s1.diff'],
};
const mPass=R.graphModel(passRun);
const nPass=byId(mPass);
assert.equal(mPass.nodes.length,7);
for(const id of ['router','brief_check','planner','w:s1:1','t:s1','j:s1','apply']){
  assert.ok(nPass.has(id),`pass run has ${id}`);
  assert.equal(nPass.get(id).status,'pass',`${id} is pass`);
}
assert.equal(nPass.get('router').tokens,100);
assert.equal(nPass.get('brief_check').tokens,150);
assert.equal(nPass.get('planner').tokens,600);
assert.equal(nPass.get('planner').model,'opus-2');
assert.equal(nPass.get('planner').effort,'max');
assert.equal(nPass.get('w:s1:1').model,'gpt-5');
assert.equal(nPass.get('w:s1:1').effort,'med');
assert.equal(nPass.get('w:s1:1').tokens,1000);
assert.equal(nPass.get('j:s1').tokens,500);
assert.equal(nPass.get('j:s1').model,'claude-4');
assert.ok(!mPass.nodes.some(n=>n.kind==='conductor'));
checkGraph(mPass,'passRun');

// (b) Three-attempt failed run.
const failRun={
  run:'run-fail-3',
  status:'fail',
  applied:false,
  slices:[{slice_id:'s1',status:'fail',attempts:3,models:['m1','m2','m3'],judge:'j-slice',tests_status:'fail',defects:['assert failed']}],
  calls:[
    {agent:'router',model:'r',tokens:50},
    {agent:'brief_check',model:'b',tokens:60},
    {agent:'planner',model:'p',tokens:70},
    {agent:'worker',model:'w1-call',effort:'low',tokens:100},
    {agent:'worker',model:'w2-call',effort:'med',tokens:200},
    {agent:'worker',model:'w3-call',effort:'high',tokens:300},
    {agent:'worker',model:'surplus',effort:'high',tokens:999},
    {agent:'judge',model:'j-call',tokens:110},
    {agent:'judge',model:'j-call',tokens:120},
    {agent:'judge',model:'j-call',tokens:130},
  ],
  verdicts:[
    {slice:'s1',attempt:1,verdict:'fail',judge:'j-slice'},
    {slice:'s1',attempt:2,verdict:'rejected',judge:'j-slice'},
    {slice:'s1',attempt:3,verdict:'fail',judge:'j-slice'},
  ],
};
const mFail=R.graphModel(failRun);
const nFail=byId(mFail);
assert.equal(mFail.nodes.length,9);
assert.equal(nFail.get('w:s1:1').model,'m1');
assert.equal(nFail.get('w:s1:2').model,'m2');
assert.equal(nFail.get('w:s1:3').model,'m3');
assert.equal(nFail.get('w:s1:1').tokens,100);
assert.equal(nFail.get('w:s1:2').tokens,200);
assert.equal(nFail.get('w:s1:3').tokens,300);
assert.equal(nFail.get('w:s1:1').status,'fail');
assert.equal(nFail.get('w:s1:2').status,'fail');
assert.equal(nFail.get('w:s1:3').status,'fail');
assert.equal(nFail.get('t:s1').col,6);
assert.equal(nFail.get('j:s1').col,7);
assert.equal(nFail.get('j:s1').status,'fail');
assert.equal(nFail.get('j:s1').tokens,360);
assert.equal(nFail.get('apply').col,8);
assert.equal(nFail.get('apply').status,'fail');
checkGraph(mFail,'failRun');

// (c) Run with no plan and no slices, plus graphModel(undefined) and graphModel(null).
for(const [label,input] of [['noSlices',{run:'empty',status:''}],['undefined',undefined],['null',null]]){
  const m=R.graphModel(input);
  assert.equal(m.nodes.length,4,`${label}: 4 fixed nodes`);
  assert.deepEqual(m.nodes.map(n=>n.id),['router','brief_check','planner','apply']);
  assert.deepEqual(m.edges,[
    {from:'router',to:'brief_check'},
    {from:'brief_check',to:'planner'},
    {from:'planner',to:'apply'},
  ]);
  for(const n of m.nodes)assert.equal(n.status,'none',`${label}: ${n.id} none`);
  checkGraph(m,label);
}

// (d) Held statuses: budget_stop, needs_fallback_approval, stopped.
for(const st of ['budget_stop','needs_fallback_approval','stopped']){
  const m=R.graphModel({
    run:`held-${st}`,
    status:st,
    applied:false,
    slices:[{slice_id:'s1',status:st,attempts:1,models:['m1'],tests_status:st}],
  });
  const n=byId(m);
  assert.equal(n.get('w:s1:1').status,'held',`${st}: worker held`);
  assert.equal(n.get('t:s1').status,'held',`${st}: test held`);
  assert.equal(n.get('j:s1').status,'held',`${st}: judge held`);
  assert.equal(n.get('apply').status,'held',`${st}: apply held`);
  const svg=checkGraph(m,`held-${st}`);
  assert.ok(svg.includes('rt-held'),`${st}: svg includes rt-held`);
}

// (e) '<script>' in goal or label is escaped and never raw.
const xssModel=R.graphModel({
  run:'xss',
  status:'pass',
  plan_slices:[{id:'s1',goal:'<script>alert(1)</script>'}],
  slices:[{slice_id:'s1',status:'pass',attempts:1,models:['<b>m</b>']}],
});
const xssSvg=checkGraph(xssModel,'xssGoal');
assert.ok(xssSvg.includes('&lt;script&gt;'));
assert.ok(!xssSvg.includes('<script'));
const directSvg=R.graphSvg({nodes:[{id:'n1',kind:'worker',label:'<script>x</script>',model:'',effort:'',tokens:0,status:'pass',col:0,row:0}],edges:[]});
assert.ok(directSvg.includes('&lt;script&gt;'));
assert.ok(!directSvg.includes('<script'));

// (g) Slice id fallback from slice_id to id (and to s<r+1>).
const fallbackModel=R.graphModel({
  run:'fallback-id',
  status:'ok',
  slices:[
    {id:'alpha',status:'ok',attempts:1,models:['m1'],tests_status:'ok'},
    {status:'ok',models:['m2'],tests_status:'ok'},
  ],
  verdicts:[{slice:'alpha',attempt:1,verdict:'pass',judge:'j1'}],
});
const nFb=byId(fallbackModel);
assert.ok(nFb.has('w:alpha:1'));
assert.ok(nFb.has('t:alpha'));
assert.ok(nFb.has('j:alpha'));
assert.ok(nFb.has('w:s2:1'));
assert.ok(nFb.has('t:s2'));
assert.ok(nFb.has('j:s2'));
checkGraph(fallbackModel,'fallbackId');

// (h) runRows on missing, empty, and partial replies.
assert.deepEqual(R.runRows(undefined),[]);
assert.deepEqual(R.runRows(null),[]);
assert.deepEqual(R.runRows({}),[]);
assert.deepEqual(
  R.runRows({runs:[{run:'r1',status:'pass',request:'hi',applied:true,lane:'fast',tag:'ui',slices:2,attempts:3,tokens:500},{}]}),
  [
    {run:'r1',status:'pass',request:'hi',slices:2,attempts:3,tokens:500,live:false,started:null,ended:null},
    {run:'',status:'',request:'',slices:0,attempts:0,tokens:0,live:false,started:null,ended:null},
  ],
);
assert.deepEqual(
  R.runRows({runs:[
    {run:'r-live',status:'running',request:'go',slices:1,attempts:1,tokens:10,live:true},
    {run:'r-str',status:'starting',request:'go2',slices:0,attempts:0,tokens:0,live:'true'},
    {run:'r-off',status:'pass',request:'done',slices:1,attempts:1,tokens:20,live:false},
  ]}),
  [
    {run:'r-live',status:'running',request:'go',slices:1,attempts:1,tokens:10,live:true,started:null,ended:null},
    {run:'r-str',status:'starting',request:'go2',slices:0,attempts:0,tokens:0,live:false,started:null,ended:null},
    {run:'r-off',status:'pass',request:'done',slices:1,attempts:1,tokens:20,live:false,started:null,ended:null},
  ],
);

// (i) render with stub body and async request, plus mount({}).
const minimalBody={innerHTML:''};
R.render(minimalBody,{runs:[]},async()=>({}));
assert.ok(minimalBody.innerHTML.includes('no route runs'));

const body={
  innerHTML:'',
  listeners:{},
  addEventListener(type,fn){this.listeners[type]=fn;},
};
const seenRequests=[];
let mode='ok';
const detailReply={
  run:'run-42',
  status:'pass',
  request:'ship <it>',
  applied:true,
  decision:{lane:'standard',tag:'ui',needs_plan:true,why:'needs <plan>'},
  plan_slices:[{id:'s1',goal:'Implement <script>safe</script>'}],
  slices:[{slice_id:'s1',status:'pass',attempts:1,models:['gpt-5'],judge:'claude-4',tests_status:'pass',defects:['minor <note>'],fallback:'none-used'}],
  calls:[
    {agent:'router',model:'haiku',tokens:100},
    {agent:'worker',model:'gpt-5',tokens:800},
    {agent:'judge',model:'claude-4',tokens:300},
    {agent:'conductor',model:'sonnet',tokens:90},
    {agent:'fault',model:'haiku',tokens:40},
    {agent:'triage',model:'haiku',tokens:25},
  ],
  verdicts:[{slice:'s1',attempt:1,verdict:'pass',judge:'claude-4'}],
  fallback:'tier-2',
  evidence:['final.patch','s1.diff','run.log'],
};
const stubRequest=async(type,payload)=>{
  seenRequests.push([type,payload]);
  if(mode==='reject')throw new Error('offline <err>');
  if(mode==='err')return {error:'missing <run>'};
  return detailReply;
};

R.render(body,{runs:[{run:'run-42',status:'pass',request:'ship <it>',slices:1,attempts:1,tokens:1200}]},stubRequest);
assert.ok(body.innerHTML.includes('run-42'));
assert.ok(body.innerHTML.includes('rt-run'));
assert.ok(body.innerHTML.includes('data-run="run-42"'));
assert.ok(body.innerHTML.includes('ship &lt;it&gt;'));
assert.ok(!body.innerHTML.includes('<it>'));

const rowTarget={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-42':null}:null};
await body.listeners.click({target:rowTarget});
assert.deepEqual(seenRequests,[['routerun',{run:'run-42'}]]);
assert.ok(body.innerHTML.includes('<svg'));
assert.ok(body.innerHTML.includes('rt-back'));
assert.ok(body.innerHTML.includes('rt-graph'));
assert.ok(body.innerHTML.includes('rt-details'));
assert.ok(body.innerHTML.includes('final.patch'));
assert.ok(body.innerHTML.includes('s1.diff'));
assert.ok(body.innerHTML.includes('run.log'));
assert.ok(body.innerHTML.includes('needs &lt;plan&gt;'));
assert.ok(body.innerHTML.includes('minor &lt;note&gt;'));
assert.ok(body.innerHTML.includes('tier-2'));
assert.ok(body.innerHTML.includes('conductor'));
assert.ok(body.innerHTML.includes('fault'));
assert.ok(body.innerHTML.includes('triage'));
assert.ok(!body.innerHTML.includes('<script'));

const backTarget={closest:sel=>sel==='.rt-back'?{}:null};
body.listeners.click({target:backTarget});
assert.ok(body.innerHTML.includes('rt-run'));
assert.ok(body.innerHTML.includes('run-42'));
assert.ok(!body.innerHTML.includes('<svg'));

mode='reject';
await body.listeners.click({target:rowTarget});
assert.ok(body.innerHTML.includes('rt-back'));
assert.ok(body.innerHTML.includes('rt-error routeerr'));
assert.ok(body.innerHTML.includes('offline &lt;err&gt;'));
assert.ok(!body.innerHTML.includes('<err>'));

mode='err';
await body.listeners.click({target:rowTarget});
assert.ok(body.innerHTML.includes('rt-back'));
assert.ok(body.innerHTML.includes('rt-error routeerr'));
assert.ok(body.innerHTML.includes('missing &lt;run&gt;'));
assert.ok(!body.innerHTML.includes('<run>'));

const hx={};
R.mount(hx);
assert.equal(hx.routeView.render,R.render);
assert.equal(typeof hx.routeView.load,'function');

// (j) shortReason on hostile and edge inputs.
assert.equal(R.shortReason(Object.create(null)),'unknown error');
assert.equal(R.shortReason(Symbol('boom')),'Symbol(boom)');
const throwMsg={get message(){throw new Error('getter');}};
assert.equal(typeof R.shortReason(throwMsg),'string');
assert.ok(R.shortReason(throwMsg).length>0&&R.shortReason(throwMsg).length<=120);
assert.equal(R.shortReason({get message(){throw new Error('getter');},error:'fallback err'}),'fallback err');
assert.equal(R.shortReason({message:'x'.repeat(500)}).length,120);
assert.equal(R.shortReason('y'.repeat(500)).length,120);
assert.equal(typeof R.shortReason(null),'string');
assert.ok(R.shortReason(null).length>0&&R.shortReason(null).length<=120);
assert.equal(typeof R.shortReason(undefined),'string');
assert.ok(R.shortReason(undefined).length>0&&R.shortReason(undefined).length<=120);
assert.equal(R.shortReason('plain reason'),'plain reason');
assert.equal(R.shortReason({error:'down'}),'down');
assert.equal(R.shortReason({message:'msg',error:'err'}),'msg');
assert.equal(R.shortReason({type:'error',reason:'fallback needed'}),'fallback needed');

// (k) makeReq failure cases and good reply.
await assert.rejects(()=>R.makeReq(null)('routeruns'),err=>err instanceof Error&&err.message.length>0);
await assert.rejects(()=>R.makeReq('nope')('routeruns'),err=>err instanceof Error&&err.message.length>0);
await assert.rejects(()=>R.makeReq({})('routeruns'),err=>err instanceof Error&&err.message.length>0);
await assert.rejects(()=>R.makeReq({feedRequest:42})('routeruns'),err=>err instanceof Error&&err.message.length>0);
await assert.rejects(()=>R.makeReq({feedRequest(){throw new Error('sync fail');}})('routeruns'),err=>err instanceof Error&&err.message==='sync fail');
await assert.rejects(()=>R.makeReq({feedRequest(){throw Object.create(null);}})('routeruns'),err=>err instanceof Error&&err.message==='unknown error');
await assert.rejects(()=>R.makeReq({feedRequest:()=>Promise.reject(Object.create(null))})('routeruns'),err=>err instanceof Error&&err.message==='unknown error');
await assert.rejects(()=>R.makeReq({feedRequest:()=>Promise.reject(Symbol('s'))})('routeruns'),err=>err instanceof Error&&err.message==='Symbol(s)');
await assert.rejects(()=>R.makeReq({feedRequest:()=>Promise.reject(throwMsg)})('routeruns'),err=>err instanceof Error&&err.message.length>0);
await assert.rejects(()=>R.makeReq({feedRequest:async()=>null})('routeruns'),err=>err instanceof Error&&err.message.length>0);
await assert.rejects(()=>R.makeReq({feedRequest:async()=>'not-obj'})('routeruns'),err=>err instanceof Error&&err.message.length>0);
await assert.rejects(()=>R.makeReq({feedRequest:async()=>({type:'error',error:'down'})})('routeruns'),err=>err instanceof Error&&err.message==='down');
await assert.rejects(()=>R.makeReq({feedRequest:async()=>({type:'error',message:'bad <b>'})})('routeruns'),err=>err instanceof Error&&err.message==='bad <b>');
const goodReply={runs:[{run:'r1'}]};
let gotArgs=null;
const resolved=await R.makeReq({feedRequest:async(...args)=>{gotArgs=args;return goodReply;}})('routeruns');
assert.equal(resolved,goodReply);
assert.deepEqual(gotArgs,['routeruns']);

// (l) load() error banners, HTML escaping, missing body, render throw, and good reply + detail failure.
let calledMissing=false;
await R.load(null,{feedRequest(){calledMissing=true;return Promise.resolve({runs:[]});}});
assert.equal(calledMissing,false);

const bMiss={innerHTML:'',addEventListener(){}};
await R.load(bMiss,{});
assert.ok(bMiss.innerHTML.includes('class="routeerr"'));
assert.ok(bMiss.innerHTML.includes('Route runs unavailable:'));

const bThrow={innerHTML:'',addEventListener(){}};
await R.load(bThrow,{feedRequest(){throw new Error('<b>boom</b>');}});
assert.ok(bThrow.innerHTML.includes('class="routeerr"'));
assert.ok(bThrow.innerHTML.includes('Route runs unavailable: &lt;b&gt;boom&lt;/b&gt;'));
assert.ok(!bThrow.innerHTML.includes('<b>'));

const bNullProto={innerHTML:'',addEventListener(){}};
await R.load(bNullProto,{feedRequest:()=>Promise.reject(Object.create(null))});
assert.ok(bNullProto.innerHTML.includes('class="routeerr"'));
assert.ok(bNullProto.innerHTML.includes('Route runs unavailable: unknown error'));

const bErrObj={innerHTML:'',addEventListener(){}};
await R.load(bErrObj,{feedRequest:async()=>({type:'error',error:'down'})});
assert.ok(bErrObj.innerHTML.includes('class="routeerr"'));
assert.ok(bErrObj.innerHTML.includes('Route runs unavailable: down'));

const bNullReply={innerHTML:'',addEventListener(){}};
await R.load(bNullReply,{feedRequest:async()=>null});
assert.ok(bNullReply.innerHTML.includes('class="routeerr"'));
assert.ok(bNullReply.innerHTML.includes('Route runs unavailable:'));

const bRenderThrow={innerHTML:'',addEventListener(){throw new Error('<b>render</b>');}};
await R.load(bRenderThrow,{feedRequest:async()=>({runs:[]})});
assert.ok(bRenderThrow.innerHTML.includes('class="routeerr"'));
assert.ok(bRenderThrow.innerHTML.includes('&lt;b&gt;render&lt;/b&gt;'));
assert.ok(!bRenderThrow.innerHTML.includes('<b>'));

const bOk={
  innerHTML:'',
  listeners:{},
  addEventListener(type,fn){this.listeners[type]=fn;},
};
const okHX={
  feedRequest(type){
    if(type==='routeruns')return Promise.resolve({runs:[{run:'run-99',status:'pass',request:'ok',slices:1,attempts:1,tokens:10}]});
    return Promise.reject(Object.create(null));
  },
};
await R.load(bOk,okHX);
assert.ok(bOk.innerHTML.includes('run-99'));
assert.ok(bOk.innerHTML.includes('rt-run'));
const row99={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-99':null}:null};
await bOk.listeners.click({target:row99});
assert.ok(bOk.innerHTML.includes('rt-back'));
assert.ok(bOk.innerHTML.includes('routeerr'));
assert.ok(bOk.innerHTML.includes('unknown error'));

// Direct render() with routerun rejecting with Object.create(null).
const bDirect={
  innerHTML:'',
  listeners:{},
  addEventListener(type,fn){this.listeners[type]=fn;},
};
R.render(bDirect,{runs:[{run:'run-77',status:'pass',request:'direct',slices:1,attempts:1,tokens:5}]},()=>Promise.reject(Object.create(null)));
const row77={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-77':null}:null};
await bDirect.listeners.click({target:row77});
assert.ok(bDirect.innerHTML.includes('rt-back'));
assert.ok(bDirect.innerHTML.includes('rt-error routeerr'));
assert.ok(bDirect.innerHTML.includes('unknown error'));

// mount(HX) wires HX.routeView.load to load(body, HX).
const hx2={feedRequest:async()=>({runs:[{run:'run-mnt',status:'pass',request:'mnt',slices:1,attempts:1,tokens:1}]})};
R.mount(hx2);
const bMnt={innerHTML:'',addEventListener(){}};
await hx2.routeView.load(bMnt);
assert.ok(bMnt.innerHTML.includes('run-mnt'));

function makeClassList(){
  const set=new Set();
  return {
    add(...cls){for(const c of cls)set.add(c);},
    remove(...cls){for(const c of cls)set.delete(c);},
    contains(c){return set.has(c);},
  };
}

function makeEl(tag,attrs={}){
  const map=new Map(Object.entries(attrs));
  const listeners=new Map();
  return {
    tagName:String(tag||'DIV').toUpperCase(),
    hidden:false,
    innerHTML:'',
    classList:makeClassList(),
    setAttribute(k,v){map.set(k,String(v));},
    getAttribute(k){return map.has(k)?map.get(k):null;},
    addEventListener(type,fn){
      if(!listeners.has(type))listeners.set(type,[]);
      listeners.get(type).push(fn);
    },
    dispatch(type,ev={}){
      let last;
      for(const fn of listeners.get(type)||[])last=fn(ev);
      return last;
    },
    listenerCount(type){return (listeners.get(type)||[]).length;},
  };
}

function makeFakeEnv(){
  const body=makeEl('BODY');
  const routebtn=makeEl('BUTTON',{'aria-pressed':'false'});
  const routeview=makeEl('SECTION');
  routeview.hidden=true;
  const layouts=makeEl('DIV');
  const byIdMap={routebtn,routeview,layouts};
  const docListeners=new Map();
  const doc={
    body,
    getElementById(id){return byIdMap[id]||null;},
    addEventListener(type,fn){
      if(!docListeners.has(type))docListeners.set(type,[]);
      docListeners.get(type).push(fn);
    },
    dispatch(type,ev={}){
      for(const fn of docListeners.get(type)||[])fn(ev);
    },
  };
  const events=[];
  const win={
    events,
    dispatchEvent(ev){events.push(ev);return true;},
  };
  return {doc,win,body,routebtn,routeview,layouts,events};
}

function deferred(){
  let resolve,reject;
  const promise=new Promise((res,rej)=>{resolve=res;reject=rej;});
  return {promise,resolve,reject};
}

const flush=()=>new Promise(r=>setImmediate(r));

// (m) mount(), mount({}), mount(undefined) without document do not throw.
assert.doesNotThrow(()=>R.mount());
assert.doesNotThrow(()=>R.mount(undefined));
const hxNoDoc={};
assert.doesNotThrow(()=>R.mount(hxNoDoc));
for(const fn of ['render','load','open','close','isOpen']){
  assert.equal(typeof hxNoDoc.routeView[fn],'function',`routeView.${fn}`);
}
assert.equal(hxNoDoc.routeView.isOpen(),false);
await hxNoDoc.routeView.open();
assert.equal(hxNoDoc.routeView.isOpen(),true);
hxNoDoc.routeView.close();
assert.equal(hxNoDoc.routeView.isOpen(),false);

// (n) open() requests routeruns once, renders list; open() twice makes one request; close/reopen resets loading line; close() updates DOM and dispatches resize.
{
  const env=makeFakeEnv();
  const reqs=[];
  const d1=deferred();
  const hx={
    feedRequest(type,data){
      reqs.push([type,data]);
      if(type==='routeruns')return d1.promise;
      return Promise.resolve(detailReply);
    },
  };
  R.mount(hx,{doc:env.doc,win:env.win});
  assert.equal(hx.routeView.isOpen(),false);
  assert.equal(env.layouts.listenerCount('click'),1,'one delegated click listener on #layouts');

  const p1=hx.routeView.open();
  assert.equal(hx.routeView.isOpen(),true);
  assert.equal(env.body.classList.contains('route-on'),true);
  assert.equal(env.routeview.hidden,false);
  assert.equal(env.routebtn.classList.contains('on'),true);
  assert.equal(env.routebtn.getAttribute('aria-pressed'),'true');
  assert.ok(env.routeview.innerHTML.includes('Loading route runs...'));

  await hx.routeView.open();
  await flush();
  assert.equal(reqs.length,1);
  assert.equal(reqs[0][0],'routeruns');

  d1.resolve({runs:[{run:'run-42',status:'pass',request:'ship it',slices:1,attempts:1,tokens:1200}]});
  await p1;
  assert.ok(env.routeview.innerHTML.includes('run-42'));
  assert.ok(env.routeview.innerHTML.includes('rt-run'));

  assert.equal(reqs.filter(([t])=>t==='routeruns').length,1);
  const reqCountAfterOpen=reqs.length;
  await hx.routeView.open();
  assert.equal(reqs.length,reqCountAfterOpen);

  const row42={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-42':null}:null};
  await env.routeview.dispatch('click',{target:row42});
  assert.ok(env.routeview.innerHTML.includes('<svg'));
  assert.ok(env.routeview.innerHTML.includes('rt-back'));

  hx.routeView.close();
  assert.equal(hx.routeView.isOpen(),false);
  assert.equal(env.body.classList.contains('route-on'),false);
  assert.equal(env.routeview.hidden,true);
  assert.equal(env.routebtn.classList.contains('on'),false);
  assert.equal(env.routebtn.getAttribute('aria-pressed'),'false');
  assert.equal(env.events.length,1);
  assert.equal(env.events[0].type,'resize');

  hx.routeView.close();
  assert.equal(env.events.length,1);

  const d2=deferred();
  hx.feedRequest=(type,data)=>{
    reqs.push([type,data]);
    return d2.promise;
  };
  const p2=hx.routeView.open();
  assert.ok(env.routeview.innerHTML.includes('Loading route runs...'));
  assert.ok(!env.routeview.innerHTML.includes('<svg'));
  d2.resolve({runs:[{run:'run-43',status:'pass',request:'fresh',slices:1,attempts:1,tokens:50}]});
  await p2;
  assert.ok(env.routeview.innerHTML.includes('run-43'));
  assert.ok(!env.routeview.innerHTML.includes('<svg'));
  hx.routeView.close();
}

// (o) #routebtn click toggles, #layouts button[data-l] click closes without stopping event, Escape closes unless editable target.
{
  const env=makeFakeEnv();
  const hx={
    feedRequest:async()=>({runs:[{run:'run-1',status:'pass',request:'ok',slices:1,attempts:1,tokens:1}]}),
  };
  R.mount(hx,{doc:env.doc,win:env.win});

  env.routebtn.dispatch('click',{});
  assert.equal(hx.routeView.isOpen(),true);
  assert.equal(env.body.classList.contains('route-on'),true);
  await flush();
  assert.ok(env.routeview.innerHTML.includes('run-1'));

  env.routebtn.dispatch('click',{});
  assert.equal(hx.routeView.isOpen(),false);
  assert.equal(env.body.classList.contains('route-on'),false);
  assert.equal(env.events.length,1);

  await hx.routeView.open();
  assert.equal(hx.routeView.isOpen(),true);
  env.layouts.dispatch('click',{target:{closest:()=>null}});
  assert.equal(hx.routeView.isOpen(),true);

  let stopped=false,prevented=false;
  env.layouts.dispatch('click',{
    target:{closest:sel=>sel==='button[data-l]'?{}:null},
    stopPropagation(){stopped=true;},
    preventDefault(){prevented=true;},
  });
  assert.equal(hx.routeView.isOpen(),false);
  assert.equal(stopped,false);
  assert.equal(prevented,false);

  const beforeResize=env.events.length;
  env.doc.dispatch('keydown',{key:'Escape',target:{tagName:'BODY'}});
  assert.equal(hx.routeView.isOpen(),false);
  assert.equal(env.events.length,beforeResize);

  await hx.routeView.open();
  env.doc.dispatch('keydown',{key:'Escape',target:{tagName:'INPUT'}});
  assert.equal(hx.routeView.isOpen(),true);
  env.doc.dispatch('keydown',{key:'Escape',target:{tagName:'TEXTAREA'}});
  assert.equal(hx.routeView.isOpen(),true);
  env.doc.dispatch('keydown',{key:'Escape',target:{tagName:'SELECT'}});
  assert.equal(hx.routeView.isOpen(),true);
  env.doc.dispatch('keydown',{key:'Escape',target:{tagName:'DIV',isContentEditable:true}});
  assert.equal(hx.routeView.isOpen(),true);
  env.doc.dispatch('keydown',{key:'Escape',target:{tagName:'DIV',contentEditable:'true'}});
  assert.equal(hx.routeView.isOpen(),true);
  env.doc.dispatch('keydown',{key:'Escape',target:{tagName:'DIV',getAttribute:k=>k==='contenteditable'?'':null}});
  assert.equal(hx.routeView.isOpen(),true);

  env.doc.dispatch('keydown',{key:'Enter',target:{tagName:'BODY'}});
  assert.equal(hx.routeView.isOpen(),true);

  env.doc.dispatch('keydown',{key:'Escape',target:{tagName:'BODY'}});
  assert.equal(hx.routeView.isOpen(),false);
}

// (p) routeruns {type:'error'} reply and rejection each render .routeerr.
{
  const env1=makeFakeEnv();
  const hxErr={feedRequest:async()=>({type:'error',error:'backend <down>'})};
  R.mount(hxErr,{doc:env1.doc,win:env1.win});
  await hxErr.routeView.open();
  assert.ok(env1.routeview.innerHTML.includes('class="routeerr"'));
  assert.ok(env1.routeview.innerHTML.includes('Route runs unavailable: backend &lt;down&gt;'));
  assert.ok(!env1.routeview.innerHTML.includes('<down>'));
  hxErr.routeView.close();

  const env2=makeFakeEnv();
  const hxRej={feedRequest:()=>Promise.reject(new Error('net <fail>'))};
  R.mount(hxRej,{doc:env2.doc,win:env2.win});
  await hxRej.routeView.open();
  assert.ok(env2.routeview.innerHTML.includes('class="routeerr"'));
  assert.ok(env2.routeview.innerHTML.includes('Route runs unavailable: net &lt;fail&gt;'));
  assert.ok(!env2.routeview.innerHTML.includes('<fail>'));
  hxRej.routeView.close();
}

// (q) Stale replies and rejections arriving after close or across reopen are dropped.
{
  const env=makeFakeEnv();
  const d1=deferred();
  const hx={feedRequest:()=>d1.promise};
  R.mount(hx,{doc:env.doc,win:env.win});

  const p1=hx.routeView.open();
  assert.ok(env.routeview.innerHTML.includes('Loading route runs...'));
  hx.routeView.close();
  d1.resolve({runs:[{run:'stale-run',status:'pass',request:'late',slices:1,attempts:1,tokens:1}]});
  await p1;
  assert.ok(!env.routeview.innerHTML.includes('stale-run'));
  assert.equal(env.routeview.hidden,true);

  const d2=deferred();
  const d3=deferred();
  let n=0;
  hx.feedRequest=()=>++n===1?d2.promise:d3.promise;
  const p2=hx.routeView.open();
  hx.routeView.close();
  const p3=hx.routeView.open();
  d2.resolve({runs:[{run:'old-epoch',status:'pass',request:'old',slices:1,attempts:1,tokens:1}]});
  await p2;
  assert.ok(!env.routeview.innerHTML.includes('old-epoch'));
  assert.ok(env.routeview.innerHTML.includes('Loading route runs...'));
  d3.resolve({runs:[{run:'new-epoch',status:'pass',request:'new',slices:1,attempts:1,tokens:2}]});
  await p3;
  assert.ok(env.routeview.innerHTML.includes('new-epoch'));

  hx.routeView.close();
  const d4=deferred();
  hx.feedRequest=()=>d4.promise;
  const p4=hx.routeView.open();
  hx.routeView.close();
  d4.reject(new Error('late boom'));
  await p4;
  assert.ok(!env.routeview.innerHTML.includes('late boom'));
  assert.ok(!env.routeview.innerHTML.includes('routeerr'));
}

function makeFakeTimers(){
  let nextId=1;
  const active=new Map();
  const created=[];
  const cleared=[];
  return {
    active,
    created,
    cleared,
    setInterval(fn,ms){
      const id=nextId++;
      const entry={id,fn,ms};
      active.set(id,entry);
      created.push(entry);
      return id;
    },
    clearInterval(id){
      cleared.push(id);
      active.delete(id);
    },
    tick(){
      const res=[];
      for(const entry of [...active.values()])res.push(entry.fn());
      return res;
    },
  };
}

// (r) Polling timer lifecycle: mount starts none, open starts one 5000 ms interval, open twice still one, close clears it, tick after close is a no-op, reopen starts one new one.
{
  const env=makeFakeEnv();
  const timers=makeFakeTimers();
  const reqs=[];
  const hx={
    feedRequest(type,data){
      reqs.push([type,data]);
      return Promise.resolve({runs:[{run:'run-1',status:'pass',request:'ok',slices:1,attempts:1,tokens:1}]});
    },
  };
  R.mount(hx,{doc:env.doc,win:env.win,setInterval:timers.setInterval,clearInterval:timers.clearInterval});
  assert.equal(timers.created.length,0,'mount without open starts no timer');
  assert.equal(timers.active.size,0);

  await hx.routeView.open();
  assert.equal(timers.created.length,1,'open starts one interval');
  assert.equal(timers.created[0].ms,5000,'interval is 5000 ms');
  assert.equal(timers.active.size,1);
  const firstId=timers.created[0].id;
  const savedTick=timers.created[0].fn;

  await hx.routeView.open();
  assert.equal(timers.created.length,1,'open twice still one interval');
  assert.equal(timers.active.size,1);

  hx.routeView.close();
  assert.equal(timers.active.size,0,'close clears interval');
  assert.deepEqual(timers.cleared,[firstId]);

  const reqCountAfterClose=reqs.length;
  savedTick();
  await flush();
  assert.equal(reqs.length,reqCountAfterClose,'tick after close makes no request');

  await hx.routeView.open();
  assert.equal(timers.created.length,2,'reopen starts one new interval');
  assert.equal(timers.created[1].ms,5000);
  assert.notEqual(timers.created[1].id,firstId);
  assert.equal(timers.active.size,1);

  hx.routeView.close();
  assert.equal(timers.active.size,0);
  assert.deepEqual(timers.cleared,[firstId,timers.created[1].id]);
}

// (s) In-flight gating: tick while open() pending skipped; tick after settled polls and re-renders; tick while poll pending skipped.
{
  const env=makeFakeEnv();
  const timers=makeFakeTimers();
  const reqs=[];
  let curDef=deferred();
  const hx={
    feedRequest(type,data){
      reqs.push([type,data]);
      return curDef.promise;
    },
  };
  R.mount(hx,{doc:env.doc,win:env.win,setInterval:timers.setInterval,clearInterval:timers.clearInterval});

  const pOpen=hx.routeView.open();
  await flush();
  assert.equal(reqs.length,1);
  assert.equal(reqs[0][0],'routeruns');

  timers.tick();
  await flush();
  assert.equal(reqs.length,1,'tick while open() request pending makes no request');

  curDef.resolve({runs:[{run:'run-a',status:'pass',request:'first',slices:1,attempts:1,tokens:10}]});
  await pOpen;
  assert.ok(env.routeview.innerHTML.includes('run-a'));

  const dPoll=deferred();
  curDef=dPoll;
  const beforePoll=reqs.length;
  timers.tick();
  await flush();
  assert.equal(reqs.length,beforePoll+1,'tick after open settled makes one request');
  assert.equal(reqs[reqs.length-1][0],'routeruns');

  timers.tick();
  await flush();
  assert.equal(reqs.length,beforePoll+1,'tick while poll pending is skipped');

  dPoll.resolve({runs:[{run:'run-b',status:'pass',request:'second',slices:2,attempts:2,tokens:20}]});
  await flush();
  assert.ok(env.routeview.innerHTML.includes('run-b'));
  assert.ok(!env.routeview.innerHTML.includes('run-a'));

  hx.routeView.close();
}

// (t) Poll reply while detail is showing leaves detail untouched and updates list shown on Back (both without and with querySelector).
{
  const env=makeFakeEnv();
  const timers=makeFakeTimers();
  let listReply={runs:[{run:'run-42',status:'pass',request:'initial',slices:1,attempts:1,tokens:100}]};
  const hx={
    feedRequest(type){
      if(type==='routeruns')return Promise.resolve(listReply);
      return Promise.resolve(detailReply);
    },
  };
  R.mount(hx,{doc:env.doc,win:env.win,setInterval:timers.setInterval,clearInterval:timers.clearInterval});
  await hx.routeView.open();
  assert.ok(env.routeview.innerHTML.includes('run-42'));

  const row42={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-42':null}:null};
  await env.routeview.dispatch('click',{target:row42});
  assert.ok(env.routeview.innerHTML.includes('<svg'));
  assert.ok(env.routeview.innerHTML.includes('rt-back'));
  const detailSnap=env.routeview.innerHTML;

  listReply={runs:[{run:'run-99',status:'pass',request:'from poll',slices:3,attempts:3,tokens:300}]};
  timers.tick();
  await flush();
  assert.equal(env.routeview.innerHTML,detailSnap,'detail is not redrawn on poll');
  assert.ok(env.routeview.innerHTML.includes('<svg'));
  assert.ok(!env.routeview.innerHTML.includes('run-99'));

  const backBtn={closest:sel=>sel==='.rt-back'?{}:null};
  env.routeview.dispatch('click',{target:backBtn});
  assert.ok(env.routeview.innerHTML.includes('run-99'));
  assert.ok(env.routeview.innerHTML.includes('from poll'));
  assert.ok(!env.routeview.innerHTML.includes('run-42'));
  assert.ok(!env.routeview.innerHTML.includes('<svg'));

  env.routeview.querySelector=sel=>(sel==='.rt-back'&&env.routeview.innerHTML.includes('class="rt-back"'))?{}:null;
  const row99={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-99':null}:null};
  await env.routeview.dispatch('click',{target:row99});
  const detailSnap2=env.routeview.innerHTML;
  listReply={runs:[{run:'run-100',status:'pass',request:'via qs',slices:1,attempts:1,tokens:50}]};
  timers.tick();
  await flush();
  assert.equal(env.routeview.innerHTML,detailSnap2);
  env.routeview.dispatch('click',{target:backBtn});
  assert.ok(env.routeview.innerHTML.includes('run-100'));

  hx.routeView.close();
}

// (u) Failed poll (rejection or {type:'error'}) keeps current list, adds no .routeerr, and clears in-flight.
{
  const env=makeFakeEnv();
  const timers=makeFakeTimers();
  let nextPoll=()=>Promise.resolve({runs:[{run:'run-keep',status:'pass',request:'steady',slices:1,attempts:1,tokens:40}]});
  const hx={feedRequest:()=>nextPoll()};
  R.mount(hx,{doc:env.doc,win:env.win,setInterval:timers.setInterval,clearInterval:timers.clearInterval});
  await hx.routeView.open();
  assert.ok(env.routeview.innerHTML.includes('run-keep'));
  const snap=env.routeview.innerHTML;

  nextPoll=()=>Promise.reject(new Error('network down'));
  timers.tick();
  await flush();
  assert.equal(env.routeview.innerHTML,snap,'rejected poll keeps current list');
  assert.ok(!env.routeview.innerHTML.includes('routeerr'));

  nextPoll=async()=>({type:'error',error:'backend busy'});
  timers.tick();
  await flush();
  assert.equal(env.routeview.innerHTML,snap,'error-reply poll keeps current list');
  assert.ok(!env.routeview.innerHTML.includes('routeerr'));

  nextPoll=async()=>({runs:[{run:'run-after-err',status:'pass',request:'ok',slices:1,attempts:1,tokens:5}]});
  timers.tick();
  await flush();
  assert.ok(env.routeview.innerHTML.includes('run-after-err'),'in-flight cleared after failed polls');

  hx.routeView.close();
}

// (v) Poll reply arriving after close or across reopen is dropped; win.setInterval/clearInterval fallback is bound to win.
{
  const env=makeFakeEnv();
  const timers=makeFakeTimers();
  let curDef=deferred();
  const hx={feedRequest:()=>curDef.promise};
  R.mount(hx,{doc:env.doc,win:env.win,setInterval:timers.setInterval,clearInterval:timers.clearInterval});

  const pOpen=hx.routeView.open();
  curDef.resolve({runs:[{run:'run-init',status:'pass',request:'init',slices:1,attempts:1,tokens:1}]});
  await pOpen;
  assert.ok(env.routeview.innerHTML.includes('run-init'));

  const dPoll=deferred();
  curDef=dPoll;
  timers.tick();
  await flush();
  const snapBeforeClose=env.routeview.innerHTML;
  hx.routeView.close();
  dPoll.resolve({runs:[{run:'run-after-close',status:'pass',request:'late',slices:1,attempts:1,tokens:2}]});
  await flush();
  assert.equal(env.routeview.innerHTML,snapBeforeClose);
  assert.ok(!env.routeview.innerHTML.includes('run-after-close'));
  assert.equal(env.routeview.hidden,true);

  const dOpen2=deferred();
  curDef=dOpen2;
  const pOpen2=hx.routeView.open();
  dOpen2.resolve({runs:[{run:'run-e2',status:'pass',request:'e2',slices:1,attempts:1,tokens:2}]});
  await pOpen2;
  const dOldPoll=deferred();
  curDef=dOldPoll;
  timers.tick();
  await flush();
  hx.routeView.close();

  const dOpen3=deferred();
  curDef=dOpen3;
  const pOpen3=hx.routeView.open();
  dOpen3.resolve({runs:[{run:'run-e3',status:'pass',request:'e3',slices:1,attempts:1,tokens:3}]});
  await pOpen3;
  dOldPoll.resolve({runs:[{run:'run-stale-poll',status:'pass',request:'stale',slices:1,attempts:1,tokens:4}]});
  await flush();
  assert.ok(env.routeview.innerHTML.includes('run-e3'));
  assert.ok(!env.routeview.innerHTML.includes('run-stale-poll'));
  hx.routeView.close();

  const env2=makeFakeEnv();
  const winTimers=makeFakeTimers();
  let setThis=null,clrThis=null;
  env2.win.setInterval=function(fn,ms){setThis=this;return winTimers.setInterval(fn,ms);};
  env2.win.clearInterval=function(id){clrThis=this;return winTimers.clearInterval(id);};
  const hx2={feedRequest:async()=>({runs:[]})};
  R.mount(hx2,{doc:env2.doc,win:env2.win});
  await hx2.routeView.open();
  assert.equal(setThis,env2.win,'win.setInterval bound to win');
  assert.equal(winTimers.active.size,1);
  hx2.routeView.close();
  assert.equal(clrThis,env2.win,'win.clearInterval bound to win');
  assert.equal(winTimers.active.size,0);
}

// (w) Live row markup (rt-live-row + badge) vs non-live row, and live detail line after Back button.
{
  const env=makeFakeEnv();
  const timers=makeFakeTimers();
  const liveDetail={
    run:'run-live',
    status:'running',
    live:true,
    request:'live work',
    slices:[{slice_id:'s1',status:'none',attempts:1,models:['gpt-5']}],
    calls:[{agent:'worker',model:'gpt-5',tokens:120}],
    verdicts:[],
  };
  const doneDetail={
    run:'run-done',
    status:'pass',
    live:false,
    request:'done work',
    slices:[{slice_id:'s1',status:'pass',attempts:1,models:['gpt-5']}],
    calls:[{agent:'worker',model:'gpt-5',tokens:200}],
    verdicts:[{slice:'s1',attempt:1,verdict:'pass',judge:'claude-4'}],
  };
  const hx={
    feedRequest(type,data){
      if(type==='routeruns'){
        return Promise.resolve({runs:[
          {run:'run-live',status:'running',request:'live work',slices:1,attempts:1,tokens:120,live:true},
          {run:'run-done',status:'pass',request:'done work',slices:1,attempts:1,tokens:200,live:false},
        ]});
      }
      return Promise.resolve(data?.run==='run-live'?liveDetail:doneDetail);
    },
  };
  R.mount(hx,{doc:env.doc,win:env.win,setInterval:timers.setInterval,clearInterval:timers.clearInterval});
  await hx.routeView.open();

  const html=env.routeview.innerHTML;
  const liveRowMatch=html.match(/<button[^>]*data-run="run-live"[^>]*>[\s\S]*?<\/button>/);
  const doneRowMatch=html.match(/<button[^>]*data-run="run-done"[^>]*>[\s\S]*?<\/button>/);
  assert.ok(liveRowMatch,'live row button rendered');
  assert.ok(doneRowMatch,'non-live row button rendered');
  assert.ok(liveRowMatch[0].includes('class="rt-run rt-live-row"'),'live row has rt-live-row');
  assert.ok(liveRowMatch[0].includes('<span class="rt-status rt-none">running</span><span class="rt-live">live</span>'),'live badge follows status span');
  assert.ok(!doneRowMatch[0].includes('rt-live-row'),'non-live row has no rt-live-row');
  assert.ok(!doneRowMatch[0].includes('rt-live'),'non-live row has no live badge');

  const rowLive={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-live':null}:null};
  await env.routeview.dispatch('click',{target:rowLive});
  assert.ok(
    env.routeview.innerHTML.includes('<button type="button" class="rt-back">Back</button><div class="rt-live">live, refreshing every 5 s</div>'),
    'live detail shows live line after Back button',
  );

  const backBtn={closest:sel=>sel==='.rt-back'?{}:null};
  env.routeview.dispatch('click',{target:backBtn});
  const rowDone={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-done':null}:null};
  await env.routeview.dispatch('click',{target:rowDone});
  assert.ok(!env.routeview.innerHTML.includes('live, refreshing every 5 s'),'non-live detail omits live line');
  assert.ok(!env.routeview.innerHTML.includes('rt-live'),'non-live detail omits rt-live');

  hx.routeView.close();
}

// (x) Live detail polling: requests 'routerun' {run}, re-renders in place, skips while in flight, switches to 'routeruns' when live becomes false; non-live detail requests 'routeruns' and keeps detail.
{
  const env=makeFakeEnv();
  const timers=makeFakeTimers();
  const reqs=[];
  let detailHandler=()=>Promise.resolve({
    run:'run-live',
    status:'running',
    live:true,
    request:'v1',
    decision:{why:'step-1'},
    slices:[{slice_id:'s1',status:'none',attempts:1,models:['gpt-5']}],
    calls:[{agent:'worker',model:'gpt-5',tokens:100}],
    verdicts:[],
  });
  let listHandler=()=>Promise.resolve({runs:[
    {run:'run-live',status:'running',request:'v1',slices:1,attempts:1,tokens:100,live:true},
    {run:'run-static',status:'pass',request:'static',slices:1,attempts:1,tokens:50,live:false},
  ]});
  const hx={
    feedRequest(type,data){
      if(type==='routepick')return Promise.resolve({});
      reqs.push([type,data]);
      if(type==='routeruns')return listHandler();
      return detailHandler(data);
    },
  };
  R.mount(hx,{doc:env.doc,win:env.win,setInterval:timers.setInterval,clearInterval:timers.clearInterval});
  await hx.routeView.open();
  assert.equal(reqs.length,1);
  assert.equal(reqs[0][0],'routeruns');

  const rowLive={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-live':null}:null};
  await env.routeview.dispatch('click',{target:rowLive});
  assert.equal(reqs.length,2);
  assert.deepEqual(reqs[1],['routerun',{run:'run-live'}]);
  assert.ok(env.routeview.innerHTML.includes('step-1'));
  assert.ok(env.routeview.innerHTML.includes('live, refreshing every 5 s'));

  const dRefresh=deferred();
  detailHandler=()=>dRefresh.promise;
  timers.tick();
  await flush();
  assert.equal(reqs.length,3,'tick on live detail requests routerun');
  assert.deepEqual(reqs[2],['routerun',{run:'run-live'}]);

  timers.tick();
  await flush();
  assert.equal(reqs.length,3,'tick while refresh is in flight sends nothing');

  dRefresh.resolve({
    run:'run-live',
    status:'running',
    live:true,
    request:'v2',
    decision:{why:'step-2'},
    slices:[{slice_id:'s1',status:'pass',attempts:1,models:['gpt-5']}],
    calls:[{agent:'worker',model:'gpt-5',tokens:250}],
    verdicts:[{slice:'s1',attempt:1,verdict:'pass',judge:'claude-4'}],
  });
  await flush();
  assert.ok(env.routeview.innerHTML.includes('step-2'),'live detail re-rendered in place');
  assert.ok(!env.routeview.innerHTML.includes('step-1'));
  assert.ok(env.routeview.innerHTML.includes('live, refreshing every 5 s'));

  detailHandler=()=>Promise.resolve({
    run:'run-live',
    status:'pass',
    live:false,
    request:'v3',
    decision:{why:'step-done'},
    slices:[{slice_id:'s1',status:'pass',attempts:1,models:['gpt-5']}],
    calls:[{agent:'worker',model:'gpt-5',tokens:300}],
    verdicts:[{slice:'s1',attempt:1,verdict:'pass',judge:'claude-4'}],
  });
  timers.tick();
  await flush();
  assert.equal(reqs.length,4);
  assert.deepEqual(reqs[3],['routerun',{run:'run-live'}]);
  assert.ok(env.routeview.innerHTML.includes('step-done'));
  assert.ok(!env.routeview.innerHTML.includes('live, refreshing every 5 s'),'live line removed once live is false');

  const doneSnap=env.routeview.innerHTML;
  listHandler=()=>Promise.resolve({runs:[
    {run:'run-live',status:'pass',request:'v3',slices:1,attempts:1,tokens:300,live:false},
    {run:'run-after',status:'pass',request:'new list',slices:1,attempts:1,tokens:10,live:false},
  ]});
  timers.tick();
  await flush();
  assert.equal(reqs.length,5,'next tick after live becomes false requests routeruns');
  assert.equal(reqs[4][0],'routeruns');
  assert.equal(env.routeview.innerHTML,doneSnap,'non-live detail kept on routeruns tick');

  const backBtn={closest:sel=>sel==='.rt-back'?{}:null};
  env.routeview.dispatch('click',{target:backBtn});
  assert.ok(env.routeview.innerHTML.includes('run-after'),'Back shows list updated by routeruns poll');
  assert.ok(!env.routeview.innerHTML.includes('rt-live-row'));

  detailHandler=()=>Promise.resolve({
    run:'run-after',
    status:'pass',
    live:false,
    decision:{why:'static-detail'},
    slices:[],
    calls:[],
    verdicts:[],
  });
  const rowAfter={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-after':null}:null};
  await env.routeview.dispatch('click',{target:rowAfter});
  const staticSnap=env.routeview.innerHTML;
  assert.ok(staticSnap.includes('static-detail'));
  timers.tick();
  await flush();
  assert.equal(reqs[reqs.length-1][0],'routeruns','tick on non-live detail requests routeruns');
  assert.equal(env.routeview.innerHTML,staticSnap,'tick on non-live detail keeps the detail');

  hx.routeView.close();
}

// (y) Refresh reply after Back or another run click is discarded; failed refresh keeps detail with no error and clears in-flight.
{
  const env=makeFakeEnv();
  const timers=makeFakeTimers();
  const reqs=[];
  let nextDetail=()=>Promise.resolve({
    run:'run-a',
    status:'running',
    live:true,
    decision:{why:'live-a-1'},
    slices:[],
    calls:[],
    verdicts:[],
  });
  const hx={
    feedRequest(type,data){
      reqs.push([type,data]);
      if(type==='routeruns'){
        return Promise.resolve({runs:[
          {run:'run-a',status:'running',request:'alpha',slices:1,attempts:1,tokens:10,live:true},
          {run:'run-b',status:'pass',request:'beta',slices:1,attempts:1,tokens:20,live:false},
        ]});
      }
      return nextDetail(data);
    },
  };
  R.mount(hx,{doc:env.doc,win:env.win,setInterval:timers.setInterval,clearInterval:timers.clearInterval});
  await hx.routeView.open();

  const rowA={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-a':null}:null};
  const rowB={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-b':null}:null};
  const backBtn={closest:sel=>sel==='.rt-back'?{}:null};

  await env.routeview.dispatch('click',{target:rowA});
  assert.ok(env.routeview.innerHTML.includes('live-a-1'));

  const dLateBack=deferred();
  nextDetail=()=>dLateBack.promise;
  timers.tick();
  await flush();
  assert.deepEqual(reqs[reqs.length-1],['routerun',{run:'run-a'}]);

  env.routeview.dispatch('click',{target:backBtn});
  const listSnap=env.routeview.innerHTML;
  assert.ok(listSnap.includes('run-a'));
  assert.ok(!listSnap.includes('<svg'));

  dLateBack.resolve({
    run:'run-a',
    status:'running',
    live:true,
    decision:{why:'stale-after-back'},
    slices:[],
    calls:[],
    verdicts:[],
  });
  await flush();
  assert.equal(env.routeview.innerHTML,listSnap,'refresh reply arriving after Back is discarded');
  assert.ok(!env.routeview.innerHTML.includes('stale-after-back'));

  nextDetail=data=>Promise.resolve(data?.run==='run-a'
    ?{run:'run-a',status:'running',live:true,decision:{why:'live-a-2'},slices:[],calls:[],verdicts:[]}
    :{run:'run-b',status:'pass',live:false,decision:{why:'detail-b'},slices:[],calls:[],verdicts:[]});
  await env.routeview.dispatch('click',{target:rowA});
  assert.ok(env.routeview.innerHTML.includes('live-a-2'));

  const dLateRun=deferred();
  nextDetail=data=>data?.run==='run-a'
    ?dLateRun.promise
    :Promise.resolve({run:'run-b',status:'pass',live:false,decision:{why:'detail-b'},slices:[],calls:[],verdicts:[]});
  timers.tick();
  await flush();
  await env.routeview.dispatch('click',{target:rowB});
  const snapB=env.routeview.innerHTML;
  assert.ok(snapB.includes('detail-b'));
  dLateRun.resolve({run:'run-a',status:'running',live:true,decision:{why:'stale-after-run-b'},slices:[],calls:[],verdicts:[]});
  await flush();
  assert.equal(env.routeview.innerHTML,snapB,'refresh reply arriving after another run click is discarded');
  assert.ok(!env.routeview.innerHTML.includes('stale-after-run-b'));

  env.routeview.dispatch('click',{target:backBtn});
  nextDetail=()=>Promise.resolve({run:'run-a',status:'running',live:true,decision:{why:'live-a-keep'},slices:[],calls:[],verdicts:[]});
  await env.routeview.dispatch('click',{target:rowA});
  const liveSnap=env.routeview.innerHTML;
  assert.ok(liveSnap.includes('live-a-keep'));

  nextDetail=()=>Promise.reject(new Error('timeout'));
  timers.tick();
  await flush();
  assert.equal(env.routeview.innerHTML,liveSnap,'rejected refresh keeps current detail');
  assert.ok(!env.routeview.innerHTML.includes('routeerr'));
  assert.ok(!env.routeview.innerHTML.includes('rt-error'));

  nextDetail=async()=>({type:'error',error:'busy'});
  timers.tick();
  await flush();
  assert.equal(env.routeview.innerHTML,liveSnap,'type:error refresh keeps current detail');
  assert.ok(!env.routeview.innerHTML.includes('routeerr'));

  nextDetail=async()=>({error:'gone'});
  timers.tick();
  await flush();
  assert.equal(env.routeview.innerHTML,liveSnap,'error-object refresh keeps current detail');
  assert.ok(!env.routeview.innerHTML.includes('routeerr'));

  nextDetail=async()=>({run:'run-a',status:'running',live:true,decision:{why:'live-a-recovered'},slices:[],calls:[],verdicts:[]});
  timers.tick();
  await flush();
  assert.ok(env.routeview.innerHTML.includes('live-a-recovered'),'in-flight cleared after failed refreshes');

  hx.routeView.close();
}

// (z1) pickerModel & pickerHtml: planner locked text, on/off-table marks, pending notice, never prefilled.
const samplePickOpts={
  rows:['edit','ui','debug'],
  planner:[
    {model:'fable',effort:'low',on_table:true},
    {model:'fable',effort:'medium',on_table:true},
    {model:'fable',effort:'high',on_table:true},
    {model:'sol',effort:'medium',on_table:false},
    {model:'sol',effort:'high',on_table:false},
    {model:'neon',effort:'high',on_table:false},
  ],
  worker:{
    edit:{
      '1':[{model:'sonnet',effort:'medium',on_table:true},{model:'sonnet',effort:'high',on_table:true},{model:'opus',effort:'high',on_table:false}],
      '2':[{model:'opus',effort:'high',on_table:true},{model:'sol',effort:'high',on_table:false}],
      '3':[{model:'sol',effort:'high',on_table:true},{model:'neon',effort:'high',on_table:false}],
    },
    ui:{
      '1':[{model:'neon',effort:'medium',on_table:true},{model:'neon',effort:'high',on_table:true},{model:'opus',effort:'high',on_table:false}],
      '2':[{model:'sol',effort:'high',on_table:true}],
      '3':[{model:'opus',effort:'high',on_table:true}],
    },
  },
  judge:[
    {model:'opus',effort:'medium',on_table:true},
    {model:'opus',effort:'high',on_table:true},
    {model:'sol',effort:'high',on_table:false},
  ],
};
{
  const m0=R.pickerModel(samplePickOpts,null,'ui');
  assert.equal(m0.row,'ui');
  assert.equal(m0.planner.lockedText,'Fable - locked');
  assert.equal(m0.needsFallback,false);
  assert.equal(m0.typed,'');
  assert.equal(m0.setDisabled,false);
  const h0=R.pickerHtml(m0);
  assert.ok(h0.includes('Next run'));
  assert.ok(h0.includes('Fable - locked'));
  assert.ok(h0.includes('sol (high) — off-table (needs typed fallback)'));
  assert.ok(h0.includes('neon (high) — off-table (needs typed fallback)'));
  assert.ok(h0.includes('fable (low) — on-table'));
  assert.ok(h0.includes('neon (medium) — on-table'));
  assert.ok(h0.includes('opus (high) — off-table'));
  assert.ok(h0.includes('opus (medium) — on-table'));
  assert.ok(!h0.includes('rt-pick-fallback'));
  assert.ok(!h0.includes('applies to the next run only'));

  const mPend=R.pickerModel(
    samplePickOpts,
    {v:1,at:100,row:'edit',typed:'fallback',steps:{planner:{model:'sol',effort:'high'}}},
    'edit',
  );
  assert.equal(mPend.needsFallback,true);
  assert.equal(mPend.typed,'','fallback input is never prefilled from pending');
  assert.equal(mPend.setDisabled,true);
  const hPend=R.pickerHtml(mPend);
  assert.ok(hPend.includes('applies to the next run only'));
  assert.ok(hPend.includes('placeholder="type fallback"'));
  assert.ok(hPend.includes('autocomplete="off"'));
  assert.match(hPend,/class="rt-pick-fallback"[^>]*value=""/);
  assert.match(hPend,/<button[^>]*class="rt-pick-set"[^>]*disabled/);

  assert.doesNotThrow(()=>R.pickerModel(null,null,undefined));
  assert.ok(R.pickerHtml(null).includes('Fable - locked'));
}

// (z2) Off-table selection disables Set until exact 'fallback'; empty click sends nothing; input cleared after set.
{
  const env=makeFakeEnv();
  const reqs=[];
  let pending=null;
  const hx={
    feedRequest(type,data){
      reqs.push([type,data]);
      if(type==='routeruns')return Promise.resolve({runs:[{run:'run-1',status:'pass',request:'go',slices:1,attempts:1,tokens:10}]});
      if(type==='routepick')return Promise.resolve({options:samplePickOpts,pending});
      if(type==='routepickset'){
        pending={v:1,at:200,row:data.row,typed:data.typed,steps:data.steps};
        return Promise.resolve({ok:true,pending});
      }
      if(type==='routepickclear'){
        pending=null;
        return Promise.resolve({ok:true});
      }
      return Promise.resolve({});
    },
  };
  R.mount(hx,{doc:env.doc,win:env.win});
  await hx.routeView.open();
  assert.ok(env.routeview.innerHTML.includes('Next run'));
  assert.ok(env.routeview.innerHTML.includes('Fable - locked'));
  assert.ok(!env.routeview.innerHTML.includes('placeholder="type fallback"'));

  env.routeview.dispatch('change',{
    target:{className:'rt-pick-select',getAttribute:k=>k==='data-pick-step'?'planner':null,value:'sol|high'},
  });
  assert.ok(env.routeview.innerHTML.includes('placeholder="type fallback"'));
  assert.ok(env.routeview.innerHTML.includes('autocomplete="off"'));
  assert.match(env.routeview.innerHTML,/class="rt-pick-fallback"[^>]*value=""/);
  assert.match(env.routeview.innerHTML,/<button[^>]*class="rt-pick-set"[^>]*disabled/);

  await env.routeview.dispatch('click',{target:{className:'rt-pick-set'}});
  assert.equal(reqs.filter(([t])=>t==='routepickset').length,0,'click with empty input sends nothing');

  for(const bad of ['fall','FALLBACK','fallback ',' fallback']){
    env.routeview.dispatch('input',{target:{className:'rt-pick-fallback',value:bad}});
    assert.match(env.routeview.innerHTML,/<button[^>]*class="rt-pick-set"[^>]*disabled/,`Set disabled for ${JSON.stringify(bad)}`);
    await env.routeview.dispatch('click',{target:{className:'rt-pick-set'}});
    assert.equal(reqs.filter(([t])=>t==='routepickset').length,0,`click with ${JSON.stringify(bad)} sends nothing`);
  }

  env.routeview.dispatch('input',{target:{className:'rt-pick-fallback',value:'fallback'}});
  assert.doesNotMatch(env.routeview.innerHTML,/<button[^>]*class="rt-pick-set"[^>]*disabled/,'Set enabled for exact fallback');

  await env.routeview.dispatch('click',{target:{className:'rt-pick-set'}});
  const setReqs=reqs.filter(([t])=>t==='routepickset');
  assert.equal(setReqs.length,1);
  assert.deepEqual(setReqs[0],['routepickset',{row:'edit',steps:{planner:{model:'sol',effort:'high'}},typed:'fallback'}]);
  assert.ok(env.routeview.innerHTML.includes('applies to the next run only'));
  assert.match(env.routeview.innerHTML,/class="rt-pick-fallback"[^>]*value=""/,'input cleared after set');
  assert.match(env.routeview.innerHTML,/<button[^>]*class="rt-pick-set"[^>]*disabled/,'Set disabled again after input cleared');

  await env.routeview.dispatch('click',{target:{className:'rt-pick-set'}});
  assert.equal(reqs.filter(([t])=>t==='routepickset').length,1,'second click without retyping sends nothing');

  hx.routeView.close();
}

// (z3) Row defaults to open run first slice tag; on-table effort pick sends typed ''; Clear sends routepickclear; errors use shortReason.
{
  const env=makeFakeEnv();
  const reqs=[];
  let setErr=null;
  let pending=null;
  const hx={
    feedRequest(type,data){
      reqs.push([type,data]);
      if(type==='routeruns')return Promise.resolve({runs:[{run:'run-ui',status:'pass',request:'ui work',slices:1,attempts:1,tokens:20}]});
      if(type==='routerun')return Promise.resolve({
        run:'run-ui',
        status:'pass',
        slices:[{slice_id:'s1',tag:'ui',status:'pass',attempts:1,models:['neon']}],
        calls:[],
        verdicts:[],
      });
      if(type==='routepick')return Promise.resolve({options:samplePickOpts,pending});
      if(type==='routepickset'){
        if(setErr)return Promise.resolve(setErr);
        pending={v:1,at:300,row:data.row,typed:data.typed,steps:data.steps};
        return Promise.resolve({ok:true,pending});
      }
      if(type==='routepickclear'){
        pending=null;
        return Promise.resolve({ok:true});
      }
      return Promise.resolve({});
    },
  };
  R.mount(hx,{doc:env.doc,win:env.win});
  await hx.routeView.open();
  assert.ok(env.routeview.innerHTML.includes('data-row="edit"'));

  const rowUi={closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-ui':null}:null};
  await env.routeview.dispatch('click',{target:rowUi});
  assert.ok(reqs.some(([t,d])=>t==='routepick'&&d?.row==='ui'),'routepick requested with open run first slice tag');
  assert.ok(env.routeview.innerHTML.includes('data-row="ui"'));

  env.routeview.dispatch('change',{
    target:{className:'rt-pick-select',getAttribute:k=>k==='data-pick-step'?'worker:1':null,value:'neon|medium'},
  });
  assert.ok(!env.routeview.innerHTML.includes('rt-pick-fallback'),'on-table effort pick shows no fallback input');
  assert.doesNotMatch(env.routeview.innerHTML,/<button[^>]*class="rt-pick-set"[^>]*disabled/);

  await env.routeview.dispatch('click',{target:{className:'rt-pick-set'}});
  const setReqs=reqs.filter(([t])=>t==='routepickset');
  assert.equal(setReqs.length,1);
  assert.deepEqual(setReqs[0],['routepickset',{row:'ui',steps:{worker:{'1':{model:'neon',effort:'medium'}}},typed:''}]);
  assert.ok(env.routeview.innerHTML.includes('applies to the next run only'));

  await env.routeview.dispatch('click',{target:{className:'rt-pick-clear'}});
  assert.equal(reqs.filter(([t])=>t==='routepickclear').length,1);
  assert.ok(!env.routeview.innerHTML.includes('applies to the next run only'));

  setErr={type:'error',reason:'ban <active>'};
  env.routeview.dispatch('change',{
    target:{className:'rt-pick-select',getAttribute:k=>k==='data-pick-step'?'worker:1':null,value:'neon|medium'},
  });
  await env.routeview.dispatch('click',{target:{className:'rt-pick-set'}});
  assert.ok(env.routeview.innerHTML.includes('ban &lt;active&gt;'));
  assert.ok(!env.routeview.innerHTML.includes('<active>'));
  hx.routeView.close();

  const envErr=makeFakeEnv();
  const hxPickErr={
    feedRequest(type){
      if(type==='routeruns')return Promise.resolve({runs:[{run:'run-ok',status:'pass',request:'ok',slices:1,attempts:1,tokens:5}]});
      return Promise.resolve({type:'error',reason:'pick <offline>'});
    },
  };
  R.mount(hxPickErr,{doc:envErr.doc,win:envErr.win});
  await hxPickErr.routeView.open();
  assert.ok(envErr.routeview.innerHTML.includes('run-ok'),'runs list stays visible on routepick error');
  assert.ok(envErr.routeview.innerHTML.includes('pick &lt;offline&gt;'));
  assert.ok(!envErr.routeview.innerHTML.includes('<offline>'));
  hxPickErr.routeView.close();
}

// (z4) All text escaped in pickerHtml.
{
  const xssOpts={
    rows:['<script>r</script>'],
    planner:[{model:'<img src=x>',effort:'<b>hi</b>',on_table:false}],
    worker:{'1':[{model:'"m"',effort:'<e>',on_table:true}],'2':[],'3':[]},
    judge:[{model:'<j>',effort:'<i>',on_table:false}],
  };
  const m=R.pickerModel(
    xssOpts,
    {v:1,row:'<script>r</script>',typed:'fallback',steps:{planner:{model:'<img src=x>',effort:'<b>hi</b>'}}},
    '<script>r</script>',
    {selections:{planner:{model:'<img src=x>',effort:'<b>hi</b>'},worker:{'1':null,'2':null,'3':null},judge:null},typed:'',error:'<svg onload=1>'},
  );
  const h=R.pickerHtml(m);
  assert.ok(!h.includes('<script'));
  assert.ok(!h.includes('<img'));
  assert.ok(!h.includes('<b>'));
  assert.ok(!h.includes('<svg'));
  assert.ok(h.includes('&lt;script&gt;r&lt;/script&gt;'));
  assert.ok(h.includes('&lt;img src=x&gt;'));
  assert.ok(h.includes('&lt;svg onload=1&gt;'));
}

// (z5) Picked badge in graphModel/graphSvg and picks.dropped in details.
{
  const pickedDetail={
    run:'run-pick',
    status:'pass',
    applied:true,
    slices:[{slice_id:'s1',status:'pass',attempts:2,models:['neon','sol'],judge:'opus',tests_status:'pass'}],
    calls:[
      {agent:'planner',model:'sol',effort:'high',tokens:100},
      {agent:'worker',model:'neon',effort:'medium',tokens:200},
      {agent:'worker',model:'sol',effort:'high',tokens:300},
      {agent:'judge',model:'opus',effort:'high',tokens:150},
    ],
    verdicts:[
      {slice:'s1',attempt:1,verdict:'fail',judge:'opus'},
      {slice:'s1',attempt:2,verdict:'pass',judge:'opus'},
    ],
    picks:{
      applied:[
        {agent:'planner',model:'sol',effort:'high'},
        {agent:'worker',slice:'s1',attempt:1,model:'neon',effort:'medium'},
        {agent:'judge',slice:'s1',model:'opus',effort:'high'},
      ],
      dropped:[
        {agent:'worker',reason:'pick_dropped',detail:'estimate_over_cap'},
        'sonnet_ban <tag>',
      ],
      typed:true,
    },
  };
  const m=R.graphModel(pickedDetail);
  const n=byId(m);
  assert.equal(n.get('planner').picked,true);
  assert.equal(n.get('w:s1:1').picked,true);
  assert.equal(n.get('w:s1:2').picked,false);
  assert.equal(n.get('j:s1').picked,true);
  assert.equal(n.get('router').picked,false);
  const svg=checkGraph(m,'pickedRun');
  assert.ok(svg.includes('rt-picked'));
  assert.ok(svg.includes('data-picked="1"'));
  assert.equal((svg.match(/>picked<\/text>/g)||[]).length,3,'three picked badges rendered');

  const b={innerHTML:'',listeners:{},addEventListener(t,fn){this.listeners[t]=fn;}};
  R.render(b,{runs:[{run:'run-pick',status:'pass',request:'p',slices:1,attempts:2,tokens:750}]},async()=>pickedDetail);
  await b.listeners.click({target:{closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'run-pick':null}:null}});
  assert.ok(b.innerHTML.includes('picks dropped'));
  assert.ok(b.innerHTML.includes('estimate_over_cap'));
  assert.ok(b.innerHTML.includes('sonnet_ban &lt;tag&gt;'));
  assert.ok(!b.innerHTML.includes('<tag>'));
}

// (z6) 5 s poll and isEditableTarget guard with picker input (stub DOM and slotted DOM).
{
  const env=makeFakeEnv();
  const timers=makeFakeTimers();
  let runName='run-poll-1';
  const hx={
    feedRequest(type){
      if(type==='routeruns')return Promise.resolve({runs:[{run:runName,status:'pass',request:'p',slices:1,attempts:1,tokens:10}]});
      if(type==='routepick')return Promise.resolve({options:samplePickOpts,pending:null});
      return Promise.resolve({});
    },
  };
  R.mount(hx,{doc:env.doc,win:env.win,setInterval:timers.setInterval,clearInterval:timers.clearInterval});
  await hx.routeView.open();

  env.routeview.dispatch('change',{
    target:{className:'rt-pick-select',getAttribute:k=>k==='data-pick-step'?'planner':null,value:'sol|high'},
  });
  env.routeview.dispatch('input',{target:{className:'rt-pick-fallback',value:'fall'}});

  env.doc.dispatch('keydown',{key:'Escape',target:{tagName:'INPUT',className:'rt-pick-fallback'}});
  assert.equal(hx.routeView.isOpen(),true,'Escape in fallback input does not close Route view');
  env.doc.dispatch('keydown',{key:'Escape',target:{tagName:'SELECT',className:'rt-pick-select'}});
  assert.equal(hx.routeView.isOpen(),true,'Escape in picker select does not close Route view');

  env.doc.activeElement={tagName:'INPUT',className:'rt-pick-fallback'};
  const snapEditing=env.routeview.innerHTML;
  runName='run-poll-2';
  timers.tick();
  await flush();
  assert.equal(env.routeview.innerHTML,snapEditing,'poll skips clobbering stub DOM while fallback input is focused');

  env.doc.activeElement=null;
  timers.tick();
  await flush();
  assert.ok(env.routeview.innerHTML.includes('run-poll-2'),'poll updates runs list after blur');
  assert.ok(env.routeview.innerHTML.includes('Next run'),'picker preserved across poll');

  const pickSlot={innerHTML:'<section class="rt-picker">keep-me</section>'};
  const viewSlot={innerHTML:''};
  env.routeview.querySelector=sel=>sel==='.rt-pick-slot'?pickSlot:sel==='.rt-view-slot'?viewSlot:null;
  env.doc.activeElement={tagName:'INPUT',className:'rt-pick-fallback'};
  runName='run-poll-3';
  timers.tick();
  await flush();
  assert.ok(viewSlot.innerHTML.includes('run-poll-3'),'slotted poll updates view slot');
  assert.equal(pickSlot.innerHTML,'<section class="rt-picker">keep-me</section>','slotted poll leaves picker slot untouched');

  hx.routeView.close();
}

console.log('PASS mc_route: esc, runRows, graphModel, graphSvg, pickerModel, pickerHtml, shortReason, makeReq, render, load, mount');

// Long node text is clipped to the node width with an ellipsis; the full text is in a <title> tooltip.
{
  const long='s1 #1: Add money ledger save/load to hgstore. (1) In native/hgstore/Cargo.toml add hgmoney';
  const svg=R.graphSvg({nodes:[{id:'n1',kind:'worker',label:long,model:'sonnet',effort:'high',tokens:5,status:'pass',col:0,row:0}],edges:[]});
  const shown=[...svg.matchAll(/<text class="rt-label"[^>]*>([^<]*)<\/text>/g)].map(m=>m[1]);
  assert.equal(shown.length,1);
  assert.ok(shown[0].endsWith('…')&&shown[0].length<=21,'label clipped: '+shown[0]);
  assert.ok(svg.includes('<title>'+R.esc(long)),'full label in tooltip');
  const short=R.graphSvg({nodes:[{id:'n2',kind:'router',label:'router',model:'flash_lite',effort:'low',tokens:0,status:'pass',col:0,row:0}],edges:[]});
  assert.ok(short.includes('>router</text>')&&short.includes('>flash_lite</text>'),'short text unchanged');
}

// fmtRunTime, runRows/listHtml/detailViewHtml timestamps, and .rt-time CSS rule.
{
  const s=new Date(2026,11,1,9,29).getTime()/1000;
  const nowSameYear=new Date(2026,11,1,12,0).getTime();
  const nowOtherYear=new Date(2027,0,2,12,0).getTime();

  assert.equal(R.fmtRunTime(s,s+45,false,nowSameYear),'Dec 1 09:29 \u00b7 45 s');
  assert.equal(R.fmtRunTime(s,s+720,false,nowSameYear),'Dec 1 09:29 \u00b7 12 min');
  assert.equal(R.fmtRunTime(s,s+3900,false,nowSameYear),'Dec 1 09:29 \u00b7 1h 5m');
  assert.equal(R.fmtRunTime(s,s-10,false,nowSameYear),'Dec 1 09:29 \u00b7 0 s');
  assert.equal(R.fmtRunTime(s,null,false,nowSameYear),'Dec 1 09:29');
  assert.ok(!R.fmtRunTime(s,s+720,false,nowSameYear).includes('2026'));
  assert.equal(R.fmtRunTime(s,null,false,nowOtherYear),'Dec 1 09:29 2026');
  assert.equal(R.fmtRunTime(s,s+720,false,nowOtherYear),'Dec 1 09:29 2026 \u00b7 12 min');
  const nowLive=new Date(2026,11,1,9,41).getTime();
  assert.equal(R.fmtRunTime(s,null,true,nowLive),'Dec 1 09:29 \u00b7 running 12 min');
  assert.equal(R.fmtRunTime(null,null,false,nowSameYear),'');
  assert.equal(R.fmtRunTime(undefined,s+10,false,nowSameYear),'');
  assert.equal(R.fmtRunTime(NaN,s+10,false,nowSameYear),'');
  assert.equal(R.fmtRunTime(Infinity,s+10,false,nowSameYear),'');
  assert.equal(R.fmtRunTime('123',s+10,false,nowSameYear),'');

  assert.deepEqual(
    R.runRows({runs:[
      {run:'r-num',status:'pass',request:'ok',slices:1,attempts:1,tokens:10,live:false,started:s,ended:s+45},
      {run:'r-bad',status:'pass',request:'bad',slices:0,attempts:0,tokens:0,live:false,started:'123',ended:NaN},
      {run:'r-inf',status:'pass',request:'inf',slices:0,attempts:0,tokens:0,live:false,started:Infinity,ended:null},
    ]}),
    [
      {run:'r-num',status:'pass',request:'ok',slices:1,attempts:1,tokens:10,live:false,started:s,ended:s+45},
      {run:'r-bad',status:'pass',request:'bad',slices:0,attempts:0,tokens:0,live:false,started:null,ended:null},
      {run:'r-inf',status:'pass',request:'inf',slices:0,attempts:0,tokens:0,live:false,started:null,ended:null},
    ],
  );

  const timeBody={
    innerHTML:'',
    listeners:{},
    addEventListener(type,fn){this.listeners[type]=fn;},
  };
  const iso=new Date(s*1000).toISOString();
  const detailWithTime={
    run:'r-timed',
    status:'pass',
    live:false,
    started:s,
    ended:s+720,
    request:'timed',
    slices:[{slice_id:'s1',status:'pass',attempts:1,models:['gpt-5']}],
    calls:[{agent:'worker',model:'gpt-5',tokens:10}],
    verdicts:[],
  };
  const detailNoTime={
    run:'r-untimed',
    status:'pass',
    live:false,
    request:'untimed',
    slices:[{slice_id:'s1',status:'pass',attempts:1,models:['gpt-5']}],
    calls:[{agent:'worker',model:'gpt-5',tokens:10}],
    verdicts:[],
  };
  R.render(
    timeBody,
    {runs:[
      {run:'r-timed',status:'pass',request:'timed',slices:1,attempts:1,tokens:10,live:false,started:s,ended:s+720},
      {run:'r-untimed',status:'pass',request:'untimed',slices:1,attempts:1,tokens:10,live:false},
    ]},
    async(_type,payload)=>payload?.run==='r-timed'?detailWithTime:detailNoTime,
  );
  const timedBtn=timeBody.innerHTML.match(/<button[^>]*data-run="r-timed"[^>]*>[\s\S]*?<\/button>/);
  const untimedBtn=timeBody.innerHTML.match(/<button[^>]*data-run="r-untimed"[^>]*>[\s\S]*?<\/button>/);
  assert.ok(timedBtn,'timed row rendered');
  assert.ok(untimedBtn,'untimed row rendered');
  assert.ok(timedBtn[0].includes(`<span class="rt-id">r-timed</span><span class="rt-time" title="${iso}">`),'listHtml has rt-time span with title immediately after rt-id');
  assert.ok(timedBtn[0].includes('Dec 1 09:29')&&timedBtn[0].includes('\u00b7 12 min'),'listHtml renders formatted time text');
  assert.ok(!untimedBtn[0].includes('rt-time'),'listHtml omits rt-time when started is null');

  await timeBody.listeners.click({target:{closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'r-timed':null}:null}});
  assert.ok(timeBody.innerHTML.includes(`<button type="button" class="rt-back">Back</button><div class="rt-time" title="${iso}">`),'detailViewHtml has div.rt-time directly under Back button');
  assert.ok(timeBody.innerHTML.includes('Dec 1 09:29')&&timeBody.innerHTML.includes('\u00b7 12 min'),'detailViewHtml renders formatted time text');

  timeBody.listeners.click({target:{closest:sel=>sel==='.rt-back'?{}:null}});
  await timeBody.listeners.click({target:{closest:sel=>sel==='.rt-run'?{getAttribute:k=>k==='data-run'?'r-untimed':null}:null}});
  assert.ok(!timeBody.innerHTML.includes('rt-time'),'detailViewHtml omits rt-time when started is missing');

  const css=await readFile(new URL('./mc_route.css',import.meta.url),'utf8');
  assert.match(css,/\.rt-time\b/,'mc_route.css contains .rt-time rule');
}

// Phase 6b: filter toolbar, collapsible Next Run, slide-over detail.
{
  const rows=R.runRows({runs:[
    {run:'r-live',status:'running',request:'build ui',live:true},
    {run:'r-ok',status:'applied',request:'fix guard'},
    {run:'r-bad',status:'failed',request:'broken test'},
  ]});
  assert.equal(R.filterRuns(rows,{}).length,3,'no filter keeps all');
  assert.deepEqual(R.filterRuns(rows,{status:'live'}).map(r=>r.run),['r-live']);
  assert.deepEqual(R.filterRuns(rows,{status:'ok'}).map(r=>r.run),['r-ok']);
  assert.deepEqual(R.filterRuns(rows,{status:'fail'}).map(r=>r.run),['r-bad']);
  assert.deepEqual(R.filterRuns(rows,{q:'GUARD'}).map(r=>r.run),['r-ok'],'text filter is case-insensitive');
  const b={innerHTML:'',addEventListener(){}};
  R.render(b,{runs:[{run:'r-ok',status:'applied',request:'fix guard'}]},()=>Promise.resolve({}));
  assert.ok(b.innerHTML.includes('rt-filter-q')&&b.innerHTML.includes('data-filter="live"'),'list has filter toolbar');
  const css=await readFile(new URL('./mc_route.css',import.meta.url),'utf8');
  assert.match(css,/\.rt-detail-slot:has\(\.rt-back\)\{position:fixed/,'detail is a right slide-over');
  assert.match(css,/\.rt-next-toggle/,'next run toggle styled');
}
