// mc_layout: the tiling workspace. Pure layout logic as named exports; all DOM work happens inside mount(HX).
// A layout is a list of {pane,col,row,w,h} with 0-based cells on a COLS x ROWS grid.
// All pane frames live inside #ws; placed panes take their gridArea and unplaced panes carry the .hidden class.
// No pane element ever relies on its own `hidden` attribute.

export const COLS=12;
export const ROWS=6;
export const PRESET_NAMES=Object.freeze(['focus','ops','voice','night']);
export const KNOWN_PANES=Object.freeze(['compose','terminal','core','comfy','review','llm','hunyuan','codexdiff','codexqueue','jobqueue','agenttree','runs','alerts','logs','cptimeline','branches','scout']);
export const TITLES=Object.freeze({compose:'Composer',terminal:'Terminal',core:'Jarvis',comfy:'ComfyUI',review:'Review',llm:'LLM',hunyuan:'Hunyuan',
  codexdiff:'Codex diff',codexqueue:'Codex queue',jobqueue:'Queue',agenttree:'Agents',runs:'Runs',alerts:'Alerts',logs:'Logs',scout:'Proposer',cptimeline:'Checkpoints',branches:'Branches'});
export const STORAGE_PREFIX='mc-layout:';
export const STORAGE_CURRENT='mc-layout-current';

const cell=(pane,col,row,w,h)=>Object.freeze({pane,col,row,w,h});
export const PRESETS=Object.freeze({
  focus:Object.freeze([cell('terminal',0,0,8,6),cell('alerts',8,0,4,4),cell('branches',8,4,4,2)]),
  ops:Object.freeze([cell('compose',0,0,6,4),cell('codexqueue',6,0,3,2),cell('agenttree',9,0,3,2),cell('runs',6,2,3,2),cell('scout',9,2,3,2),
    cell('alerts',0,4,12,2)]),
  voice:Object.freeze([cell('core',0,0,8,6),cell('compose',8,0,4,4),cell('alerts',8,4,4,2)]),
  night:Object.freeze([cell('runs',0,0,6,3),cell('logs',6,0,6,3),cell('alerts',0,3,4,3),cell('cptimeline',4,3,4,3),cell('agenttree',8,3,4,3)]),
});

const has=(known,id)=>known instanceof Set?known.has(id):Array.isArray(known)?known.includes(id):false;
const int=n=>Number.isInteger(n);

export function copy(layout){
  return Array.isArray(layout)?layout.map(e=>({pane:e.pane,col:e.col,row:e.row,w:e.w,h:e.h})):[];
}
export function preset(name){return copy(PRESETS[name]||PRESETS.focus);}

// Owner 2026-11-20: "the Jarvis pane should not even be open outside the Voice area".
export const VOICE_ONLY=Object.freeze(['core']);
// Tab-only panes (owner 2026-11-24): Jarvis lives in Voice, the tmux Terminal only in the Terminal tab (focus).
export const PANE_HOME=Object.freeze({core:'voice',terminal:'focus'});
export function paneAllowed(id,name){const h=PANE_HOME[id];return !h||h===name;}
export function forLayout(layout,name){return fill(copy(layout).filter(e=>paneAllowed(e.pane,name)));}

// Owner 2026-11-20: "Just having a missing pane like that a hole." Grow panes one track at a time
// (up, down, left, right) into strips of empty cells until no pane can grow; an empty layout stays empty.
export function fill(layout){
  const L=copy(layout);
  const g=occupied(L),free=(r,c)=>r>=0&&r<ROWS&&c>=0&&c<COLS&&!g[r*COLS+c];
  const take=(r,c)=>{g[r*COLS+c]=true;};
  let grew=true;
  while(grew){
    grew=false;
    for(const e of L){
      const col=[...Array(e.w)].map((_,i)=>e.col+i),row=[...Array(e.h)].map((_,i)=>e.row+i);
      if(col.every(c=>free(e.row-1,c))){col.forEach(c=>take(e.row-1,c));e.row--;e.h++;grew=true;continue;}
      if(col.every(c=>free(e.row+e.h,c))){col.forEach(c=>take(e.row+e.h,c));e.h++;grew=true;continue;}
      if(row.every(r=>free(r,e.col-1))){row.forEach(r=>take(r,e.col-1));e.col--;e.w++;grew=true;continue;}
      if(row.every(r=>free(r,e.col+e.w))){row.forEach(r=>take(r,e.col+e.w));e.w++;grew=true;}
    }
  }
  return L;
}

// Every reason the layout is not valid; empty when valid.
export function problems(layout,known=KNOWN_PANES){
  if(!Array.isArray(layout))return ['layout is not a list'];
  const out=[],seen=new Set(),grid=new Array(COLS*ROWS).fill(null);
  for(const e of layout){
    if(!e||typeof e!=='object'){out.push('entry is not an object');continue;}
    const {pane,col,row,w,h}=e;
    if(typeof pane!=='string'||!has(known,pane)){out.push('unknown pane '+pane);continue;}
    if(seen.has(pane)){out.push('duplicate pane '+pane);continue;}
    seen.add(pane);
    if(![col,row,w,h].every(int)||w<1||h<1||col<0||row<0||col+w>COLS||row+h>ROWS){out.push('pane '+pane+' is outside the grid');continue;}
    for(let r=row;r<row+h;r++)for(let c=col;c<col+w;c++){
      const k=r*COLS+c;
      if(grid[k]!==null){out.push('pane '+pane+' overlaps '+grid[k]);r=row+h;break;}
      grid[k]=pane;
    }
  }
  return out;
}
export function validate(layout,known=KNOWN_PANES){return problems(layout,known).length===0;}

export function placed(layout){return Array.isArray(layout)?layout.map(e=>e.pane):[];}

// Exchange the cells of a and b. A pane from the tray takes the cell of the placed one, which goes to the tray.
export function swap(layout,a,b){
  const L=copy(layout);
  if(a===b)return L;
  const ia=L.findIndex(e=>e.pane===a),ib=L.findIndex(e=>e.pane===b);
  if(ia>=0&&ib>=0){L[ia].pane=b;L[ib].pane=a;}
  // Owner 2026-12-23: nothing ever takes the terminal's place; the other pane is added beside it.
  else if(ia>=0){if(a==='terminal')return addPane(L,b);L[ia].pane=b;}
  else if(ib>=0){if(b==='terminal')return addPane(L,a);L[ib].pane=a;}
  return L;
}

export function toTray(layout,id){return copy(layout).filter(e=>e.pane!==id);}

function occupied(layout){
  const grid=new Array(COLS*ROWS).fill(false);
  for(const e of copy(layout))for(let r=e.row;r<e.row+e.h;r++)for(let c=e.col;c<e.col+e.w;c++)
    if(r>=0&&r<ROWS&&c>=0&&c<COLS)grid[r*COLS+c]=true;
  return grid;
}

// First empty cell in row-major order, grown right and then down while the cells stay empty.
export function freeSlot(layout){
  const g=occupied(layout),free=(r,c)=>!g[r*COLS+c];
  for(let r=0;r<ROWS;r++)for(let c=0;c<COLS;c++){
    if(!free(r,c))continue;
    let w=1;while(c+w<COLS&&free(r,c+w))w++;
    let h=1;
    grow:while(r+h<ROWS){for(let x=c;x<c+w;x++)if(!free(r+h,x))break grow;h++;}
    return {col:c,row:r,w,h};
  }
  return null;
}

// Place id in the first free slot; with no free cell it replaces the smallest pane (first one on a tie), never
// the terminal: when that is the only pane, id is added beside it.
export function summon(layout,id){
  const L=copy(layout);
  if(typeof id!=='string'||!id||L.some(e=>e.pane===id))return L;
  const slot=freeSlot(L);
  if(slot){L.push({pane:id,...slot});return L;}
  let best=-1;
  L.forEach((e,i)=>{if(e.pane!=='terminal'&&(best<0||e.w*e.h<L[best].w*L[best].h))best=i;});
  if(best<0)return addPane(L,id);
  L[best].pane=id;
  return L;
}

// Tray chip click: add id without replacing anything. A free slot is used first; else the largest pane
// (first one on a tie) is halved along its longer side and id takes the right or lower half. The terminal is
// halved only when no other pane is big enough (6 wide or 4 tall).
// Only when no pane can be split (all 1x1) does it fall back to summon().
export function addPane(layout,id){
  const L=copy(layout);
  if(typeof id!=='string'||!id||L.some(e=>e.pane===id))return L;
  const slot=freeSlot(L);
  if(slot){L.push({pane:id,...slot});return L;}
  let best=-1;
  const largest=ok=>L.forEach((e,i)=>{if(ok(e)&&(best<0||e.w*e.h>L[best].w*L[best].h))best=i;});
  largest(e=>e.pane!=='terminal'&&(e.w>=6||e.h>=4));
  if(best<0)largest(e=>e.w>1||e.h>1);
  if(best<0)return summon(L,id);
  const e=L[best];
  if(e.w>=e.h&&e.w>1&&(e.pane==='terminal'||e.w>=6)||e.h<2){const half=Math.ceil(e.w/2);L.push({pane:id,col:e.col+half,row:e.row,w:e.w-half,h:e.h});e.w=half;}
  else{const half=Math.ceil(e.h/2);L.push({pane:id,col:e.col,row:e.row+half,w:e.w,h:e.h-half});e.h=half;}
  return L;
}

// One pane over the whole grid. The layout before it rides along as a non-enumerable `prev`,
// so serialize() never stores it and restore() can bring it back.
export function maximise(layout,id){
  const prev=Array.isArray(layout)&&Array.isArray(layout.prev)?layout.prev:layout;
  const out=[{pane:id,col:0,row:0,w:COLS,h:ROWS}];
  Object.defineProperty(out,'prev',{value:copy(prev),enumerable:false});
  return out;
}
export function isMaximised(layout){return !!(Array.isArray(layout)&&Array.isArray(layout.prev));}
export function restore(layout,prev){
  const p=Array.isArray(prev)?prev:Array.isArray(layout)&&Array.isArray(layout.prev)?layout.prev:layout;
  return copy(p);
}

export function serialize(layout){return JSON.stringify(copy(layout));}
// Keep the first Review cell, or the first legacy Images cell when Review is absent.
export function migrateReview(layout){
  const winner=layout.find(e=>e.pane==='review')||layout.find(e=>e.pane==='images');
  return layout.flatMap(e=>{
    if(e.pane!=='review'&&e.pane!=='images')return [{...e}];
    return e===winner?[{...e,pane:'review'}]:[];
  });
}
export function parse(text,name='focus',known=KNOWN_PANES){
  const fallback=preset(name);
  if(typeof text!=='string'||!text)return fallback;
  let v;try{v=JSON.parse(text);}catch(e){return fallback;}
  if(!Array.isArray(v)||v.some(e=>!e||typeof e!=='object'))return fallback;
  let L=migrateReview(copy(v));
  if(["ops","voice"].includes(name)){
    if(validate(L,known))L=migrateCompose(L);
    const old=preset(name).map(e=>({...e,pane:e.pane==="compose"?"terminal":e.pane}));
    if(JSON.stringify(L)===JSON.stringify(old))return preset(name);
    return validate(L,known)?(L.every(e=>paneAllowed(e.pane,name))?L:forLayout(L,name)):fallback;
  }
  return validate(L,known)?forLayout(L,name):fallback;
}

// One-time migration (owner decision): a stored Focus layout without 'branches' gets it in the bottom 2 rows of
// alerts when alerts is at least 3 rows tall; otherwise it is returned unchanged and the pane stays a tray chip.
// Terminal header chips: the live model of each role of the attached project (owner 2026-11-21).
// MODELS: inventory row models [{role, live, configured, at, fallback, via, effort}] (via: worker row 'route' | 'claude'); roles never seen live are left out.
// EFFORT (owner 2026-11-21): shown after the model when the role has one ('main opus-5-5 medium'); haiku roles have none.
export const STALE_WORKER_MIN=2*60;
export function shortModel(id){return String(id||'').replace(/^claude-/,'').replace(/-\d{8}$/,'');}
export function modelChips(models,now=Date.now()/1000){
  const out=[];
  for(const m of Array.isArray(models)?models:[]){
    if(!m||!m.live)continue;
    const age=typeof m.at==='number'?Math.max(0,Math.round((now-m.at)/60)):null;
    const eff=m.effort?' '+m.effort:'';
    const title=m.role+': '+m.live+eff+(m.configured?', configured '+m.configured:'')+(m.fallback?' (FALLBACK)':'')+
      (age===null?'':', last reply '+(age<1?'now':age<120?age+' min ago':Math.round(age/60)+' h ago'))+
      (m.via==='route'?' via ./hx route run':'');
    // worker via 'claude': the Claude worker subagent ran because ./hx route run could not (the fallback).
    // A Claude worker run older than STALE_WORKER_MIN is history, not a live fallback: grey "worker idle" (owner 2026-11-21).
    const stale=m.via==='claude'&&age!==null&&age>STALE_WORKER_MIN;
    const text=stale?'worker idle':m.via==='claude'?'worker fallback ('+shortModel(m.live)+eff+')':m.role+' '+shortModel(m.live)+eff;
    out.push({role:m.role,text,title,fallback:!!m.fallback&&!stale});
  }
  return out;
}
// Roles whose header chip opens the model popover; every other chip (route) stays plain.
export const SETTABLE_ROLES=Object.freeze(['main','planner','explorer','worker','tester']);
// The option CONFIGURED stands for: itself, or the alias inside a full id ('claude-opus-5-5' -> 'opus'); '' when none does.
export function modelOption(configured,options){
  const v=String(configured||'').toLowerCase();
  return options.includes(v)?v:options.find(o=>v.split(/[^a-z]+/).includes(o))||'';
}
// Terminal header token stats: inventory row tokens {lifetime, week, week_new, week_cached, share_pct, complete} -> {text, title} or null.
function compactCount(value){
  const n=Math.round(value);
  if(n<1000)return String(n);
  const units=[[1e3,'K'],[1e6,'M'],[1e9,'B']];
  for(const [size,unit] of units){
    const v=Math.round(n/(size/10))/10;
    // A value that rounds to 1000 of a unit moves up to the next one; B is the last unit.
    if(v<1000||unit==='B')return v+unit;
  }
}
function commaCount(value){return String(Math.round(value)).replace(/\B(?=(\d{3})+$)/g,',');}
export function tokenStats(tokens){
  if(!tokens||typeof tokens!=='object')return null;
  const {lifetime,week,week_new:fresh,week_cached:cached,share_pct:share}=tokens;
  const has=Number.isFinite;
  if(!has(lifetime)&&!has(week))return null;
  const parts=[];
  if(has(lifetime))parts.push('lifetime '+compactCount(lifetime));
  if(has(week))parts.push('week '+compactCount(week));
  if(has(share))parts.push((share>0&&share<1?'<1':Math.round(share))+'% of all');
  if(tokens.complete===false)parts.push('counting…');
  const full=[];
  if(has(lifetime))full.push('lifetime '+commaCount(lifetime));
  if(has(week))full.push('week '+commaCount(week));
  if(has(fresh))full.push('week new '+commaCount(fresh));
  if(has(cached))full.push('week cached '+commaCount(cached));
  full.push('Claude tokens only');
  return {text:parts.join(' · '),title:full.join(' · ')};
}
export const MIGRATED_BRANCHES='mc.layout.migrated.branches';
export function migrateBranches(layout){
  const L=copy(layout);
  if(!Array.isArray(L)||L.some(e=>e.pane==='branches'))return L;
  const a=L.find(e=>e.pane==='alerts');
  if(!a||!(a.h>=3))return L;
  a.h-=2;
  L.push({pane:'branches',col:a.col,row:a.row+a.h,w:a.w,h:2});
  return L;
}

export const MIGRATED_SCOUT='mc.layout.migrated.scout';
// One-time migration (owner 2026-11-24): a stored Ops/Voice layout, customised or not, gets the Composer in the
// Terminal cell (same geometry); one with a Composer already is returned unchanged. The Terminal tab is untouched.
export const MIGRATED_COMPOSE='mc.layout.migrated.compose.';
export function migrateCompose(L){
  if(!Array.isArray(L)||L.some(e=>e.pane==='compose')||!L.some(e=>e.pane==='terminal'))return L;
  return L.map(e=>e.pane==='terminal'?{...e,pane:'compose'}:{...e});
}
export function migrateScout(layout){
  const L=copy(layout);
  if(L.some(e=>e.pane==='scout'))return L;
  const a=L.find(e=>e.pane==='runs');
  if(!a||a.w<2)return L;
  const w=Math.floor(a.w/2);a.w-=w;
  L.push({pane:'scout',col:a.col+a.w,row:a.row,w,h:a.h});
  return L;
}

// Owner 2026-11-24: the Composer is fixed in its layouts; it never gets a tray chip or a Send to tray button.
export const NO_TRAY=Object.freeze(['compose']);
export function trayOf(layout,allIds,name){
  const on=new Set(placed(layout)),out=[];
  for(const id of allIds||[])if(!on.has(id)&&!out.includes(id)&&!NO_TRAY.includes(id)&&(name==null||paneAllowed(id,name)))out.push(id);
  return out;
}

export function gridArea(e){return `${e.row+1} / ${e.col+1} / ${e.row+1+e.h} / ${e.col+1+e.w}`;}

// Render-time only: drop empty 'alerts'/'scout' cells, merging each into one full-edge neighbour. Never mutates its input.
export const COLLAPSIBLE=Object.freeze(['alerts','scout']);
export function collapseEmpty(cells,emptySet){
  const src=Array.isArray(cells)?cells:[];
  const gone=e=>COLLAPSIBLE.includes(e.pane)&&has(emptySet,e.pane);
  const out=src.map(e=>({...e}));
  const strip=[];
  const live=out.filter(e=>!gone(e));
  for(const r of out){
    if(!gone(r))continue;
    strip.push(r.pane);
    const cand=live.filter(n=>(n.row===r.row&&n.h===r.h&&(n.col+n.w===r.col||r.col+r.w===n.col))
      ||(n.col===r.col&&n.w===r.w&&(n.row+n.h===r.row||r.row+r.h===n.row)));
    if(!cand.length)continue;
    let best=cand.find(n=>n.pane==='terminal');
    // Largest neighbour; on equal area prefer a left/right one (same row), so the row widens.
    const side=n=>n.row===r.row&&n.h===r.h;
    if(!best){best=cand[0];for(const n of cand){const a=n.w*n.h,b=best.w*best.h;if(a>b||(a===b&&side(n)&&!side(best)))best=n;}}
    const c0=Math.min(best.col,r.col),r0=Math.min(best.row,r.row);
    const c1=Math.max(best.col+best.w,r.col+r.w),r1=Math.max(best.row+best.h,r.row+r.h);
    best.col=c0;best.row=r0;best.w=c1-c0;best.h=r1-r0;
  }
  return {cells:live,strip};
}

export function storedPreset(value){return PRESET_NAMES.includes(value)?value:'focus';}

// Resizable dividers (owner 2026-11-20: "panes need to be resizable and smart").
// Each layout keeps a weight per grid track ({cols:[COLS], rows:[ROWS]}); a divider is a grid line where a pane edge sits.
// Dragging a divider moves that whole line, so every pane on it follows and the neighbouring dividers stay put.
export const TRACKS_PREFIX='mc-tracks:';
export function defaultTracks(n){return new Array(n).fill(1);}
const sum=(a,i=0,j=a.length)=>{let s=0;for(let k=i;k<j;k++)s+=a[k];return s;};
export function lines(layout,axis){
  const n=axis==='row'?ROWS:COLS,out=new Set();
  for(const e of copy(layout)){
    const a=axis==='row'?e.row:e.col,b=a+(axis==='row'?e.h:e.w);
    if(a>0&&a<n)out.add(a);
    if(b>0&&b<n)out.add(b);
  }
  return [...out].sort((x,y)=>x-y);
}
// Put grid line `line` at fraction `frac` of the whole axis. Only the tracks between the dividers on either side change.
export function moveLine(tracks,line,frac,active,minFrac=0){
  const t=tracks.slice(),n=t.length,total=sum(t);
  if(!(line>0&&line<n)||!(total>0)||!Number.isFinite(frac))return t;
  const others=(active||[]).filter(x=>x!==line);
  const lo=Math.max(0,...others.filter(x=>x<line)),hi=Math.min(n,...others.filter(x=>x>line));
  const pLo=sum(t,0,lo)/total,pHi=sum(t,0,hi)/total;
  let f=Math.min(Math.max(frac,pLo+minFrac),pHi-minFrac);
  if(pHi-pLo<2*minFrac)f=(pLo+pHi)/2;
  const oldL=sum(t,lo,line),oldR=sum(t,line,hi),newL=(f-pLo)*total,newR=(pHi-f)*total;
  for(let k=lo;k<line;k++)t[k]=t[k]*newL/oldL;
  for(let k=line;k<hi;k++)t[k]=t[k]*newR/oldR;
  return t;
}
export function serializeTracks(s){return JSON.stringify({cols:s.cols,rows:s.rows});}
export function parseTracks(text){
  const fallback={cols:defaultTracks(COLS),rows:defaultTracks(ROWS)};
  if(typeof text!=='string'||!text)return fallback;
  let v;try{v=JSON.parse(text);}catch(e){return fallback;}
  const ok=(a,n)=>Array.isArray(a)&&a.length===n&&a.every(x=>typeof x==='number'&&Number.isFinite(x)&&x>0);
  return v&&ok(v.cols,COLS)&&ok(v.rows,ROWS)?{cols:v.cols.slice(),rows:v.rows.slice()}:fallback;
}
// Owner 2026-12-19 (Ops had an empty band under the panes): rows below the lowest pane edge take no space, so the
// panes that are placed fill the workspace (a layout without its Alerts pane no longer leaves rows 5-6 blank).
export function usedRows(layout){
  const L=Array.isArray(layout)?layout:[];
  return L.length?Math.min(ROWS,Math.max(...L.map(e=>e.row+e.h))):ROWS;
}
export function template(tracks,used=tracks.length){
  return tracks.map((w,i)=>i<used?`minmax(0, ${+w.toFixed(4)}fr)`:'minmax(0, 0fr)').join(' ');
}

export function mount(HX){
  if(typeof document==='undefined'||typeof window==='undefined')return null;
  const hx=HX&&typeof HX==='object'?HX:null;
  if(!hx||typeof hx.paneMode!=='function')return null;
  if(hx.panes&&hx.panes.__mcLayout)return hx.panes;
  const doc=document,win=window;
  const ws=doc.getElementById('ws'),tray=doc.getElementById('tray');
  if(!ws||!tray)return null;
  const noop=()=>{};
  const call=(fn,...a)=>{try{return typeof fn==='function'?fn(...a):undefined;}catch(e){console.warn('[mc_layout]',e);}};
  const mq=typeof win.matchMedia==='function'?win.matchMedia('(prefers-reduced-motion: reduce)'):null;
  const reduced=()=>!!(mq&&mq.matches);
  const store=(()=>{try{return win.localStorage||null;}catch(e){return null;}})();
  const load=k=>{try{return store?store.getItem(k):null;}catch(e){return null;}};
  const save=(k,v)=>{try{if(store)store.setItem(k,v);}catch(e){}};
  // Stored layout for preset n; a stored Focus layout gets the one-time branches migration, recorded so it never repeats.
  const loadLayout=n=>{
    const text=load(STORAGE_PREFIX+n);
    let lay=parse(text,n,known());
    try{
      const saved=JSON.parse(text);
      if(Array.isArray(saved)&&JSON.stringify(saved)!==JSON.stringify(migrateReview(saved))&&validate(migrateReview(saved),known()))save(STORAGE_PREFIX+n,serialize(lay));
    }catch(_){}
    if(text&&['ops','voice'].includes(n)){
      const old=preset(n).map(e=>({...e,pane:e.pane==='compose'?'terminal':e.pane}));
      try{if(JSON.stringify(copy(JSON.parse(text)))===JSON.stringify(old))save(STORAGE_PREFIX+n,serialize(lay));}catch(_){}
    }
    if(n==='focus'&&!load(MIGRATED_BRANCHES)){
      if(text){
        const m=migrateBranches(lay);
        if(m.length!==lay.length&&validate(m,known())){lay=m;save(STORAGE_PREFIX+n,serialize(m));}
      }
      save(MIGRATED_BRANCHES,'1');
    }
    if(['ops','voice'].includes(n)&&!load(MIGRATED_COMPOSE+n)){
      if(text){
        const m=migrateCompose(lay);
        if(m!==lay&&validate(m,known())){lay=m;save(STORAGE_PREFIX+n,serialize(m));}
      }
      save(MIGRATED_COMPOSE+n,'1');
    }
    if(n==='ops'&&!load(MIGRATED_SCOUT)){
      if(text){
        const m=migrateScout(lay);
        if(m.length!==lay.length&&validate(m,known())){lay=m;save(STORAGE_PREFIX+n,serialize(m));}
      }
      save(MIGRATED_SCOUT,'1');
    }
    return lay;
  };
  const make=(tag,cls,text)=>{const n=doc.createElement(tag);if(cls)n.className=cls;if(text!=null)n.textContent=text;return n;};

  hx.paneMode(true);
  doc.body.classList.add('mc-layout');

  const layouts=doc.getElementById('layouts');
  const pill=layouts?layouts.querySelector('.pill'):null;
  const presetBtns=layouts?[...layouts.querySelectorAll('button[data-l]')]:[];

  // Divider handles float over the grid (absolute, so they take no grid cell).
  const splits=make('div','mc-splits');
  ws.appendChild(splits);

  const recs=new Map();
  // Panes popover (spec phase 3): the tray opens upward from a footer button; chips keep their own click and Ctrl-click.
  let panesBtn=doc.getElementById('panes-btn');
  if(!panesBtn){
    panesBtn=make('button','panes-btn','Panes ');panesBtn.id='panes-btn';panesBtn.type='button';
    panesBtn.setAttribute('aria-haspopup','true');panesBtn.setAttribute('aria-expanded','false');
    const caret=make('span','caret','▾');panesBtn.appendChild(caret);
    tray.parentNode.insertBefore(panesBtn,tray);
    const setOpen=o=>{tray.classList.toggle('open',o);panesBtn.setAttribute('aria-expanded',String(o));};
    panesBtn.addEventListener('click',e=>{e.stopPropagation();setOpen(!tray.classList.contains('open'));});
    doc.addEventListener('click',e=>{if(tray.classList.contains('open')&&!tray.contains(e.target))setOpen(false);});
    doc.addEventListener('keydown',e=>{if(e.key==='Escape'&&tray.classList.contains('open'))setOpen(false);});
    tray.addEventListener('click',e=>{if(e.target.closest&&e.target.closest('.chip,.tray-reset')&&!e.ctrlKey&&!e.metaKey)setOpen(false);});
  }
  let name=storedPreset(load(STORAGE_CURRENT)),base=null,maxId=null,fitTimer=0,roTimer=0;
  let tracks=parseTracks(load(TRACKS_PREFIX+name)),dragging=null;
  const MIN_PX={col:180,row:90};
  const known=()=>{const s=new Set(KNOWN_PANES);for(const id of recs.keys())s.add(id);return s;};
  const rendered=()=>base?(maxId?maximise(base,maxId):base):[];
  const registeredIds=()=>[...recs.values()].filter(r=>r.registered).map(r=>r.id);
  const DRAG='text/x-mc-pane';

  function fitNow(){call(hx.fit);}
  function scheduleFit(){clearTimeout(fitTimer);fitTimer=setTimeout(fitNow,reduced()?0:300);}

  function dragData(e,id){
    if(!e.dataTransfer)return;
    e.dataTransfer.setData(DRAG,id);e.dataTransfer.setData('text/plain',id);e.dataTransfer.effectAllowed='move';
  }

  function ensure(id,title){
    let r=recs.get(id);if(r)return r;
    const pane=make('section','pane glass hidden');pane.dataset.pane=id;
    const head=make('h3');head.draggable=true;
    const dot=make('span','live');dot.dataset.state='wait';dot.setAttribute('aria-hidden','true');
    const label=make('span','pane-title',title||TITLES[id]||id);
    const act=make('span','act');
    const maxBtn=make('button','pane-max','⤢');maxBtn.type='button';maxBtn.title='Maximise';maxBtn.dataset.a='max';maxBtn.setAttribute('aria-pressed','false');
    const trayBtn=make('button','pane-min','–');trayBtn.type='button';trayBtn.title='Send to tray';trayBtn.dataset.a='min';
    act.append(maxBtn);if(!NO_TRAY.includes(id))act.append(trayBtn);
    head.append(dot,label,act);
    const body=make('div','body');
    body.appendChild(make('p','pane-wait','Waiting for '+(title||TITLES[id]||id)+'…'));
    pane.append(head,body);pane.setAttribute('aria-label',title||TITLES[id]||id);
    r={id,title:title||TITLES[id]||id,el:null,onShow:noop,onHide:noop,pane,head,body,dot,label,maxBtn,registered:false,shown:false};
    maxBtn.addEventListener('click',e=>{e.stopPropagation();api.maximise(id);});
    trayBtn.addEventListener('click',e=>{e.stopPropagation();api.hide(id);});
    head.addEventListener('dblclick',e=>{if(e.target.closest&&e.target.closest('button'))return;api.maximise(id);});
    head.addEventListener('dragstart',e=>{dragData(e,id);pane.classList.add('dragging');});
    head.addEventListener('dragend',()=>pane.classList.remove('dragging'));
    pane.addEventListener('dragover',e=>{
      if(!e.dataTransfer||![...e.dataTransfer.types].includes(DRAG))return;
      e.preventDefault();e.dataTransfer.dropEffect='move';pane.classList.add('drop');
    });
    pane.addEventListener('dragleave',e=>{if(!pane.contains(e.relatedTarget))pane.classList.remove('drop');});
    pane.addEventListener('drop',e=>{
      pane.classList.remove('drop');
      const src=e.dataTransfer&&e.dataTransfer.getData(DRAG);
      if(!src)return;
      e.preventDefault();
      if(src!==id)api.swap(src,id);
    });
    recs.set(id,r);ws.appendChild(pane);
    return r;
  }

  function paintDots(){
    for(const r of recs.values())r.dot.dataset.state=!r.registered?'wait':r.shown?'live':'idle';
  }

  function positionPill(){
    if(!pill)return;
    const active=presetBtns.find(b=>b.dataset.l===name);
    if(!active)return;
    pill.style.left=active.offsetLeft+'px';
    pill.style.width=active.offsetWidth+'px';
  }

  function paintTray(){
    tray.replaceChildren();
    const ids=trayOf(base||[],registeredIds(),name);
    for(const id of ids){
      const r=recs.get(id);
      const chip=make('button','chip',r.title);chip.type='button';chip.dataset.pane=id;chip.draggable=true;
      chip.title='Add '+r.title;
      const feed=hx.feeds instanceof Map?hx.feeds.get(id):null;
      if(feed&&feed.button&&feed.button.classList.contains('fresh'))chip.classList.add('fresh');
      chip.addEventListener('click',()=>api.show(id,{add:true}));
      chip.addEventListener('dragstart',e=>dragData(e,id));
      tray.appendChild(chip);
    }
    const rs=make('button','tray-reset','Reset preset');rs.type='button';rs.title='Restore the default layout of this tab';
    rs.addEventListener('click',()=>{api.resetLayout();});
    tray.appendChild(rs);
    if(panesBtn){panesBtn.firstChild.nodeValue='Panes'+(ids.length?' '+ids.length:'')+' ';panesBtn.hidden=false;}
    for(const b of presetBtns){
      const on=b.dataset.l===name;
      b.classList.toggle('on',on);
      b.setAttribute('aria-pressed',on?'true':'false');
    }
    positionPill();
  }

  // DOM placement only. All pane frames live in #ws; unplaced ones carry .hidden so #terminal and feed sections stay put.
  function paint(){
    const L=rendered(),at=new Map(L.map(e=>[e.pane,e]));
    for(const e of L)ensure(e.pane);
    for(const r of recs.values()){
      const e=at.get(r.id);
      if(e){
        r.pane.style.gridArea=gridArea(e);
        r.pane.classList.remove('hidden');
        if(r.pane.parentNode!==ws)ws.appendChild(r.pane);
      }else{
        r.pane.classList.add('hidden');
        r.pane.style.gridArea='';
      }
      const isMax=r.id===maxId;
      r.pane.classList.toggle('mc-maxed',isMax);
      r.maxBtn.setAttribute('aria-pressed',isMax?'true':'false');r.maxBtn.title=isMax?'Restore':'Maximise';
    }
    ws.classList.toggle('mc-has-max',!!maxId);
    paintTray();
  }

  // Shown state follows placement: hide first so the tail goes to the last shown tail pane.
  function sync(){
    const on=new Set(placed(rendered()));
    for(const r of recs.values())if(r.registered&&r.shown&&!on.has(r.id)){r.shown=false;call(r.onHide);}
    for(const r of recs.values())if(r.registered&&!r.shown&&on.has(r.id)){r.shown=true;call(r.onShow);}
    paintDots();
  }

  // Geometry of one axis of the workspace: content start, track space (without gaps) and gap, in px.
  function axisBox(axis){
    const cs=win.getComputedStyle(ws),px=v=>parseFloat(v)||0,n=axis==='row'?ROWS:COLS;
    const start=axis==='row'?px(cs.paddingTop):px(cs.paddingLeft);
    const size=axis==='row'?ws.clientHeight-start-px(cs.paddingBottom):ws.clientWidth-start-px(cs.paddingRight);
    const gap=px(axis==='row'?cs.rowGap:cs.columnGap);
    return {start,gap,space:Math.max(1,size-(n-1)*gap)};
  }
  function applyTracks(){
    ws.style.gridTemplateColumns=template(tracks.cols);
    ws.style.gridTemplateRows=template(tracks.rows,maxId?ROWS:usedRows(base));
    placeSplits();
  }
  function saveTracks(){save(TRACKS_PREFIX+name,serializeTracks(tracks));}
  function nudge(axis,line,deltaFrac){
    const key=axis==='row'?'rows':'cols',t=tracks[key],box=axisBox(axis);
    const at=sum(t,0,line)/sum(t)+deltaFrac;
    tracks={...tracks,[key]:moveLine(t,line,at,lines(base,axis),MIN_PX[axis]/box.space)};
    applyTracks();
  }
  // One handle per pane edge that sits on an inner line; offset* ignores FLIP transforms mid-animation.
  // Handles are reused by key, so the one under a drag keeps its pointer capture while the grid changes.
  function placeSplits(){
    const old=new Map([...splits.children].map(h=>[h.dataset.key,h])),keep=new Set();
    if(!maxId&&base){
      const col=axisBox('col'),row=axisBox('row');
      for(const e of base){
        const r=recs.get(e.pane);if(!r||r.pane.parentNode!==ws||r.pane.classList.contains('hidden'))continue;
        const p=r.pane;
        for(const axis of ['col','row']){
          const line=axis==='col'?e.col:e.row;
          if(line<=0)continue;
          const key=axis+':'+line+':'+e.pane;keep.add(key);
          let h=old.get(key);
          if(!h){
            h=make('div','mc-split mc-split-'+axis);
            h.dataset.key=key;h.dataset.axis=axis;h.dataset.line=String(line);
            h.setAttribute('role','separator');h.tabIndex=0;
            h.setAttribute('aria-orientation',axis==='col'?'vertical':'horizontal');
            h.title='Drag to resize; double-click to reset';
            splits.appendChild(h);
          }
          if(axis==='col'){h.style.left=(p.offsetLeft-col.gap/2)+'px';h.style.top=p.offsetTop+'px';h.style.height=p.offsetHeight+'px';}
          else{h.style.top=(p.offsetTop-row.gap/2)+'px';h.style.left=p.offsetLeft+'px';h.style.width=p.offsetWidth+'px';}
        }
      }
    }
    for(const [k,h] of old)if(!keep.has(k))h.remove();
  }
  splits.addEventListener('pointerdown',ev=>{
    const h=ev.target.closest&&ev.target.closest('.mc-split');if(!h||ev.button!==0)return;
    ev.preventDefault();
    const axis=h.dataset.axis,line=+h.dataset.line;
    dragging={axis,line,id:ev.pointerId,active:lines(base,axis),box:axisBox(axis),rect:ws.getBoundingClientRect(),raf:0,at:null};
    try{h.setPointerCapture(ev.pointerId);}catch(e){}
    doc.body.classList.add('mc-resizing','mc-resizing-'+axis);
  });
  splits.addEventListener('pointermove',ev=>{
    const d=dragging;if(!d||ev.pointerId!==d.id)return;
    const pos=d.axis==='row'?ev.clientY-d.rect.top:ev.clientX-d.rect.left;
    d.at=(pos-d.box.start-(d.line-0.5)*d.box.gap)/d.box.space;
    if(d.raf)return;
    d.raf=win.requestAnimationFrame(()=>{
      d.raf=0;if(dragging!==d||d.at==null)return;
      const key=d.axis==='row'?'rows':'cols';
      tracks={...tracks,[key]:moveLine(tracks[key],d.line,d.at,d.active,MIN_PX[d.axis]/d.box.space)};
      applyTracks();
    });
  });
  const endDrag=ev=>{
    const d=dragging;if(!d||(ev?.pointerId!=null&&ev.pointerId!==d.id))return;
    dragging=null;doc.body.classList.remove('mc-resizing','mc-resizing-col','mc-resizing-row');
    if(d.raf){win.cancelAnimationFrame(d.raf);d.raf=0;
      // Apply the move the cancelled frame would have applied, so the saved split matches the visible one.
      if(d.at!=null){const key=d.axis==='row'?'rows':'cols';
        tracks={...tracks,[key]:moveLine(tracks[key],d.line,d.at,d.active,MIN_PX[d.axis]/d.box.space)};applyTracks();}}
    saveTracks();scheduleFit();dispatch();
  };
  splits.addEventListener('pointerup',endDrag);
  splits.addEventListener('pointercancel',endDrag);
  // Capture can end without pointerup/cancel (window deactivation or a removed handle).
  splits.addEventListener('lostpointercapture',endDrag);
  win.addEventListener('blur',endDrag);
  splits.addEventListener('dblclick',ev=>{
    const h=ev.target.closest&&ev.target.closest('.mc-split');if(!h)return;
    const key=h.dataset.axis==='row'?'rows':'cols';
    tracks={...tracks,[key]:defaultTracks(key==='rows'?ROWS:COLS)};
    applyTracks();saveTracks();scheduleFit();
  });
  splits.addEventListener('keydown',ev=>{
    const h=ev.target.closest&&ev.target.closest('.mc-split');if(!h)return;
    const axis=h.dataset.axis,step=ev.shiftKey?0.05:0.01;
    const k=axis==='col'?{ArrowLeft:-step,ArrowRight:step}:{ArrowUp:-step,ArrowDown:step};
    if(!(ev.key in k))return;
    ev.preventDefault();nudge(axis,+h.dataset.line,k[ev.key]);saveTracks();scheduleFit();
    const again=splits.querySelector(`.mc-split[data-axis="${axis}"][data-line="${h.dataset.line}"]`);if(again)again.focus();
  });

  function dispatch(){
    try{doc.dispatchEvent(new CustomEvent('hx:layout',{detail:{name,layout:copy(base),maximised:maxId}}));}catch(e){}
  }

  function apply(next,{persist=true,animate=true}={}){
    endDrag(); // Finish before paint/placeSplits can detach the captured handle.
    base=forLayout(next,name);
    if(maxId&&!recs.has(maxId))maxId=null;
    const moving=[...ws.children].filter(n=>n.classList&&n.classList.contains('pane')&&!n.classList.contains('hidden'));
    if(animate&&hx.fx&&typeof hx.fx.flip==='function'){try{hx.fx.flip(moving,paint);}catch(e){paint();}}
    else paint();
    sync();applyTracks();
    if(persist){save(STORAGE_PREFIX+name,serialize(base));save(STORAGE_CURRENT,name);}
    scheduleFit();dispatch();
  }

  function flash(id){
    const r=recs.get(id);if(!r)return false;
    const target=r.pane.parentNode===ws&&!r.pane.classList.contains('hidden')
      ?r.pane
      :tray.querySelector(`.chip[data-pane="${CSS.escape(id)}"]`);
    if(!target)return false;
    target.classList.remove('flash');void target.offsetWidth;target.classList.add('flash');
    setTimeout(()=>target.classList.remove('flash'),900);
    return true;
  }

  function register({id,title,el,onShow,onHide,shown=false}={}){
    if(typeof id!=='string'||!id)return null;
    const r=ensure(id,title);
    if(title){r.title=title;r.label.textContent=title;r.pane.setAttribute('aria-label',title);}
    if(el&&el!==r.el){r.body.replaceChildren(el);r.el=el;}
    r.onShow=typeof onShow==='function'?onShow:noop;
    r.onHide=typeof onHide==='function'?onHide:noop;
    if(!r.registered){r.registered=true;r.shown=!!shown;}
    if(base){paint();sync();}
    return api.get(id);
  }

  function adoptFeed(id,feed){
    const sec=feed&&feed.section;if(!sec)return;
    const title=(feed.button&&feed.button.textContent)||TITLES[id]||id;
    register({id,title,el:sec,shown:call(hx.feedShown,id)===true,
      onShow:()=>{sec.hidden=false;call(hx.showFeed,id);},
      onHide:()=>call(hx.hideFeed,id)});
    sec.hidden=false;
    if(feed.button&&typeof MutationObserver==='function'){
      new MutationObserver(()=>{
        const chip=tray.querySelector(`.chip[data-pane="${CSS.escape(id)}"]`);
        if(chip)chip.classList.toggle('fresh',feed.button.classList.contains('fresh'));
      }).observe(feed.button,{attributes:true,attributeFilter:['class']});
    }
  }
  function syncFeeds(){
    if(!(hx.feeds instanceof Map))return;
    for(const [id,feed] of hx.feeds)if(!(recs.get(id)&&recs.get(id).registered))adoptFeed(id,feed);
  }

  const api={
    __mcLayout:true,
    register,
    show(id,opts){
      id=id==null?'terminal':id;
      const add=!!(opts&&opts.add);
      const r=recs.get(id);
      if(!r&&!KNOWN_PANES.includes(id))return false;
      if(!paneAllowed(id,name)){api.setLayout(PANE_HOME[id]);flash(id);return true;}
      const wasMax=maxId;
      if(maxId&&maxId!==id)maxId=null;
      if(!placed(base).includes(id))apply((add?addPane:summon)(base,id));
      else if(wasMax!==maxId)apply(base);
      flash(id);return true;
    },
    hide(id){
      id=id==null?'terminal':id;
      if(!placed(base).includes(id))return false;
      if(maxId===id)maxId=null;
      apply(toTray(base,id));return true;
    },
    swap(a,b){if(!a||!b||a===b)return false;maxId=null;apply(swap(base,a,b));return true;},
    maximise(id){
      if(!recs.has(id))return false;
      if(!paneAllowed(id,name))api.setLayout(PANE_HOME[id]);
      maxId=maxId===id?null:id;
      apply(!maxId||placed(base).includes(id)?base:summon(base,id));return true;
    },
    restore(){if(!maxId)return false;maxId=null;apply(base);return true;},
    flash,
    get(id){
      const r=recs.get(id);if(!r)return null;
      return {id:r.id,title:r.title,el:r.el,pane:r.pane,body:r.body,registered:r.registered,shown:r.shown};
    },
    list:registeredIds,
    resetLayout(){maxId=null;apply(preset(name));return true;},
    setLayout(n){
      if(!PRESET_NAMES.includes(n))return false;
      endDrag(); // Persist the drag's tracks under the old tab, before switching names.
      name=n;maxId=null;tracks=parseTracks(load(TRACKS_PREFIX+n));
      apply(loadLayout(n));return true;
    },
    current(){return {name,layout:copy(base),maximised:maxId,tray:trayOf(base||[],registeredIds(),name)};},
  };

  for(const b of presetBtns){
    b.type='button';
    b.addEventListener('click',()=>api.setLayout(b.dataset.l));
  }

  const termEl=hx.terminalEl||doc.getElementById('terminal');
  register({id:'terminal',title:'Terminal',el:termEl,shown:true,
    onShow:()=>call(hx.showFeed,null),onHide:()=>call(hx.hideFeed,null)});
  // The terminal header names the project of the attached session (owner 2026-11-21).
  const proj=make('span','pane-project');proj.hidden=true;
  recs.get('terminal').label.after(proj);
  const syncProject=()=>{const n=(call(hx.conn)||{}).name||'';if(proj.textContent!==n)proj.textContent=n;proj.hidden=!n;};
  doc.addEventListener('hx:conn',syncProject);doc.addEventListener('hx:frame',syncProject);syncProject();
  const chips=make('span','pane-models');chips.hidden=true;proj.after(chips);
  // Model popover of a settable role chip. It lives in <body> (the pane clips its overflow) and requests go over the
  // console bridge: feedRequest('api',{method,path,body}) answers {result}. Nothing is set without a change event.
  let pop=null;
  const saved=new Map(); // project+role -> values set since the last inventory, which may still hold the old ones
  const closePop=()=>{if(pop){pop.el.remove();pop=null;}};
  const apiCall=async(method,path,body)=>{
    const reply=await hx.feedRequest('api',{method,path,body}),r=reply&&reply.result;
    if(!r||typeof r!=='object')throw new Error((reply&&reply.message)||'no reply from the backend');
    if(r.ok===false)throw new Error(r.error||'request failed');
    return r;
  };
  const fillSelect=(sel,options)=>sel.replaceChildren(...['',...options].map(o=>{
    const n=make('option',null,o||'choose…');n.value=o;n.disabled=!o;return n;}));
  function openPop(chip,role){
    closePop();
    const project=call(hx.session),key=project+'\n'+role;
    const row=(call(hx.sessions)||[]).find(r=>r&&r.session===project);
    const m=(row&&Array.isArray(row.models)?row.models:[]).find(x=>x&&x.role===role)||{};
    const el=make('div','model-pop console-overlay'); // console-overlay: console.js leaves the focus alone
    const model=make('select'),effort=make('select'),fallback=make('input'),error=make('div');
    el.dataset.role=role;el.tabIndex=-1;el.setAttribute('role','dialog');el.setAttribute('aria-label',role+' model');
    model.name='model';effort.name='effort';fallback.name='fallback';fallback.type='checkbox';
    error.setAttribute('role','alert');error.hidden=true;
    const box=chip.getBoundingClientRect();
    Object.assign(el.style,{position:'fixed',top:Math.max(8,Math.min(box.bottom+6,win.innerHeight-200))+'px',
      left:Math.max(8,Math.min(box.left,win.innerWidth-236))+'px',width:'228px',
      boxSizing:'border-box',zIndex:'60',display:'grid',gap:'8px',padding:'10px 12px',background:'var(--bg-2)',color:'var(--ink)',
      border:'1px solid var(--edge)',borderRadius:'8px',font:'12px var(--sans)',outline:'none'});
    Object.assign(error.style,{color:'var(--red)',overflowWrap:'anywhere'});
    el.append(make('b',null,role));
    for(const [text,ctl] of [['Model',model],['Effort',effort],['Fallback',fallback]]){
      const l=make('label');l.append(make('span',null,text),ctl);
      Object.assign(l.style,{display:'flex',justifyContent:'space-between',alignItems:'center',gap:'8px'});
      if(ctl!==fallback)Object.assign(ctl.style,{width:'130px',background:'var(--bg-3)',color:'var(--ink)',border:'1px solid var(--edge)',borderRadius:'6px',padding:'3px'});
      el.append(l);
    }
    el.append(error);
    const cur={model:'',effort:'',on:false};
    const lock=on=>{model.disabled=effort.disabled=fallback.disabled=on;};
    const say=text=>{error.textContent=text;error.hidden=!text;};
    const paint=()=>{model.value=cur.model;effort.value=cur.effort;fallback.checked=cur.on;};
    // Send one owner change; a failure shows its text and puts the controls back to the values in force.
    const change=async(path,body,next)=>{
      say('');lock(true);
      try{
        await apiCall('POST',path,{project,role,...body});
        Object.assign(cur,next);
        if(next.model)saved.set(key,next);
      }catch(e){say(String(e&&e.message||e));}
      paint();lock(false);
    };
    const set=()=>{
      const next={model:model.value,effort:effort.value};
      // A worker chip showing a route run does not say which Claude model is configured: the owner picks both.
      if(!next.model||!next.effort){say('Choose a model and an effort');return;}
      return change('/api/models/set',next,next);
    };
    model.addEventListener('change',set);effort.addEventListener('change',set);
    fallback.addEventListener('change',()=>change('/api/models/fallback',{on:fallback.checked},{on:fallback.checked}));
    el.addEventListener('mousedown',e=>e.stopPropagation()); // console.js refocuses the terminal on a document mousedown
    pop={el,chip,project,back:doc.activeElement};
    lock(true);doc.body.appendChild(el);el.focus();
    apiCall('GET','/api/models/state?project='+encodeURIComponent(project)).then(s=>{
      fillSelect(model,s.models);fillSelect(effort,s.efforts);
      const routed=m.via==='route',eff=m.effort||'none';
      Object.assign(cur,{model:routed?'':modelOption(m.configured,s.models),effort:!routed&&s.efforts.includes(eff)?eff:''},saved.get(key));
      cur.on=!!(s.fallback&&s.fallback[role]);
      paint();lock(false);
    }).catch(e=>say(String(e&&e.message||e)));
  }
  function clickable(chip,role){
    chip.style.cursor='pointer';chip.tabIndex=0;chip.setAttribute('role','button');chip.setAttribute('aria-haspopup','dialog');
    const toggle=()=>{if(pop&&pop.chip===chip)closePop();else openPop(chip,role);};
    chip.addEventListener('click',toggle);
    chip.addEventListener('dblclick',e=>e.stopPropagation()); // the header maximises on a double click
    chip.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();toggle();}});
    return chip;
  }
  // Capture phase: a handler that stops propagation cannot keep the popover open, and Escape never reaches the terminal.
  doc.addEventListener('click',e=>{if(pop&&!pop.el.contains(e.target)&&!pop.chip.contains(e.target))closePop();},true);
  doc.addEventListener('keydown',e=>{
    if(!pop||e.key!=='Escape')return;
    const back=pop.back;
    e.preventDefault();e.stopPropagation();closePop();
    if(back&&typeof back.focus==='function')back.focus();
  },true);
  doc.addEventListener('hx:frame',e=>{if(e.detail&&e.detail.type==='inventory')saved.clear();});
  let chipKey='';
  const syncModels=()=>{
    const sid=call(hx.session),row=(call(hx.sessions)||[]).find(r=>r&&r.session===sid);
    if(pop&&pop.project!==sid)closePop();
    const list=modelChips(row&&row.models);
    const key=JSON.stringify(list.map(c=>[c.text,c.fallback,c.title]));
    if(key===chipKey)return;chipKey=key;
    chips.replaceChildren(...list.map(c=>{const e=make('span','model-chip'+(c.fallback?' fallback':''),c.text);e.title=c.title;return SETTABLE_ROLES.includes(c.role)?clickable(e,c.role):e;}));
    chips.hidden=!list.length;
  };
  const tokenEl=make('span','pane-tokens');tokenEl.hidden=true;chips.after(tokenEl);
  let tokenKey='';
  const syncTokens=()=>{
    const sid=call(hx.session),row=(call(hx.sessions)||[]).find(r=>r&&r.session===sid);
    const stats=tokenStats(row&&row.tokens);
    const key=stats?JSON.stringify([stats.text,stats.title]):'';
    if(key===tokenKey)return;tokenKey=key;
    if(!stats){tokenEl.hidden=true;return;}
    tokenEl.textContent=stats.text;tokenEl.title=stats.title;tokenEl.hidden=false;
  };
  const syncHeader=()=>{syncModels();syncTokens();};
  doc.addEventListener('hx:conn',syncHeader);doc.addEventListener('hx:frame',e=>{if(e.detail&&e.detail.type==='inventory')syncHeader();});syncHeader();
  const note=make('div','pane-note');
  note.appendChild(make('p',null,'Logs stream here when opened.'));
  const open=make('button','mini','Open logs');open.type='button';open.addEventListener('click',()=>call(hx.showFeed,'logs'));
  note.appendChild(open);
  register({id:'logs',title:'Logs',el:note,onShow:()=>call(hx.showFeed,'logs')});
  syncFeeds();

  apply(loadLayout(name),{animate:false});
  if(typeof win.requestAnimationFrame==='function')win.requestAnimationFrame(positionPill);

  if(typeof win.ResizeObserver==='function'){
    new win.ResizeObserver(()=>{clearTimeout(roTimer);roTimer=setTimeout(fitNow,120);}).observe(recs.get('terminal').pane);
    new win.ResizeObserver(()=>{if(!dragging)placeSplits();}).observe(ws);
    if(layouts)new win.ResizeObserver(positionPill).observe(layouts);
  }
  win.addEventListener('resize',()=>{scheduleFit();positionPill();});
  doc.addEventListener('hx:feed',e=>{
    const d=e.detail||{};
    if(d.action==='summon')api.show(d.id||'terminal');
  });
  doc.addEventListener('hx:frame',e=>{if(e.detail&&e.detail.type==='inventory')syncFeeds();});

  hx.panes=api;
  return api;
}
