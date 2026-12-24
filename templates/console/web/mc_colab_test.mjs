import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {test} from 'node:test';

const source=await readFile(new URL('./mc_colab.js',import.meta.url),'utf8');
const {colabModel,mount}=await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
const consoleSource=await readFile(new URL('./console.js',import.meta.url),'utf8');
const methods=consoleSource.match(/^  colab(?:Request|Act):.+$/gm);
const makeHX=new Function('feedRequest',`return {${methods.join('\n')}};`);

const requested={id:'cj-00000001',status:'requested',script:'train <script>.py',gpu:'T4',cap_min:120};
const running={...requested,id:'cj-00000002',status:'running',started_at:Date.now()/1000-65};
const available={available:true,signed_in:true,balance:137.5,rate:1.25};

async function openPane(reply){
  const frames=[];
  const HX=makeHX(async(type,fields)=>{
    frames.push({type,...fields});
    return type==='colab'?reply:{ok:true};
  });
  const nodes={};
  const anchor={after:node=>{nodes[node.id]=node;}};
  nodes.routebtn=nodes.routeview=anchor;
  const mainKids=[];
  const main={append:node=>{mainKids.push(node);nodes[node.id]=node;}};
  const doc={
    querySelector:sel=>sel==='main'?main:null,
    body:{classList:{add(){}}},
    defaultView:{setInterval(){},MutationObserver:class{observe(){}}},
    getElementById:id=>nodes[id],
    createElement:()=>({setAttribute(){}}),
    addEventListener(){},
  };
  mount(HX,{doc});
  assert.deepEqual(mainKids.map(n=>n.id),['colabview'],'#colabview is appended into <main>');
  assert.equal(nodes.colabview.hidden,true);
  await nodes.colabbtn.onclick();
  const view=nodes.colabview;
  assert.equal(view.hidden,false);
  assert.deepEqual(frames,[{type:'colab'}]);
  return {view,frames};
}

function click(view,label){
  const buttons=[...view.innerHTML.matchAll(/<button type="button" data-colab-act="([^"]+)"(?: data-job="([^"]+)")?>([^<]+)<\/button>/g)];
  const button=buttons.find(([, , ,text])=>text===label);
  assert.ok(button,`${label} button is rendered`);
  const [,colabAct,job]=button;
  return view.onclick({target:{closest:()=>({dataset:{colabAct,job}})}});
}

test('model groups jobs into requested, running, finished',()=>{
  const done={...running,status:'done',finished_at:25};
  const denied={...requested,status:'denied',created_at:10};
  const approved={...requested,status:'approved'};
  const jobs=Object.freeze([denied,running,requested,approved,done]);
  const model=colabModel({...available,jobs});
  assert.deepEqual(model.requested,[requested]);
  assert.deepEqual(model.approved,[approved]);
  assert.deepEqual(model.running,[running]);
  assert.deepEqual(model.finished,[done,denied]);
  assert.equal(model.balance,137.5);
  assert.equal(model.rate,1.25);
});

test('approve button sends colabapprove with the job id',async()=>{
  const {view,frames}=await openPane({...available,jobs:[requested]});
  assert.match(view.innerHTML,/137\.5 CU/);
  assert.match(view.innerHTML,/1\.25 CU\/h/);
  assert.match(view.innerHTML,/Guard Clear/);
  assert.match(view.innerHTML,/train &lt;script&gt;\.py/);
  await click(view,'Approve');
  assert.deepEqual(frames[1],{type:'colabapprove',job:'cj-00000001'});
  await click(view,'Deny');
  assert.deepEqual(frames[3],{type:'colabdeny',job:'cj-00000001'});
});

test('stop button sends colabstop',async()=>{
  const {view,frames}=await openPane({...available,jobs:[running]});
  assert.match(view.innerHTML,/\d+m \d+s elapsed \/ 120 min cap/);
  await click(view,'Stop');
  assert.deepEqual(frames[1],{type:'colabstop',job:'cj-00000002'});
});

test('tripped state shows release and hides approve',async()=>{
  const {view,frames}=await openPane({...available,tripped:true,jobs:[requested,running]});
  assert.match(view.innerHTML,/>Tripped</);
  assert.match(view.innerHTML,/>Release<\/button>/);
  assert.doesNotMatch(view.innerHTML,/>Approve<\/button>/);
  assert.match(view.innerHTML,/>Deny<\/button>/);
  assert.match(view.innerHTML,/>Stop<\/button>/);
  await click(view,'Release');
  assert.deepEqual(frames[1],{type:'colabresume',job:undefined});
});

test('unavailable shows not set up',async()=>{
  for(const reply of [{available:false},{available:true,signed_in:false}]){
    const {view}=await openPane({...reply,jobs:[requested,running]});
    assert.match(view.innerHTML,/Colab is not set up/);
    assert.doesNotMatch(view.innerHTML,/<button/);
  }
});
