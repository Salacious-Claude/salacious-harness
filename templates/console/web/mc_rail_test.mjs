import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';

// Load the module through a data: URL in plain Node (no DOM): fails on a static import or top-level DOM access.
const src=await readFile(new URL('./mc_rail.js',import.meta.url),'utf8');
const css=await readFile(new URL('./mc_rail.css',import.meta.url),'utf8');
const load=async()=>import('data:text/javascript;base64,'+Buffer.from(src).toString('base64'));

assert(src.includes("'+ New session'"));
assert(src.includes("doc.dispatchEvent(new CustomEvent('hx:newsession'))"));
let failed=0;
async function check(name,fn){
  try{await fn();console.log('PASS '+name);}
  catch(e){failed++;console.log('FAIL '+name);console.log(e&&e.stack||e);}
}

let R;
await check('mc_rail.js imports through a data: URL without a DOM',async()=>{
  assert.equal(typeof globalThis.document,'undefined');
  assert.equal(typeof globalThis.window,'undefined');
  R=await load();
  assert.deepEqual(R.canonicalHiddenIds(['images','review']),['review']);
  assert.deepEqual(R.canonicalHiddenIds(['review']),['review']);
  for(const k of ['sessionLabel','setSessionLabel','cardModel','sparkPath','pushSample','peekLines','sysModel','gitModel','orderSessions','mount'])
    assert.equal(typeof R[k],'function',k);
  assert.ok(Array.isArray(R.SECTIONS)&&R.SECTIONS.includes('Sessions')&&R.SECTIONS.includes('System')&&R.SECTIONS.includes('Git'));
  assert.doesNotMatch(src,/^\s*import\s/m,'no static import');
});
if(!R){console.log('cannot continue without the module');process.exit(1);}
const {cardModel,sparkPath,pushSample,peekLines,sysModel,gitModel,orderSessions,mount}=R;
const NOW=1_000_000;
const st=(o={})=>({tokens:30000,zone:'OK',busy:'idle',model:'opus',time:NOW-10,...o});

await check('CTX_CEILING is 120000',()=>{
  assert.equal(R.CTX_CEILING,120000);
  assert.match(src,/CTX_CEILING *= *120000/);
  assert.doesNotMatch(src,/150000/);
});

await check('cardModel: gives stateClass, stateLabel and ring value per session status',()=>{
  const idle=cardModel({session:'$1',name:'alpha'},st(),NOW);
  assert.deepEqual(
    {name:idle.name,ring:idle.ring,ringPct:idle.ringPct,tone:idle.tone,dot:idle.dot,stateClass:idle.stateClass,stateLabel:idle.stateLabel,needsOwner:idle.needsOwner,stale:idle.stale},
    {name:'alpha',ring:0.25,ringPct:25,tone:'blue',dot:'idle',stateClass:'idle',stateLabel:'idle',needsOwner:false,stale:false});

  const busy=cardModel({session:'$2',name:'beta',status:st({busy:'busy',tokens:75000})},undefined,NOW);
  assert.equal(busy.stateClass,'working');
  assert.equal(busy.stateLabel,'working');
  assert.equal(busy.dot,'busy');
  assert.equal(busy.ring,0.63);
  assert.equal(busy.ringPct,63);

  const comp=cardModel({session:'$3',name:'gamma',status:st({busy:'compacting'})},null,NOW);
  assert.equal(comp.stateClass,'working');
  assert.equal(comp.dot,'busy');
});

await check('cardModel: near/over/hard ceiling tones and ring values',()=>{
  const near=cardModel({session:'$1',name:'a'},st({tokens:110000,zone:'NEAR CEILING'}),NOW);
  assert.equal(near.tone,'amber');assert.equal(near.zone,'near');assert.equal(near.ringPct,92);assert.equal(near.ring,0.92);
  assert.equal(cardModel({session:'$1',name:'a',ceiling:1e6},st({tokens:100000,zone:'NEAR CEILING'}),NOW).tone,'amber');
  assert.equal(cardModel({session:'$1',name:'a'},st({tokens:105000}),NOW).tone,'amber');

  const over=cardModel({session:'$1',name:'a'},st({tokens:160000,zone:'OVER CEILING'}),NOW);
  assert.equal(over.tone,'red');assert.equal(over.zone,'over');assert.equal(over.ringPct,100);assert.equal(over.ring,1);
  const big=cardModel({session:'$1',name:'a',ceiling:1e6},st({tokens:200000,zone:'OVER CEILING'}),NOW);
  assert.equal(big.tone,'red');assert.ok(big.ringPct>=90&&big.ring>=0.9);

  const hard=cardModel({session:'$1',name:'a',ceiling:1e6},st({tokens:10000,zone:'HARD CAP'}),NOW);
  assert.equal(hard.tone,'red');assert.equal(hard.zone,'hard');assert.equal(hard.ringPct,100);assert.equal(hard.ring,1);
});

await check('cardModel: stale from flag or age, attention sets need stateClass',()=>{
  const a=cardModel({session:'$1',name:'a'},st({stale:true}),NOW);
  assert.equal(a.stale,true);assert.equal(a.dot,'stale');assert.equal(a.stateClass,'idle');assert.equal(a.stateLabel,'stale');
  const b=cardModel({session:'$1',name:'a'},st({time:NOW-3600}),NOW);
  assert.equal(b.stale,true);assert.equal(b.age,'1h');
  assert.equal(cardModel({session:'$1',name:'a'},st({time:NOW-60}),NOW).stale,false);

  for(const kind of ['permission','input','waiting']){
    const m=cardModel({session:'$1',name:'a',attention:kind},st({busy:'busy',stale:true}),NOW);
    assert.equal(m.needsOwner,true);
    assert.equal(m.stateClass,'need');
    assert.equal(m.stateLabel,'needs you');
    assert.equal(m.dot,'attn');
    assert.equal(m.attention,kind);
  }
  assert.equal(cardModel({session:'$1',name:'a',attention:''},st(),NOW).needsOwner,false);
});

await check('cardModel: missing data stays finite and safe',()=>{
  for(const [s,t] of [[undefined,undefined],[null,null],[{},{}],[{session:'$9'},null],['x',7]]){
    const m=cardModel(s,t,NOW);
    assert.equal(typeof m.name,'string');
    assert.ok(Number.isFinite(m.ringPct)&&Number.isFinite(m.ring));
    assert.ok(['blue','amber','red','none'].includes(m.tone));
    assert.ok(['attn','busy','stale','idle','none'].includes(m.dot));
    assert.ok(['need','working','idle'].includes(m.stateClass));
    assert.equal(typeof m.needsOwner,'boolean');assert.equal(typeof m.stale,'boolean');
  }
  const m=cardModel({session:'$9'},null,NOW);
  assert.equal(m.name,'$9');assert.equal(m.tone,'none');assert.equal(m.dot,'none');assert.equal(m.ringPct,0);assert.equal(m.ring,0);
  assert.equal(cardModel({session:'$1',name:'a'},st({tokens:null}),NOW).tone,'none');
});

const nums=d=>(d.match(/-?\d+(\.\d+)?(e[-+]?\d+)?|NaN|Infinity/g)||[]);
const finitePath=d=>{assert.equal(typeof d,'string');assert.match(d,/^M/);const n=nums(d);assert.ok(n.length>=4,d);for(const x of n)assert.ok(Number.isFinite(Number(x)),d);};

await check('sparkPath: 0, 1 and N samples are finite paths inside the box',()=>{
  for(const v of [[],undefined,null,[NaN,Infinity]])finitePath(sparkPath(v,120,34));
  assert.equal(sparkPath([],120,34),'M0 34 L120 34');
  const one=sparkPath([50],120,34);finitePath(one);assert.equal(one,'M0 17 L120 17');
  const many=sparkPath([0,25,50,100,250,-5],120,34);finitePath(many);
  const n=nums(many).map(Number);
  for(let i=0;i<n.length;i+=2){assert.ok(n[i]>=0&&n[i]<=120);assert.ok(n[i+1]>=0&&n[i+1]<=34);}
  assert.equal(n.length,12);
  finitePath(sparkPath([1,2,3],0,NaN));
  finitePath(sparkPath([0,0,0],120,34));
});

await check('pushSample caps the buffer and drops non-finite values',()=>{
  const b=[];
  for(let i=0;i<100;i++)assert.equal(pushSample(b,i,10),b);
  assert.equal(b.length,10);assert.deepEqual(b,[90,91,92,93,94,95,96,97,98,99]);
  pushSample(b,NaN,10);pushSample(b,null,10);pushSample(b,undefined,10);pushSample(b,'x',10);
  assert.equal(b.length,10);assert.equal(b.at(-1),99);
  pushSample(b,'7',3);assert.deepEqual(b,[98,99,7]);
  const fresh=pushSample(null,5,4);assert.deepEqual(fresh,[5]);
  const def=[];for(let i=0;i<200;i++)pushSample(def,i);assert.equal(def.length,R.SPARK_MAX);
});

await check('peekLines: last n non-blank lines without escapes',()=>{
  assert.deepEqual(peekLines('a\nb\nc\nd',2),['c','d']);
  assert.deepEqual(peekLines('one\r\ntwo\r\n\r\n  \n',3),['one','two']);
  assert.deepEqual(peekLines('\x1b[31mred\x1b[0m  \n\x1b]0;title\x07plain\tx',5),['red','plain x']);
  assert.deepEqual(peekLines('a\nb\nc\nd\ne'),['c','d','e']);
  for(const v of [undefined,null,'',42,{},[]])assert.deepEqual(peekLines(v,3),[]);
});

await check('sysModel reads gpu, vram, ram, cpu, Local AI rows and spend guard',()=>{
  const G=1024**3;
  const frame={
    type:'system',
    gpu:{name:'RTX 4080',temperature:61,percent:42,used:6*G,total:16*G},
    ram:{used:16*G,total:64*G},
    cpu:27.6,
    ai:[
      {name:'ComfyUI',state:'running',detail:'queue 1',log:true},
      {name:'Ollama',probe:'ollama',state:'running',detail:'qwen3.5:9b 6.6 GB',log:true},
    ],
    banners:[{kind:'spend',title:'Spend guard tripped',detail:'cap'}],
  };
  const s=sysModel(frame);
  assert.equal(s.gpuName,'RTX 4080');
  assert.equal(s.temp,61);
  assert.equal(s.gpuPct,42);
  assert.deepEqual(s.vram,{used:6,total:16,pct:38});
  assert.deepEqual(s.ram,{used:16,total:64,pct:25});
  assert.equal(s.cpuPct,28);
  assert.equal(s.ai.length,2);
  assert.equal(s.ai[0].name,'ComfyUI');
  assert.equal(s.ai[0].log,true);
  assert.equal(s.ollama.text,'qwen3.5:9b 6.6 GB');
  assert.equal(s.ollama.state,'running');
  assert.equal(s.spend.tripped,true);
  assert.match(s.spend.text,/cap/);

  // HX.spendGuard() string overrides when provided.
  const sg=sysModel({type:'system'},'Daily limit: $25');
  assert.equal(sg.spend.tripped,true);
  assert.equal(sg.spend.text,'Daily limit: $25');

  const e=sysModel(null);
  assert.equal(e.gpuPct,null);assert.equal(e.vram,null);assert.equal(e.ram,null);assert.equal(e.cpuPct,null);
  assert.deepEqual(e.ai,[]);assert.equal(e.ollama.state,'absent');assert.equal(e.spend.tripped,false);
  assert.equal(sysModel({ai:[{name:'Ollama',state:'idle',detail:''}]}).ollama.text,'idle');
});

await check('gitModel reads sample git frames',()=>{
  const g=gitModel({type:'git',top:'/r',branch:'main',dirty:4,ahead:2,behind:0,commits:['abc123 first','def second']});
  assert.deepEqual(g,{repo:true,branch:'main',head:'abc123 first',modified:4,untracked:null,ahead:2,behind:0});
  assert.equal(gitModel({top:'/r',branch:'x',dirty:'1000+',commits:[]}).modified,'1000+');
  assert.equal(gitModel({top:'/r',modified:3,untracked:5,dirty:8}).untracked,5);
  assert.equal(gitModel({top:null}).repo,false);
  assert.equal(gitModel(undefined).repo,true);
});

await check('orderSessions follows saved order by session id or name, unknown last',()=>{
  const list=[{session:'a',name:'alpha'},{session:'b',name:'beta'},{session:'c',name:'gamma'},{session:'d',name:'delta'}];
  assert.deepEqual(orderSessions(list,['c','a']).map(s=>s.session),['c','a','b','d']);
  assert.deepEqual(orderSessions(list,['delta','beta']).map(s=>s.session),['d','b','a','c']);
  assert.deepEqual(orderSessions(list,null).map(s=>s.session),['a','b','c','d']);
  assert.deepEqual(orderSessions(null,['a']),[]);
});

await check('mount without a DOM returns null',()=>{
  assert.equal(mount({}),null);assert.equal(mount(null),null);
});

// Minimal DOM stub matching index.html (aside#sessions, #hx-hosts children, #settings-sections).
function makeStubDom({stored={}}={}){
  function matchSimple(el,part){
    const m=/^([a-z0-9-]+)?(?:#([a-zA-Z0-9_-]+))?((?:\.[a-zA-Z0-9_-]+)*)((?:\[[^\]]+\])*)$/.exec(part);
    if(!m)return false;
    const [,tag,id,cls,attrs]=m;
    if(tag&&el.tagName!==tag.toUpperCase())return false;
    if(id&&el.id!==id)return false;
    if(cls){for(const c of cls.slice(1).split('.'))if(!el.classList.contains(c))return false;}
    if(attrs){
      for(const am of attrs.matchAll(/\[([^=\]]+)(?:=["']?([^"'\]]*)["']?)?\]/g)){
        const v=el.getAttribute(am[1]);
        if(v===null)return false;
        if(am[2]!==undefined&&v!==am[2])return false;
      }
    }
    return true;
  }
  function matchSelector(el,sel){
    const parts=sel.trim().split(/\s+/);
    if(!matchSimple(el,parts[parts.length-1]))return false;
    let cur=el.parentNode;
    for(let i=parts.length-2;i>=0;i--){
      while(cur&&!matchSimple(cur,parts[i]))cur=cur.parentNode;
      if(!cur)return false;
      cur=cur.parentNode;
    }
    return true;
  }
  function walk(node,out=[]){
    for(const c of node.children){out.push(c);walk(c,out);}
    return out;
  }
  class StubEl{
    constructor(tag){
      this.tagName=tag.toUpperCase();
      this.id='';
      this._classes=new Set();
      this.dataset={};
      this.style={};
      this._attrs=new Map();
      this.hidden=false;
      this.title='';
      this.textContent='';
      this.checked=false;
      this.open=false;
      this.type='';
      this.tabIndex=0;
      this.parentNode=null;
      this.children=[];
      this.listeners=[];
      this.classList={
        add:(...cs)=>{for(const c of cs)if(c)this._classes.add(c);},
        remove:(...cs)=>{for(const c of cs)this._classes.delete(c);},
        contains:c=>this._classes.has(c),
        toggle:(c,force)=>{
          const on=force===undefined?!this._classes.has(c):!!force;
          if(on)this._classes.add(c);else this._classes.delete(c);
          return on;
        },
      };
    }
    get className(){return [...this._classes].join(' ');}
    set className(v){this._classes=new Set(String(v||'').trim().split(/\s+/).filter(Boolean));}
    get nextSibling(){
      if(!this.parentNode)return null;
      const i=this.parentNode.children.indexOf(this);
      return i>=0&&i+1<this.parentNode.children.length?this.parentNode.children[i+1]:null;
    }
    setAttribute(k,v){
      const s=String(v);
      this._attrs.set(k,s);
      if(k==='id')this.id=s;
      if(k==='class')this.className=s;
      if(k.startsWith('data-'))this.dataset[k.slice(5)]=s;
    }
    getAttribute(k){
      if(this._attrs.has(k))return this._attrs.get(k);
      if(k.startsWith('data-')){
        const dk=k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase());
        if(dk in this.dataset)return String(this.dataset[dk]);
      }
      return null;
    }
    appendChild(c){if(c.parentNode)c.remove();c.parentNode=this;this.children.push(c);return c;}
    append(...ns){for(const n of ns)this.appendChild(n);}
    insertBefore(c,ref){
      if(c.parentNode)c.remove();
      c.parentNode=this;
      const i=ref?this.children.indexOf(ref):-1;
      if(i<0)this.children.push(c);else this.children.splice(i,0,c);
      return c;
    }
    replaceChildren(...ns){
      for(const c of this.children)c.parentNode=null;
      this.children=[];
      for(const n of ns)this.appendChild(n);
    }
    remove(){
      if(!this.parentNode)return;
      const i=this.parentNode.children.indexOf(this);
      if(i>=0)this.parentNode.children.splice(i,1);
      this.parentNode=null;
    }
    getBoundingClientRect(){return {left:0,top:24,right:220,bottom:84,width:220,height:60};}
    querySelector(sel){return walk(this).find(n=>matchSelector(n,sel))||null;}
    querySelectorAll(sel){return walk(this).filter(n=>matchSelector(n,sel));}
    addEventListener(type,fn,opts){this.listeners.push({type,fn,opts});}
    dispatchEvent(ev){
      const e=ev||{};
      if(!e.preventDefault)e.preventDefault=()=>{};
      for(const l of this.listeners)if(l.type===e.type)l.fn(e);
      return true;
    }
    click(){return this.dispatchEvent({type:'click',target:this});}
  }
  const el=(tag,{id,cls,text,hidden}={})=>{
    const n=new StubEl(tag);
    if(id)n.id=id;if(cls)n.className=cls;if(text!=null)n.textContent=text;if(hidden)n.hidden=true;
    return n;
  };

  const body=el('body');
  const app=el('div',{id:'app'});
  const main=el('main');
  const sessions=el('aside',{id:'sessions',cls:'sessions'});
  const ws=el('section',{id:'ws',cls:'ws'});
  main.append(sessions,ws);
  app.appendChild(main);

  const hosts=el('div',{id:'hx-hosts',hidden:true});
  const hostChildren={};
  for(const id of ['fleet','git','ai','system','allow-bars']){
    hostChildren[id]=el('div',{id,text:'legacy-'+id});
    hosts.appendChild(hostChildren[id]);
  }

  const settings=el('div',{id:'settings',cls:'overlay',hidden:true});
  const settingsSections=el('fieldset',{id:'settings-sections'});
  settingsSections.appendChild(el('legend',{text:'Left column sections'}));
  settings.appendChild(settingsSections);

  body.append(app,hosts,settings);

  const kv=new Map(Object.entries(stored));
  const localStorage={
    getItem:k=>kv.has(k)?kv.get(k):null,
    setItem:(k,v)=>{kv.set(k,String(v));},
    removeItem:k=>{kv.delete(k);},
  };
  const docListeners=[],winListeners=[],intervals=[],timeouts=[];
  const doc={
    body,hidden:false,
    createElement(tag){return new StubEl(tag);},
    createElementNS(_ns,tag){return new StubEl(tag);},
    getElementById(id){return walk(body).find(n=>n.id===id)||null;},
    querySelector(sel){return walk(body).find(n=>matchSelector(n,sel))||null;},
    querySelectorAll(sel){return walk(body).filter(n=>matchSelector(n,sel));},
    addEventListener(type,fn,opts){docListeners.push({type,fn,opts});},
    dispatchEvent(ev){for(const l of docListeners)if(l.type===ev.type)l.fn(ev);return true;},
  };
  const win={
    innerHeight:900,localStorage,
    addEventListener(type,fn,opts){winListeners.push({type,fn,opts});},
    dispatchEvent(ev){for(const l of winListeners)if(l.type===ev.type)l.fn(ev);return true;},
    setInterval(fn,ms){const h={fn,ms,unref(){}};intervals.push(h);return h;},
    setTimeout(fn,ms){const h={fn,ms,unref(){}};timeouts.push(h);return h;},
  };
  return {doc,win,body,sessions,hosts,hostChildren,settings,settingsSections,localStorage,intervals,timeouts};
}

await check('mount targets #sessions, renders cards/System/Git/Details from HX getters, leaves #hx-hosts untouched',()=>{
  const G=1024**3;
  const liveNow=Math.floor(Date.now()/1000);
  const dom=makeStubDom({stored:{'sections-hidden':JSON.stringify(['Details','images','review'])}});
  const opened=[],logsOpened=[];
  const state={
    cur:'$1',
    sessions:[
      {session:'$1',name:'DemoGame',status:{tokens:45000,zone:'OK',busy:'busy',model:'opus',time:liveNow-5}},
      {session:'$2',name:'demo-sim',attention:'permission',status:{tokens:110000,zone:'NEAR CEILING',busy:'idle',model:'sonnet',time:liveNow-20}},
      {session:'$3',name:'demo2',status:{tokens:0,zone:'OK',busy:'idle',model:'haiku',time:liveNow-30}},
    ],
    statusBy:{
      '$1':{tokens:45000,zone:'OK',busy:'busy',model:'opus',time:liveNow-5},
      '$2':{tokens:110000,zone:'NEAR CEILING',busy:'idle',model:'sonnet',time:liveNow-20},
      '$3':{tokens:0,zone:'OK',busy:'idle',model:'haiku',time:liveNow-30},
    },
    system:{
      type:'system',
      gpu:{name:'RTX 4080',temperature:58,percent:35,used:4*G,total:16*G},
      ram:{used:20*G,total:64*G},
      cpu:18.4,
      ai:[
        {name:'Ollama',probe:'ollama',state:'running',detail:'qwen3.5:9b',log:true},
        {name:'ComfyUI',state:'stopped',detail:'stopped',log:false},
      ],
      banners:[],
    },
    git:{type:'git',top:'/repo',branch:'main',modified:4,untracked:2,ahead:1,behind:0,commits:['3b4bce4 feat']},
    fleet:[
      {session:'$1',name:'DemoGame',pct:30,tokens:45000,zone:'',model:'opus',age:'5s',cp:'12m',peek:'\x1b[32mPASS\x1b[0m\nline two'},
      {session:'$2',name:'demo-sim',pct:73,tokens:110000,zone:'near',model:'sonnet',age:'20s',cp:''},
    ],
    allowance:[
      {group:'Claude',label:'5h',pct:61,tone:'amber',reset:'Resets 3h 40m'},
      {group:'Codex',label:'wk',pct:100,tone:'red',reset:'Resets Sat'},
    ],
    spendGuard:null,
  };
  const hx={
    sessions:()=>state.sessions,
    statusBy:state.statusBy,
    session:()=>state.cur,
    open:id=>{opened.push(id);state.cur=id;},
    system:()=>state.system,
    git:()=>state.git,
    fleet:()=>state.fleet,
    allowance:()=>state.allowance,
    spendGuard:()=>state.spendGuard,
    openLog:name=>logsOpened.push(name),
    fit:()=>{},
  };
  const prevDoc=globalThis.document,prevWin=globalThis.window;
  globalThis.document=dom.doc;globalThis.window=dom.win;
  try{
    const ret=mount(hx);
    assert.equal(ret,dom.sessions,'mount returns existing aside#sessions');
    assert.equal(mount(hx),dom.sessions,'second mount is idempotent');

    // #hx-hosts children untouched.
    for(const [id,el] of Object.entries(dom.hostChildren)){
      assert.equal(el.parentNode,dom.hosts,`#${id} stays inside #hx-hosts`);
      assert.equal(el.textContent,'legacy-'+id,`#${id} content untouched`);
    }

    // Headings (.side-h).
    const headings=dom.sessions.querySelectorAll('.side-h').map(h=>h.textContent);
    assert.ok(headings.includes('Sessions')&&headings.includes('System'));

    // Session cards (.sess.glass).
    const cards=dom.sessions.querySelectorAll('.sess');
    assert.equal(cards.length,3);
    assert.equal(cards[0].classList.contains('glass'),true);
    assert.equal(cards[0].classList.contains('on'),true,'active session has .on');
    assert.equal(cards[0].classList.contains('working'),true,'busy session has .working');
    assert.equal(cards[1].classList.contains('need'),true,'attention session has .need');
    assert.equal(cards[1].dataset.tone,'amber');
    assert.equal(cards[2].classList.contains('idle'),true,'idle session has .idle');

    // Click switches session via HX.open.
    cards[1].click();
    assert.deepEqual(opened,['$2']);
    assert.equal(cards[1].classList.contains('on'),true);
    assert.equal(cards[0].classList.contains('on'),false);

    // Hover peek shows lines and hides on leave.
    const peek=dom.body.querySelector('.rail-peek');
    assert.ok(peek,'floating peek element exists');
    assert.equal(peek.hidden,true);
    cards[0].dispatchEvent({type:'pointerenter'});
    assert.equal(peek.hidden,false);
    assert.match(peek.children.map(c=>c.textContent).join('\n'),/PASS/);
    cards[0].dispatchEvent({type:'pointerleave'});
    assert.equal(peek.hidden,true);

    // System .mini.glass rendered from HX.system() + HX.spendGuard().
    const sysPanel=dom.sessions.querySelector('[data-panel="system"]');
    assert.ok(sysPanel&&sysPanel.classList.contains('mini')&&sysPanel.classList.contains('glass'));
    const sysRows=sysPanel.querySelectorAll('.row');
    const sysText=sysRows.map(r=>r.children[0].textContent+':'+r.children[1].textContent).join(' | ');
    assert.match(sysText,/GPU · RTX 4080 · 58°C:35%/);
    assert.match(sysText,/VRAM:4\.0 \/ 16\.0 GB/);
    assert.match(sysText,/RAM:20\.0 \/ 64\.0 GB/);
    assert.match(sysText,/CPU:18%/);
    assert.match(sysText,/Ollama:qwen3\.5:9b/);
    assert.match(sysText,/ComfyUI:stopped/);
    assert.match(sysText,/Spend guard:ok/);
    // Clicking clickable Local AI row opens its log.
    const ollamaRow=sysPanel.querySelector('.row.ai-log');
    assert.ok(ollamaRow);
    ollamaRow.click();
    assert.deepEqual(logsOpened,['Ollama']);

    // Re-render System on hx:frame type 'system' with spend guard tripped.
    state.spendGuard='Spend guard tripped: cap';
    state.system={...state.system,gpu:{...state.system.gpu,percent:88},cpu:91};
    dom.doc.dispatchEvent({type:'hx:frame',detail:{type:'system'}});
    assert.equal(sysPanel.querySelector('.row.guard-tripped b').textContent,'tripped');
    const sparkPathD=sysPanel.querySelector('.spark-line').getAttribute('d');
    assert.match(sparkPathD,/^M/);

    // Git .mini.glass rendered from HX.git() and re-rendered on hx:frame type 'git'.
    const gitPanel=dom.sessions.querySelector('[data-panel="git"]');
    assert.ok(gitPanel&&gitPanel.classList.contains('mini')&&gitPanel.classList.contains('glass'));
    const gitRows=gitPanel.querySelectorAll('.row');
    assert.equal(gitRows[0].children[0].textContent,'git · main');
    assert.equal(gitRows[0].children[1].textContent,'3b4bce4');
    assert.equal(gitRows[1].children[1].textContent,'4');
    assert.equal(gitRows[2].children[1].textContent,'2');
    assert.equal(gitRows[3].children[1].textContent,'1');
    state.git={type:'git',top:null};
    dom.doc.dispatchEvent({type:'hx:frame',detail:{type:'git'}});
    assert.equal(gitPanel.classList.contains('no-repo'),true);
    assert.equal(gitRows[0].children[1].textContent,'Not a Git repo');

    // Details draws from HX.fleet() and HX.allowance().
    const details=dom.sessions.querySelector('.rail-details');
    assert.equal(details.hidden,true,'honours initial sections-hidden from localStorage');
    assert.deepEqual(JSON.parse(dom.localStorage.getItem('sections-hidden')),['Details','review']);
    dom.localStorage.setItem('sections-hidden',JSON.stringify(['Details','images','review']));
    dom.win.dispatchEvent({type:'storage',key:'sections-hidden'});
    assert.deepEqual(JSON.parse(dom.localStorage.getItem('sections-hidden')),['Details','review']);

    assert.equal(details.querySelectorAll('.rail-fleet-item').length,2);
    assert.equal(details.querySelectorAll('.rail-allow-group').length,2);

    // Re-render on hx:frame inventory and limits.
    state.sessions=[...state.sessions,{session:'$4',name:'extra',status:{tokens:15000,zone:'OK',busy:'idle',model:'opus',time:liveNow-2}}];
    dom.doc.dispatchEvent({type:'hx:frame',detail:{type:'inventory'}});
    assert.equal(dom.sessions.querySelectorAll('.sess').length,4);
    state.allowance=[...state.allowance,{group:'Gemini',label:'Lite',pct:20,tone:'blue',reset:'100/500'}];
    dom.doc.dispatchEvent({type:'hx:frame',detail:{type:'limits'}});
    assert.equal(details.querySelectorAll('.rail-allow-group').length,3);

    // Settings 'Left column sections' checkboxes toggle section visibility and persist.
    const checks=dom.settingsSections.querySelectorAll('input');
    assert.equal(checks.length,R.SECTIONS.length);
    const gitCheck=checks.find(c=>c.dataset.section==='Git');
    assert.equal(gitCheck.checked,true);
    gitCheck.checked=false;
    gitCheck.dispatchEvent({type:'change'});
    assert.equal(dom.sessions.querySelector('[data-section="Git"]').hidden,true);
    assert.ok(JSON.parse(dom.localStorage.getItem('sections-hidden')).includes('Git'));
  }finally{
    if(prevDoc===undefined)delete globalThis.document;else globalThis.document=prevDoc;
    if(prevWin===undefined)delete globalThis.window;else globalThis.window=prevWin;
  }
});

await check('source contract: mounts on #sessions, no #row/#side or #hx-hosts child lookups',()=>{
  assert.match(src,/getElementById\(\s*['"]sessions['"]\s*\)/);
  assert.doesNotMatch(src,/getElementById\(\s*['"](row|side|fleet|git|ai|system|allow-bars|tabrow|mc-rail|alerts-section)['"]\s*\)/);
  assert.doesNotMatch(src,/(querySelector(All)?|closest)\(\s*['"`][^'"`]*#(row|side|fleet|git|ai|system|tabrow|mc-rail)(?![\w-])/);
  for(const s of ["'hx:frame'","'inventory'","'system'","'git'","'limits'","'sections-hidden'","'settings-sections'"])
    assert.ok(src.includes(s),s);
});

await check('css uses console.css tokens only, no hex colours, no legacy variables or #row/#side selectors',()=>{
  assert.doesNotMatch(css,/#[0-9a-fA-F]{3,8}\b/,'no hex colour');
  assert.doesNotMatch(css,/--(c-[0-9a-f]|bg-|mc-glass-|mc-radius|mc-dur|mc-ease|mc-glow|border-|font-ui|ok\b|warn\b|fg\b)/,'no legacy CSS tokens');
  assert.doesNotMatch(css,/#(row|side|tabrow|mc-rail|alerts-section)\b/,'no legacy selectors');
  assert.match(css,/\.sess\.working\b/);
  assert.match(css,/\.sess\.need\b/);
  assert.match(css,/\.rail-peek\b/);
  assert.match(css,/\.spark-line\b/);
  assert.match(css,/prefers-reduced-motion:\s*reduce/);
});

await check('sessionLabel/setSessionLabel: console-only nickname keyed by tmux name; blank or same name resets',()=>{
  const {sessionLabel,setSessionLabel}=R;
  assert.equal(sessionLabel('demo',null),'demo');
  assert.equal(sessionLabel('demo',{demo:'  Demo sim  '}),'Demo sim');
  assert.equal(sessionLabel('demo',{demo:'   '}),'demo');
  assert.equal(sessionLabel('toString',{}),'toString');
  const a=setSessionLabel({},'demo','Sim');
  assert.deepEqual(a,{demo:'Sim'});
  assert.deepEqual(setSessionLabel(a,'demo',''),{});
  assert.deepEqual(setSessionLabel(a,'demo','demo'),{});
  assert.deepEqual(a,{demo:'Sim'},'input not mutated');
  assert.equal(setSessionLabel({},'x','y'.repeat(99)).x.length,60);
  assert.deepEqual(setSessionLabel({},'','y'),{});
});

await check('right-click a session card: Rename edits the label inline, Enter saves to localStorage, Reset name clears it',()=>{
  const dom=makeStubDom({stored:{'mc-session-labels':JSON.stringify({demo2:'Viking'})}});
  const opened=[];
  const sessions=[{session:'$1',name:'DemoGame',status:{tokens:1000,zone:'OK',busy:'idle',model:'opus',time:Math.floor(Date.now()/1000)}},
    {session:'$3',name:'demo2',status:{tokens:0,zone:'OK',busy:'idle',model:'haiku',time:Math.floor(Date.now()/1000)}}];
  const hx={session:()=>'$1',sessions:()=>sessions,statusBy:null,openSession:id=>opened.push(id),system:()=>null,git:()=>null,
    fleet:()=>[],allowance:()=>null,spendGuard:()=>null,openLog:()=>{},fit:()=>{}};
  const prevDoc=globalThis.document,prevWin=globalThis.window;
  globalThis.document=dom.doc;globalThis.window=dom.win;
  try{
    mount(hx);
    const name=id=>dom.sessions.querySelectorAll('.sess').find(c=>c.dataset.session===id).querySelector('b');
    assert.equal(name('$3').textContent,'Viking','stored label shown');
    assert.equal(name('$1').textContent,'DemoGame');
    const card=dom.sessions.querySelectorAll('.sess').find(c=>c.dataset.session==='$1');
    let prevented=false;
    card.dispatchEvent({type:'contextmenu',target:card,clientX:30,clientY:40,preventDefault(){prevented=true;}});
    assert.ok(prevented,'native menu suppressed');
    const menu=dom.doc.body.querySelector('.rail-menu');
    assert.ok(menu,'menu shown');
    const items=menu.querySelectorAll('.rail-menu-item').map(b=>b.textContent);
    assert.deepEqual(items,['Rename'],'no Reset for an unlabeled session');
    menu.querySelector('.rail-menu-item').click();
    assert.equal(dom.doc.body.querySelector('.rail-menu'),null,'menu closes');
    const input=card.querySelector('.sess-rename');
    assert.ok(input,'inline field');
    assert.equal(input.value,'DemoGame');
    input.value='  Game  ';
    let stopped=false;
    input.dispatchEvent({type:'keydown',key:'Enter',target:input,preventDefault(){},stopPropagation(){stopped=true;}});
    assert.ok(stopped,'Enter does not reach the card (no session open)');
    assert.deepEqual(opened,[]);
    assert.equal(card.querySelector('.sess-rename'),null,'field removed');
    assert.equal(name('$1').textContent,'Game');
    assert.deepEqual(JSON.parse(dom.localStorage.getItem('mc-session-labels')),{demo2:'Viking',DemoGame:'Game'});
    // Escape cancels.
    card.dispatchEvent({type:'contextmenu',target:card,clientX:1,clientY:1,preventDefault(){}});
    const m2=dom.doc.body.querySelector('.rail-menu');
    assert.deepEqual(m2.querySelectorAll('.rail-menu-item').map(b=>b.textContent),['Rename','Reset name (DemoGame)']);
    m2.querySelectorAll('.rail-menu-item')[0].click();
    const in2=card.querySelector('.sess-rename');in2.value='Nope';
    in2.dispatchEvent({type:'keydown',key:'Escape',target:in2,preventDefault(){},stopPropagation(){}});
    assert.equal(name('$1').textContent,'Game','Escape keeps the old label');
    // Reset name.
    card.dispatchEvent({type:'contextmenu',target:card,clientX:1,clientY:1,preventDefault(){}});
    dom.doc.body.querySelector('.rail-menu').querySelectorAll('.rail-menu-item')[1].click();
    assert.equal(name('$1').textContent,'DemoGame');
    assert.deepEqual(JSON.parse(dom.localStorage.getItem('mc-session-labels')),{demo2:'Viking'});
  }finally{globalThis.document=prevDoc;globalThis.window=prevWin;}
});

if(failed){console.log(failed+' mc_rail test(s) failed');process.exit(1);}
console.log('all mc_rail tests passed');
assert(src.includes("item('Close project'"));
assert(src.includes("item('Delete project…'"));
assert(src.includes('if(rec.tmux&&hx.projectActions)'));
