import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';

// The model popover of the terminal header chips, on a small fake DOM. Requests go to a stubbed HX.feedRequest.
const src=await readFile(new URL('./mc_layout.js',import.meta.url),'utf8');
const L=await import('data:text/javascript;base64,'+Buffer.from(src).toString('base64'));
globalThis.fetch=()=>{throw new Error('no network in tests');};

let failed=0;
async function check(name,fn){
  try{await fn();console.log('PASS '+name);}
  catch(e){failed++;console.log('FAIL '+name);console.log(e&&e.stack||e);}
}

class El{
  constructor(tag,doc){Object.assign(this,{tagName:tag,doc,children:[],parentNode:null,style:{},dataset:{},attrs:{},listeners:[],className:'',hidden:false,text:'',firstChild:{nodeValue:''}});}
  get classList(){
    const get=()=>this.className.split(' ').filter(Boolean),put=a=>{this.className=a.join(' ');};
    return {contains:c=>get().includes(c),add:(...c)=>put([...new Set([...get(),...c])]),remove:(...c)=>put(get().filter(x=>!c.includes(x))),
      toggle:(c,on=!get().includes(c))=>{put(get().filter(x=>x!==c).concat(on?[c]:[]));return on;}};
  }
  get textContent(){return this.text+this.children.map(c=>c.textContent).join('');}
  set textContent(v){this.replaceChildren();this.text=String(v);}
  setAttribute(k,v){this.attrs[k]=String(v);}
  append(...nodes){for(const n of nodes){n.remove();n.parentNode=this;this.children.push(n);}}
  appendChild(n){this.append(n);return n;}
  after(n){n.remove();const p=this.parentNode;n.parentNode=p;p.children.splice(p.children.indexOf(this)+1,0,n);}
  remove(){const p=this.parentNode;if(p){p.children.splice(p.children.indexOf(this),1);this.parentNode=null;}}
  replaceChildren(...nodes){for(const c of [...this.children])c.remove();this.text='';this.append(...nodes);}
  contains(n){for(;n;n=n.parentNode)if(n===this)return true;return false;}
  closest(){return null;}
  focus(){this.doc.activeElement=this;}
  getBoundingClientRect(){return {left:10,top:10,bottom:30,right:60,width:50,height:20};}
  addEventListener(type,fn,capture=false){this.listeners.push({type,fn,capture:capture===true});}
  dispatchEvent(e){for(const l of [...this.listeners])if(l.type===e.type)l.fn(e);return true;}
}
const all=n=>[n,...n.children.flatMap(all)];

// Dispatch with a capture and a bubble phase, as the browser does.
function fire(target,type,props={}){
  let stopped=false;
  const e={type,target,stopPropagation(){stopped=true;},preventDefault(){},...props};
  const path=[];for(let n=target;n;n=n.parentNode)path.push(n);
  const run=(n,capture)=>{if(!stopped)for(const l of [...n.listeners])if(l.type===type&&l.capture===capture)l.fn(e);};
  for(const n of [...path].reverse())run(n,true);
  for(const n of path)run(n,false);
}
const settle=()=>new Promise(r=>setImmediate(r));

const STATE={roles:['main','planner','explorer','worker','tester'],models:['inherit','haiku','sonnet','opus','fable','opusplan'],
  efforts:['low','medium','high','xhigh','max','none'],fallback:{main:false,planner:true,explorer:false,worker:false,tester:false}};
const MODELS=[
  {role:'main',live:'claude-opus-5-5',configured:'claude-opus-5-5',effort:'high'},
  {role:'planner',live:'claude-opus-5-5',configured:'opus',effort:'xhigh'},
  {role:'explorer',live:'claude-haiku-4-5-20251001',configured:'haiku',effort:null},
  {role:'worker',live:'claude-sonnet-5',configured:'sonnet',effort:'medium',via:'claude'},
  {role:'tester',live:'claude-sonnet-5',configured:'sonnet',effort:'low'},
  {role:'route',live:'neon',configured:'router',effort:'high'},
];

// Mount the layout with one attached session; POST answers what `post` returns, GET what `get` returns.
function setup({models=MODELS,post=()=>({ok:true}),get=()=>STATE}={}){
  const doc=new El('#document');doc.doc=doc;
  const ids={};
  const add=(id,parent)=>{const n=new El('div',doc);parent.append(n);ids[id]=n;return n;};
  doc.body=new El('body',doc);doc.append(doc.body);
  for(const id of ['ws','tray','panes-btn','outside'])add(id,doc.body);
  doc.getElementById=id=>ids[id]||null;
  doc.createElement=tag=>new El(tag,doc);
  globalThis.document=doc;
  globalThis.window={innerWidth:1200,innerHeight:800,addEventListener(){},getComputedStyle:()=>({})};
  const requests=[];
  const HX={
    paneMode(){},terminalEl:new El('div',doc),session:()=>'$3',sessions:()=>[{session:'$3',name:'alpha',models}],
    async feedRequest(type,{method,path,body}){
      requests.push({type,method,path,body});
      return {type,result:method==='GET'?await get(path):await post(path,body)};
    },
  };
  assert.ok(L.mount(HX),'mounts on the fake DOM');
  const chip=role=>all(ids.ws).find(n=>n.classList.contains('model-chip')&&n.textContent.startsWith(role+' '));
  const popovers=()=>all(doc.body).filter(n=>n.classList.contains('model-pop'));
  const control=name=>all(popovers()[0]).find(n=>n.name===name);
  const alert=()=>all(popovers()[0]).find(n=>n.attrs.role==='alert');
  const open=async role=>{fire(chip(role),'click');await settle();assert.equal(popovers().length,1,role+' popover opens');return popovers()[0];};
  const pick=async(name,value)=>{const c=control(name);c[name==='fallback'?'checked':'value']=value;fire(c,'change');await settle();};
  return {doc,outside:ids.outside,requests,posts:()=>requests.filter(r=>r.method==='POST'),chip,popovers,control,alert,open,pick};
}
const values=sel=>sel.children.map(o=>o.value).filter(Boolean);

async function test_chip_popover_opens_on_click(){
  const t=setup();
  assert.equal(t.requests.length,0,'rendering the chips sends nothing');
  const want={main:['opus','high',false],planner:['opus','xhigh',true],explorer:['haiku','none',false],worker:['sonnet','medium',false],tester:['sonnet','low',false]};
  for(const [role,[model,effort,on]] of Object.entries(want)){
    // Opening the next chip closes the popover before it: open() asserts exactly one.
    assert.equal(t.chip(role).style.cursor,'pointer',role);
    const pop=await t.open(role);
    assert.equal(pop.dataset.role,role);
    assert.equal(t.control('model').tagName,'select');assert.equal(t.control('effort').tagName,'select');
    assert.equal(t.control('fallback').type,'checkbox');
    assert.deepEqual(values(t.control('model')),STATE.models);
    assert.deepEqual(values(t.control('effort')),STATE.efforts);
    assert.deepEqual([t.control('model').value,t.control('effort').value,t.control('fallback').checked],[model,effort,on],role);
    assert.deepEqual(t.requests.at(-1),{type:'api',method:'GET',path:'/api/models/state?project=%243',body:undefined});
  }
  assert.equal(t.posts().length,0,'opening sends no change');

  await t.open('planner');
  await t.pick('model','sonnet');
  assert.deepEqual(t.posts().at(-1),{type:'api',method:'POST',path:'/api/models/set',body:{project:'$3',role:'planner',model:'sonnet',effort:'xhigh'}});
  await t.pick('effort','low');
  assert.deepEqual(t.posts().at(-1),{type:'api',method:'POST',path:'/api/models/set',body:{project:'$3',role:'planner',model:'sonnet',effort:'low'}});
  await t.pick('fallback',false);
  assert.deepEqual(t.posts().at(-1),{type:'api',method:'POST',path:'/api/models/fallback',body:{project:'$3',role:'planner',on:false}});
  assert.equal(t.posts().length,3);
  // Reopened before the next inventory: the values just set, not the old row.
  await t.open('main');await t.open('planner');
  assert.deepEqual([t.control('model').value,t.control('effort').value],['sonnet','low']);

  // A worker chip that shows a route run does not know the configured model: nothing is guessed or sent until both are picked.
  const r=setup({models:[{role:'worker',live:'neon',configured:'route',effort:'high',via:'route'}]});
  await r.open('worker');
  assert.deepEqual([r.control('model').value,r.control('effort').value],['','']);
  await r.pick('model','opus');
  assert.equal(r.posts().length,0);
  await r.pick('effort','high');
  assert.deepEqual(r.posts().map(p=>p.body),[{project:'$3',role:'worker',model:'opus',effort:'high'}]);
}

async function test_chip_popover_closes_on_escape(){
  const t=setup();
  let leaked=0;t.outside.addEventListener('keydown',()=>leaked++);
  t.outside.focus();
  await t.open('main');
  fire(t.popovers()[0],'keydown',{key:'a'});
  assert.equal(t.popovers().length,1,'another key keeps it open');
  fire(t.outside,'keydown',{key:'Escape'});
  assert.equal(t.popovers().length,0);
  assert.equal(leaked,0,'the Escape that closes it does not reach the focused element');
  assert.equal(t.doc.activeElement,t.outside,'focus goes back');
  fire(t.outside,'keydown',{key:'Escape'});
  assert.equal(leaked,1,'Escape is untouched with no popover open');
}

async function test_chip_popover_closes_on_outside_click(){
  const t=setup();
  await t.open('main');
  fire(t.control('model'),'click');
  assert.equal(t.popovers().length,1,'a click inside keeps it open');
  t.outside.addEventListener('click',e=>e.stopPropagation());
  fire(t.outside,'click');
  assert.equal(t.popovers().length,0);
}

async function test_plain_chip_not_clickable(){
  const t=setup();
  const route=t.chip('route');
  assert.equal(route.textContent,'route neon high');
  fire(route,'click');await settle();
  assert.equal(t.popovers().length,0);
  assert.equal(t.requests.length,0);
  assert.equal(route.listeners.length,0,'no handler');
  assert.deepEqual([route.style,route.attrs,route.className,route.tabIndex],[{},{},'model-chip',undefined],'markup unchanged');
  await t.open('main'); // the same click on a settable chip does open one
}

async function test_chip_popover_shows_error(){
  let post=()=>({ok:false,error:'x'});
  const t=setup({post:(...a)=>post(...a)});
  await t.open('main');
  assert.equal(t.alert().hidden,true);
  await t.pick('model','sonnet');
  assert.equal(t.posts().length,1);
  assert.equal(t.popovers().length,1,'stays open');
  assert.equal(t.alert().textContent,'x');assert.equal(t.alert().hidden,false);
  assert.equal(t.control('model').value,'opus','back to the model in force');
  assert.equal(t.control('model').disabled,false);
  post=()=>{throw new Error('feed request timed out');};
  await t.pick('fallback',true);
  assert.equal(t.popovers().length,1);
  assert.equal(t.alert().textContent,'feed request timed out');
  assert.equal(t.control('fallback').checked,false);
  post=()=>({ok:true});
  await t.pick('fallback',true);
  assert.equal(t.alert().hidden,true,'a good reply clears the error');
  assert.equal(t.control('fallback').checked,true);

  // A failed state request also shows its text; there is nothing to pick from, so the controls stay locked.
  const g=setup({get:()=>{throw new Error('unknown project');}});
  await g.open('main');
  assert.equal(g.alert().textContent,'unknown project');assert.equal(g.alert().hidden,false);
  assert.equal(g.control('model').disabled,true);
}

await check('test_chip_popover_opens_on_click',test_chip_popover_opens_on_click);
await check('test_chip_popover_closes_on_escape',test_chip_popover_closes_on_escape);
await check('test_chip_popover_closes_on_outside_click',test_chip_popover_closes_on_outside_click);
await check('test_plain_chip_not_clickable',test_plain_chip_not_clickable);
await check('test_chip_popover_shows_error',test_chip_popover_shows_error);

process.exit(failed?1:0);
