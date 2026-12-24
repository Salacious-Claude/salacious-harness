import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import fs from 'node:fs';
// Import pure exports through a data URL, like core_test.mjs; no DOM exists here, so mount must not run on import.
const source=await readFile(new URL('./mc_dock.js',import.meta.url),'utf8');
const css=await readFile(new URL('./mc_dock.css',import.meta.url),'utf8');
const mod=await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
const {dockItems,dockTiles,tileLook,magnify,stateOf,selectKeys,mount}=mod;

assert(!/^\s*import\s/m.test(source),'no static import');
for(const fn of ['dockItems','dockTiles','tileLook','stateOf','selectKeys','mount'])assert.equal(typeof mod[fn],'function',fn);
assert.equal(mount(undefined),null,'mount without DOM returns null');
assert.equal(mount({}),null,'mount without DOM does not throw');
console.log('PASS module shape: no static import, exports present, import is DOM free');

{
  const frame={type:'status',session:'$1',fg:'default',bg:'green',segments:[
    {text:'[main] ',fg:'default',bg:'green',bold:false,align:'left'},
    {text:'0:claude- ',fg:'default',bg:'green',bold:false,align:'left'},
    {text:'1:codex*',fg:'black',bg:'white',bold:true,align:'left'},
    {text:' 2:logs:Codex# 3:cx-run',fg:'default',bg:'green',bold:false,align:'left'},
    {text:'"host" 12:34 20-Nov-26',fg:'default',bg:'green',bold:false,align:'right'}]};
  assert.deepEqual(dockItems(frame),[
    {index:0,name:'claude',state:'last',current:false,log:false,logName:null},
    {index:1,name:'codex',state:'active',current:true,log:false,logName:null},
    {index:2,name:'logs:Codex',state:'alert',current:false,log:true,logName:'Codex'},
    {index:3,name:'cx-run',state:'idle',current:false,log:false,logName:null}]);
  assert.deepEqual(dockItems({type:'status',segments:[{text:'0:zsh*Z 12:34',align:'left'}]}).map(i=>[i.index,i.name,i.state]),[[0,'zsh','active']]);
  assert.deepEqual(dockItems({type:'status',windows:[{index:4,name:'logs',flags:'*'}]}),
    [{index:4,name:'logs',state:'active',current:true,log:true,logName:null}]);
  assert.deepEqual(dockItems(null),[]);assert.deepEqual(dockItems({type:'status'}),[]);
  assert.deepEqual(dockItems({type:'status',segments:[{text:'0:a 0:b',align:'left'}]}).map(i=>i.name),['a'],'one item per index');
  assert.equal(stateOf('#'),'alert');assert.equal(stateOf('!'),'alert');assert.equal(stateOf(''),'idle');
  console.log('PASS dockItems from a sample status frame: names, indexes, state dots, log windows');
}

{
  // Mockup DK table glyphs and colours for all 10 names, plus fallback for unknown names.
  const expected=[
    ['Logs','≡','#5ee7ff','#a07bff'],
    ['Ollama','◎','#7dffa8','#5ee7ff','ollama'],
    ['llama-qwen','λ','#a07bff','#ff5fb8','qwen'],
    ['Hunyuan3D','◆','#ffc35e','#ff5fb8','hunyuan'],
    ['ComfyUI','✿','#ff5fb8','#a07bff','comfyui'],
    ['Codex','⌘','#5ee7ff','#7dffa8','openai'],
    ['Explorer','⌕','#7dffa8','#ffc35e'],
    ['Worker','⚒','#a07bff','#5ee7ff'],
    ['Tester','✓','#ff5fb8','#ffc35e'],
    ['Planner','✦','#ffc35e','#a07bff'],
  ];
  const here=new URL('.',import.meta.url).pathname;
  for(const [name,glyph,c1,c2,logo] of expected){
    const want=logo?{glyph,c1,c2,logo:`vendor/icons/${logo}.png`}:{glyph,c1,c2};
    assert.deepEqual(tileLook(name),want,name);
    assert.deepEqual(tileLook(name.toLowerCase()),want,name.toLowerCase());
    if(logo){
      const head=fs.readFileSync(here+want.logo).subarray(0,8);
      assert.deepEqual([...head],[137,80,78,71,13,10,26,10],`${want.logo} is a PNG`);
    }
  }
  assert.deepEqual(tileLook('agent:worker'),{glyph:'⚒',c1:'#a07bff',c2:'#5ee7ff'},'agent: prefix matches Worker');
  assert.deepEqual(tileLook('agent:explorer'),{glyph:'⌕',c1:'#7dffa8',c2:'#ffc35e'},'agent: prefix matches Explorer');
  assert.deepEqual(tileLook('cx-run'),{glyph:'C',c1:'var(--accent)',c2:'var(--accent2)'},'unknown gets first letter and accent tokens');
  assert.deepEqual(tileLook(''),{glyph:'?',c1:'var(--accent)',c2:'var(--accent2)'},'empty name gets fallback');
  console.log('PASS tileLook returns the mockup glyph and colours for all 10 names and fallback for unknown');
}

{
  const sources=[
    {name:'Ollama',label:'Ollama',kind:'ai',state:'running',log:true},
    {name:'llama-qwen',label:'llama-qwen',kind:'ai',state:'stopped',log:false},
    {name:'Codex',label:'Codex',kind:'ai',state:'running',log:true},
    {name:'agent:worker',label:'Worker',kind:'agent',state:'busy',log:true},
    {name:'agent:explorer',label:'Explorer',kind:'agent',state:'idle',log:true},
  ];
  const windows=[
    {index:0,name:'main',state:'last',current:false,log:false,logName:null},
    {index:1,name:'codex',state:'active',current:true,log:false,logName:null},
    {index:2,name:'worker',state:'idle',current:false,log:false,logName:null},
    {index:3,name:'cx-run',state:'idle',current:false,log:false,logName:null},
  ];
  const tiles=dockTiles({sources,windows});
  assert.deepEqual(tiles.map(t=>t.label),['Logs','Ollama','llama-qwen','Codex','Worker','Explorer'],'unknown window cx-run gets no tile');
  assert(!tiles.some(t=>t.label.toLowerCase()==='main'||t.name.toLowerCase()==='main'),'no tile for main');

  const byLabel=Object.fromEntries(tiles.map(t=>[t.label,t]));
  assert.equal(byLabel.Logs.kind,'logs');assert.equal(byLabel.Logs.glyph,'≡');assert.equal(byLabel.Logs.on,true);
  assert.equal(byLabel.Ollama.kind,'log');assert.equal(byLabel.Ollama.logName,'Ollama');assert.equal(byLabel.Ollama.on,true);assert.equal(byLabel.Ollama.index,null);
  assert.equal(byLabel['llama-qwen'].kind,'log');assert.equal(byLabel['llama-qwen'].on,false);assert.equal(byLabel['llama-qwen'].state,'off');
  assert.equal(byLabel.Codex.kind,'window');assert.equal(byLabel.Codex.index,1);assert.equal(byLabel.Codex.current,true);assert.equal(byLabel.Codex.mainIndex,0);
  assert.equal(byLabel.Worker.kind,'window');assert.equal(byLabel.Worker.index,2);assert.equal(byLabel.Worker.current,false);assert.equal(byLabel.Worker.on,true);assert.equal(byLabel.Worker.glyph,'⚒');
  assert.equal(byLabel.Explorer.kind,'log');assert.equal(byLabel.Explorer.logName,'agent:explorer');assert.equal(byLabel.Explorer.index,null);assert.equal(byLabel.Explorer.on,true);

  // Also accepts a raw status frame for windows and skips main.
  const rawFrame={type:'status',segments:[{text:'0:main* 1:shell- 2:worker# 3:planner',align:'left'}]};
  const fromFrame=dockTiles({sources:[{name:'agent:worker',label:'Worker',kind:'agent',state:'idle',log:true}],windows:rawFrame});
  assert.deepEqual(fromFrame.map(t=>[t.label,t.kind,t.index,t.state]),[
    ['Logs','logs',null,'active'],
    ['Worker','window',2,'alert'],
    ['planner','window',3,'idle'],
  ]);
  assert.deepEqual(dockTiles().map(t=>t.label),['Logs'],'empty input still yields Logs tile');
  console.log('PASS dockTiles merges log sources and windows by name, drops main, keeps unmatched windows of a known role only');
}

{
  // Owner 2026-11-20 (screenshot): "This looks bad when hovered over". Scaled chips overlapped their neighbours.
  assert.equal(magnify,undefined,'no magnifier');
  assert(!/mc-dock-s|pointermove/.test(source),'mount sets no scale on hover');
  assert(!/transform/.test(css),'dock items are never scaled');
  console.log('PASS hover never scales dock items over their neighbours');
}

{
  assert.equal(selectKeys(3),'\x023');assert.equal(selectKeys(12),"\x02'12\r");
  console.log('PASS window select keys');
}

{
  // No legacy #status, #tmuxbar, or #mc-dock references; CSS uses only console.css tokens.
  for(const legacy of ['#status','#tmuxbar','#mc-dock','mc-dock-item','mc-dock-dot','mc-dock-idx','body.mc-dock']){
    assert(!source.includes(legacy),'mc_dock.js has no '+legacy);
    assert(!css.includes(legacy),'mc_dock.css has no '+legacy);
  }
  assert(!/getElementById\(\s*['"]status['"]\s*\)/.test(source),'no stale #status lookup');
  assert(/getElementById\(\s*['"]dock['"]\s*\)/.test(source),'mounts on #dock');
  assert(/getElementById\(\s*['"]conn['"]\s*\)/.test(source),'renders #conn');
  assert(!/#[0-9a-fA-F]{3,8}\b/.test(css),'mc_dock.css has no hex colours');
  assert(!/--(c-[0-9a-f]|bg-|mc-glass-)/.test(css),'mc_dock.css has no legacy CSS variables');
  assert(!/#tray\b|\.tray\b/.test(css),'mc_dock.css does not touch #tray');
  assert(/help-btn/.test(source)&&/key:'\?'/.test(source),'footer ? button sends the help key');
  assert(/height:\s*22px/.test(css),'dock chips are 22px');
  assert(/prefers-reduced-motion:\s*reduce/.test(css),'mc_dock.css respects reduced motion');
  console.log('PASS legacy ids removed, #dock/#conn targeted, CSS uses console.css tokens only');
}

{
  // Minimal DOM stub for footer.glass > #dock + #tray + #conn to verify mount, clicks, status/system frames and hx:conn.
  class StubEl{
    constructor(tag){
      this.tagName=tag.toUpperCase();
      this.id='';
      this._classes=new Set();
      this.dataset={};
      this._props=new Map();
      this.style={setProperty:(k,v)=>this._props.set(k,String(v)),getPropertyValue:k=>this._props.get(k)||''};
      this._attrs=new Map();
      this.title='';
      this._text='';
      this.parentNode=null;
      this.children=[];
      this.listeners=[];
      this.focused=0;
      this.classList={
        add:(...cs)=>{for(const c of cs)if(c)this._classes.add(c);},
        remove:(...cs)=>{for(const c of cs)this._classes.delete(c);},
        contains:c=>this._classes.has(c),
        toggle:(c,force)=>{const on=force===undefined?!this._classes.has(c):!!force;if(on)this._classes.add(c);else this._classes.delete(c);return on;},
      };
    }
    get className(){return [...this._classes].join(' ');}
    set className(v){this._classes=new Set(String(v||'').trim().split(/\s+/).filter(Boolean));}
    get textContent(){return this.children.length?this.children.map(c=>c.textContent).join(''):this._text;}
    set textContent(v){this.children=[];this._text=String(v??'');}
    setAttribute(k,v){this._attrs.set(k,String(v));if(k==='id')this.id=String(v);}
    getAttribute(k){return this._attrs.has(k)?this._attrs.get(k):null;}
    removeAttribute(k){this._attrs.delete(k);}
    appendChild(c){if(c.parentNode)c.remove();c.parentNode=this;this.children.push(c);return c;}
    append(...ns){for(const n of ns)this.appendChild(n);}
    replaceChildren(...ns){for(const c of this.children)c.parentNode=null;this.children=[];this.append(...ns);}
    remove(){if(!this.parentNode)return;const i=this.parentNode.children.indexOf(this);if(i>=0)this.parentNode.children.splice(i,1);this.parentNode=null;}
    addEventListener(type,fn){this.listeners.push({type,fn});}
    click(){for(const l of this.listeners)if(l.type==='click')l.fn({type:'click',target:this});}
    focus(){this.focused++;}
    querySelector(sel){
      const hit=n=>{
        if(sel.startsWith('.'))return n.classList.contains(sel.slice(1));
        return n.tagName===sel.toUpperCase();
      };
      const walk=list=>{for(const c of list){if(hit(c))return c;const r=walk(c.children);if(r)return r;}return null;};
      return walk(this.children);
    }
  }
  const footer=new StubEl('footer');footer.className='glass';
  const dock=new StubEl('div');dock.id='dock';dock.className='dock';
  const tray=new StubEl('div');tray.id='tray';tray.className='tray';
  const conn=new StubEl('div');conn.id='conn';conn.className='conn';
  footer.append(dock,tray,conn);
  const termEl=new StubEl('div');const ta=new StubEl('textarea');termEl.appendChild(ta);
  const docListeners=[];
  const byId={dock,tray,conn};
  const doc={
    createElement:tag=>new StubEl(tag),
    getElementById:id=>byId[id]||null,
    addEventListener:(type,fn)=>docListeners.push({type,fn}),
    dispatchEvent:ev=>{for(const l of docListeners)if(l.type===ev.type)l.fn(ev);return true;},
  };

  const sent=[],openedLogs=[],shownPanes=[];
  let statusFrame={type:'status',session:'$1',segments:[{text:'0:main 1:codex* 2:tester',align:'left'}]};
  let sources=[
    {name:'Ollama',label:'Ollama',kind:'ai',state:'running',log:true},
    {name:'Codex',label:'Codex',kind:'ai',state:'running',log:true},
    {name:'agent:explorer',label:'Explorer',kind:'agent',state:'idle',log:true},
  ];
  let connState={online:true,session:'$1',name:'DemoGame',text:'connected · DemoGame'};

  const hx={
    online:()=>true,
    session:()=>'$1',
    tmuxWindows:()=>statusFrame,
    logSources:()=>sources,
    conn:()=>connState,
    terminalEl:termEl,
    send:(type,fields)=>{sent.push([type,fields]);return Promise.resolve();},
    openLog:name=>openedLogs.push(name),
    panes:{show:id=>{shownPanes.push(id);return true;}},
  };

  const prevDoc=globalThis.document;
  globalThis.document=doc;
  try{
    const api=mount(hx);
    assert.equal(api.dock,dock);
    assert.equal(mount(hx),api,'mount is idempotent');
    assert.equal(tray.children.length,0,'#tray stays untouched by mc_dock');

    // Initial render: Logs, Ollama, Codex (merged w/ window 1*), Explorer, tester (unmatched window 2).
    assert.deepEqual(dock.children.map(b=>b.querySelector('.lb').textContent),['Logs','Ollama','Codex','Explorer','tester']);
    const codexBtn=dock.children[2];
    assert.equal(codexBtn.classList.contains('current'),true);
    assert.equal(codexBtn.querySelector('.ic').textContent,'⌘');
    assert.equal(codexBtn.querySelector('.ic').classList.contains('logo'),true,'Codex tile shows its logo');
    const logoImg=codexBtn.querySelector('img');
    assert.equal(logoImg.src,'vendor/icons/openai.png');
    logoImg.listeners.find(l=>l.type==='error').fn({type:'error'});
    assert.equal(codexBtn.querySelector('img'),null,'broken logo is removed');
    assert.equal(codexBtn.querySelector('.ic').classList.contains('logo'),false,'glyph shows again after a load error');
    assert.equal(codexBtn.querySelector('.ic').textContent,'⌘');
    assert.equal(codexBtn.querySelector('.ic').style.getPropertyValue('--c1'),'#5ee7ff');

    // Click unmatched window tile -> selectKeys(2).
    dock.children[4].click();
    assert.equal(sent.length,1);
    assert.equal(sent[0][0],'input');
    assert.equal(Buffer.from(sent[0][1].data,'base64').toString(),selectKeys(2));
    assert.equal(ta.focused,1,'focuses terminal textarea');

    // Click the same window tile again -> still selects its own index (2).
    dock.children[4].click();
    assert.equal(sent.length,2);
    assert.equal(Buffer.from(sent[1][1].data,'base64').toString(),selectKeys(2));

    // Click log-source tile -> HX.openLog(name) + HX.panes.show('logs').
    dock.children[1].click();
    assert.deepEqual(openedLogs,['Ollama']);
    assert.deepEqual(shownPanes,['logs']);

    dock.children[3].click();
    assert.deepEqual(openedLogs,['Ollama','agent:explorer']);
    assert.deepEqual(shownPanes,['logs','logs']);

    // Tile merged with a tmux window opens its feed; it never types prefix+index into the terminal.
    const sentBefore=sent.length;
    dock.children[2].click();
    assert.equal(sent.length,sentBefore,'merged window tile sends no keys');
    assert.equal(openedLogs.at(-1),'Codex');
    openedLogs.pop();shownPanes.pop();

    // Click Logs tile -> HX.panes.show('logs').
    dock.children[0].click();
    assert.deepEqual(shownPanes,['logs','logs','logs']);

    // Re-render on hx:frame type 'status' (ignore other sessions).
    doc.dispatchEvent({type:'hx:frame',detail:{type:'status',session:'$other',segments:[{text:'0:ignored*',align:'left'}]}});
    assert.deepEqual(dock.children.map(b=>b.querySelector('.lb').textContent),['Logs','Ollama','Codex','Explorer','tester']);

    statusFrame={type:'status',session:'$1',segments:[{text:'0:main* 3:planner',align:'left'}]};
    doc.dispatchEvent({type:'hx:frame',detail:statusFrame});
    assert.deepEqual(dock.children.map(b=>b.querySelector('.lb').textContent),['Logs','Ollama','Codex','Explorer','planner']);

    // Re-render on hx:frame type 'system' when HX.logSources() updates.
    sources=[...sources,{name:'ComfyUI',label:'ComfyUI',kind:'ai',state:'idle',log:true}];
    doc.dispatchEvent({type:'hx:frame',detail:{type:'system'}});
    assert.deepEqual(dock.children.map(b=>b.querySelector('.lb').textContent),['Logs','Ollama','Codex','Explorer','ComfyUI','planner']);

    // #conn initial state + hx:conn updates.
    assert.equal(conn.classList.contains('on'),true);
    assert.equal(conn.textContent,'connected · DemoGame');
    doc.dispatchEvent({type:'hx:conn',detail:{online:false,session:'$1',name:'DemoGame',text:'offline · DemoGame'}});
    assert.equal(conn.classList.contains('on'),false);
    assert.equal(conn.textContent,'offline · DemoGame');
    doc.dispatchEvent({type:'hx:conn',detail:{online:true,session:'$1',name:'DemoGame',text:'copied'}});
    assert.equal(conn.classList.contains('on'),true);
    assert.equal(conn.textContent,'copied');
  }finally{
    if(prevDoc===undefined)delete globalThis.document;else globalThis.document=prevDoc;
  }
  console.log('PASS mount: #dock tiles, window/log clicks, status/system re-renders, #conn + hx:conn');
}

// The queue is the Queue pane (mc_queue.js), not a dock tile (owner 2026-12-16).
{
  const g=dockTiles({sources:[],windows:[{index:0,name:'main',state:'',current:true},{index:6,name:'queue',state:'',current:false},{index:7,name:'zsh',state:'',current:false},{index:8,name:'gpu',state:'',current:false}]});
  const names=g.filter(x=>x.kind==='window').map(x=>x.name);
  assert.ok(!names.includes('queue'),'queue window not docked');
  assert.ok(!names.includes('gpu'),'gpu window not docked');
  assert.deepEqual(names,[],'no queue, gpu or stray shell tile');
  assert.equal(mod.DOCK_WINDOWS.includes('queue'),false);
  assert.equal(mod.DOCK_WINDOWS.includes('gpu'),false);
}
