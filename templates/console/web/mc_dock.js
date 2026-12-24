// Dock and footer connection line: mounts on #dock and #conn from index.html.
// No hover magnification or scaling (owner 2026-11-20). Pure helpers are named exports;
// mount(HX) does all DOM work. No static import, no top-level DOM access.

const LOG_NAME=/^(?:logs?|tail)(?:[:._-](.+))?$/i;

const TILE_LOOK=Object.freeze({
  logs:Object.freeze({glyph:'≡',c1:'#5ee7ff',c2:'#a07bff'}),
  ollama:Object.freeze({glyph:'◎',c1:'#7dffa8',c2:'#5ee7ff',logo:'vendor/icons/ollama.png'}),
  'llama-qwen':Object.freeze({glyph:'λ',c1:'#a07bff',c2:'#ff5fb8',logo:'vendor/icons/qwen.png'}),
  hunyuan3d:Object.freeze({glyph:'◆',c1:'#ffc35e',c2:'#ff5fb8',logo:'vendor/icons/hunyuan.png'}),
  comfyui:Object.freeze({glyph:'✿',c1:'#ff5fb8',c2:'#a07bff',logo:'vendor/icons/comfyui.png'}),
  codex:Object.freeze({glyph:'⌘',c1:'#5ee7ff',c2:'#7dffa8',logo:'vendor/icons/openai.png'}),
  explorer:Object.freeze({glyph:'⌕',c1:'#7dffa8',c2:'#ffc35e'}),
  worker:Object.freeze({glyph:'⚒',c1:'#a07bff',c2:'#5ee7ff'}),
  queue:Object.freeze({glyph:'▦',c1:'#7dffa8',c2:'#ff5fb8'}),
  gpu:Object.freeze({glyph:'▦',c1:'#7dffa8',c2:'#ff5fb8'}),
  tester:Object.freeze({glyph:'✓',c1:'#ff5fb8',c2:'#ffc35e'}),
  planner:Object.freeze({glyph:'✦',c1:'#ffc35e',c2:'#a07bff'}),
});

function normName(name){return String(name||'').trim().replace(/^agent:/i,'');}

// Mockup glyph and gradient colours for the 10 known names; unknown names get their first letter and --accent/--accent2.
// Agent roles carry no logo: one shared Claude logo made the four tiles identical; each shows its own glyph (owner 2026-11-23).
// logo: a local brand image under vendor/icons (owner 2026-11-22); the glyph shows when it is missing or fails to load.
export function tileLook(name){
  const raw=normName(name);
  const hit=TILE_LOOK[raw.toLowerCase()];
  if(hit)return hit.logo?{glyph:hit.glyph,c1:hit.c1,c2:hit.c2,logo:hit.logo}:{glyph:hit.glyph,c1:hit.c1,c2:hit.c2};
  return {glyph:raw?raw[0].toUpperCase():'?',c1:'var(--accent)',c2:'var(--accent2)'};
}

// tmux window_flags: '*' current, '-' last, '#' activity, '!' bell, '~' silence, then 'M' marked, 'Z' zoomed.
export function stateOf(flags){
  const f=String(flags||'');
  if(f.includes('*'))return 'active';
  if(/[#!~]/.test(f))return 'alert';
  if(f.includes('-'))return 'last';
  return 'idle';
}
function item(index,name,flags){
  const log=LOG_NAME.exec(name);
  return {index,name,state:stateOf(flags),current:String(flags||'').includes('*'),log:!!log,logName:log?log[1]||null:null};
}
// Windows of a `status` frame. A `windows` list is used when the backend sends one; otherwise the window
// list is read from the left-aligned status text ("0:claude- 1:codex*"). Times and numbers-only names are skipped.
export function dockItems(statusFrame){
  const m=statusFrame;if(!m||typeof m!=='object')return [];
  if(Array.isArray(m.windows)){
    return m.windows.filter(w=>w&&Number.isInteger(Number(w.index))&&w.name!=null)
      .map(w=>item(Number(w.index),String(w.name),w.flags??(w.active?'*':'')));
  }
  if(!Array.isArray(m.segments))return [];
  const text=m.segments.filter(s=>s&&s.align!=='right').map(s=>String(s.text??'')).join('');
  const out=[],seen=new Set();
  for(const hit of text.matchAll(/(?<![^\s\[\]|()])(\d+):([^\s|]+)/g)){
    const raw=hit[2],flag=/[*\-#!~][*\-#!~MZ]*$/.exec(raw);
    const name=flag?raw.slice(0,flag.index):raw,index=Number(hit[1]);
    if(!name||/^\d+(?::\d+)*$/.test(name)||seen.has(index))continue;
    seen.add(index);out.push(item(index,name,flag?flag[0]:''));
  }
  return out;
}

function normalizeWindows(windows){
  if(!windows)return [];
  if(Array.isArray(windows)){
    return windows.filter(w=>w&&Number.isInteger(Number(w.index))&&w.name!=null).map(w=>{
      if('state' in w&&'current' in w)return {...w,index:Number(w.index),name:String(w.name)};
      return item(Number(w.index),String(w.name),w.flags??(w.active?'*':''));
    });
  }
  if(typeof windows==='object')return dockItems(windows);
  return [];
}
function sourceOn(state){
  const s=String(state||'').toLowerCase();
  return s==='running'||s==='busy'||s==='active'||s==='up'||s==='online'||s==='idle';
}
function sourceState(state){
  const s=String(state||'').toLowerCase();
  if(s==='running'||s==='busy'||s==='active'||s==='up'||s==='online')return 'active';
  if(s==='idle')return 'idle';
  if(s==='alert'||s==='warn'||s==='error')return 'alert';
  return 'off';
}

// Merge HX.logSources() and tmux windows into dock tiles: Logs first, every source next (merged by name
// with any matching tmux window, case-insensitive), then unmatched windows of a known role only
// (DOCK_WINDOWS): a leftover window such as 'unsticker' or a shell gets no tile (owner 2026-11-21).
// The machine-wide GPU and CPU queue is the Queue pane (mc_queue.js), not a dock tile, so the
// 'queue' and 'gpu' windows are not docked; their TILE_LOOK entries stay (owner 2026-12-16).
export const DOCK_WINDOWS=['explorer','worker','tester','planner','codex'];
export function dockTiles({sources=[],windows=[]}={}){
  const srcs=Array.isArray(sources)?sources.filter(s=>s&&typeof s==='object'&&s.name!=null):[];
  const wins=normalizeWindows(windows);
  const mainWin=wins.find(w=>normName(w.name).toLowerCase()==='main')||null;
  const mainIndex=mainWin?mainWin.index:null;
  const byKey=new Map();
  for(const w of wins){
    const k=normName(w.name).toLowerCase();
    if(!k||k==='main'||byKey.has(k))continue;
    byKey.set(k,w);
  }
  const used=new Set();
  const seen=new Set(['main','logs']);
  const tiles=[];

  const logsWin=byKey.get('logs')||null;
  if(logsWin)used.add(logsWin.index);
  const anyLog=srcs.some(s=>!!s.log);
  tiles.push({
    name:'Logs',
    label:'Logs',
    kind:'logs',
    ...tileLook('Logs'),
    on:anyLog||!!(logsWin&&(logsWin.current||logsWin.state==='active'||logsWin.state==='alert')),
    state:logsWin&&logsWin.state==='alert'?'alert':(anyLog||(logsWin&&logsWin.current))?'active':'off',
    index:null,
    mainIndex,
    current:false,
    logName:null,
  });

  for(const s of srcs){
    const rawName=String(s.name);
    const label=s.label?String(s.label):normName(rawName)||rawName;
    const key=normName(label).toLowerCase()||normName(rawName).toLowerCase();
    if(!key||seen.has(key))continue;
    seen.add(key);
    const win=byKey.get(key)||byKey.get(normName(rawName).toLowerCase())||null;
    const look=tileLook(label||rawName);
    if(win){
      used.add(win.index);
      const sOn=sourceOn(s.state);
      const state=win.state==='alert'?'alert':(win.current||win.state==='active')?'active':sOn?sourceState(s.state):win.state;
      const on=win.current||win.state==='active'||win.state==='alert'||sOn;
      tiles.push({
        name:rawName,
        label,
        kind:'window',
        ...look,
        on,
        state,
        index:win.index,
        mainIndex,
        current:!!win.current,
        logName:rawName,
      });
    }else{
      tiles.push({
        name:rawName,
        label,
        kind:'log',
        ...look,
        on:sourceOn(s.state),
        state:sourceState(s.state),
        index:null,
        mainIndex,
        current:false,
        logName:rawName,
      });
    }
  }

  for(const w of wins){
    const k=normName(w.name).toLowerCase();
    if(!k||k==='main'||used.has(w.index)||!DOCK_WINDOWS.includes(k))continue;
    used.add(w.index);
    tiles.push({
      name:w.name,
      label:w.name,
      kind:'window',
      ...tileLook(w.name),
      on:!!w.current||w.state==='active'||w.state==='alert',
      state:w.state,
      index:w.index,
      mainIndex,
      current:!!w.current,
      logName:null,
    });
  }

  return tiles;
}

function b64(text){
  const bytes=new TextEncoder().encode(text);let s='';for(const b of bytes)s+=String.fromCharCode(b);return btoa(s);
}
// tmux keys that select a window: prefix + digit, or prefix ' (index prompt) for 10 and up.
export function selectKeys(index){return index>=0&&index<=9?'\x02'+index:"\x02'"+index+'\r';}

export function mount(HX){
  if(typeof document==='undefined')return null;
  const hx=HX&&typeof HX==='object'?HX:null;
  if(!hx)return null;
  const doc=document;
  const dock=doc.getElementById('dock');
  if(!dock)return null;
  if(dock.__mcDock)return dock.__mcDock;
  const connEl=doc.getElementById('conn');
  const call=(fn,...a)=>{try{return typeof fn==='function'?fn.apply(hx,a):undefined;}catch(e){console.warn('mc_dock',e);}};
  const showLogsPane=()=>{
    try{
      if(hx.panes&&typeof hx.panes.show==='function'){hx.panes.show('logs');return true;}
    }catch(e){console.warn('mc_dock',e);}
    return false;
  };
  // '?' button at the footer's right edge: opens #help through the same key path as the keyboard shortcut.
  if(!doc.getElementById('help-btn')&&connEl&&connEl.parentNode){
    const hb=doc.createElement('button');hb.id='help-btn';hb.type='button';hb.className='help-btn';hb.textContent='?';
    hb.title='Keyboard help';hb.setAttribute('aria-label','Keyboard help');
    hb.addEventListener('click',()=>{try{doc.body.dispatchEvent(new KeyboardEvent('keydown',{key:'?',bubbles:true}));}catch(e){console.warn('mc_dock',e);}});
    connEl.parentNode.appendChild(hb);
  }
  dock.setAttribute('role','navigation');
  dock.setAttribute('aria-label','Dock');
  if(connEl){
    connEl.setAttribute('role','status');
    connEl.setAttribute('aria-live','polite');
  }

  let tiles=[],lastKey='',lastStatus=null;

  function select(tile){
    if(!tile)return;
    if(tile.kind==='logs'){
      if(!showLogsPane())call(hx.setLogs,false);
      return;
    }
    // A tile with a feed opens it, even when a tmux window of that name exists: the console terminal is not
    // a tmux client, so prefix+index typed digits into the input (owner 2026-11-23).
    if(tile.kind==='log'||tile.logName){
      call(hx.openLog,tile.logName||tile.name);
      showLogsPane();
      return;
    }
    if(!call(hx.online))return;
    const target=tile.index;
    if(target==null)return;
    Promise.resolve(call(hx.send,'input',{data:b64(selectKeys(target))})).catch(e=>console.warn('mc_dock',e));
    const nextCurrent=target===tile.index?tile.index:null;
    tiles=tiles.map(t=>t.kind==='window'?{...t,current:nextCurrent!=null&&t.index===nextCurrent}:t);
    lastKey=JSON.stringify(tiles);
    for(const b of dock.children){
      const isCur=nextCurrent!=null&&b.dataset.kind==='window'&&Number(b.dataset.index)===nextCurrent;
      b.classList.toggle('current',isCur);
      if(isCur)b.setAttribute('aria-current','true');else b.removeAttribute('aria-current');
    }
    hx.terminalEl?.querySelector?.('textarea')?.focus();
  }

  function renderDock(frame){
    const curSess=call(hx.session);
    if(frame!==undefined){
      if(frame&&frame.session!=null&&curSess!=null&&frame.session!==curSess)return;
      lastStatus=frame;
    }else{
      const fromHx=call(hx.tmuxWindows);
      if(fromHx!==undefined)lastStatus=fromHx;
    }
    const winSrc=lastStatus&&lastStatus.session!=null&&curSess!=null&&lastStatus.session!==curSess?null:lastStatus;
    const sources=call(hx.logSources)||[];
    const next=dockTiles({sources,windows:winSrc});
    const key=JSON.stringify(next);
    if(key===lastKey)return;
    lastKey=key;
    tiles=next;
    dock.replaceChildren();
    tiles.forEach((tile,i)=>{
      const b=doc.createElement('button');
      b.type='button';
      b.className='dk';
      b.dataset.kind=tile.kind;
      b.dataset.name=tile.name;
      if(tile.index!=null)b.dataset.index=String(tile.index);
      b.classList.toggle('current',!!tile.current);
      if(tile.current)b.setAttribute('aria-current','true');
      b.title=tile.kind==='window'
        ?`${tile.index}: ${tile.label} · ${tile.state}`
        :tile.kind==='logs'
          ?'Open logs'
          :`${tile.label} · open log${tile.state&&tile.state!=='off'?' · '+tile.state:''}`;
      const st=doc.createElement('span');
      st.className=tile.on?'st':'st off';
      st.dataset.state=tile.state;
      const ic=doc.createElement('span');
      ic.className='ic';
      if(tile.logo){
        const gl=doc.createElement('span');
        gl.className='gl';
        gl.textContent=tile.glyph;
        ic.appendChild(gl);
        const img=doc.createElement('img');
        img.alt='';
        img.draggable=false;
        img.addEventListener('error',()=>{img.remove();ic.classList.remove('logo');});
        img.src=tile.logo;
        ic.classList.add('logo');
        ic.appendChild(img);
      }else ic.textContent=tile.glyph;
      if(ic.style&&typeof ic.style.setProperty==='function'){
        ic.style.setProperty('--c1',tile.c1);
        ic.style.setProperty('--c2',tile.c2);
      }
      const lb=doc.createElement('span');
      lb.className='lb';
      lb.textContent=tile.label;
      b.append(st,ic,lb);
      b.addEventListener('click',()=>select(tiles[i]));
      dock.appendChild(b);
    });
  }

  let connSpan=null;
  function renderConn(info){
    if(!connEl)return;
    const c=info&&typeof info==='object'?info:call(hx.conn);
    const on=!!(c&&c.online);
    const text=c&&c.text?String(c.text):on?'connected':'offline';
    connEl.classList.toggle('on',on);
    if(!connSpan||connSpan.parentNode!==connEl){
      connSpan=doc.createElement('span');
      connSpan.className='conn-text';
      connEl.replaceChildren(connSpan);
    }
    if(connSpan.textContent!==text)connSpan.textContent=text;
    connEl.title=text;
  }

  doc.addEventListener('hx:frame',e=>{
    const m=e&&e.detail;
    if(!m||typeof m!=='object')return;
    if(m.type==='status')renderDock(m);
    else if(m.type==='system')renderDock();
  });
  doc.addEventListener('hx:conn',e=>renderConn(e&&e.detail));

  renderDock(call(hx.tmuxWindows)||null);
  renderConn(call(hx.conn));

  const api={dock,conn:connEl,tiles:()=>tiles.slice()};
  dock.__mcDock=api;
  return api;
}
