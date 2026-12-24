import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';

// Load module source through data: URLs in plain Node (no DOM). This fails if
// either module touches window or document at top level or has a static import.
const src=async name=>readFile(new URL('./'+name,import.meta.url),'utf8');
const load=async name=>import('data:text/javascript;base64,'+Buffer.from(await src(name)).toString('base64'));

let failed=0;
async function check(name,fn){
  try{await fn();console.log('PASS '+name);}
  catch(e){failed++;console.log('FAIL '+name);console.log(e&&e.stack||e);}
}

let fx,boot;
await check('mc_fx.js and mc_boot.js import through data: URLs without a DOM',async()=>{
  assert.equal(typeof globalThis.document,'undefined');
  assert.equal(typeof globalThis.window,'undefined');
  fx=await load('mc_fx.js');
  boot=await load('mc_boot.js');
  for(const k of ['frameInterval','flipDelta','magnetOffset','countUp','gaugeTone','createTicker','toastPath','bezierPoint','toastTarget','isTransientConn','connToastTarget','bootText','mount'])
    assert.equal(typeof fx[k],'function',k);
  for(const k of ['bootModules','MANIFEST'])assert.ok(k in boot,k);
});
if(!fx||!boot){console.log('fails=1');process.exit(1);}

await check('frameInterval 33 focused, 1000 unfocused, Infinity hidden and reduced',()=>{
  const {frameInterval}=fx;
  assert.equal(frameInterval({focused:true,visible:true,reduced:false}),33);
  assert.equal(frameInterval({focused:false,visible:true,reduced:false}),1000);
  assert.equal(frameInterval({focused:true,visible:false,reduced:false}),Infinity);
  assert.equal(frameInterval({focused:false,visible:false,reduced:false}),Infinity);
  assert.equal(frameInterval({focused:true,visible:true,reduced:true}),Infinity);
  assert.equal(frameInterval({focused:false,visible:true,reduced:true}),Infinity);
});

await check('flipDelta translate and scale',()=>{
  const {flipDelta}=fx;
  assert.deepEqual(flipDelta({left:10,top:20,width:200,height:100},{left:60,top:5,width:100,height:50}),{dx:-50,dy:15,sx:2,sy:2});
  assert.deepEqual(flipDelta({x:0,y:0,width:50,height:50},{x:0,y:0,width:50,height:50}),{dx:0,dy:0,sx:1,sy:1});
  assert.deepEqual(flipDelta({left:5,top:5,width:10,height:10},{left:0,top:0,width:0,height:0}),{dx:5,dy:5,sx:1,sy:1});
});

await check('magnetOffset pulls toward the pointer',()=>{
  const {magnetOffset}=fx;
  const rect={left:100,top:100,width:40,height:20}; // centre 120,110
  assert.deepEqual(magnetOffset(rect,120,110,0.5),{x:0,y:0});
  assert.deepEqual(magnetOffset(rect,140,100,0.5),{x:10,y:-5});
  assert.deepEqual(magnetOffset(rect,100,120,0.25),{x:-5,y:2.5});
  assert.deepEqual(magnetOffset(rect,140,120,0),{x:0,y:0});
});

await check('gaugeTone edges 69/70/89/90',()=>{
  const {gaugeTone}=fx;
  assert.equal(gaugeTone(0),'ok');
  assert.equal(gaugeTone(69),'ok');
  assert.equal(gaugeTone(69.9),'ok');
  assert.equal(gaugeTone(70),'amber');
  assert.equal(gaugeTone(89),'amber');
  assert.equal(gaugeTone(89.9),'amber');
  assert.equal(gaugeTone(90),'red');
  assert.equal(gaugeTone(100),'red');
});

await check('countUp t=0, t=1 and midpoint',()=>{
  const {countUp}=fx;
  assert.equal(countUp(0,100,0),0);
  assert.equal(countUp(0,100,1),100);
  assert.equal(countUp(0,100,0.5),87.5);
  const mid=countUp(40,10,0.5);assert.ok(mid<40&&mid>10);
  assert.equal(countUp(5,9,-1),5);
  assert.equal(countUp(5,9,2),9);
});

await check('toastPath, bezierPoint, toastTarget, isTransientConn and bootText',()=>{
  const {toastPath,bezierPoint,toastTarget,isTransientConn,connToastTarget,bootText}=fx;
  const p=toastPath({x:900,y:40},{left:100,top:300,width:200,height:100});
  assert.deepEqual(p.start,{x:900,y:40});
  assert.deepEqual(p.end,{x:200,y:350});
  assert.ok(p.control.y<Math.min(p.start.y,p.end.y),'control point lifts the arc');
  assert.deepEqual(bezierPoint(p,0),p.start);
  assert.deepEqual(bezierPoint(p,1),p.end);

  assert.equal(toastTarget({kind:'permission'}),'terminal');
  assert.equal(toastTarget('input'),'terminal');
  assert.equal(toastTarget({kind:'spend'}),'alerts');
  assert.equal(toastTarget({kind:'jobqueue'}),'jobqueue');
  assert.equal(toastTarget({type:'jobqueue'}),'jobqueue');
  assert.equal(toastTarget({type:'core_activity'}),'core');
  assert.equal(toastTarget({type:'logs'}),'logs');
  assert.equal(toastTarget({kind:'nope',type:'whatever'}),'alerts');
  assert.equal(toastTarget('toString'),'alerts');
  assert.equal(toastTarget(null),'alerts');

  assert.equal(isTransientConn({online:true,text:'connected · DemoGame'}),false);
  assert.equal(isTransientConn({online:false,text:'offline · $2'}),false);
  assert.equal(isTransientConn({online:true,text:''}),false);
  assert.equal(isTransientConn({online:true,text:'copied'}),true);
  assert.equal(isTransientConn({online:true,text:'pasted shot.png'}),true);
  assert.equal(isTransientConn({online:true,text:'No active pane'}),true);
  assert.equal(connToastTarget('copied'),'terminal');
  assert.equal(connToastTarget('spend guard tripped'),'alerts');

  assert.equal(bootText('Starting up...'),'MISSION CONTROL · Starting up');
  assert.equal(bootText('Updating console'),'MISSION CONTROL · Updating console');
  assert.equal(bootText(''),'MISSION CONTROL · ONLINE');
  assert.equal(bootText('MISSION CONTROL · ONLINE'),'MISSION CONTROL · ONLINE');
});

await check('createTicker with a fake clock and fake schedule',()=>{
  const {createTicker}=fx;
  let clock=1000;const queue=[];const cancelled=[];
  const st={focused:true,visible:true,reduced:false};
  const t=createTicker({now:()=>clock,schedule:(fn,ms)=>{queue.push({fn,ms});return queue.length;},cancel:h=>cancelled.push(h),state:()=>st});
  const run=()=>{const job=queue.shift();clock+=job.ms===Infinity?0:job.ms;job.fn();return job.ms;};
  assert.equal(t.interval(),33);
  assert.equal(queue.length,0,'idle ticker schedules nothing');
  const calls=[];
  const off=t.subscribe((now,dt)=>calls.push([now,dt]));
  assert.equal(t.running,true);
  assert.deepEqual(queue.map(j=>j.ms),[33]);
  run();
  assert.deepEqual(calls,[[1033,0]]);
  run();
  assert.deepEqual(calls[1],[1066,33]);
  st.focused=false;
  run();assert.equal(queue[0].ms,1000);
  run();assert.deepEqual(calls.at(-1)[1],1000);
  const before=calls.length;
  st.visible=false;
  run();assert.equal(calls.length,before,'hidden: no subscriber call');
  assert.equal(queue[0].ms,1000,'hidden: polls state at 1000 ms');
  st.visible=true;st.reduced=true;
  run();assert.equal(calls.length,before,'reduced: no subscriber call');
  st.reduced=false;st.focused=true;
  run();assert.equal(calls.length,before+1);assert.equal(calls.at(-1)[1],0,'dt resets after a pause');
  let other=0;const off2=t.subscribe(()=>{throw new Error('boom');});const off3=t.subscribe(()=>other++);
  run();assert.equal(other,1);
  off2();off3();off();
  assert.equal(t.running,false);
  assert.equal(cancelled.length,1);
  const n=queue.length;if(n)queue.shift().fn();
  assert.equal(queue.length,0,'stopped ticker does not reschedule');
});

await check('mount(HX) without a DOM sets HX.fx',()=>{
  const HX={};
  const out=fx.mount(HX);
  assert.equal(out,HX.fx);
  for(const k of ['flip','ripple','magnetic','spotlight','countUp','reduced','toast','boot'])
    assert.equal(typeof HX.fx[k],'function',k);
  assert.equal(typeof HX.fx.ticker.subscribe,'function');
  assert.equal(HX.fx.reduced(),false);
  let ran=0;assert.equal(HX.fx.flip([],()=>{ran++;return 'ok';}),'ok');assert.equal(ran,1);
  assert.equal(HX.fx.ripple(null),null);
  assert.equal(HX.fx.toast('hi'),null);
  assert.equal(HX.fx.boot('Ready'),'MISSION CONTROL · Ready');
});

await check('mount with a stub DOM: .btn/.kbd magnetic+spotlight+ripple (not .dk), boot text, hx:conn toasts, flying alert toast',()=>{
  class StubEl{
    constructor(tag,cls=''){
      this.tagName=tag.toUpperCase();this.id='';this._cls=new Set(cls.split(/\s+/).filter(Boolean));
      this._props=new Map();this.children=[];this.parentNode=null;this.textContent='';this.isConnected=true;this.disabled=false;
      this.rect={left:100,top:100,width:80,height:32};
      this.style={
        setProperty:(k,v)=>this._props.set(k,String(v)),
        getPropertyValue:k=>this._props.get(k)||'',
        removeProperty:k=>this._props.delete(k),
      };
      this.classList={
        add:(...cs)=>{for(const c of cs)if(c)this._cls.add(c);},
        remove:(...cs)=>{for(const c of cs)this._cls.delete(c);},
        contains:c=>this._cls.has(c),
        toggle:(c,on)=>{on=on===undefined?!this._cls.has(c):!!on;if(on)this._cls.add(c);else this._cls.delete(c);return on;},
      };
    }
    get className(){return [...this._cls].join(' ');}
    set className(v){this._cls=new Set(String(v||'').trim().split(/\s+/).filter(Boolean));}
    setAttribute(){}
    addEventListener(){}
    getBoundingClientRect(){return this.rect;}
    closest(sel){
      for(const part of sel.split(',').map(s=>s.trim())){
        if(part.startsWith('.')&&this.classList.contains(part.slice(1)))return this;
      }
      return null;
    }
    contains(n){return n===this;}
    appendChild(c){c.parentNode=this;this.children.push(c);return c;}
    remove(){this.removed=true;if(this.parentNode){const i=this.parentNode.children.indexOf(this);if(i>=0)this.parentNode.children.splice(i,1);this.parentNode=null;}}
  }
  const body=new StubEl('body');
  const bootEl=new StubEl('div','boot gone');bootEl.id='boot';
  const bootMsg=new StubEl('div','boot-msg');bootMsg.id='boot-msg';bootMsg.textContent='Starting up';
  bootEl.appendChild(bootMsg);
  const btn=new StubEl('button','btn');
  const kbd=new StubEl('span','kbd');
  const dk=new StubEl('button','dk');
  body.appendChild(bootEl);body.appendChild(btn);body.appendChild(kbd);body.appendChild(dk);
  const listeners={};
  const byId={boot:bootEl,'boot-msg':bootMsg};
  globalThis.document={
    body,documentElement:body,
    getElementById:id=>byId[id]||body.children.find(c=>c.id===id)||null,
    createElement:tag=>new StubEl(tag),
    querySelector:()=>null,
    addEventListener:(t,f)=>{(listeners[t]||=[]).push(f);},
  };
  globalThis.window={
    innerWidth:1200,innerHeight:800,
    matchMedia:()=>({matches:false}),
    requestAnimationFrame:f=>f(),
    getComputedStyle:()=>({borderRadius:'11px'}),
  };
  try{
    let clock=0;
    const ticker=fx.createTicker({now:()=>clock,schedule:()=>0,cancel:()=>{},state:()=>({focused:true,visible:true,reduced:false})});
    const flashed=[];let alerts=[];
    const paneEl={isConnected:true,classList:{contains:()=>false},getBoundingClientRect:()=>({left:100,top:300,width:200,height:100})};
    const HX={
      alertCount:()=>alerts.length,alerts:()=>alerts,
      panes:{get:id=>id==='terminal'?{id,pane:paneEl}:null,flash:id=>flashed.push(id)},
    };
    const api=fx.mount(HX,{ticker});
    assert.equal(bootMsg.textContent,'MISSION CONTROL · Starting up','boot text formatted on mount');

    // Magnetic + spotlight on .btn and .kbd, NEVER on .dk.
    const fire=(t,ev)=>(listeners[t]||[]).forEach(f=>f(ev));
    fire('pointermove',{target:kbd,clientX:160,clientY:120});
    assert.ok(kbd.style.getPropertyValue('--mx'),'kbd gets magnetic --mx');
    assert.ok(kbd.style.getPropertyValue('--hx'),'kbd gets spotlight --hx');
    fire('pointermove',{target:dk,clientX:160,clientY:120});
    assert.equal(kbd.style.getPropertyValue('--mx'),'','previous target released');
    assert.equal(dk.style.getPropertyValue('--mx'),'','dock tile never gets magnetic transform');
    fire('pointerdown',{target:btn,clientX:120,clientY:110});
    assert.ok(body.children.some(c=>c.className==='mc-ripple'),'.btn click creates ripple overlay');

    // Transient hx:conn creates a .toast.glass; steady connected line does not.
    fire('hx:conn',{detail:{online:true,text:'connected · DemoGame'}});
    assert.equal(document.getElementById('toasts'),null,'steady conn line creates no toast');
    fire('hx:conn',{detail:{online:true,text:'copied'}});
    const host=document.getElementById('toasts');
    assert.ok(host&&host.children.length===1,'transient conn status creates a toast');
    assert.ok(host.children[0].classList.contains('toast')&&host.children[0].classList.contains('glass'));
    assert.equal(host.children[0].children[1].textContent,'copied');

    // Flying toast to its pane using the manual ticker.
    api.toast({kind:'permission',text:'approve tool'},null,{holdMs:0});
    const flyer=body.children.find(c=>c.classList.contains('flyer'));
    assert.ok(flyer,'flyer created for pane flight');
    assert.equal(flashed.length,0,'flash waits for flyer arrival');
    ticker.tick();clock=350;ticker.tick();
    assert.ok(!flyer.removed,'still flying mid-way');
    clock=900;ticker.tick();
    assert.ok(flyer.removed,'flyer removed on arrival');
    assert.deepEqual(flashed,['terminal']);
    assert.equal(ticker.size,0,'ticker idle after flight');

    // New alert on hx:frame creates a toast automatically.
    alerts=[{key:'a1',kind:'spend',text:'Spend guard tripped'}];
    fire('hx:frame',{detail:{type:'system'}});
    assert.ok(host.children.some(c=>c.children[1].textContent==='Spend guard tripped'),'alert frame spawns toast');
    ticker.stop();
  }finally{
    delete globalThis.document;delete globalThis.window;
  }
});

await check('mc_fx.css uses mockup tokens only, no hex colour, no legacy variables, .kbd never clips #bellN',async()=>{
  const css=await src('mc_fx.css');
  const plain=css.replace(/\/\*[\s\S]*?\*\//g,'');
  assert.doesNotMatch(plain,/#[0-9a-fA-F]{3,8}\b/,'no hex colour in mc_fx.css');
  assert.doesNotMatch(plain,/rgba?\s*\(/i,'no raw rgb/rgba in mc_fx.css');
  assert.doesNotMatch(plain,/--(c-[0-9a-f]|bg-|mc-glass-|mc-fg|mc-btn-|mc-spot-|mc-ripple-|mc-radius|mc-dur|mc-accent)/,'no legacy CSS variables');
  assert.match(plain,/\.kbd\s*\{/);
  const kbdBlock=plain.slice(plain.indexOf('.kbd {'),plain.indexOf('}',plain.indexOf('.kbd {')));
  assert.ok(!/overflow\s*:\s*hidden/.test(kbdBlock),'.kbd must not clip #bellN');
  assert.match(plain,/\.mc-ripple-wave\b/);
  assert.match(plain,/\.toast\b/);
  assert.match(plain,/\.flyer\b/);
  assert.match(plain,/#boot\.gone\s*\{[^}]*animation:/);
  assert.match(plain,/prefers-reduced-motion:\s*reduce/);
});

await check('MANIFEST equals [fx, layout, header, rail, panes, review, route, colab, tickets, office, queue, compose, session_view, session_input, dock, palette, new_session, project_actions, backdrop]',()=>{
  assert.deepEqual([...boot.MANIFEST],['fx','layout','header','rail','panes','review','route','colab','tickets','office','queue','compose','session_view','session_input','dock','palette','new_session','project_actions','backdrop']);
});

await check('bootModules skips a failing import, mounts the rest in order and warns',async()=>{
  const order=[],styles=[],warns=[];
  const hx={tag:'HX'};
  const mod=name=>({mount(h){assert.equal(h,hx);order.push(name);}});
  const importer=async name=>{
    if(name==='header')throw new Error('404 mc_header.js');
    if(name==='dock')return {};
    if(name==='rail')return {mount(){throw new Error('mount failed');}};
    if(name==='panes')return {async mount(h){await new Promise(r=>setTimeout(r,5));order.push('panes');}};
    return mod(name);
  };
  const mounted=await boot.bootModules(boot.MANIFEST,{importer,addStyle:n=>styles.push(n),warn:(...a)=>warns.push(a.join(' ')),hx});
  assert.deepEqual(mounted,['fx','layout','panes','review','route','colab','tickets','office','queue','compose','session_view','session_input','palette','new_session','project_actions','backdrop']);
  assert.deepEqual(order,mounted);
  assert.deepEqual(styles,[...boot.MANIFEST]);
  assert.equal(warns.length,3);
  assert.ok(warns[0].includes('header'));
  assert.ok(warns[1].includes('rail'));
  assert.ok(warns[2].includes('dock'));
  const w2=[];
  const m2=await boot.bootModules(['fx'],{importer,addStyle:()=>{throw new Error('no head');},warn:(...a)=>w2.push(a),hx});
  assert.deepEqual(m2,['fx']);assert.equal(w2.length,1);
});

await check('waitForHX resolves when HX appears and times out to {} after 5 s',async()=>{
  let clock=0,hx;const queue=[];
  const schedule=(fn,ms)=>queue.push(()=>{clock+=ms;fn();});
  const p=boot.waitForHX({get:()=>hx,now:()=>clock,schedule});
  queue.shift()();queue.shift()();hx={ready:true};queue.shift()();
  assert.deepEqual(await p,{hx:{ready:true},timedOut:false});
  clock=0;queue.length=0;
  const p2=boot.waitForHX({get:()=>undefined,now:()=>clock,schedule});
  while(queue.length)queue.shift()();
  assert.equal(clock,5000);
  assert.deepEqual(await p2,{hx:{},timedOut:true});
});

console.log(failed?`fails=${failed}`:'fails=0');
process.exit(failed?1:0);
