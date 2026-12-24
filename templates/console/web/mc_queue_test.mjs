import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {test} from 'node:test';

const source=await readFile(new URL('./mc_queue.js',import.meta.url),'utf8');
const {queueModel,render,mount,PANE_ID}=await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));

const NOW=1700003600;
const gpuSide=(over={})=>({holders:[],queue:[],memory_used_mib:1024.4,waiting_reason:null,queue_off:false,...over});
const cpuSide=(over={})=>({holders:[],queue:[],waiting_reason:null,cpu_pct:41.26,mem_available_gib:20,mem_total_gib:64,...over});

// A small element tree. Setting innerHTML throws: the view must build DOM nodes.
class FakeNode{
  constructor(doc,tag){
    this.ownerDocument=doc;this.tag=tag;this.children=[];this.parent=null;
    this.attrs={};this.listeners={};this.own='';this.className='';this.hidden=false;
  }
  set textContent(value){this.own=String(value);this.children=[];}
  get textContent(){return this.own+this.children.map(child=>child.textContent).join(' ');}
  set innerHTML(value){throw new Error('innerHTML used');}
  setAttribute(name,value){this.attrs[name]=value;}
  append(...nodes){for(const n of nodes){n.parent=this;this.children.push(n);}}
  replaceChildren(...nodes){this.own='';this.children=[];this.append(...nodes);}
  after(node){
    node.parent=this.parent;
    this.parent.children.splice(this.parent.children.indexOf(this)+1,0,node);
  }
  addEventListener(type,fn){(this.listeners[type]??=[]).push(fn);}
  fire(type,event){for(const fn of this.listeners[type]||[])fn(event);}
  all(){return this.children.flatMap(child=>[child,...child.all()]);}
  byClass(name){return this.all().filter(n=>n.className.split(' ').includes(name));}
}

function makeDoc({buttons=['routebtn','colabbtn','ticketsbtn']}={}){
  const doc=new FakeNode(null,'#document');
  const observers=[],timers=new Map(),classes=new Set();
  let nextTimer=1;
  doc.createElement=tag=>new FakeNode(doc,tag);
  doc.getElementById=id=>doc.all().find(n=>n.id===id)||null;
  doc.querySelector=sel=>doc.all().find(n=>n.tag===sel)||null;
  doc.body={classList:{add:c=>classes.add(c),remove:c=>classes.delete(c)}};
  doc.defaultView={
    setInterval(fn,ms){timers.set(nextTimer,{fn,ms});return nextTimer++;},
    clearInterval(id){timers.delete(id);},
    MutationObserver:class{
      constructor(fn){this.fn=fn;}
      observe(target,options){observers.push({fn:this.fn,target,options});}
    },
    Event:class{},
    dispatchEvent(){},
  };
  const add=(parent,tag,id)=>{const n=doc.createElement(tag);n.id=id;parent.append(n);return n;};
  const header=add(doc,'header','header');
  add(header,'div','layouts');
  for(const id of buttons)add(header,'button',id);
  const main=add(doc,'main','main');
  for(const id of ['ws','routeview','colabview','ticketsview'])add(main,'section',id).hidden=id!=='ws';
  const setHidden=(id,hidden)=>{
    const target=doc.getElementById(id);
    target.hidden=hidden;
    for(const o of observers)if(o.target===target&&o.options.attributeFilter.includes('hidden'))o.fn();
  };
  return {doc,header,main,timers,classes,setHidden,tick:()=>{for(const t of [...timers.values()])t.fn();}};
}

const settle=()=>new Promise(resolve=>setImmediate(resolve));

test('queueModel: gpu waiter with wants_cpu waits for GPU + CPU',()=>{
  const reply={
    gpu:gpuSide({
      waiting_reason:'2000 MiB free, needs 8000',
      queue:[
        {id:'a',project:'/home/x/alpha/',cmd:['python','train.py','x'.repeat(100)],eta_s:600,eta_source:'declared',wait_s:30,next:true,wants_cpu:true},
        {id:'b',project:'/home/x/beta',cmd:'plain cmd',eta_s:null,eta_source:null,wait_s:10,next:false,wants_cpu:false},
      ],
    }),
    cpu:cpuSide(),
    errors:[],
  };
  const frozen=JSON.stringify(reply);
  const model=queueModel(reply);
  assert.equal(JSON.stringify(reply),frozen,'the reply is not changed');
  assert.deepEqual(model.running,[]);
  assert.deepEqual(model.waiting,[
    {id:'a',project:'alpha',cmd:('python train.py '+'x'.repeat(100)).slice(0,80),waitsFor:['gpu','cpu'],holds:[],label:'GPU + CPU',
      next:true,reason:'2000 MiB free, needs 8000',wait_s:30,age_s:null,eta_s:600,eta_source:'declared',flags:[]},
    {id:'b',project:'beta',cmd:'plain cmd',waitsFor:['gpu'],holds:[],label:'GPU',
      next:false,reason:'',wait_s:10,age_s:null,eta_s:null,eta_source:null,flags:[]},
  ]);
  assert.deepEqual(model.readings,{gpu:'1024 MiB used',cpu:'41.3% · 20.0/64.0 GiB free'});
});

test('queueModel: gpu holder in the cpu queue is one card waiting for CPU (holds GPU)',()=>{
  const ticket={id:'j1',project:'/p/demo',cmd:['run'],eta_s:120,granted_at:NOW-60};
  const waiting=queueModel({
    gpu:gpuSide({holders:[{...ticket,overrun:false}]}),
    cpu:cpuSide({waiting_reason:'all 2 cpu_slots held',queue:[{id:'j1',project:'/p/demo',cmd:['run'],eta_s:120,wait_s:5,next:true}]}),
    errors:[],
  },NOW);
  assert.equal(waiting.running.length,0);
  assert.equal(waiting.waiting.length,1);
  const [job]=waiting.waiting;
  assert.deepEqual(job.waitsFor,['cpu']);
  assert.deepEqual(job.holds,['gpu']);
  assert.equal(job.label,'CPU (holds GPU)');
  assert.equal(job.reason,'all 2 cpu_slots held');
  assert.equal(job.next,true);
  assert.equal(job.wait_s,5);
  assert.equal(job.age_s,60);

  // Once the CPU slot is granted the same id is in both holders lists: still one card, now running.
  const running=queueModel({gpu:gpuSide({holders:[ticket]}),cpu:cpuSide({holders:[{...ticket,age_s:3}]}),errors:[]},NOW);
  assert.equal(running.waiting.length,0);
  assert.equal(running.running.length,1);
  assert.deepEqual(running.running[0].waitsFor,[]);
  assert.deepEqual(running.running[0].holds,['gpu','cpu']);
});

test('queueModel: cpu-only waiter, queue off, paused and suspended rows',()=>{
  const model=queueModel({
    gpu:gpuSide({
      queue_off:true,
      waiting_reason:'queue off',
      holders:[{id:'g0',project:'/p/g0',cmd:'x',overrun:true,pause_asked:true,paused:false}],
      queue:[
        {id:'g1',project:'/p/g1',cmd:'x',next:true,paused:true,pause_asked:false},
        {id:'g2',project:'/p/g2',cmd:'x',next:false,lease_class:'yield'},
      ],
    }),
    cpu:cpuSide({
      waiting_reason:'cpu 97% busy',
      holders:[{id:'c0',project:'/p/c0',cmd:'x',age_s:9,suspended:true}],
      queue:[{id:'c1',project:'/p/c1',cmd:'x',next:true},{id:'c2',project:'/p/c2',cmd:'x',next:false}],
    }),
    errors:[],
  });
  const jobs=Object.fromEntries([...model.running,...model.waiting].map(job=>[job.id,job]));
  assert.deepEqual(model.running.map(job=>job.id),['g0','c0']);
  assert.deepEqual(model.waiting.map(job=>job.id),['g1','g2','c1','c2']);

  assert.deepEqual(jobs.c1.waitsFor,['cpu']);
  assert.deepEqual(jobs.c1.holds,[]);
  assert.equal(jobs.c1.label,'CPU');
  assert.equal(jobs.c1.reason,'cpu 97% busy');
  assert.equal(jobs.c2.reason,'','waiting_reason goes on the next row only');

  assert.equal(jobs.g1.reason,'GPU queue off');
  assert.equal(jobs.g2.reason,'GPU queue off');
  assert.deepEqual(jobs.g1.flags,['paused']);
  assert.deepEqual(jobs.g2.flags,['yield']);
  assert.deepEqual(jobs.g0.flags,['overrun','pause asked']);
  assert.deepEqual(jobs.g0.holds,['gpu']);

  assert.deepEqual(jobs.c0.holds,['cpu']);
  assert.deepEqual(jobs.c0.flags,['suspended']);
  assert.equal(jobs.c0.reason,'suspended: slot free');
});

test('render: null side and errors do not throw and waiting cards say what they wait for',()=>{
  const {doc}=makeDoc();
  const body=doc.createElement('div');
  const evil='<img src=x onerror=alert(1)>';
  const cpu=cpuSide({
    waiting_reason:`busy ${evil}`,
    holders:[{id:'h',project:'/p/holder',cmd:'hold',age_s:120,eta_s:null}],
    queue:[{id:'w',project:`/p/${'<b>w<'}`,cmd:[evil],wait_s:65,eta_s:3600,eta_source:'history',next:true}],
  });
  render(body,{gpu:null,cpu,errors:['gpu_lease.py: timeout']},NOW);
  assert.deepEqual(body.byClass('queue-error').map(n=>n.textContent),['gpu_lease.py: timeout']);
  assert.deepEqual(body.byClass('queue-reading').map(n=>n.textContent),['GPU —','CPU 41.3% · 20.0/64.0 GiB free']);
  assert.deepEqual(body.byClass('queue-title').map(n=>n.textContent),['Running','Waiting']);
  const [running,waiting]=body.byClass('queue-card');
  assert.match(running.textContent,/holder holds CPU/);
  assert.match(running.textContent,/age 2m · no eta/);
  assert.equal(waiting.byClass('queue-waits')[0].textContent,'waits for CPU');
  assert.equal(waiting.byClass('queue-project')[0].textContent,'<b>w<');
  assert.equal(waiting.byClass('queue-cmd')[0].textContent,evil);
  assert.equal(waiting.byClass('queue-reason')[0].textContent,`busy ${evil}`);
  assert.equal(waiting.byClass('queue-meta')[0].textContent,'wait 1m · eta 1h (history)');
  assert.ok(!body.all().some(n=>n.tag==='img'));

  render(body,{gpu:gpuSide({queue:[{id:'g',project:'/p/g',cmd:'x',wants_cpu:true}]}),cpu:null,errors:['cpu_lease.py: exit 1']},NOW);
  assert.deepEqual(body.byClass('queue-reading').map(n=>n.textContent),['GPU 1024 MiB used','CPU —']);
  assert.equal(body.byClass('queue-waits')[0].textContent,'waits for GPU + CPU');

  for(const reply of [null,undefined,'bad',{},{gpu:null,cpu:null,errors:['both down']},{gpu:{},cpu:{holders:'bad',queue:[null,1]},errors:'bad'}]){
    assert.doesNotThrow(()=>render(body,reply,NOW));
    assert.equal(body.byClass('queue-card').length,0);
  }
});

test('mount: gives the jobqueue pane its renderer, creates no #queuebtn or header view and polls nothing',async()=>{
  const env=makeDoc();
  const {doc,header,main,timers,classes}=env;
  const calls=[],requests=[];
  const HX={feedRequest(kind){requests.push(kind);return Promise.resolve({});}};
  for(const name of ['routeView','colabView','ticketsView'])HX[name]={close:()=>calls.push(name)};
  const had=Object.getOwnPropertyDescriptor(globalThis,'document');
  globalThis.document=doc;
  let api;
  try{api=mount(HX,{doc});}
  finally{if(had)Object.defineProperty(globalThis,'document',had);else delete globalThis.document;}
  assert.equal(HX.queuePane,api);
  assert.equal(api.id,'jobqueue');
  assert.equal(PANE_ID,'jobqueue');
  assert.equal(api.render,render,'the pane uses the one renderer');
  assert.equal(HX.queueView,undefined,'no header view API');

  // No header button, no view section, no body class: the header and main are as they were.
  assert.equal(doc.getElementById('queuebtn'),null);
  assert.equal(doc.getElementById('queueview'),null);
  assert.deepEqual(header.children.map(n=>n.id),['layouts','routebtn','colabbtn','ticketsbtn']);
  assert.deepEqual(main.children.map(n=>n.id),['ws','routeview','colabview','ticketsview']);
  assert.equal(classes.size,0);
  assert.doesNotMatch(source,/queuebtn|queueview|queue-on/);

  // Polling is the pane feed's job: mount requests nothing, starts no timer and closes no other view.
  await settle();
  assert.deepEqual(requests,[]);
  assert.equal(timers.size,0);
  assert.deepEqual(calls,[]);
  assert.doesNotMatch(source,/setInterval|feedRequest/);

  // The pane body renders job cards with the waits-for label.
  const body=doc.createElement('div');
  api.render(body,{
    gpu:gpuSide({holders:[{id:'h',project:'/p/holder',cmd:'train',granted_at:NOW-60}],queue:[{id:'w',project:'/p/waiter',cmd:'bake',wants_cpu:true,wait_s:5}]}),
    cpu:cpuSide(),errors:[],
  },NOW);
  assert.deepEqual(body.byClass('queue-title').map(n=>n.textContent),['Running','Waiting']);
  const cards=body.byClass('queue-card');
  assert.equal(cards.length,2);
  assert.equal(cards[0].byClass('queue-label')[0].textContent,'holds GPU');
  assert.equal(cards[1].byClass('queue-project')[0].textContent,'waiter');
  assert.equal(cards[1].byClass('queue-waits')[0].textContent,'waits for GPU + CPU');
  assert.equal(cards[1].byClass('queue-meta')[0].textContent,'wait 5s · no eta');
  assert.deepEqual(body.byClass('queue-reading').map(n=>n.textContent),['GPU 1024 MiB used','CPU 41.3% · 20.0/64.0 GiB free']);
});

test('console.js: the jobqueue pane is a poll feed that renders through mc_queue only',async()=>{
  const consoleSource=await readFile(new URL('./console.js',import.meta.url),'utf8');
  const start=consoleSource.indexOf("addPollFeed('jobqueue','Queue',3000,");
  assert.ok(start>=0,'jobqueue feed registered');
  const block=consoleSource.slice(start,consoleSource.indexOf("addPollFeed('codexqueue'",start));
  assert.match(block,/feedRequest\('jobqueue'\)/);
  assert.match(block,/feedShown\('jobqueue'\)/);
  assert.match(block,/window\.HX\?\.queuePane/);
  assert.match(block,/pane\.render\(s\.body,m\)/);
  assert.equal(consoleSource.split("feedRequest('jobqueue')").length,2,'one request site');
  assert.doesNotMatch(consoleSource,/queue-card|queue-waits|waits for|queuebtn|queueview|queue-on|queueView/);
  // addPollFeed polls only while the feed is shown and stops its timer on hide.
  assert.match(consoleSource,/if\(state\.busy\|\|!online\|\|!feedShown\(id\)\)return;/);
  assert.match(consoleSource,/onHide:\(\)=>\{state\.epoch\+\+;clearInterval\(state\.timer\);/);
});

test('mc_queue.css: the pane scrolls in its cell and has no header view rules',async()=>{
  const css=await readFile(new URL('./mc_queue.css',import.meta.url),'utf8');
  assert.match(css,/#jobqueue\s*\{[^}]*overflow:\s*auto/);
  assert.match(css,/#jobqueue \.feed-body\s*\{[^}]*overflow-wrap:\s*anywhere/);
  assert.doesNotMatch(css,/queuebtn|queueview|queue-on/);
});
