import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
// Import pure exports through a data URL; no DOM exists here, so mount must not run on import.
const source=await readFile(new URL('./mc_palette.js',import.meta.url),'utf8');
const css=await readFile(new URL('./mc_palette.css',import.meta.url),'utf8');
const mod=await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
const {fuzzyScore,fuzzyMatch,rank,buildItems,coversMenus,LAYOUTS,LAYOUT_LABELS,mount}=mod;

assert.equal(buildItems({}).find(i=>i.label==='New session…')?.action.type,'newsession');
const paneItems=buildItems({panes:Object.keys(mod.TITLES)});
assert.equal(paneItems.filter(i=>i.label==='Review').length,1);
assert.ok(!paneItems.some(i=>i.label==='Images'||i.action?.pane==='images'));
assert.equal(paneItems.find(i=>i.label==='Review').action.pane,'review');
// The queue is a pane: the palette lists it once, as 'Queue'.
assert.equal(mod.TITLES.jobqueue,'Queue');
assert.equal(paneItems.filter(i=>i.action?.pane==='jobqueue').length,1);
assert(source.includes("doc.dispatchEvent(new CustomEvent('hx:newsession'))"));
// Import folder as session item has action type newsession and mode import
const importItem=buildItems({}).find(i=>i.label==='Import folder as session');
assert.ok(importItem);
assert.equal(importItem.group,'Console');
assert.equal(importItem.action.type,'newsession');
assert.equal(importItem.action.mode,'import');

let failed=0;
function check(name,fn){
  try{fn();console.log('PASS '+name);}
  catch(e){failed++;console.log('FAIL '+name);console.log(e&&e.stack||e);}
}

check('module shape: no static import, mount exported, import is DOM free',()=>{
  assert(!/^\s*import\s/m.test(source),'no static import');
  assert.equal(typeof mount,'function');
  assert.equal(mount({}),null,'mount without DOM returns null');
  assert.equal(LAYOUT_LABELS.night,'Night watch');
});

check("'cq' ranks 'Codex queue' first; non-matches dropped",()=>{
  const items=['Codex diff','./hx codex queue','Checkpoints','Docs quick','acquire','Codex queue','Settings'].map(label=>({label}));
  const ranked=rank('cq',items);
  assert.equal(ranked[0].label,'Codex queue');
  assert.deepEqual(ranked.map(i=>i.label).slice(0,2),['Codex queue','./hx codex queue']);
  assert(!ranked.some(i=>['Codex diff','Checkpoints','Settings'].includes(i.label)));
});

check('no match returns null',()=>{
  assert.equal(fuzzyScore('zz','Codex queue'),null);
  assert.equal(fuzzyScore('qc','Codex queue'),null,'order matters');
  assert.equal(fuzzyMatch('xyz','Settings'),null);
  assert.deepEqual(rank('zz',[{label:'Codex queue'}]),[]);
});

check('empty query keeps input order',()=>{
  const items=[{label:'b'},{label:'a'},{label:'c'}];
  assert.deepEqual(rank('',items),items);assert.deepEqual(rank('   ',items),items);
  assert.notEqual(rank('',items),items,'a copy, not the input array');
  assert.deepEqual(rank('',undefined),[]);
  assert.equal(fuzzyScore('','anything'),0);
});

check('word start, camel case and adjacency bonuses; stable ties',()=>{
  assert(fuzzyScore('cod','Codex')>fuzzyScore('cod','Cxoxd'),'adjacency bonus');
  assert(fuzzyScore('nw','Night watch')>fuzzyScore('nw','unwise'),'word start bonus');
  assert(fuzzyScore('cd','codexDiff')>fuzzyScore('cd','codexdiff'),'camel case counts as a word start');
  assert.deepEqual(fuzzyMatch('cq','Codex queue').positions,[0,6]);
  assert.equal(rank('CQ',[{label:'x'},{label:'Codex queue'}])[0].label,'Codex queue','case insensitive');
  const tie=rank('a',[{label:'ab',id:1},{label:'ab',id:2}]);assert.deepEqual(tie.map(i=>i.id),[1,2],'stable ties');
});

check("buildItems includes every HX.menu() entry, 'Layout: Night watch', Help and Settings, no dropped legacy items",()=>{
  const ran=[];
  const menu=[
    {label:'./hx codex status',group:'Codex',run:()=>ran.push('codex-status')},
    {label:'./hx codex list',group:'Codex',run:()=>ran.push('codex-list')},
    {label:'./hx status',group:'Harness',run:()=>ran.push('status')},
    {label:'./hg help (project)',group:'Harness',run:()=>ran.push('hg-help')},
    {label:'Terminal',group:'View',run:()=>ran.push('terminal')},
    {label:'Toggle log pane',group:'View',run:()=>ran.push('logs')},
    {label:'Command palette...',group:'View',run:()=>ran.push('palette')},
    {label:'Settings...',group:'View',run:()=>ran.push('settings-menu')},
  ];
  const commands=['./hx status','./hx codex status','./hx codex list','./hg help'];
  const items=buildItems({
    panes:['terminal','codexqueue',{id:'runs',title:'Runs'},'logs'],
    layouts:LAYOUTS,
    sessions:[{session:'$1',name:'main'},{session:'$2',name:'game'}],
    commands,
    menu,
  });
  for(const e of menu){
    const hit=items.find(i=>i.label===e.label);
    assert.ok(hit,'menu entry present: '+e.label);
    assert.equal(hit.group,e.group,'menu group preserved: '+e.label);
    assert.equal(hit.action.type,'menu');
    assert.equal(hit.action.run,e.run);
  }
  assert.deepEqual(items.filter(i=>i.action.type==='layout').map(i=>i.label),
    ['Layout: Terminal','Layout: Ops','Layout: Voice','Layout: Night watch']);
  assert.equal(items.find(i=>i.label==='Layout: Night watch').action.name,'night');
  assert.equal(items.find(i=>i.label==='Settings').action.type,'settings');
  assert.equal(items.find(i=>i.label==='Help').action.type,'help');
  assert.equal(items.filter(i=>i.label==='Terminal').length,1,'Terminal appears once');
  assert.equal(items.filter(i=>i.label==='Toggle log pane').length,1,'Toggle log pane appears once');
  assert.equal(items.filter(i=>i.label==='./hx status').length,1,'menu command not duplicated by commands[]');
  assert(!items.some(i=>i.label==='Toggle tmux status bar'),'dropped legacy item absent');
  assert(!items.some(i=>i.label==='Toggle side panel'),'dropped legacy item absent');
  assert.deepEqual(items.filter(i=>i.action.type==='session').map(i=>i.action.session),['$1','$2']);
  assert.deepEqual(items.filter(i=>i.action.type==='summon').map(i=>i.action.pane),['codexqueue','runs','logs']);
  assert.equal(rank('cq',items)[0].label,'Codex queue');
  assert.equal(rank('night watch',items)[0].label,'Layout: Night watch');
  assert(coversMenus(items,commands,menu));
  assert(!coversMenus(items,[...commands,'./hx verify'],menu));
  assert(!coversMenus(items.filter(i=>i.label!=='Route view'),commands,menu),'coversMenus requires Route view');
  // Backwards-compatible call with commands only (no menu array) still covers commands and fixed entries.
  const cmdOnly=buildItems({commands});
  assert(cmdOnly.some(i=>i.action.type==='command'&&i.action.command==='./hx status'));
  assert(cmdOnly.find(i=>i.action.command==='./hg help').label.endsWith('(project)'));
  assert(coversMenus(cmdOnly,commands));
  assert(!coversMenus(cmdOnly.filter(i=>i.label!=='Route view'),commands));
  assert.equal(buildItems().filter(i=>i.label==='Route view').length,1,'Route view appears once');
  assert.equal(buildItems({menu:[{label:'Route view',group:'View',run(){}}]}).filter(i=>i.label==='Route view').length,1,'Route view deduped with menu');
  assert(buildItems().some(i=>i.label==='Settings')&&buildItems().some(i=>i.label==='Help'));
  assert(buildItems().some(i=>i.label==='Layout: Night watch'));
});

check('mount renders .pal rows with group badges, runs menu entries, Layout: Night watch, Help and Settings',()=>{
  class StubEl{
    constructor(tag){
      this.tagName=tag.toUpperCase();this.id='';this._cls=new Set();this.hidden=false;
      this.value='';this.placeholder='';this._text='';this.children=[];this.parentNode=null;
      this.listeners=[];this.attrs=new Map();this.isConnected=true;this.focused=0;
      this.classList={
        add:(...cs)=>{for(const c of cs)if(c)this._cls.add(c);},
        remove:(...cs)=>{for(const c of cs)this._cls.delete(c);},
        contains:c=>this._cls.has(c),
        toggle:(c,on)=>{on=on===undefined?!this._cls.has(c):!!on;if(on)this._cls.add(c);else this._cls.delete(c);return on;},
      };
    }
    get className(){return [...this._cls].join(' ');}
    set className(v){this._cls=new Set(String(v||'').trim().split(/\s+/).filter(Boolean));}
    get firstElementChild(){return this.children[0]||null;}
    get textContent(){return this.children.length?this.children.map(c=>c.textContent).join(''):this._text;}
    set textContent(v){this.children=[];this._text=String(v??'');}
    setAttribute(k,v){this.attrs.set(k,String(v));}
    getAttribute(k){return this.attrs.has(k)?this.attrs.get(k):null;}
    appendChild(c){c.parentNode=this;this.children.push(c);return c;}
    append(...ns){for(const n of ns)this.appendChild(n);}
    replaceChildren(...ns){this.children=[];this.append(...ns);}
    addEventListener(type,fn,capture){this.listeners.push({type,fn,capture:!!capture});}
    click(){for(const l of this.listeners)if(l.type==='click')l.fn({type:'click',target:this});}
    focus(){this.focused++;doc.activeElement=this;}
    querySelector(){return null;}
    querySelectorAll(){return [];}
  }
  const body=new StubEl('body');
  const palette=new StubEl('div');palette.id='palette';palette.hidden=true;
  const filter=new StubEl('input');filter.id='palette-filter';
  const list=new StubEl('div');list.id='palette-list';
  const target=new StubEl('p');target.id='palette-target';
  const settings=new StubEl('div');settings.id='settings';settings.hidden=true;
  const help=new StubEl('div');help.id='help';help.hidden=true;
  palette.append(filter,list,target);
  body.append(palette,settings,help);
  const byId={palette,'palette-filter':filter,'palette-list':list,'palette-target':target,settings,help};
  const docListeners=[],winListeners=[];
  const doc={
    body,activeElement:null,
    getElementById:id=>byId[id]||null,
    createElement:tag=>new StubEl(tag),
    createTextNode:text=>{const n=new StubEl('#text');n.textContent=text;return n;},
    addEventListener:(t,fn)=>docListeners.push({t,fn}),
    dispatchEvent:ev=>{for(const l of docListeners)if(l.t===ev.type)l.fn(ev);},
  };
  const win={
    addEventListener:(t,fn)=>winListeners.push({t,fn}),
    dispatchEvent:ev=>{for(const l of winListeners)if(l.t===ev.type)l.fn(ev);},
  };
  const calls=[];
  let routeOpens=0;
  const hx={
    online:()=>true,
    paneMode:()=>true,
    panes:{list:()=>['terminal','runs'],setLayout:n=>calls.push(['layout',n]),show:id=>calls.push(['show',id]),hide:id=>calls.push(['hide',id]),get:()=>({shown:false})},
    feeds:new Map([['runs',{id:'runs',label:'Runs'}]]),
    sessions:()=>[{session:'$1',name:'DemoGame'}],
    menu:()=>[{label:'./hx codex status',group:'Codex',run:()=>calls.push(['menu','codex-status'])},{label:'Terminal',group:'View',run:()=>calls.push(['menu','terminal'])}],
    commands:['./hx codex status'],
    openSettings:()=>calls.push(['settings']),
    setHelp:on=>calls.push(['help',on]),
    open:s=>calls.push(['session',s]),
    showFeed:id=>calls.push(['showFeed',id]),
    routeView:{open:()=>{routeOpens++;calls.push(['route']);}},
  };
  const prevDoc=globalThis.document,prevWin=globalThis.window;
  globalThis.document=doc;globalThis.window=win;
  try{
    const api=mount(hx);
    assert.ok(api&&typeof api.open==='function');
    // Ctrl+K opens palette.
    win.dispatchEvent({type:'keydown',key:'k',ctrlKey:true,altKey:false,shiftKey:false,metaKey:false});
    assert.equal(api.isOpen(),true);
    assert.equal(body.classList.contains('mc-pal-open'),true);
    assert.ok(list.children.length>0);
    // Each row has group badge (.k), label, and enter kbd.
    const first=list.children[0];
    assert.ok(first.children[0].classList.contains('k'));
    assert.ok(first.children.at(-1).tagName==='KBD');
    // Filter for Night watch and press Enter.
    filter.value='night watch';
    for(const l of filter.listeners)if(l.type==='input'&&l.capture)l.fn({type:'input'});
    assert.equal(list.children[0].children[1].textContent,'Layout: Night watch');
    win.dispatchEvent({type:'keydown',key:'Enter'});
    assert.equal(api.isOpen(),false);
    assert.deepEqual(calls,[['layout','night']]);
    // Open via hx:palette, filter for codex status, click it.
    doc.dispatchEvent({type:'hx:palette'});
    assert.equal(api.isOpen(),true);
    filter.value='codex status';
    for(const l of filter.listeners)if(l.type==='input'&&l.capture)l.fn({type:'input'});
    list.children[0].click();
    assert.deepEqual(calls.at(-1),['menu','codex-status']);
    // Filter for Help and Settings.
    api.open();filter.value='Help';
    for(const l of filter.listeners)if(l.type==='input'&&l.capture)l.fn({type:'input'});
    list.children[0].click();
    assert.deepEqual(calls.at(-1),['help',true]);
    api.open();filter.value='Settings';
    for(const l of filter.listeners)if(l.type==='input'&&l.capture)l.fn({type:'input'});
    list.children[0].click();
    assert.deepEqual(calls.at(-1),['settings']);
    // Filter for Route view (from FIXED action.type==='route') and click it.
    api.open();filter.value='Route view';
    for(const l of filter.listeners)if(l.type==='input'&&l.capture)l.fn({type:'input'});
    assert.equal(list.children[0].children[1].textContent,'Route view');
    list.children[0].click();
    assert.equal(routeOpens,1,'Route view calls HX.routeView.open once');
    assert.deepEqual(calls.at(-1),['route']);
    // With HX.routeView undefined, running Route view does not throw.
    hx.routeView=undefined;
    api.open();filter.value='Route view';
    for(const l of filter.listeners)if(l.type==='input'&&l.capture)l.fn({type:'input'});
    assert.doesNotThrow(()=>list.children[0].click());
    assert.equal(routeOpens,1);
  }finally{
    if(prevDoc===undefined)delete globalThis.document;else globalThis.document=prevDoc;
    if(prevWin===undefined)delete globalThis.window;else globalThis.window=prevWin;
  }
});

check('mc_palette.js and mc_palette.css use mockup tokens only, no hex colour, no legacy variables or ids',()=>{
  const plain=css.replace(/\/\*[\s\S]*?\*\//g,'');
  assert(!/#[0-9a-fA-F]{3,8}\b/.test(plain),'no hex colour in mc_palette.css');
  assert(!/rgba?\s*\(/i.test(plain),'no raw rgb/rgba in mc_palette.css');
  assert(!/--(c-[0-9a-f]|bg-|mc-glass-)/.test(plain),'no legacy CSS variables in mc_palette.css');
  for(const legacy of ['#menu-codex','#menu-harness','#menu-view','body.mc-palette','#tmuxbar','#side-toggle']){
    assert(!css.includes(legacy),'mc_palette.css has no '+legacy);
    assert(!source.includes(legacy),'mc_palette.js has no '+legacy);
  }
  assert(/body\.mc-pal-open\s+#palette\[hidden\]\s*\{[^}]*display:\s*grid\s*!important/.test(plain),'beats [hidden]{display:none!important}');
  assert(/prefers-reduced-motion:\s*reduce/.test(plain),'reduced motion handled');
});

console.log(failed?`fails=${failed}`:'fails=0');
process.exit(failed?1:0);
