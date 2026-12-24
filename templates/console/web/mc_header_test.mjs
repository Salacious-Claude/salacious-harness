import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';

// Load the module through a data: URL in plain Node (no DOM): fails on a static import or top-level DOM access.
const src=await readFile(new URL('./mc_header.js',import.meta.url),'utf8');
const css=await readFile(new URL('./mc_header.css',import.meta.url),'utf8');
const load=async()=>import('data:text/javascript;base64,'+Buffer.from(src).toString('base64'));

let failed=0;
async function check(name,fn){
  try{await fn();console.log('PASS '+name);}
  catch(e){failed++;console.log('FAIL '+name);console.log(e&&e.stack||e);}
}

let H;
await check('mc_header.js imports through a data: URL without a DOM',async()=>{
  assert.equal(typeof globalThis.document,'undefined');
  assert.equal(typeof globalThis.window,'undefined');
  H=await load();
  for(const k of ['meterRows','tickerText','pillIndex','toneOf','actions','bellText','mount'])assert.equal(typeof H[k],'function',k);
  assert.doesNotMatch(src,/^\s*import\s/m,'no static import');
});
if(!H){console.log('cannot continue without the module');process.exit(1);}
const {meterRows,tickerText,pillIndex,toneOf,actions,bellText,mount,countdown,quotaSummary,QUOTA_SECTIONS}=H;
const KEYS=['ctx','claude5h','claudewk','fablewk','codex5h','codexwk','geminipro5h','geminiprowk','geminilite','geminiflash'];
const LABELS=['Context','Claude 5h','Claude week','Fable week','Codex 5h','Codex week','Gemini Pro 5h','Gemini Pro week','Gemini Lite day','Gemini Flash day'];

await check('eight rows in fixed order with missing data including geminilite and geminiflash',()=>{
  for(const [a,c] of [[undefined,undefined],[null,null],[[],null],['x',{}],[[null,{group:'Other',label:'5h',pct:4}],{tokens:null}]]){
    const rows=meterRows(a,c);
    assert.equal(rows.length,10);
    assert.deepEqual(rows.map(r=>r.key),KEYS);
    assert.deepEqual(rows.map(r=>r.label),LABELS);
    for(const r of rows){
      assert.deepEqual(Object.keys(r).sort(),['forecast','key','label','pct','sub','tip','tone']);
      assert.equal(r.pct,null,r.key);
      assert.equal(r.tone,'none',r.key);
      assert.match(r.tip,/no data/,r.key);
    }
  }
  // Rows arrive in any order; output order stays fixed and a missing source stays null.
  const rows=meterRows([
    {group:'Codex',label:'wk',pct:12,reset:'Resets in 3d 4h'},
    {group:'Claude',label:'Fable wk',pct:33,reset:'Resets Fri 9am'},
    {group:'Claude',label:'5h',pct:55.4,reset:'Resets 4pm'},
    {group:'Gemini',label:'Lite',pct:25,reset:'125/500 · Resets in 1h 0m'},
    {group:'Gemini',label:'Flash',pct:10,reset:'2/20 · Resets in 1h 0m'},
    {group:'Gemini Pro',label:'5h',pct:27,reset:'Resets in 4h 0m'},
  ],{session:'a',pct:41,tokens:61500});
  assert.deepEqual(rows.map(r=>r.key),KEYS);
  assert.deepEqual(rows.map(r=>r.pct),[41,55,null,33,null,12,27,null,25,10]);
  assert.match(rows[9].tip,/2\/20/);
  assert.match(rows[8].tip,/125\/500/);
  assert.match(rows[6].tip,/4h 0m/);
});

await check('Codex with only a weekly window says no 5h limit; no Codex data stays no data',()=>{
  const r=meterRows([{group:'Codex',label:'wk',pct:13,reset:''}],null);
  assert.equal(r[4].sub,'no 5h limit');
  assert.equal(r[4].pct,null);
  assert.equal(r[5].pct,13);
  assert.equal(meterRows([],null)[4].sub,'');
  assert.match(meterRows([],null)[4].tip,/no data/);
});

await check('tone edges follow the 70/90 rule',()=>{
  const cases=[[0,'blue'],[69,'blue'],[69.4,'blue'],[69.6,'amber'],[70,'amber'],[89,'amber'],[90,'red'],[100,'red'],[140,'red'],[-5,'blue']];
  for(const [p,t] of cases){
    const r=meterRows([{group:'Codex',label:'5h',pct:p,reset:''}],p)[4];
    assert.equal(r.tone,t,'codex '+p);
    assert.equal(meterRows([],p)[0].tone,t,'ctx '+p);
    assert.ok(r.pct>=0&&r.pct<=100,'clamped '+p);
  }
  assert.equal(toneOf(null),'none');
  assert.equal(toneOf(NaN),'none');
  assert.equal(toneOf(70),'amber');
  assert.equal(toneOf(90),'red');
  // The rule is copied, not imported, and differs from allowanceModel on purpose.
  assert.equal(meterRows([{group:'Claude',label:'5h',pct:60,tone:'amber'}],null)[1].tone,'blue');
});

await check('tip carries the reset text',()=>{
  const rows=meterRows([
    {group:'Claude',label:'5h',pct:20,reset:'Resets 4pm'},
    {group:'Claude',label:'wk',pct:71,reset:'Resets Mon 9am'},
    {group:'Claude',label:'Fable wk',pct:5,reset:'Resets Tue 1am'},
    {group:'Codex',label:'5h',pct:92,reset:'Resets in 2h 5m'},
    {group:'Codex',label:'wk',pct:0,reset:'reset; waiting for a newer Codex run'},
  ],{pct:30,tokens:45000});
  assert.match(rows[1].tip,/Claude 5h: 20% used · Resets 4pm/);
  assert.match(rows[2].tip,/Resets Mon 9am/);
  assert.match(rows[3].tip,/Resets Tue 1am/);
  assert.match(rows[4].tip,/Resets in 2h 5m/);
  assert.match(rows[5].tip,/reset; waiting for a newer Codex run/);
  assert.match(rows[0].tip,/30%/);
  assert.match(rows[0].tip,/45k tokens/);
  assert.equal(meterRows([],{tokens:75000,ceiling:150000})[0].pct,50);
});

await check('reset countdown under each gauge',()=>{
  assert.equal(countdown(null,0),'');assert.equal(countdown('x',0),'');
  assert.equal(countdown(1000,1000),'reset due');
  assert.equal(countdown(1030,1000),'resets in 1m');
  assert.equal(countdown(1000+2*3600+5*60,1000),'resets in 2h 5m');
  assert.equal(countdown(1000+6*86400+5*3600+59,1000),'resets in 6d 5h');
  const rows=meterRows([{group:'Claude',label:'5h',pct:9,resetAt:1000+4*3600+26*60},{group:'Codex',label:'wk',pct:1}],{tokens:77000},1000);
  assert.equal(rows[0].sub,'77k tokens');
  assert.equal(rows[1].sub,'resets in 4h 26m');
  assert.equal(rows[5].sub,'');
  assert.equal(rows[2].sub,'');
  assert.match(css,/\.gauge \.row > \.sub/);
});

function test_forecast_watch_row_amber_runs_out_tip(){
  const row=meterRows([{group:'Claude',label:'5h',pct:40,reset:'Resets 4pm'}],null,1000,{claude5h:{state:'watch',eta_s:7800}})[1];
  assert.equal(row.key,'claude5h');
  assert.equal(row.tone,'amber');
  assert.equal(row.forecast,'watch');
  assert.ok(row.tip.includes('runs out 2h10m'),row.tip);
  assert.equal(row.tip,'Claude 5h: 40% used · Resets 4pm · runs out 2h10m');
}
await check('test_forecast_watch_row_amber_runs_out_tip',test_forecast_watch_row_amber_runs_out_tip);

function test_forecast_hard_row_red(){
  const row=meterRows([{group:'Codex',label:'wk',pct:40,reset:''}],null,1000,{codexwk:{state:'hard',eta_s:1500,rate_per_h:90}})[5];
  assert.equal(row.key,'codexwk');
  assert.equal(row.tone,'red');
  assert.equal(row.forecast,'hard');
  assert.equal(row.tip,'Codex week: 40% used · runs out 25m');
}
await check('test_forecast_hard_row_red',test_forecast_hard_row_red);

function test_no_forecast_arg_rows_unchanged(){
  const a=[
    {group:'Claude',label:'5h',pct:40,reset:'Resets 4pm'},
    {group:'Claude',label:'wk',pct:72,reset:'Resets Mon 9am'},
    {group:'Codex',label:'wk',pct:95,reset:''},
  ];
  const c={pct:30,tokens:45000};
  const rows=meterRows(a,c,1000);
  assert.deepEqual(rows.map(r=>r.key),KEYS);
  assert.deepEqual(rows.map(r=>r.tone),['blue','blue','amber','none','none','red','none','none','none','none']);
  assert.deepEqual(rows.map(r=>r.tip),[
    'Context: 30% of ceiling (45k tokens)',
    'Claude 5h: 40% used · Resets 4pm',
    'Claude week: 72% used · Resets Mon 9am',
    'Fable week: no data',
    'Codex 5h: Codex reports no 5-hour limit now, only its weekly one',
    'Codex week: 95% used',
    'Gemini Pro 5h: no data',
    'Gemini Pro week: no data',
    'Gemini Lite day: no data',
    'Gemini Flash day: no data',
  ]);
  assert.deepEqual(rows,meterRows(a,c,1000,undefined));
  for(const r of rows)assert.equal(r.forecast,'',r.key);
  // A missing entry, or an entry without eta_s, changes nothing either.
  assert.deepEqual(meterRows(a,c,1000,{claude5h:{state:'hard'}}),rows);
}
await check('test_no_forecast_arg_rows_unchanged',test_no_forecast_arg_rows_unchanged);

await check('tickerText on empty input and real shapes',()=>{
  for(const d of [undefined,null,'',0,{},[],{question:null,checkpoint:null},{question:{error:'x'},checkpoint:{error:'y'}}])
    assert.equal(tickerText(d),'No decision yet',JSON.stringify(d));
  assert.equal(tickerText({checkpoint:{title:'CP 12 header'}}),'Checkpoint: CP 12 header');
  assert.equal(tickerText({checkpoint:{}}),'Checkpoint');
  const q={state:'answered',questions:[{header:'Mode',question:'Which mode?'},{question:'Ship?'}],answers:{'Which mode?':'Fast'}};
  assert.equal(tickerText({question:q}),'Decision: Mode: Fast · Answer: ?');
  assert.equal(tickerText({question:{state:'pending',questions:[{header:'Mode',question:'Which?'}]}}),'Waiting for your choice: Mode');
  assert.equal(tickerText({question:{state:'declined'}}),'Not answered');
  assert.equal(tickerText({question:{state:'answered'}}),'Decision');
  assert.equal(tickerText({question:q,checkpoint:{title:'CP'},newest:'checkpoint'}),'Checkpoint: CP');
  assert.equal(tickerText({question:q,checkpoint:{title:'CP'},newest:'question'}).startsWith('Decision'),true);
});

await check('pillIndex and bellText',()=>{
  assert.deepEqual(['focus','ops','voice','night'].map(pillIndex),[0,1,2,3]);
  for(const x of ['',null,undefined,'Focus','tray'])assert.equal(pillIndex(x),-1);
  assert.equal(bellText(0),'0');assert.equal(bellText(3),'3');assert.equal(bellText(-1),'0');assert.equal(bellText(250),'99+');assert.equal(bellText(NaN),'0');
});

await check('actions: orb, switch, bell and Ctrl K reach HX at click time',()=>{
  const calls=[],events=[];
  const HX={};
  const a=actions(HX,n=>events.push(n));
  // HX.panes is installed after the header mounts; actions must still find it.
  assert.equal(a.orb(),false);
  HX.panes={setLayout:n=>{calls.push(['setLayout',n]);return true;},show:id=>{calls.push(['show',id]);return true;}};
  assert.equal(a.orb(),true);
  assert.equal(a.preset('night'),true);
  assert.equal(a.bell(),true);
  assert.equal(a.kbtn(),true);
  assert.deepEqual(calls,[['setLayout','voice'],['setLayout','night'],['show','alerts']]);
  assert.deepEqual(events,['hx:palette']);
  // Without pane mode the bell falls back to showFeed.
  const shown=[];
  assert.equal(actions({showFeed:id=>shown.push(id)}).bell(),true);
  assert.deepEqual(shown,['alerts']);
  assert.equal(actions(undefined).bell(),false);
  assert.equal(actions(null).kbtn(),true);
});

await check('quotaSummary: calm, inline alerts, and the top two with an alert count',()=>{
  const mk=(o)=>meterRows(Object.entries(o).map(([k,v])=>{const m={claude5h:['Claude','5h'],claudewk:['Claude','wk'],codexwk:['Codex','wk'],geminiprowk:['Gemini Pro','wk']}[k];return {group:m[0],label:m[1],pct:v};}),{pct:99,tokens:1},1000);
  const calm=quotaSummary(mk({claude5h:10,codexwk:20}));
  assert.equal(calm.ok,true);assert.deepEqual(calm.chips,[]);
  const two=quotaSummary(mk({claude5h:10,codexwk:100,geminiprowk:95}));
  assert.equal(two.ok,false);assert.equal(two.alerts,false);
  assert.deepEqual(two.chips.map(c=>c.key),['codexwk','geminiprowk'],'context is not a quota, highest first');
  assert.equal(two.more,7,'the other provider meters');
  const three=quotaSummary(mk({claude5h:75,codexwk:100,geminiprowk:95}));
  assert.equal(three.alerts,true);assert.equal(three.more,1);
  assert.deepEqual(QUOTA_SECTIONS.flatMap(x=>x.keys),meterRows([],null).map(r=>r.key),'popover covers all ten meters');
});

await check('mount without a DOM returns null and does not throw',()=>{
  assert.equal(mount(undefined),null);
  assert.equal(mount({panes:{setLayout(){throw new Error('no DOM');}}}),null);
});

// Minimal DOM stub holding the exact static header markup from index.html lines 8-17 + #hx-hosts > #ld-body.
function makeStubDom({withMenuStatus=false}={}){
  const created=[];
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
      this.parentNode=null;
      this.children=[];
      this.childNodes=this.children;
      this.listeners=[];
      this.clicks=0;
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
    setAttribute(k,v){this._attrs.set(k,String(v));if(k==='id')this.id=String(v);if(k.startsWith('data-'))this.dataset[k.slice(5)]=String(v);}
    getAttribute(k){return this._attrs.has(k)?this._attrs.get(k):null;}
    appendChild(c){
      if(c.parentNode)c.remove();
      c.parentNode=this;this.children.push(c);return c;
    }
    append(...ns){for(const n of ns)this.appendChild(n);}
    remove(){
      if(!this.parentNode)return;
      const i=this.parentNode.children.indexOf(this);
      if(i>=0)this.parentNode.children.splice(i,1);
      this.parentNode=null;
    }
    contains(n){let c=n;while(c){if(c===this)return true;c=c.parentNode;}return false;}
    querySelector(sel){return walk(this).find(n=>matchSelector(n,sel))||null;}
    querySelectorAll(sel){return walk(this).filter(n=>matchSelector(n,sel));}
    addEventListener(type,fn,opts){this.listeners.push({type,fn,opts});}
    dispatchEvent(ev){
      const e=ev||{};
      if(!e.stopPropagation)e.stopPropagation=()=>{};
      for(const l of this.listeners)if(l.type===e.type)l.fn(e);
      return true;
    }
    click(){this.clicks++;return this.dispatchEvent({type:'click',target:this});}
  }
  const el=(tag,{id,cls,text,attrs,hidden}={})=>{
    const n=new StubEl(tag);
    if(id)n.id=id;
    if(cls)n.className=cls;
    if(text!=null)n.textContent=text;
    if(attrs)for(const [k,v] of Object.entries(attrs))n.setAttribute(k,v);
    if(hidden)n.hidden=true;
    return n;
  };
  const body=el('body');
  const app=el('div',{id:'app'});
  const header=el('header',{cls:'glass'});
  const orb=el('div',{id:'orb',cls:'orb',attrs:{title:'Jarvis'}});
  const brand=el('div',{cls:'brand'});
  brand.appendChild(el('b',{text:'Mission Control'}));
  const tickerWrap=el('div',{cls:'ticker'});
  const ticker=el('span',{id:'ticker'});
  tickerWrap.appendChild(ticker);
  brand.appendChild(tickerWrap);
  const layouts=el('div',{id:'layouts',cls:'layouts'});
  const pill=el('div',{cls:'pill'});
  layouts.appendChild(pill);
  const layoutBtns=['focus','ops','voice','night'].map(l=>el('button',{attrs:{'data-l':l},text:l}));
  for(const b of layoutBtns)layouts.appendChild(b);
  const gauges=el('div',{id:'gauges',cls:'gauges'});
  const bell=el('span',{id:'bell',cls:'kbd bell',text:'Alerts'});
  const bellN=el('i',{id:'bellN',hidden:true});
  bell.appendChild(bellN);
  const kbtn=el('span',{id:'kbtn',cls:'kbd',text:'Ctrl K'});
  header.append(orb,brand,layouts,gauges,bell,kbtn);
  app.appendChild(header);
  const hosts=el('div',{id:'hx-hosts',hidden:true});
  const ldBody=el('div',{id:'ld-body'});
  hosts.appendChild(ldBody);
  body.append(app,hosts);
  const menustatus=withMenuStatus?el('button',{id:'menustatus'}):null;
  if(menustatus)body.appendChild(menustatus);

  const docListeners=[];
  const winListeners=[];
  const intervals=[];
  const doc={
    body,
    hidden:false,
    createElement(tag){const n=new StubEl(tag);created.push(n);return n;},
    getElementById(id){return walk(body).find(n=>n.id===id)||null;},
    querySelector(sel){return walk(body).find(n=>matchSelector(n,sel))||null;},
    querySelectorAll(sel){return walk(body).filter(n=>matchSelector(n,sel));},
    addEventListener(type,fn,opts){docListeners.push({type,fn,opts});},
    dispatchEvent(ev){for(const l of docListeners)if(l.type===ev.type)l.fn(ev);return true;},
  };
  const win={
    addEventListener(type,fn,opts){winListeners.push({type,fn,opts});},
    dispatchEvent(ev){for(const l of winListeners)if(l.type===ev.type)l.fn(ev);return true;},
    setInterval(fn,ms){const h={fn,ms,unref(){}};intervals.push(h);return h;},
  };
  return {doc,win,body,header,orb,brand,tickerWrap,ticker,layouts,pill,layoutBtns,gauges,bell,bellN,kbtn,hosts,ldBody,menustatus,created,docListeners,winListeners,intervals,walk:()=>walk(body)};
}

await check('mount fills static index.html header markup, creates no mc-* ids, leaves #layouts untouched',()=>{
  const dom=makeStubDom({withMenuStatus:true});
  const state={
    allowance:[
      {group:'Claude',label:'5h',pct:40,reset:'Resets 4pm'},
      {group:'Claude',label:'wk',pct:72,reset:'Resets Mon 9am'},
      {group:'Claude',label:'Fable wk',pct:95,reset:'Resets Tue 1am'},
      {group:'Codex',label:'5h',pct:15,reset:'Resets in 2h'},
      {group:'Codex',label:'wk',pct:80,reset:'Resets in 3d'},
      {group:'Gemini',label:'Lite',pct:25,reset:'125/500 · Resets in 1h'},
      {group:'Gemini',label:'Flash',pct:91,reset:'18/20 · Resets in 1h'},
    ],
    fleet:[{session:'$1',pct:55,tokens:82500}],
    session:'$1',
    decision:{checkpoint:{title:'CP 42 header wire'}},
    alerts:0,
  };
  const calls=[];
  const hx={
    allowance:()=>state.allowance,
    fleet:()=>state.fleet,
    session:()=>state.session,
    lastDecision:()=>state.decision,
    alertCount:()=>state.alerts,
    panes:{
      setLayout:n=>{calls.push(['setLayout',n]);return true;},
      show:id=>{calls.push(['show',id]);return true;},
    },
  };
  const prevDoc=globalThis.document,prevWin=globalThis.window;
  globalThis.document=dom.doc;globalThis.window=dom.win;
  try{
    const ret=mount(hx);
    assert.equal(ret,dom.header,'mount returns existing header.glass');
    assert.equal(mount(hx),dom.header,'second mount is idempotent');

    // No created element has an id starting with mc-.
    for(const el of [...dom.created,...dom.walk()]){
      assert.ok(!String(el.id||'').startsWith('mc-'),'no mc-* id: '+el.id);
    }

    // #layouts, its .pill and its buttons have zero listeners and no hx:layout listener on document.
    assert.equal(dom.layouts.listeners.length,0,'no listener on #layouts');
    assert.equal(dom.pill.listeners.length,0,'no listener on .pill');
    for(const b of dom.layoutBtns)assert.equal(b.listeners.length,0,'no listener on layout button '+b.dataset.l);
    assert.equal(dom.docListeners.some(l=>l.type==='hx:layout'),false,'no hx:layout listener');

    // (1) #orb click -> actions(hx).orb() ('voice').
    dom.orb.click();
    assert.deepEqual(calls,[['setLayout','voice']]);

    // (2) #ticker text and title from tickerText; clicking toggles popover inside .brand .ticker; #ld-body looked up at open time.
    const wantTicker=tickerText(state.decision);
    assert.equal(dom.ticker.textContent,wantTicker);
    assert.equal(dom.ticker.title,wantTicker);
    assert.equal(dom.ldBody.parentNode,dom.hosts,'#ld-body is not moved or cached at mount time');
    const pop=dom.tickerWrap.querySelector('.ld-pop');
    assert.ok(pop,'popover appended inside .brand .ticker');
    assert.equal(pop.hidden,true,'popover starts hidden');

    // Replace #ld-body after mount to prove lookup happens at open time, not cached.
    dom.ldBody.remove();
    const freshLd=dom.doc.createElement('div');freshLd.id='ld-body';
    dom.hosts.appendChild(freshLd);
    dom.ticker.click();
    assert.equal(pop.hidden,false,'clicking #ticker opens popover');
    assert.equal(dom.ticker.getAttribute('aria-expanded'),'true');
    assert.equal(freshLd.parentNode,pop,'open moves the live #ld-body found at open time into popover');
    // Clicking outside closes popover.
    dom.doc.dispatchEvent({type:'pointerdown',target:dom.kbtn});
    assert.equal(pop.hidden,true,'pointerdown outside closes popover');
    assert.equal(dom.ticker.getAttribute('aria-expanded'),'false');
    // Reopen and close with Escape.
    dom.ticker.click();
    assert.equal(pop.hidden,false);
    dom.win.dispatchEvent({type:'keydown',key:'Escape'});
    assert.equal(pop.hidden,true,'Escape closes popover');

    // (4) #gauges has 8 rows with expected keys, labels, pcts, tones, widths, tips.
    const rows=dom.gauges.querySelectorAll('.gauge');
    assert.equal(rows.length,10);
    assert.deepEqual(rows.map(r=>r.dataset.key),KEYS);
    const byKey=Object.fromEntries(rows.map(r=>[r.dataset.key,r]));
    assert.equal(byKey.ctx.querySelector('.row b').textContent,'55%');
    assert.equal(byKey.ctx.querySelector('.val').style.width,'55%');
    assert.equal(byKey.claudewk.classList.contains('tone-amber'),true);
    assert.equal(byKey.fablewk.classList.contains('tone-red'),true);
    assert.equal(byKey.fablewk.classList.contains('hot'),true);
    assert.equal(byKey.geminilite.querySelector('.row b').textContent,'25%');
    assert.match(byKey.geminilite.title,/125\/500/);
    assert.equal(byKey.geminiflash.querySelector('.row b').textContent,'91%');
    assert.equal(byKey.geminiflash.classList.contains('tone-red'),true);
    assert.match(byKey.geminiflash.title,/18\/20/);

    // Re-render on hx:frame limits and inventory.
    state.allowance=[{group:'Gemini',label:'Flash',pct:12,reset:'2/20'}];
    state.fleet=[{session:'$1',pct:92,tokens:138000}];
    dom.doc.dispatchEvent({type:'hx:frame',detail:{type:'limits'}});
    assert.equal(byKey.geminiflash.querySelector('.row b').textContent,'12%');
    assert.equal(byKey.geminiflash.classList.contains('tone-red'),false);
    assert.equal(byKey.ctx.querySelector('.row b').textContent,'92%');
    assert.equal(byKey.ctx.classList.contains('tone-red'),true);
    assert.equal(byKey.claude5h.querySelector('.row b').textContent,'–');
    assert.equal(byKey.claude5h.classList.contains('tone-none'),true);

    state.fleet=[{session:'$1',pct:75,tokens:112500}];
    dom.doc.dispatchEvent({type:'hx:frame',detail:{type:'inventory'}});
    assert.equal(byKey.ctx.querySelector('.row b').textContent,'75%');
    assert.equal(byKey.ctx.classList.contains('tone-amber'),true);

    // The trigger opens the quota popover (all ten meters, four sections); Escape closes it; "Usage details" clicks #menustatus.
    const trig=dom.gauges.querySelector('#quota-trigger'),qpop=dom.gauges.querySelector('#quota-pop');
    assert.equal(qpop.hidden,true);
    trig.click();
    assert.equal(qpop.hidden,false,'trigger opens the popover');
    assert.equal(qpop.querySelectorAll('.qsec').length,4);
    dom.win.dispatchEvent({type:'keydown',key:'Escape'});
    assert.equal(qpop.hidden,true,'Escape closes the quota popover');
    qpop.querySelector('.qmore').click();
    assert.equal(dom.menustatus.clicks,1);

    // (5) #bellN hidden at 0, '3' and visible at 3; #bell gets has-alerts when >0; click -> actions(hx).bell().
    assert.equal(dom.bellN.hidden,true,'#bellN hidden at 0');
    assert.equal(dom.bellN.textContent,'0');
    assert.equal(dom.bell.classList.contains('has-alerts'),false);

    state.alerts=3;
    state.decision={question:{state:'pending',questions:[{header:'Deploy',question:'Ship?'}]}};
    assert.equal(dom.intervals.length,1,'slow poll registered');
    dom.doc.hidden=true;
    dom.intervals[0].fn();
    assert.equal(dom.bellN.hidden,true,'poll skips when document is hidden');
    dom.doc.hidden=false;
    dom.intervals[0].fn();
    assert.equal(dom.bellN.hidden,false,'#bellN visible at 3');
    assert.equal(dom.bellN.textContent,'3');
    assert.equal(dom.bell.classList.contains('has-alerts'),true);
    assert.equal(dom.ticker.textContent,tickerText(state.decision));

    dom.bell.click();
    assert.deepEqual(calls.at(-1),['show','alerts']);

    // (6) #kbtn click -> actions(hx).kbtn() dispatches hx:palette.
    const palEvents=[];
    dom.doc.addEventListener('hx:palette',e=>palEvents.push(e.type));
    dom.kbtn.click();
    assert.deepEqual(palEvents,['hx:palette']);
  }finally{
    if(prevDoc===undefined)delete globalThis.document;else globalThis.document=prevDoc;
    if(prevWin===undefined)delete globalThis.window;else globalThis.window=prevWin;
  }
});

await check('source has no bell emoji, no menubar, no cloneNode, no mc-* ids and no hx:layout',()=>{
  assert.doesNotMatch(src,/\u{1F514}/u,'no bell emoji');
  assert.doesNotMatch(src,/\\u\{1F514\}/i,'no escaped bell emoji');
  assert.doesNotMatch(src,/menubar/i,'no menubar lookup');
  assert.doesNotMatch(src,/cloneNode/,'ld-body is moved, not copied');
  assert.doesNotMatch(src,/hx:layout/,'no hx:layout listener');
  assert.doesNotMatch(src,/renderSwitch|presetBtns/,'no switcher rendering');
  for(const id of ['mc-header','mc-orb','mc-ticker','mc-switch','mc-meters','mc-bell','mc-kbtn','mc-menus','mc-ld-pop'])
    assert.doesNotMatch(src,new RegExp(id),id+' removed');
  for(const s of ["'header.glass'","'orb'","'ticker'","'ld-body'","'gauges'","'bell'","'bellN'","'kbtn'","'hx:frame'","'hx:palette'","'limits'","'inventory'"])
    assert.ok(src.includes(s),s);
});

await check('css uses console.css tokens only, no hex colours, no legacy variables or mc-* selectors',()=>{
  assert.doesNotMatch(css,/#[0-9a-fA-F]{3,8}\b/,'no hex colour');
  assert.doesNotMatch(css,/--(c-[0-9a-f]|mc-|font-ui|fg\b)/,'no legacy CSS tokens');
  assert.doesNotMatch(css,/#mc-|\.mc-/,'no legacy mc-* selectors');
  assert.doesNotMatch(css,/#layouts\b/,'mc_header.css does not select #layouts by id');
  assert.match(css,/\.ld-pop\b/);
  assert.match(css,/\.gauge\.tone-amber\b/);
  assert.match(css,/\.gauge\.tone-red\b/);
  assert.match(css,/#bell\.has-alerts\b/);
  assert.match(css,/prefers-reduced-motion:\s*reduce/);
});

if(failed){console.log(failed+' mc_header test(s) failed');process.exit(1);}
console.log('all mc_header tests passed');
