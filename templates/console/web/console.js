'use strict';
const {invoke} = window.__TAURI__.core;
const {listen} = window.__TAURI__.event;
// Match Windows Terminal's defaults (Campbell scheme, Cascadia Mono) so the console looks like the owner's terminal.
const FONT_FAMILY="'Cascadia Mono', Consolas, monospace", FONT_SIZE=16;
// Window title: name and version, plus a science quote centred in the native title bar (title_quotes.js, every 30 s).
let titleBase='Salacious Harness',titleQuote='',titleVersion='';
function applyTitle(){
  const TQ=window.TitleQuotes;
  const title=TQ?TQ.centred(titleBase,titleQuote,window.outerWidth||window.innerWidth,TQ.measureTitle):titleBase;
  if(document.title===title)return;
  document.title=title;
  try{window.__TAURI__.window.getCurrentWindow().setTitle(title).catch(e=>show(String(e)));}catch(e){show(String(e));}
}
function applyHarnessVersion(v){
  if(typeof v!=='string'||!v||v===titleVersion)return;
  titleVersion=v;
  titleBase=`Salacious Harness · version ${v}`;
  applyTitle();
}
window.TitleQuotes?.start(q=>{titleQuote=q;applyTitle();});
window.addEventListener('resize',()=>applyTitle());
const CAMPBELL={background:'#07090d',foreground:'#e6edf3',cursor:'#ffffff',selectionBackground:'#3a6ea5',
  black:'#7a8594',red:'#ff6b6b',green:'#4ade80',yellow:'#f5c542',blue:'#5aa2ff',magenta:'#d28cff',cyan:'#4dd8e6',white:'#d5dbe3',
  brightBlack:'#9aa5b4',brightRed:'#ff8f8f',brightGreen:'#7ef0a0',brightYellow:'#ffe27a',brightBlue:'#8cc0ff',
  brightMagenta:'#e5b3ff',brightCyan:'#8eeaf2',brightWhite:'#ffffff'};
// cursor: Windows Terminal's default is a blinking bar, also when unfocused (xterm defaults: block, outline).
const term = new Terminal({fontFamily:FONT_FAMILY,fontSize:FONT_SIZE,cursorStyle:'bar',cursorInactiveStyle:'bar',cursorBlink:true,theme:CAMPBELL,scrollback:2000,allowProposedApi:false});
term.open(document.getElementById('terminal'));
// Windows Terminal snaps the cell width to whole pixels (9 px for Cascadia Mono 16 px); xterm keeps the fractional
// advance (9.375 px), so every glyph lands on a different sub-pixel offset and looks blurred. Snap it the same way
// (xterm 6.0.0 internals, vendored, so they cannot change under us).
function snapCells(t){const cs=t._core&&t._core._charSizeService,ms=cs&&cs._measureStrategy;if(!ms)return;
  const raw=ms.measure.bind(ms);ms.measure=()=>{const r=raw(),d=window.devicePixelRatio||1;return{width:Math.round(r.width*d)/d,height:r.height};};
  cs.measure();}
snapCells(term);
// Box-drawing lines (the rules around Claude Code's input) are drawn by xterm itself only in the WebGL renderer, as solid
// whole-pixel lines like Windows Terminal; the DOM renderer uses the font glyph, which smears over 3 pixel rows.
// Without WebGL, or after a lost context, the DOM renderer takes over again.
function useWebgl(t){if(!window.WebglAddon)return;
  try{const a=new WebglAddon.WebglAddon();a.onContextLoss(()=>a.dispose());t.loadAddon(a);}catch(e){console.warn('WebGL renderer unavailable',e);}}
useWebgl(term);
// Cell size in CSS px as xterm lays it out after snapCells: whole device px wide, rows rounded up.
function cellSize(px){const probe=document.createElement('span');probe.textContent='MMMMMMMMMM';
  probe.style.cssText=`position:absolute;visibility:hidden;white-space:pre;font:${px}px ${FONT_FAMILY}`;
  document.body.appendChild(probe);const box=probe.getBoundingClientRect(),d=window.devicePixelRatio||1;probe.remove();
  return{w:Math.round(box.width/10*d)/d,h:Math.ceil(box.height*d)/d};}
term.focus();
// Focusing the window re-sends the size, so the console takes the tmux window back from another attached terminal.
window.addEventListener('focus',()=>{if(terminalShown()&&!overlayFocus())term.focus();clearTimeout(timer);timer=setTimeout(fit,50);});
document.addEventListener('mousedown',e=>setTimeout(()=>{if(terminalShown()&&!inFeedPane(e.target)&&!overlayFocus(e.target)&&!e.target.closest('#logterm,input,select,textarea,button'))term.focus();},0));
// Never accept terminal-requested clipboard writes.
term.parser.registerOscHandler(52, () => true);
let generation=null, online=false, session=null, pane=null, request=0, preferred='', timer, changeTimer, opening=false, openTimer;
const launchInfo=invoke('bridge_info');
let connMsg='';
const names={},paths={};
// Jarvis shows the selected session's project at the top.
function teleProject(){if(session)teleCore({project:{name:names[session]||'',path:paths[session]||''}});}
// The connection line has no node here: mc_dock shows it from HX.conn() and the hx:conn event.
function show(text){connMsg=text||'';document.dispatchEvent(new CustomEvent('hx:conn',{detail:connModel({online,session,name:names[session]||'',text:connMsg})}));if(text&&!booted)bootState(text);}
// Animated start/update screen (#boot): up until the first session list, and while `hx console update` runs.
const bootEl=document.getElementById('boot'),bootMsg=document.getElementById('boot-msg');let booted=false;
function bootState(text){if(!bootEl)return;if(text==null){bootEl.classList.add('gone');return;}bootEl.classList.remove('gone');bootMsg.textContent=String(text).replace(/[.…]+$/,'');}
// <console-model>
// Pure row models for the fleet strip, allowance card and alert centre (tested in console_test.mjs).
const CTX_CEILING=120000;
// gemini_plan ages by the agy cache file: the backend re-reads it only once it is 300 s old (GEMINI_PLAN_STALE), agy takes up to 90 s
// and the page polls every 60 s, so its limit must stay above 450 s or the Gemini Pro meters blank once every refresh cycle.
const MAX_AGE_MS={gemini:300000,gemini_plan:600000,claude:900000,codex:60000,colab:60000,status:60000,system:60000,comfy:60000};
function meterText(value){
  return typeof value==='number'&&Number.isFinite(value)?String(value):'--';
}
function isFresh(sourceTimeMs,maxAgeMs,nowMs){
  return typeof sourceTimeMs==='number'&&Number.isFinite(sourceTimeMs)
    &&typeof maxAgeMs==='number'&&Number.isFinite(maxAgeMs)
    &&typeof nowMs==='number'&&Number.isFinite(nowMs)
    &&nowMs-sourceTimeMs<=maxAgeMs;
}
function parseSourceTimeMs(raw){
  if(typeof raw==='number'&&Number.isFinite(raw))return raw*1000;
  if(typeof raw==='string'&&raw.trim()){const ms=Date.parse(raw);if(Number.isFinite(ms))return ms;}
  return null;
}
function meterMaxAgeMs(name){
  return MAX_AGE_MS[name];
}
function nullMeterData(name,data){
  if(data==null)return data;
  if(name==='claude')return {...data,windows:(data.windows||[]).map(w=>({...w,used_percent:null}))};
  if(name==='codex')return {...data,
    primary:data.primary?{...data.primary,used_percent:null}:null,
    secondary:data.secondary?{...data.secondary,used_percent:null}:null};
  if(name==='gemini_plan')return {...data,rows:(data.rows||[]).map(r=>({...r,used:null}))};
  if(name==='gemini')return {...data,models:(data.models||[]).map(m=>({...m,used:null,limited:false}))};
  if(name==='system')return {...data,cpu:null,
    ram:data.ram?{...data.ram,used:null,total:null}:null,
    gpu:data.gpu?{...data.gpu,used:null,total:null,percent:null,temperature:null}:null};
  if(name==='comfy')return {...data,queue:null,value:null,max:null};
  if(name==='status')return Array.isArray(data)?data.map(s=>s&&s.status?{...s,status:{...s.status,tokens:null}}:s):data;
  return null;
}
function meterSourceTimeMs(name,data,receivedAtMs){
  if(data&&typeof data==='object'){
    if(name==='claude'){const ms=parseSourceTimeMs(data.as_of);if(ms!=null)return ms;}
    if(name==='gemini_plan'){const ms=parseSourceTimeMs(data.asof??data.as_of);if(ms!=null)return ms;}
  }
  return receivedAtMs;
}
function comfyDisplay(m){
  const d=m&&typeof m==='object'?m:{};
  const queue=meterText(d.queue),value=meterText(d.value),max=meterText(d.max);
  return {
    state:`${d.running?(d.busy?'running':'idle'):'stopped'} · queue ${queue}${d.error?' · '+d.error:''}`,
    step:`${value}/${max}`,
    queue,value,max
  };
}
function allowanceText(pct){
  const t=meterText(pct);
  return t==='--'?'--':t+'%';
}
class MeterStore{
  constructor(){this.entries=new Map();}
  receive(name,data,nowMs,sourceTimeMs){
    const atMs=arguments.length>=4?sourceTimeMs:meterSourceTimeMs(name,data,nowMs);
    const maxAge=meterMaxAgeMs(name);
    const fresh=data!=null&&isFresh(atMs,maxAge,nowMs);
    const stored=data==null?data:(fresh?data:nullMeterData(name,data));
    this.entries.set(name,{data:stored,atMs,expired:data!=null&&!fresh});
    return stored;
  }
  get(name){const e=this.entries.get(name);return e?e.data:null;}
  fail(name){
    const e=this.entries.get(name);
    if(!e)return false;
    e.atMs=null;
    if(e.data==null)return false;
    e.data=nullMeterData(name,e.data);
    const changed=!e.expired;
    e.expired=true;
    return changed;
  }
  expire(nowMs){
    const expired=[];
    for(const [name,e] of this.entries){
      if(e.data==null||e.expired)continue;
      if(!isFresh(e.atMs,meterMaxAgeMs(name),nowMs)){
        e.data=nullMeterData(name,e.data);
        e.expired=true;
        expired.push(name);
      }
    }
    return expired;
  }
}
function agoText(sec){return sec<60?sec+'s':sec<3600?Math.floor(sec/60)+'m':Math.floor(sec/3600)+'h';}
function fleetRows(sessions,now,ceiling=CTX_CEILING){
  return (sessions||[]).map(s=>{const st=s.status;
    const zone=st?({'NEAR CEILING':'near','OVER CEILING':'over','HARD CAP':'hard'})[st.zone]||st.zone||'':'';
    const age=st&&Number.isFinite(st.time)?Math.max(0,Math.floor(now-st.time)):null;
    const limit=Number.isFinite(s.ceiling)&&s.ceiling>0?s.ceiling:ceiling;
    const cp=Number.isFinite(s.cp_time)?Math.max(0,Math.floor(now-s.cp_time)):null;
    // Owner 2026-11-23: context tokens are event-based; the last value holds while the session is idle.
    const tokens=st&&typeof st.tokens==='number'&&Number.isFinite(st.tokens)?st.tokens:null;
    return {session:s.session,name:s.name,zone,
      tokens,
      pct:tokens!=null?Math.max(0,Math.min(100,Math.round(100*tokens/limit))):null,
      busy:!!st&&(st.busy==='busy'||st.busy==='compacting'),attention:s.attention||'',model:st&&st.model||'',stale:!!(st&&st.stale),
      age:age==null?'':agoText(age),cp:cp==null?'':agoText(cp)};});
}
// Agent tree: main first, then the subagent roles, then Codex jobs; one row per run with its latest tool line.
const AGENT_ORDER=['main','explorer','worker','tester','planner'];
function agentTreeRows(reply,now){
  if(!reply)return [];
  const rows=[];
  const agents=(reply.agents||[]).slice().sort((a,b)=>AGENT_ORDER.indexOf(a.role)-AGENT_ORDER.indexOf(b.role));
  for(const a of agents){
    rows.push({key:a.role,label:a.role,desc:a.desc||'',depth:a.role==='main'?0:1,tool:a.tool||'',
      elapsed:Number.isFinite(a.started)?agoText(Math.max(0,Math.floor(now-a.started))):'',
      active:Number.isFinite(a.updated)&&now-a.updated<120});}
  for(const c of reply.codex||[])
    rows.push({key:c.id,label:c.id,desc:c.title||'',depth:1,tool:(c.mode||'')+(c.last?' '+c.last:''),
      elapsed:Number.isFinite(c.elapsed)?agoText(c.elapsed):'',active:c.state==='RUNNING'});
  return rows;
}
// Branches pane: one header per repo; an open repo lists the branches worth seeing (current, checked out in a
// worktree, ahead/behind, upstream gone, no upstream) with their worktrees nested, then detached worktrees, then "+N more".
// openSet maps a repo path to true/false (explicit); a missing entry opens the repo that holds selectedPath.
// showAll (optional Set of repo paths) lists every branch of those repos.
function branchRows(repos,openSet,selectedPath,showAll){
  if(!Array.isArray(repos))return [];
  const num=v=>Number.isFinite(v)?v:0;
  const flag=p=>{if(!openSet)return undefined;const v=openSet instanceof Map?openSet.get(p):openSet[p];return typeof v==='boolean'?v:undefined;};
  const inside=(top,p)=>typeof top==='string'&&top!==''&&typeof p==='string'&&(p===top||p.startsWith(top.replace(/\/+$/,'')+'/'));
  const short=b=>typeof b==='string'?b.replace(/^refs\/heads\//,''):'';
  const rows=[];
  for(const r of repos){
    if(!r||typeof r!=='object'||typeof r.path!=='string')continue;
    const branches=Array.isArray(r.branches)?r.branches.filter(b=>b&&typeof b.name==='string'):[];
    const wts=Array.isArray(r.worktrees)?r.worktrees.filter(w=>w&&typeof w.path==='string'):[];
    const cur=branches.find(b=>b.current);
    const explicit=flag(r.path);
    const open=explicit!==undefined?explicit:inside(r.top||r.path,selectedPath);
    rows.push({kind:'repo',key:r.path,name:r.name||r.path,branch:r.detached?'detached':(r.head||''),dirty:!!r.dirty,
      ahead:cur?num(cur.ahead):0,behind:cur?num(cur.behind):0,worktrees:wts.length,open:!!open,error:r.error||null});
    if(r.error||!open)continue;
    const all=!!(showAll&&showAll.has&&showAll.has(r.path));
    const shown=[];let hidden=0;
    for(const b of branches){
      if(all||b.current||b.worktree||num(b.ahead)||num(b.behind)||b.gone||!b.upstream)shown.push(b);else hidden++;}
    shown.sort((a,b)=>(b.current?1:0)-(a.current?1:0)||num(b.time)-num(a.time));
    const top=r.top||r.path,used=new Set();
    for(const b of shown){
      rows.push({kind:'branch',repo:r.path,name:b.name,current:!!b.current,upstream:b.upstream||null,ahead:num(b.ahead),behind:num(b.behind),
        gone:!!b.gone,noUpstream:!b.upstream&&!b.gone,worktree:b.worktree||null});
      if(!b.worktree)continue;
      const w=wts.find(x=>x.path===b.worktree)||wts.find(x=>short(x.branch)===b.name)||{path:b.worktree};
      used.add(w.path);
      // The repo's own checkout is the header; only linked worktrees get a row.
      if(w.path!==top)rows.push({kind:'worktree',repo:r.path,path:w.path,locked:!!w.locked,prunable:!!w.prunable});
    }
    for(const w of wts)if(!used.has(w.path)&&(w.detached||!w.branch)&&w.path!==top)
      rows.push({kind:'worktree',repo:r.path,path:w.path,locked:!!w.locked,prunable:!!w.prunable,detached:true,head:w.head||''});
    const more=hidden+num(r.more);
    if(more>0)rows.push({kind:'more',repo:r.path,count:more,all});
  }
  return rows;
}
// Codex kanban: queued / running / done columns; progress from the count of finished events in events.jsonl.
function kanbanColumns(rows){
  const out={queued:[],running:[],done:[]};
  for(const r of rows||[])(r.state==='RUNNING'?out.running:r.state==='QUEUED'||r.state==='READY'?out.queued:out.done).push(r);
  return out;
}
function kanbanProgress(row){
  if(row.state!=='RUNNING')return row.state==='QUEUED'||row.state==='READY'?0:100;
  const n=Math.max(0,row.events||0);
  return Math.min(95,Math.round(100*n/(n+20)));
}
// Checkpoint timeline: "## CP" entries newest first, plus how much context has grown since the newest one.
function cpTimeline(entries,status,now,ceiling=CTX_CEILING){
  const rows=(entries||[]).map(e=>({n:e.n,title:e.title,time:e.time,age:Number.isFinite(e.time)?agoText(Math.max(0,Math.floor(now-e.time))):''}));
  const tokens=status&&status.tokens!=null?status.tokens:null;
  const pct=tokens==null?null:Math.max(0,Math.min(100,Math.round(100*tokens/ceiling)));
  const last=entries&&entries.length?entries[0].time:null;
  const sec=Number.isFinite(last)?now-last:null;
  return {rows,since:{tokens,pct,age:sec==null?'none':agoText(Math.max(0,Math.floor(sec))),warn:pct!=null&&pct>=70&&(sec==null||sec>=1800)}};
}
function resetText(sec){
  if(sec<=0)return 'reset; waiting for a newer Codex run';
  const d=Math.floor(sec/86400),h=Math.floor(sec%86400/3600),m=Math.floor(sec%3600/60);
  return 'Resets in '+(d?`${d}d ${h}h`:h?`${h}h ${m}m`:`${m}m`);
}
function allowanceModel(claude,codex,now,gemini,plan,colab){
  const num=v=>typeof v==='number'&&Number.isFinite(v)?v:null;
  const tone=p=>p==null?'blue':p>=90?'red':p>=75||false?'amber':'blue';
  const out=[];
  for(const w of (claude&&claude.windows)||[]){
    const used=num(w.used_percent),pct=used==null?null:Math.min(100,used);
    const label=/session/i.test(w.name)?'5h':/^this week$/i.test(w.name)?'wk':w.name.replace(/\s*only$/i,'')+' wk';
    out.push({group:'Claude',label,pct,tone:pct==null?'blue':pct>=90?'red':pct>=50?'amber':'blue',reset:'Resets '+String(w.resets||'').replace(/\s*\([^)]*\)\s*$/,''),resetAt:Number.isFinite(w.resets_at)?w.resets_at:null});}
  for(const w of codex?[codex.primary,codex.secondary]:[]){if(!w)continue;
    const left=Number.isFinite(w.resets_at)?w.resets_at-now:NaN,used=num(w.used_percent),pct=left<=0?0:(used==null?null:Math.round(used));
    out.push({group:'Codex',label:w.window_minutes===300?'5h':w.window_minutes===10080?'wk':w.window_minutes%60===0?w.window_minutes/60+'h':w.window_minutes+'m',pct,tone:tone(pct),reset:Number.isFinite(left)?resetText(left):'',resetAt:Number.isFinite(w.resets_at)?w.resets_at:null});}
  // Gemini subscription (agy /usage: what Neon runs on): share used per window.
  for(const r of (plan&&plan.rows)||[]){const main=/^gemini models$/i.test(r.group);
    const used=num(r.used),pct=used==null?null:Math.round(used),left=Date.parse(r.resets)/1000-now;
    out.push({group:'Gemini Pro',label:main?r.window:r.group.replace(/ models?$/i,'')+' '+r.window,pct,tone:tone(pct),reset:Number.isFinite(left)?resetText(Math.max(60,left)):'',resetAt:Number.isFinite(left)?now+left:null});}
  // Gemini free key: requests per model per day (LA midnight reset); a 429 today shows the model as full.
  for(const m of (gemini&&gemini.models)||[]){if(!m.limit)continue;
    const used=num(m.used),pct=m.limited?100:(used==null?null:Math.min(100,Math.round(100*used/m.limit)));
    out.push({group:'Gemini',label:/lite/i.test(m.model)?'Lite':/flash/i.test(m.model)?'Flash':m.model.replace(/^gemini-/,''),pct,tone:tone(pct),reset:`${meterText(used)}/${meterText(m.limit)} · ${resetText(Math.max(60,gemini.reset-now))}`,resetAt:Number.isFinite(gemini.reset)?gemini.reset:null});}
  if(colab?.available)out.push({group:'Colab',label:`CU ${colab.balance}`,pct:colab.pct,tone:colab.tone,
    reset:`${colab.rate}/h · ${colab.running} running`});
  return out;
}
function alertAdd(list,alert,now,cap=50){
  if(list.some(a=>a.key===alert.key))return list;
  return [{...alert,time:now,dismissed:false},...list].slice(0,cap);
}
function alertDismiss(list,key){return list.map(a=>a.key===key?{...a,dismissed:true}:a);}
function alertClear(list){return list.map(a=>({...a,dismissed:true}));}
function alertCount(list){return list.filter(a=>!a.dismissed).length;}
function alertPrune(list,activeKeys){return list.filter(a=>!a.cond||activeKeys.includes(a.key));}
// </console-model>
// <console-hx>
// Pure models behind HX.logSources(), HX.conn() and HX.menu() (tested in console_test.mjs).
function logSourcesModel(m){
  const out=[];
  for(const e of (m&&m.ai)||[])out.push({name:e.name,label:e.name,kind:'ai',state:e.state||'',log:!!e.log});
  for(const a of (m&&m.agents)||[])out.push({name:a.name,label:a.role.charAt(0).toUpperCase()+a.role.slice(1),kind:'agent',state:a.state||'',log:true});
  return out;
}
function connModel({online,session,name,text}){
  return {online:!!online,session:session??null,name:name||'',text:text||`${online?'connected':'offline'} · ${name||session||''}`};
}
// The former Codex, Harness and View menus, as palette entries.
function menuModel(catalog,act){
  const cmd=(group,c)=>({label:c+(c.startsWith('./hg')?' (project)':''),group,run:()=>act.type(c)});
  return [...catalog.filter(c=>c.startsWith('./hx codex')).map(c=>cmd('Codex',c)),
    ...catalog.filter(c=>!c.startsWith('./hx codex')).map(c=>cmd('Harness',c)),
    {label:'Terminal',group:'View',run:()=>act.terminal()},
    {label:'Route view',group:'View',run:()=>act.route()},
    {label:'Toggle log pane',group:'View',run:()=>act.logs()},
    {label:'Command palette...',group:'View',run:()=>act.palette()},
    {label:'Settings...',group:'View',run:()=>act.settings()}];
}
// </console-hx>
// <resume-gate>
// tmux %pause (or a dropped frame) asks the page to resume. A resume of the shown pane resnapshots it, so answer
// only once xterm has drawn its backlog, merge repeated pauses, and resnapshot one pane at most once per minMs.
class ResumeGate{
  constructor(send,{minMs=1000,drainMs=2000,now=()=>performance.now(),later=(f,ms)=>setTimeout(f,ms)}={}){
    this.send=send;this.minMs=minMs;this.drainMs=drainMs;this.now=now;this.later=later;this.last=new Map();this.waiting=new Set();}
  paused(session,pane,shown,drain){
    if(!shown){this.send(session,pane);return;}
    const key=session+' '+pane;if(this.waiting.has(key))return;this.waiting.add(key);
    let drained=false;
    const ready=()=>{if(drained)return;drained=true;const wait=Math.max(0,(this.last.has(key)?this.last.get(key):-Infinity)+this.minMs-this.now());
      this.later(()=>{this.waiting.delete(key);this.last.set(key,this.now());this.send(session,pane);},wait);};
    this.later(ready,this.drainMs);drain(ready);}
}
// </resume-gate>
// <keymap>
// Global keys are only Alt+1..9 (sessions) and Ctrl+Tab (feeds); '?' toggles help outside the terminal and inputs.
function keymapAction(e,{inTerminal=false,inInput=false,overlayOpen=false}={}){
  if(overlayOpen||e.metaKey)return null;
  if(e.altKey&&!e.ctrlKey&&!e.shiftKey){const m=/^Digit([1-9])$/.exec(e.code||'');if(m)return {type:'session',index:Number(m[1])-1};}
  if(e.ctrlKey&&!e.altKey&&e.key==='Tab')return {type:'feed',dir:e.shiftKey?-1:1};
  if(e.key==='?'&&!e.ctrlKey&&!e.altKey&&!inTerminal&&!inInput)return {type:'help'};
  return null;
}
function cycleIndex(cur,n,dir){if(n<=0)return -1;if(cur<0)return dir>0?0:n-1;return (cur+dir+n)%n;}
function rovingIndex(key,i,n){
  if(n<=0)return -1;
  if(key==='ArrowDown')return Math.min(n-1,i+1);if(key==='ArrowUp')return Math.max(0,i-1);
  if(key==='Home')return 0;if(key==='End')return n-1;return -1;
}
// </keymap>
const resumeGate=new ResumeGate((s,p)=>send('resume',{session:s,pane:p}).catch(e=>show(String(e))));
function send(type,fields={}) {
  if(!online) return Promise.reject(new Error('offline; input discarded'));
  return invoke('send_frame',{message:{v:1,id:++request,generation,session,pane,type,...fields}});
}
const pasteWaiters=new Map();
let pasteActive=false;
function pasteRequest(type,fields={}){
  const id=++request;
  return new Promise((resolve,reject)=>{
    const timer=setTimeout(()=>{pasteWaiters.delete(id);reject(new Error('timeout'));},type==='pasteclip'?20000:10000);
    pasteWaiters.set(id,{resolve,reject,timer});
    send(type,{...fields,id}).catch(e=>{clearTimeout(timer);pasteWaiters.delete(id);reject(e);});
  });
}
document.getElementById('terminal').addEventListener('paste',event=>{
  if(overlayFocus()){event.preventDefault();return;}
  const clipboard=event.clipboardData;
  if(!clipboard)return;
  const item=Array.from(clipboard.items).find(i=>i.kind==='file'&&['image/png','image/jpeg','image/webp'].includes(i.type));
  if(!item&&clipboard.getData('text/plain'))return;
  event.preventDefault();event.stopPropagation();
  if(pasteActive){show('paste busy');return;}
  pasteActive=true;
  // Clipboard items go blank once the paste event returns, so keep the type before the first await.
  const target={session,pane},mime=item?item.type:null;
  (async()=>{
    if(!item){show('pasting image 0%');await pasteRequest('pasteclip',target);return;}
    const file=item.getAsFile();
    if(!file)throw new Error('clipboard has no image');
    if(file.size>20*1024*1024){show('image too large');return;}
    const data=new Uint8Array(await file.arrayBuffer()),chunk=768*1024;
    const upload=Array.from(crypto.getRandomValues(new Uint8Array(12)),v=>v.toString(16).padStart(2,'0')).join('');
    const total=Math.max(1,Math.ceil(data.length/chunk));
    show('pasting image 0%');
    for(let seq=0;seq<total;seq++){
      let binary='';
      const part=data.subarray(seq*chunk,(seq+1)*chunk);
      for(let i=0;i<part.length;i+=8192)binary+=String.fromCharCode(...part.subarray(i,i+8192));
      await pasteRequest('pasteimage',{...target,upload,seq,total,mime,data:btoa(binary)});
      if(seq+1<total)show(`pasting image ${Math.floor((seq+1)*100/total)}%`);
    }
  })().catch(e=>show('paste failed: '+e.message)).finally(()=>{pasteActive=false;});
},true);
// <feed-set>
// Pane mode: several feeds are shown at once. The set keeps them in show order; the tail is one shared backend
// source, so the last shown of the tail panes (hunyuan, runs, logs) owns it.
class FeedSet{
  constructor(tailIds=['hunyuan','runs','logs']){this.order=[];this.tailIds=tailIds;}
  show(id){this.hide(id);this.order.push(id);return this;}
  hide(id){const i=this.order.indexOf(id);if(i<0)return false;this.order.splice(i,1);return true;}
  has(id){return this.order.includes(id);}
  list(){return this.order.slice();}
  tailOwner(){for(let i=this.order.length-1;i>=0;i--)if(this.tailIds.includes(this.order[i]))return this.order[i];return null;}
}
// </feed-set>
// Legacy mode (default): one feed at a time in selectedFeed. Pane mode starts only with HX.paneMode(true).
const feedSet=new FeedSet();let paneOn=false,paneFeed=null,tailKey='',feedEventBusy=false;
const feeds=new Map();let selectedFeed=null,savedFeed=null;const statusBy={};
try{savedFeed=localStorage.getItem('selected-feed');}catch(e){}
function registerFeed({id,label,section,onShow=()=>{},onHide=()=>{}}){
  section.hidden=true;
  const feed={id,label,section,onShow,onHide,fresh:false,busy:false};feeds.set(id,feed);
  if(!paneOn&&savedFeed===id)selectFeed(id);return feed;
}
function selectFeed(id){
  // Pane mode hides nothing: the layout module gets the request and summons the pane (id null: the terminal).
  if(paneOn){paneFeed=id||null;feedEvent(id||null,'summon');if(!id&&!overlayFocus())term.focus();return;}
  if(selectedFeed!==id){const old=feeds.get(selectedFeed);if(old)old.onHide();}
  selectedFeed=id;savedFeed=id;
  for(const [key,f] of feeds)f.section.hidden=key!==id;
  document.getElementById('terminal').hidden=!!id;
  try{if(id)localStorage.setItem('selected-feed',id);else localStorage.removeItem('selected-feed');}catch(e){}
  const feed=feeds.get(id);if(feed){feedFresh(id,false);feed.onShow();}else{fit();if(!overlayFocus())term.focus();}
}
function feedActivity(id){if(feeds.has(id)&&!feedShown(id))feedFresh(id,true);}
function feedFresh(id,on){const f=feeds.get(id);if(!f||f.fresh===on)return;f.fresh=on;feedEvent(id,'fresh');}
function feedShown(id){return paneOn?feedSet.has(id):selectedFeed===id;}
function shownFeeds(){return paneOn?feedSet.list().filter(id=>feeds.has(id)):selectedFeed?[selectedFeed]:[];}
function terminalShown(){
  if(!paneOn)return !selectedFeed;
  const el=document.getElementById('terminal');return !el.hidden&&el.getClientRects().length>0;
}
function inFeedPane(target){
  if(!paneOn||!(target instanceof Node))return false;
  for(const f of feeds.values())if(f.section.contains(target))return true;
  return false;
}
function feedEvent(id,action){
  // A listener that answers a summon through selectFeed or setLogs must not start a second event.
  if(feedEventBusy)return;feedEventBusy=true;
  try{document.dispatchEvent(new CustomEvent('hx:feed',{detail:{id,action}}));}finally{feedEventBusy=false;}
}
// The tail stream goes to its owner: in legacy mode the shown feed, in pane mode the last shown tail pane.
function tailOwned(id){return paneOn?feedSet.tailOwner()===id:feedShown(id);}
function tailClaim(force=false){
  if(!paneOn)return;
  const owner=feedSet.tailOwner();let type='untail',fields={};
  if(owner==='hunyuan'){type='tail';fields={ai:'Hunyuan3D'};}
  else if(owner==='runs'){const path=document.getElementById('runs')?.dataset.path;if(path){type='tailrun';fields={path};}else type='';}
  else if(owner==='logs'){if(logAI){type='tail';fields={ai:logAI,job:logJob||undefined};}else type='';}
  logStarted=owner==='logs'&&type==='tail';
  if(!type){tailKey='';return;}
  const key=generation+' '+type+' '+JSON.stringify(fields);
  if(!online||(key===tailKey&&!force))return;
  tailKey=key;send(type,fields).catch(e=>{tailKey='';if(type!=='untail')show(String(e));});
}
function showFeed(id){
  if(id==='terminal')id=null;
  if(!paneOn){if(id==='logs')setLogs(false);else selectFeed(id);return true;}
  if(!id){document.getElementById('terminal').hidden=false;clearTimeout(timer);timer=setTimeout(fit,50);return true;}
  const feed=feeds.get(id);if(id!=='logs'&&!feed)return false;
  const was=feedSet.has(id);feedSet.show(id);
  if(id==='logs'){
    setLogOpen(true);ensureLogTerm();setTimeout(fitLogs,0);
  }else{
    feed.section.hidden=false;feedFresh(id,false);if(!was)feed.onShow();
  }
  tailClaim();return true;
}
function hideFeed(id){
  if(id==='terminal')id=null;
  if(!paneOn){if(id==='logs')setLogs(true);else if(id&&feedShown(id))selectFeed(null);return true;}
  if(!id){document.getElementById('terminal').hidden=true;return true;}
  if(!feedSet.hide(id))return false;
  if(id==='logs')setLogOpen(false);
  else{const feed=feeds.get(id);if(feed){feed.section.hidden=true;feed.onHide();}}
  tailClaim();return true;
}
function paneMode(on){
  if(on===undefined||!!on===paneOn)return paneOn;
  if(on){
    paneOn=true;paneFeed=selectedFeed;
    if(logOpen)feedSet.show('logs');
    if(selectedFeed&&feeds.has(selectedFeed))feedSet.show(selectedFeed);
    document.getElementById('terminal').hidden=false;
    tailKey='';tailClaim();clearTimeout(timer);timer=setTimeout(fit,50);
  }else{
    for(const id of feedSet.list())hideFeed(id);
    paneOn=false;paneFeed=null;tailKey='';selectedFeed=null;
    selectFeed(feeds.has(savedFeed)?savedFeed:null);
  }
  return paneOn;
}
// The scene and vendored modules are fetched only on the first Core visit.
let coreScene=null,coreLoading=null,coreChromatic=false;
// Live numbers for the Jarvis HUD; kept here so a scene loaded later still gets them.
const jarvisTele={};
function teleCore(part){Object.assign(jarvisTele,part);coreScene?.setTelemetry(jarvisTele);}
try{coreChromatic=localStorage.getItem('core-chromatic')==='1';}catch(e){}
async function showCore(){
  if(!coreLoading)coreLoading=import('./core.js').then(m=>m.createCore({
    host:document.getElementById('core'),
    // No native window query: the capabilities allow only set-title and user-attention; document visibility covers minimize.
    subscribe:enabled=>{if(online&&session)send('core_subscribe',{session,enabled}).catch(()=>{});}
  })).then(scene=>{coreScene=scene;scene.setChromatic(coreChromatic);scene.setTelemetry(jarvisTele);scene.setVoice(voiceLastState);return scene;}).catch(e=>{
    document.querySelector('#core .core-state').textContent='Jarvis unavailable';console.warn('Core unavailable',e);return null;
  });
  const scene=await coreLoading;
  if(scene&&feedShown('core')){scene.setSession(session);scene.setSelected(true);}
}
// Voice (V0 spike): the worker and microphone run only while the Jarvis tab is shown and the window visible.
// <voice-actions>
// A spoken action types text + Enter into a session open in the console, matched by name; the worker gets the outcome.
function voiceActionHandler({find,paneOf,send,result}){
  return async({id,session,text})=>{
    const target=find(session);
    if(!target){result(id,false,`${session} is not open in the console`);return;}
    try{
      const data=btoa(String.fromCharCode(...new TextEncoder().encode(String(text??'')+'\r')));
      await send('input',{session:target,pane:paneOf(target),data});
      result(id,true,'');
    }catch(e){result(id,false,String(e?.message||e));}
  };
}
// </voice-actions>
let voiceLoading=null,voiceWanted=false;
function voiceSay(text){const el=document.querySelector('#core .voice-caption');if(el)el.textContent=text?`“${text}”`:'';}
function voiceState(state,info){
  if(state==='say'){voiceSay(info?.text);return;}
  if(!['idle','listening','thinking','speaking','claude'].includes(state))return;
  coreScene?.setVoice(state);voiceLastState=state;
  if(info&&info.escalations!=null){const el=document.querySelector('#core .voice-esc');if(el){el.textContent=`escalations ${info.escalations|0}`;el.hidden=false;}}
}
let voiceLastState='idle';
const voiceAct=voiceActionHandler({
  find:name=>Object.keys(names).find(k=>names[k]===name&&inventorySessions.has(k))??null,
  paneOf:s=>s===session?pane:null,send:(t,f)=>send(t,f),
  result:(id,ok,err)=>voiceLoading?.then(v=>v?.actionResult(id,ok,err))});
function voiceClient(){
  voiceLoading??=import('./voice.js').then(m=>m.createVoice({host:document.getElementById('core'),onState:voiceState,onAction:voiceAct}))
    .catch(e=>{console.warn('voice unavailable',e);return null;});
  return voiceLoading;
}
async function voiceShow(){
  if(document.hidden||!feedShown('core'))return;
  voiceWanted=true;const v=await voiceClient();
  if(!v||!voiceWanted)return;
  if(!online){v.fail('console offline');return;}
  v.waking();send('voice',{enabled:true}).catch(e=>v.fail(String(e.message||e)));
}
function voiceHide(){
  if(!voiceWanted)return;voiceWanted=false;
  voiceLoading?.then(v=>v?.stop());
  if(online)send('voice',{enabled:false}).catch(()=>{});
}
document.addEventListener('visibilitychange',()=>{if(document.hidden)voiceHide();else voiceShow();});
registerFeed({id:'core',label:'Jarvis',section:document.getElementById('core'),onShow:()=>{voiceShow();return showCore();},
  onHide:()=>{coreScene?.setSelected(false);voiceHide();}});
document.getElementById('settings-core-chromatic').checked=coreChromatic;
document.getElementById('settings-core-chromatic').onchange=e=>{
  coreChromatic=e.target.checked;try{localStorage.setItem('core-chromatic',coreChromatic?'1':'0');}catch(e){}
  coreScene?.setChromatic(coreChromatic);
};
window.addEventListener('beforeunload',()=>coreScene?.dispose());
let comfyStarted=false,comfySignature='';
function enableComfy(available){
  if(!available)return;
  if(!feeds.has('comfy'))registerFeed({id:'comfy',label:'ComfyUI',section:document.getElementById('comfy')});
  if(!comfyStarted&&online){comfyStarted=true;pollMeter('comfy',['comfy']).catch(()=>{comfyStarted=false;});}
}
function renderComfy(m){
  if(!m||m.available===false)return;enableComfy(true);
  const f=feeds.get('comfy');if(f.busy!==!!m.busy){f.busy=!!m.busy;feedEvent('comfy','busy');}
  const disp=comfyDisplay(m);
  document.getElementById('comfy-state').textContent=disp.state;
  document.getElementById('comfy-node').textContent=m.node||'';
  const bar=document.getElementById('comfy-progress');
  bar.max=Math.max(1,typeof m.max==='number'&&Number.isFinite(m.max)?m.max:1);
  if(typeof m.value==='number'&&Number.isFinite(m.value))bar.value=m.value;else bar.removeAttribute('value');
  document.getElementById('comfy-step').textContent=disp.step;
  document.getElementById('comfy-prompt').textContent=(m.prompt||'').slice(0,300);
  if(m.image&&['image/jpeg','image/png','image/webp'].includes(m.mime))document.getElementById('comfy-image').src=`data:${m.mime};base64,${m.image}`;
  const signature=JSON.stringify([m.running,m.busy,m.node,m.value,m.max,m.prompt,m.queue,m.error]);
  if(m.image||signature!==comfySignature)feedActivity('comfy');comfySignature=signature;
}
// B2 feeds share the registry and correlate one reply with each bounded poll.
const feedReplies=new Map();
function feedRequest(type,fields={}){
  return new Promise((resolve,reject)=>{
    const id=request+1;
    const timeout=setTimeout(()=>{feedReplies.delete(id);reject(new Error('feed request timed out'));},20000);
    feedReplies.set(id,{resolve,reject,timeout});
    send(type,fields).catch(e=>{clearTimeout(timeout);feedReplies.delete(id);reject(e);});
  });
}
let llmActivity='',llmActivityAt=0;
function receiveFeed(m){
  if(m.type==='system'&&Date.now()-llmActivityAt>=10000){
    llmActivityAt=Date.now();const signature=JSON.stringify((m.ai||[]).filter(e=>['llama','ollama'].includes(e.probe)).map(e=>[e.name,e.state,e.detail]));
    if(llmActivity&&llmActivity!==signature)feedActivity('llm');llmActivity=signature;
  }
  const pending=feedReplies.get(m.id);
  if(pending){clearTimeout(pending.timeout);feedReplies.delete(m.id);m.type==='error'?pending.reject(new Error(m.message)):pending.resolve(m);}
  const tailId=m.type!=='tail'?null:m.ai==='Hunyuan3D'?'hunyuan':m.ai==='Runs'?'runs':null;
  if(tailId&&tailOwned(tailId)){
    const pre=document.getElementById(tailId+'-log');
    const text=new TextDecoder().decode(bytes(m.data)).replace(/\x1b\[[0-9;]*[A-Za-z]/g,'');
    pre.textContent=((m.reset?'':pre.textContent)+text).slice(-131072);pre.scrollTop=pre.scrollHeight;
  }
}
function node(tag,text,parent){const el=document.createElement(tag);if(text!==undefined)el.textContent=text;if(parent)parent.appendChild(el);return el;}
function metadata(row){return row?`${row.path} · ${new Date(row.mtime*1000).toLocaleString()} · ${row.size.toLocaleString()} bytes`:'none';}
let b2Initialized=false,branchesRepaint=null;
// Top-level view of the Proposer state (scoutState is local to initB2Feeds); null until the feeds are built.
let scoutView=null;
function initB2Feeds(){
if(b2Initialized)return;b2Initialized=true;
const b2={};
function addPollFeed(id,label,period,render){
  const section=node('section');section.id=id;section.className='feed b2-feed';section.hidden=true;
  const host=document.getElementById('hx-hosts')||document.getElementById('row'),side=document.getElementById('side');
  host.insertBefore(section,side&&side.parentNode===host?side:null);
  const error=node('div','',section);error.className='feed-error';
  const body=node('div',undefined,section);body.className='feed-body';
  const state={section,body,error,busy:false,timer:null,epoch:0};b2[id]=state;
  state.poll=async()=>{
    if(state.busy||!online||!feedShown(id))return;
    state.busy=true;const epoch=state.epoch;
    try{await render(state,epoch);if(epoch===state.epoch)error.textContent='';}
    catch(e){if(epoch===state.epoch)error.textContent=String(e);}
    finally{state.busy=false;}
  };
  registerFeed({id,label,section,onShow:()=>{
    state.epoch++;clearInterval(state.timer);state.timer=setInterval(state.poll,period);state.poll();
    if(!paneOn&&(id==='hunyuan'||id==='runs')){
      // Tail is a single shared source; collapse the side log before owning it. Pane mode: tailClaim() decides.
      if(logOpen)setLogs(true);
      if(online&&id==='hunyuan')send('tail',{ai:'Hunyuan3D'}).catch(e=>show(String(e)));
      if(online&&id==='runs'&&state.path)send('tailrun',{path:state.path}).catch(e=>show(String(e)));
    }
  },onHide:()=>{state.epoch++;clearInterval(state.timer);if(online&&!paneOn&&(id==='hunyuan'||id==='runs'))send('untail').catch(()=>{});}});
  return state;
}
addPollFeed('llm','LLM',2000,async(s,epoch)=>{
  const m=await feedRequest('llm');if(!feedShown('llm')||epoch!==s.epoch)return;s.body.replaceChildren();
  for(const service of m.services){node('h3',`${service.name} · ${service.state}`,s.body);if(service.error)node('p',service.error,s.body);
    for(const slot of service.slots||[]){const card=node('div',undefined,s.body);card.className='llm-slot';
      node('div',`Slot ${slot.id} · ${slot.is_processing?'processing':'idle'} · context ${slot.n_ctx??'—'} · decoded ${slot.n_decoded??'—'} · ${slot.tokens_per_second??'—'} tokens/s`,card);
      node('pre',slot.prompt||'No prompt exposed',card);}
    for(const model of service.models||[])node('p',`${model.name} · VRAM ${model.size_vram??'—'} bytes · expires ${model.expires_at??'—'}`,s.body);
    if(service.props)node('div',`Model: ${service.props.model_path||service.props.model_alias||'—'}`,s.body);
  }
});
const hunyuanFeed=addPollFeed('hunyuan','Hunyuan',3000,async(s,epoch)=>{
  const m=await feedRequest('hunyuan');if(!feedShown('hunyuan')||epoch!==s.epoch)return;
  s.body.querySelector('.hunyuan-meta').textContent=`${m.state}\nInput: ${metadata(m.input)}\nGLB: ${metadata(m.output)}\nLog: ${m.log||'not configured'}`;
});
node('pre','',hunyuanFeed.body).className='hunyuan-meta';node('pre','',hunyuanFeed.body).id='hunyuan-log';
let diffJob='',diffFile='',selectedDiffJob='';
const diffFeed=addPollFeed('codexdiff','Codex diff',3000,async(s,epoch)=>{
  const requestedFile=diffFile,requestedJob=selectedDiffJob;const m=await feedRequest('codexdiff',{job:requestedJob||undefined,file:requestedFile||undefined});
  if(!feedShown('codexdiff')||epoch!==s.epoch||requestedFile!==diffFile||requestedJob!==selectedDiffJob)return;
  if(diffJob!==m.job||!m.files.includes(diffFile)){diffJob=m.job;diffFile='';}
  s.body.querySelector('.diff-stat').textContent=m.job?`${m.job} · ${m.state}\n${m.stat}`:'No running or review job';
  const list=s.body.querySelector('select');list.replaceChildren();node('option','Select file',list).value='';
  for(const file of m.files)node('option',file,list).value=file;list.value=diffFile;
  const pre=s.body.querySelector('.diff-code');pre.replaceChildren();
  for(const line of (m.diff||'').split('\n')){const span=node('span',line+'\n',pre);span.className=line.startsWith('@@')?'diff-hunk':line.startsWith('+')?'diff-add':line.startsWith('-')?'diff-remove':'';}
  if(m.truncated)node('span','\n[Diff capped at 256 KB]',pre);
});
function newestDiff(){selectedDiffJob='';diffFile='';diffFeed.epoch++;diffFeed.poll();}
node('button','newest',diffFeed.body).onclick=newestDiff;
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&feedShown('codexdiff'))newestDiff();});
// Machine-wide GPU and CPU queue. The one card renderer is mc_queue.js (HX.queuePane, set by its mount).
addPollFeed('jobqueue','Queue',3000,async(s,epoch)=>{
  const m=await feedRequest('jobqueue');if(!feedShown('jobqueue')||epoch!==s.epoch)return;
  const pane=window.HX?.queuePane;if(!pane)throw new Error('Queue module not loaded');
  pane.render(s.body,m);
});
const queueFeed=addPollFeed('codexqueue','Codex queue',3000,async(s,epoch)=>{
  const m=await feedRequest('codexqueue');if(!feedShown('codexqueue')||epoch!==s.epoch)return;
  if(!s.board){
    s.note=node('div','',s.body);s.board=node('div',undefined,s.body);s.board.className='kanban';s.cols={};s.cards=new Map();
    for(const [key,label] of [['queued','Queued'],['running','Running'],['done','Done']]){
      const col=node('section',undefined,s.board);col.className='kan-col';col.setAttribute('aria-label',label);
      s.cols[key]={h:node('h3','',col),list:node('div',undefined,col),label};s.cols[key].list.className='kan-list';}
  }
  s.note.replaceChildren();
  if(m.error)node('div',m.error,s.note);
  if(m.limit&&!(Number(m.limit.until)>0&&Number(m.limit.until)*1000<=Date.now())){const until=Number(m.limit.until);node('div',`Codex limit hit · resets ${until?new Date(until*1000).toLocaleTimeString():'unknown'}${m.limit.known===false?' (estimated)':''}${m.limit.text?' · '+m.limit.text:''}`,s.note).style.color='var(--red)';}
  const cols=kanbanColumns(m.rows),seen=new Set();
  // Cards are updated in place (bar width, text) so a 3 s refresh does not repaint or lose focus.
  for(const key of Object.keys(cols)){
    s.cols[key].h.textContent=`${s.cols[key].label} (${cols[key].length})`;
    cols[key].forEach((row,i)=>{
      seen.add(row.id);let card=s.cards.get(row.id);
      if(!card){
        card=node('div');card.className='kan-card';card.tabIndex=0;
        card.innerHTML='<div class="kan-head"><b></b><span class="kan-state"></span></div><div class="kan-title"></div><div class="ubar kan-bar"><div></div></div><div class="kan-meta"></div><div class="kan-actions"></div>';
        const actions=card.querySelector('.kan-actions');
        const diff=node('button','Diff',actions);diff.type='button';diff.className='mini';diff.onclick=e=>{e.stopPropagation();selectedDiffJob=row.id;diffFile='';selectFeed('codexdiff');};
        const events=node('button','Events',actions);events.type='button';events.className='mini';events.onclick=e=>{e.stopPropagation();openLog('Codex',row.id);};
        card.dataset.id=row.id;s.cards.set(row.id,card);
      }
      card.querySelector('b').textContent=row.id+(row.mode?' · '+row.mode:'');
      card.querySelector('.kan-state').textContent=row.state==='RUNNING'&&!row.alive?'stale':row.state.toLowerCase().replace(/_/g,' ');
      card.querySelector('.kan-title').textContent=row.title||'';
      const bar=card.querySelector('.kan-bar');bar.hidden=row.state==='QUEUED'||row.state==='READY';
      bar.classList.toggle('red',!!(row.state==='RUNNING'&&!row.alive));bar.firstChild.style.width=kanbanProgress(row)+'%';
      const t=row.elapsed??row.secs;
      card.querySelector('.kan-meta').textContent=[t!=null?agoText(t):'',row.state==='RUNNING'?(row.events||0)+' steps':'',row.last||''].filter(Boolean).join(' · ');
      card.querySelector('.kan-actions').firstChild.hidden=!row.has_patch;
      card.title=row.has_patch?'Diff or events':'Events';
      card.onclick=()=>{if(row.has_patch){selectedDiffJob=row.id;diffFile='';selectFeed('codexdiff');}else openLog('Codex',row.id);};
      card.onkeydown=e=>{if(e.target===card&&(e.key==='Enter'||e.key===' ')){e.preventDefault();card.onclick();}};
      const list=s.cols[key].list;if(list.children[i]!==card)list.insertBefore(card,list.children[i]||null);
    });
  }
  for(const [id,card] of s.cards)if(!seen.has(id)){card.remove();s.cards.delete(id);}
  for(const key of Object.keys(cols))if(!cols[key].length&&!s.cols[key].list.children.length)node('div','Empty',s.cols[key].list).className='muted kan-empty';
  else for(const e of s.cols[key].list.querySelectorAll('.kan-empty'))if(cols[key].length)e.remove();
});
const treeFeed=addPollFeed('agenttree','Agents',2000,async(s,epoch)=>{
  const m=await feedRequest('agenttree');if(!feedShown('agenttree')||epoch!==s.epoch)return;
  s.last=m;s.paint=()=>{
    s.body.replaceChildren();
    const rows=agentTreeRows(s.last,Date.now()/1000);
    if(!rows.length){node('div','No agent runs found.',s.body).className='muted';return;}
    for(const r of rows){
      const el=node('div',undefined,s.body);el.className='tree-row depth'+r.depth+(r.active?' active':'');el.tabIndex=0;
      node('span','',el).className='tree-dot';node('b',r.label,el);
      node('span',r.desc,el).className='tree-desc';node('span',r.tool||(r.active?'working':'idle'),el).className='tree-tool';
      node('span',r.elapsed,el).className='tree-time';
      if(r.label.startsWith('cx-')){el.style.cursor='pointer';el.onclick=()=>openLog('Codex',r.label);}
      else if(r.label!=='main'){el.style.cursor='pointer';el.onclick=()=>openLog('agent:'+r.label);}
    }
  };
  s.paint();
});
// <scout-feed>
function scoutRows(proposals){
  // Highest score first; equal scores keep incoming order; unscored rows (score null/undefined) last. filter() copies, so the input is not mutated.
  const rows=(Array.isArray(proposals)?proposals:[]).filter(p=>p&&p.status==='kept'&&!p.owner?.decision);
  return rows.map((p,i)=>({p,i,s:p.score==null?null:Number(p.score)}))
    .sort((a,b)=>a.s===null&&b.s===null?a.i-b.i:a.s===null?1:b.s===null?-1:(b.s-a.s)||(a.i-b.i)).map(r=>r.p);
}
function scoutLabel(p){
  const ps=(Array.isArray(p.paths)?p.paths:[]).filter(Boolean).join(' + ');
  const prefix=p.score==null?'':'['+p.score+' '+(p.category||'-')+'] ';
  return prefix+[p.title,p.kind,ps].filter(Boolean).join(' · ');
}
function scoutProposal(p){return p?{...p,revision:p.revision??p.rev}:p;}
function scoutText(value){return typeof value==='string'?value:JSON.stringify(value??'',null,2);}
const SCOUT_MODES={bugfix:'Bugfix/Features',consolidate:'Consolidate',design:'Design'};
// lines: design/bugfix rows send a list of line numbers, consolidate rows an "a-b" string.
function scoutLines(v){return Array.isArray(v)?v.join(', '):typeof v==='string'?v:scoutText(v);}
const SCOUT_TAB_KEY='mc.scout.tab',SCOUT_TABS=['waiting','activity','progress','finished','reviewdrop','paused'];
function scoutTab(){
  try{const t=localStorage.getItem(SCOUT_TAB_KEY);return SCOUT_TABS.includes(t)?t:'waiting';}catch{return 'waiting';}
}
function scoutSetTab(tab){
  try{localStorage.setItem(SCOUT_TAB_KEY,SCOUT_TABS.includes(tab)?tab:'waiting');}catch{}
}
// Owner 2026-11-23: Activity is the log only. In progress = approved and not yet applied, merged or discarded
// (planner queued/running/failed/refused/interrupted with Retry, plan ready with Apply, applying, patch ready with
// Merge/Discard). Finished = dropped by the owner, applied, discarded, or apply failed (Retry apply unless the
// proposal went stale). Review dropped (own tab, owner 2026-11-23) = dropped, stale or error at the 27B review.
const SCOUT_RETRY=['failed','refused','interrupted'],SCOUT_REVIEW_END={dropped:'review dropped',stale:'stale',error:'review error'};
const scoutApplyRetry=p=>!['paused','dismissed'].includes(p.state)&&p.apply?.status==='failed'&&!/^stale:/.test(p.apply.reason||'');
function scoutGroups(proposals){
  const all=Array.isArray(proposals)?proposals.filter(Boolean):[],progress=[],finished=[],reviewdrop=[],paused=[];
  for(const p of all){
    if(p.state==='paused'){paused.push(p);continue;}
    const d=p.owner?.decision;
    if(d==='agreed')(['applied','failed','discarded'].includes(p.apply?.status)?finished:progress).push(p);
    else if(d==='dismissed')finished.push(p);
    else if(SCOUT_REVIEW_END[p.status])reviewdrop.push(p);
  }
  return {progress,finished,reviewdrop,paused};
}
function scoutOutcome(p){
  if(p.owner?.decision==='dismissed')return 'dropped';
  if(!p.owner?.decision&&SCOUT_REVIEW_END[p.status])return SCOUT_REVIEW_END[p.status];
  const a=p.apply||{};
  if(a.status==='failed')return /^(merge failed|stale):/.test(a.reason||'')?a.reason:'apply failed: '+(a.reason||'unknown');
  if(a.status==='ready')return 'review diff';
  if(['queued','running'].includes(a.status))return 'applying';
  if(['applied','discarded'].includes(a.status))return a.status;
  if(p.owner?.decision==='agreed')return p.planner?.status==='done'?'plan ready':'planner '+(p.planner?.status||'queued');
  return '';
}
function scoutTokens(n){
  return n>=1e6?+(n/1e6).toFixed(1)+'M':n>=1e3?+(n/1e3).toFixed(1)+'k':String(n);
}
function scoutUsage(p){
  if(!p.usage)return '';
  const u=p.usage.total,cache=u.cache_read+u.cache_write;
  return ' · '+scoutTokens(u.input+u.output)+(u.partial?'+':'')+' tok'+(cache?' · '+scoutTokens(cache)+' cache':'');
}
function scoutUsageTitle(p){
  if(!p.usage)return '';
  return Object.entries(p.usage.stages).map(([stage,u])=>stage[0].toUpperCase()+stage.slice(1)+': in '+scoutTokens(u.input)+' / out '+scoutTokens(u.output)+' / cache '+scoutTokens(u.cache_read+u.cache_write)).join('\n');
}
function scoutTime(at){
  const d=typeof at==='number'?new Date(at*1000):typeof at==='string'?new Date(at):new Date(NaN);
  if(Number.isNaN(d.getTime()))return at==null?'':String(at);
  return [d.getHours(),d.getMinutes(),d.getSeconds()].map(n=>String(n).padStart(2,'0')).join(':');
}
const scoutState={session:null,mode:null,open:null,proposal:null,snapshot:null,inflight:false,generation:0,error:'',plan:null,log:null};
scoutView=scoutState;
// Project dropdown: the Proposer runs in the chosen live session's project folder (one worker per root in the
// backend, each with its own cursor). Empty choice = follow the selected session. Kept per viewer in localStorage.
let scoutPick='';try{scoutPick=localStorage.getItem('mc.scout.root')||'';}catch{}
function scoutRoots(){
  const roots=new Map();
  for(const s of hxSessions||[])if(s&&s.path&&!roots.has(s.path))roots.set(s.path,{path:s.path,name:s.name||s.path,session:s.session});
  return [...roots.values()];
}
function scoutTarget(){
  if(!scoutPick||paths[session]===scoutPick)return session;
  const hit=scoutRoots().find(r=>r.path===scoutPick);
  return hit?hit.session:session;
}
function scoutModeKey(){
  return scoutPick&&scoutRoots().some(r=>r.path===scoutPick)?scoutPick:(paths[session]||'');
}
function scoutModes(){
  try{const v=JSON.parse(localStorage.getItem('mc.scout.mode')||'{}');return v&&typeof v==='object'&&!Array.isArray(v)?v:{};}catch{return {};}
}
function scoutMode(key=scoutModeKey()){
  const m=scoutModes()[key];return m==='consolidate'||m==='design'?m:'bugfix';
}
function scoutSetMode(mode,key=scoutModeKey()){
  try{const map=scoutModes();map[key]=mode==='consolidate'||mode==='design'?mode:'bugfix';localStorage.setItem('mc.scout.mode',JSON.stringify(map));}catch{}
}
// Switching project, session or mode stops the old target's loop first (save, unload); fire and forget.
function scoutStopOld(v){
  if(v.session&&v.snapshot?.worker?.running)feedRequest('scoutstop',v.mode?{session:v.session,mode:v.mode}:{session:v.session}).catch(()=>{});
}
const scoutFeed=addPollFeed('scout','Proposer',5000,async(s,epoch)=>{
  const target=scoutTarget(),mode=scoutMode(),v=scoutState,generation=v.generation;
  if(v.inflight)return;
  if(v.session!==target||v.mode!==mode){scoutStopOld(v);Object.assign(v,{session:target,mode,open:null,proposal:null,snapshot:null,error:'',plan:null,log:null});}
  const m=await feedRequest('scoutqueue',{session:target,mode});
  if(target!==scoutTarget()||mode!==scoutMode()||epoch!==s.epoch||generation!==v.generation||v.inflight)return;
  v.snapshot=m;
  syncEmptyLayout();
  if(v.open&&!m.error){
    const id=v.open,p=await feedRequest('scoutdetail',{session:target,mode,proposal:id});
    if(target!==scoutTarget()||mode!==scoutMode()||epoch!==s.epoch||generation!==v.generation||v.inflight||id!==v.open)return;
    if(!p.error&&p.proposal)v.proposal=scoutProposal(p.proposal);
  }
  if(scoutTab()==='activity'){
    let log;
    try{log=await feedRequest('scoutlog',{session:target,mode,limit:200});}
    catch(e){log={error:String(e)};}
    if(target!==scoutTarget()||mode!==scoutMode()||epoch!==s.epoch||generation!==v.generation||v.inflight)return;
    v.log=log;
  }
  // A repaint rebuilds the dropdown; skip it while the owner has the dropdown focused so it does not close.
  if(document.activeElement?.tagName==='SELECT'&&s.body.contains(document.activeElement))return;
  paintScout();
});
function paintScout(){
  const s=scoutFeed,v=scoutState,m=v.snapshot||{};
  // The open proposal shows in a modal window over the console; each repaint rebuilds it, keeping its scroll.
  const oldModal=document.getElementById('scout-modal'),modalScroll=oldModal?.querySelector('.overlay-card')?.scrollTop||0;
  const hadFocus=!!oldModal&&oldModal.contains(document.activeElement);
  oldModal?.remove();
  s.body.replaceChildren();
  const make=(tag,text,parent=s.body)=>node(tag,text,parent);
  if(m.error==='Proposer not installed'||v.error==='Proposer not installed'){
    make('div','Proposer not installed');syncEmptyLayout();return;
  }
  const worker=m.worker||{},rows=scoutRows((m.proposals||[]).filter(p=>p.state!=='paused'&&p.state!=='dismissed')),all=m.proposals||[];
  // Status banner: running or not, which project, what it is doing now (owner 2026-12-19).
  const banner=make('div');banner.className='scout-banner';
  const bState=worker.stopping?'stopping':worker.pausing?'pausing':worker.running?'running':(worker.last?.state==='paused'?'paused':'stopped');
  banner.dataset.state=bState;
  make('span','●',banner).className='scout-dot';
  make('b',bState==='running'?'RUNNING':bState.toUpperCase(),banner);
  const bRoot=scoutPick&&scoutRoots().some(r=>r.path===scoutPick)?scoutRoots().find(r=>r.path===scoutPick):scoutRoots().find(r=>r.session===v.session);
  const bProj=make('span','Project: '+(bRoot?.name||v.session||'none'),banner);if(bRoot?.path)bProj.title=bRoot.path;
  make('span','Mode: '+(SCOUT_MODES[scoutMode()]||scoutMode()),banner);
  const bDrive=m.proposer?.drive;if(bDrive)make('span','Drive: '+bDrive,banner);
  const bDoing=(worker.last?.state||'').replace(/_/g,' ');
  make('span','Doing: '+(bDoing||(worker.running?'scouting':'nothing'))+(worker.last?.detail?' · '+worker.last.detail:''),banner);
  if(m.cursor?.path)make('span','File: '+m.cursor.path+(m.cursor.exhausted?' (pass complete)':''),banner);
  const head=make('div');head.className='scout-header';
  const pick=make('select',undefined,head);pick.title='Project folder the Proposer runs in';pick.disabled=v.inflight;
  const current=make('option','Selected session'+(names[session]?' ('+names[session]+')':''),pick);current.value='';
  for(const r of scoutRoots()){const o=make('option',r.name,pick);o.value=r.path;o.title=r.path;}
  pick.value=scoutRoots().some(r=>r.path===scoutPick)?scoutPick:'';
  pick.onchange=()=>{scoutPick=pick.value;try{localStorage.setItem('mc.scout.root',scoutPick);}catch{}
    scoutStopOld(v);Object.assign(v,{session:null,mode:null,open:null,proposal:null,snapshot:null,error:'',plan:null,log:null});paintScout();s.poll();};
  const mode=scoutMode(),modePick=make('select',undefined,head);
  modePick.title='What the Proposer looks for';modePick.disabled=v.inflight;
  for(const [val,label] of Object.entries(SCOUT_MODES)){const o=make('option',label,modePick);o.value=val;}
  modePick.value=mode;
  modePick.onchange=()=>{scoutSetMode(modePick.value);
    scoutStopOld(v);Object.assign(v,{session:null,mode:null,open:null,proposal:null,snapshot:null,error:'',plan:null,log:null});paintScout();s.poll();};
  const state=worker.last?.state||(worker.running?'scouting':'idle');
  make('span',(SCOUT_MODES[mode]||mode)+' · '+state.replace(/_/g,' ')+(worker.last?.detail?' · '+worker.last.detail:''),head);
  make('span',`${worker.pending??m.pending??rows.length} of ${worker.target||10} waiting for you`,head);
  const button=(label,action,parent=s.body)=>{
    const b=make('button',label,parent);b.type='button';b.disabled=v.inflight;b.onclick=action;return b;
  };
  // Start resumes from the saved cursor. Pause finishes the current step and keeps the model loaded;
  // Stop saves, unloads both models and shuts the loop down.
  const start=button('Start',()=>act('scoutrun'),head);start.disabled=v.inflight||!!worker.running;
  const pause=button(worker.pausing?'Pausing…':'Pause',()=>act('scoutpause'),head);
  pause.disabled=v.inflight||!worker.running||!!worker.pausing;
  const stop=button(worker.stopping?'Stopping…':'Stop',()=>act('scoutstop'),head);
  stop.disabled=v.inflight||!!worker.stopping||(!worker.running&&worker.last?.state!=='paused');
  // Auto/Manual drive toggle and 7-day stats from the scoutqueue reply's proposer block (null when unreadable).
  const proposer=m.proposer&&typeof m.proposer==='object'?m.proposer:null,drive=proposer?.drive;
  const driveBtn=button(drive==='auto'?'Auto':drive==='manual'?'Manual':'Auto/Manual',
    ()=>act('proposerdrive',{value:drive==='auto'?'manual':'auto'}),head);
  driveBtn.title='Proposer drive (click to switch Auto/Manual)';
  driveBtn.disabled=v.inflight||(drive!=='auto'&&drive!=='manual');
  if(proposer?.stats){
    const st=proposer.stats,pr=typeof st.precision==='number'?Math.round(st.precision*100):'–';
    make('span',`last 7 days: ${st.passes??0} passes, ${st.kept??0} kept, ${pr}% precision`,head);
  }
  function pausedButtons(g,id,parent){
    make('div',`${g.stage}: ${g.reason} · ${g.ticket?.id||''} ${g.ticket?.state||g.ticket?.status||''}${g.ticket?.error?' · Reporting error: '+g.ticket.error:''}`,parent);
    const resume=button('Resume',()=>{if(g.ticket?.state==='closed'||confirm('The incident is not closed. Retry this step anyway?'))act('scoutresume',{proposal:id});},parent);
    resume.title=g.ticket?.state==='closed'?'Retry failed stage':'Incident still open or unreported; confirmation required';
    button('Dismiss',()=>act('scoutdismiss',{proposal:id}),parent);
    if(g.ticket?.status==='error')button('Retry report',()=>act('scoutretryreport',{proposal:id}),parent);
  }
  if(m.scan_paused?.state==='paused')pausedButtons(m.scan_paused,'scan',head);
  const groups=scoutGroups(all),dropped=groups.reviewdrop;
  const bulk=make('div');bulk.className='scout-bulk';  // own row under the header, so it never wraps into it
  // Bulk actions on the Review dropped proposals, beside Start/Pause/Stop (owner 2026-11-23):
  // Re-review sends them back to candidate; Clear forgets them (blacklist too), second click confirms.
  const again=button(`Re-review dropped (${dropped.length})`,()=>{v.confirmClear=false;act('scoutrereview');},bulk);
  again.disabled=v.inflight||!dropped.length;
  const clear=button(v.confirmClear?`Confirm: forget ${dropped.length}`:'Clear dropped (forget)',()=>{
    if(!v.confirmClear){v.confirmClear=true;paintScout();return;}
    v.confirmClear=false;act('scoutcleardropped');
  },bulk);
  clear.disabled=v.inflight||!dropped.length;
  make('small',`${all.filter(p=>p.state!=='paused'&&p.owner?.decision==='agreed').length} agreed / ${all.filter(p=>p.state!=='paused'&&p.planner?.status==='done').length} planned`);
  if(m.error||v.error)make('div',v.error||m.error);
  const tab=scoutTab(),tabs=make('div');tabs.className='scout-tabs';
  for(const [id,label] of [['waiting',`Waiting (${rows.length})`],['activity','Activity'],
    ['paused',`Paused (${groups.paused.length})`],['progress',`In progress (${groups.progress.length})`],['finished',`Finished (${groups.finished.length})`],['reviewdrop',`Review dropped (${groups.reviewdrop.length})`]]){
    const b=button(label,()=>{v.confirmClear=false;scoutSetTab(id);paintScout();if(id==='activity')s.poll();},tabs);
    if(tab===id)b.className='active';
    b.setAttribute('aria-pressed',String(tab===id));
  }
  if(tab==='waiting'){
    const list=make('div');list.className='scout-list';
    for(const p of rows){
      const row=make('div',undefined,list);row.className='scout-row';
      const b=button('',()=>act('scoutdetail',{proposal:p.id},true),row);
      // Card: kind badge, title, monospace path; the plain label stays as the tooltip and aria-label.
      b.title=scoutLabel(p);b.setAttribute('aria-label',scoutLabel(p));
      if(p.kind)make('span',String(p.kind),b).className='scout-badge';
      make('span',(p.score==null?'':'['+p.score+' '+(p.category||'-')+'] ')+(p.title||''),b).className='scout-title';
      const ps=(Array.isArray(p.paths)?p.paths:[]).filter(Boolean).join(' + ');
      if(ps)make('span',ps,b).className='scout-path';
      if(p.id===v.open)b.classList.add('active');
      button('Dismiss',()=>act('scoutdismiss',{proposal:p.id}),row);
    }
    if(!rows.length)make('div','No proposals waiting',list);
  }else if(tab==='progress'||tab==='finished'||tab==='reviewdrop'||tab==='paused'){
    const list=make('div');list.className='scout-list';
    const items=groups[tab];
    for(const p of items){
      const row=make('div',undefined,list);row.className='scout-row';
      const b=button(scoutLabel(p)+' · '+scoutOutcome(p)+(tab==='finished'?scoutUsage(p):''),()=>act('scoutdetail',{proposal:p.id},true),row);
      if(p.id===v.open)b.classList.add('active');
      if(tab==='finished')b.title=[scoutUsageTitle(p),p.apply?.commit_sha].filter(Boolean).join(' · ');
      if(tab==='paused'){pausedButtons(p.paused,p.id,row);continue;}
      if(p.apply?.merge_refusal)make('div',p.apply.merge_refusal,row);
      if(tab==='progress'&&SCOUT_RETRY.includes(p.planner?.status))button('Retry',()=>act('scoutreplan',{proposal:p.id}),row);
      if(tab==='progress'&&p.planner?.status==='done'&&!p.apply?.status)button('Apply',()=>act('scoutapply',{proposal:p.id}),row);
      if(scoutApplyRetry(p))button('Retry apply',()=>act('scoutapply',{proposal:p.id}),row);
      if(!['paused','dismissed'].includes(p.state)&&p.apply?.status==='ready'){
        button('Merge',()=>act('scoutmerge',{proposal:p.id}),row);
        button('Discard',()=>act('scoutdiscard',{proposal:p.id}),row);
      }
    }
    if(!items.length)make('div',({progress:'Nothing in progress',finished:'Nothing finished yet',reviewdrop:'Nothing dropped at review',paused:'Nothing paused'})[tab],list);
  }else{
    const actList=make('div');actList.className='scout-activity';
    const log=v.log;
    if(log==null)make('div','Loading…',actList);
    else if(log.error)make('div',String(log.error),actList);
    else if(!Array.isArray(log.rows)||!log.rows.length)make('div','No activity yet',actList);
    else for(const row of log.rows.slice(0,200)){
      if(!row||typeof row!=='object')continue;
      const el=row.id?button(undefined,()=>act('scoutdetail',{proposal:row.id},true),actList):make('div',undefined,actList);
      const when=make('span',scoutTime(row.at),el);when.className='when';
      const kind=[row.kind,row.state,row.status,row.decision].filter(Boolean).join(' ');
      const detail=row.detail!=null&&row.detail!==''?String(row.detail):'';
      const body=[kind,detail].filter(Boolean).join(' · ')+(row.reason?' — '+row.reason:'');
      if(body)make('span',' · '+body,el);
    }
  }
  syncEmptyLayout();
  const p=v.proposal;if(!p)return;
  const close=()=>{if(v.inflight)return;Object.assign(v,{open:null,proposal:null,plan:null});paintScout();};
  const modal=node('div',undefined,document.body);modal.id='scout-modal';modal.className='overlay scout-modal';
  modal.setAttribute('role','dialog');modal.setAttribute('aria-modal','true');modal.setAttribute('aria-label','Proposal');
  modal.onclick=e=>{if(e.target===modal)close();};
  modal.onkeydown=e=>{if(e.key==='Escape'){e.preventDefault();e.stopPropagation();close();}};
  const view=node('article',undefined,modal);view.className='overlay-card glass scout-detail';
  const bar=make('div',undefined,view);bar.className='scout-modal-bar';
  make('h3',p.title,bar);
  const closeButton=button('Close',close,bar);closeButton.disabled=false;closeButton.className='scout-close';
  if(p.owner_terms){const b=make('span','owner terms',view);b.className='scout-badge';}
  for(const key of ['problem','evidence','suggestion','acceptance','paths','lines']){
    make('h4',key,view);make('pre',key==='lines'?scoutLines(p[key]):scoutText(p[key]),view);
  }
  for(const key of ['refs','removes','preserved_at','check']){
    if(p[key]!=null&&(!Array.isArray(p[key])||p[key].length)){make('h4',key,view);make('pre',scoutText(p[key]),view);}
  }
  if(p.state!=='paused'&&p.state!=='dismissed'&&scoutRows([p]).length){
    const decide=decision=>act('scoutdecision',{proposal:p.id,decision,revision:p.revision});
    const choices=make('div',undefined,view);choices.className='scout-choices';
    button('Approve',()=>decide('agreed'),choices).className='scout-approve';
    button('Drop',()=>decide('dismissed'),choices);
  }
  if(p.owner?.decision==='agreed'){
    const planner=p.planner||{};make('div','Planner: '+(planner.status||'queued'),view);
    if(planner.error)make('pre',scoutText(planner.error),view);
    if(planner.status==='done')button('View plan',()=>act('scoutplan',{proposal:p.id}),view);
    if(p.state!=='paused'&&p.state!=='dismissed'&&SCOUT_RETRY.includes(planner.status))button('Retry',()=>act('scoutreplan',{proposal:p.id}),view);
  }
  if(!p.owner?.decision&&SCOUT_REVIEW_END[p.status]){
    make('div','Review: '+SCOUT_REVIEW_END[p.status],view);
    if(p.review?.reason)make('pre',scoutText(p.review.reason),view);
  }
  if(p.state==='paused')pausedButtons(p.paused,p.id,view);
  if(p.apply?.merge_refusal)make('div',p.apply.merge_refusal,view);
  if(!['paused','dismissed'].includes(p.state)&&p.apply?.status==='failed'){
    make('div','Apply: '+scoutOutcome(p),view);
    if(scoutApplyRetry(p))button('Retry apply',()=>act('scoutapply',{proposal:p.id}),view);
  }
  if(!['paused','dismissed'].includes(p.state)&&p.apply?.status==='ready'){
    make('h4','Patch',view);
    const diff=make('pre',p.apply.text||'Reopen the proposal to load the patch.',view);diff.className='scout-patch';
    button('Merge',()=>act('scoutmerge',{proposal:p.id}),view);
    button('Discard',()=>act('scoutdiscard',{proposal:p.id}),view);
  }
  if(v.plan!=null)make('pre',v.plan,view);
  view.scrollTop=modalScroll;
  if(!hadFocus||!modal.contains(document.activeElement))closeButton.focus({preventScroll:true});
  async function act(type,fields={},opening=false){
    if(v.inflight)return;
    const target=scoutTarget(),mode=scoutMode();
    v.inflight=true;v.generation++;v.error='';
    syncEmptyLayout();
    // Disable both decision controls before sending; every action shares this guard.
    for(const b of s.body.querySelectorAll('button,select'))b.disabled=true;
    try{
      const reply=await feedRequest(type,{session:target,mode,...fields});
      if(target!==scoutTarget()||mode!==scoutMode())return;
      if(reply.error){v.error=reply.error;if(reply.current)v.proposal=scoutProposal(reply.current);}
      else if(opening){v.open=fields.proposal;v.proposal=scoutProposal(reply.proposal);v.plan=null;}
      else if(type==='scoutplan')v.plan=reply.text??reply.error??'Plan text unavailable';
      else if(reply.proposal){
        // Retry from the In progress list updates that row only; it does not open the proposal window.
        const q=scoutProposal(reply.proposal);
        if((type!=='scoutreplan'&&!['scoutapply','scoutmerge','scoutdiscard'].includes(type))||v.open===q.id)v.proposal=q;
        else if(v.snapshot?.proposals)v.snapshot.proposals=v.snapshot.proposals.map(p=>p.id===q.id?q:p);
      }
      if(v.proposal&&v.snapshot?.proposals){
        v.snapshot.proposals=v.snapshot.proposals.map(p=>p.id===v.proposal.id?v.proposal:p);
        if(type==='scoutdecision'&&!reply.error&&v.snapshot.worker)v.snapshot.worker.pending=scoutRows(v.snapshot.proposals).length;
      }
      if(type==='scoutdecision'&&!reply.error)Object.assign(v,{open:null,proposal:null,plan:null});
    }catch(e){if(target===scoutTarget()&&mode===scoutMode())v.error=String(e);}
    finally{v.inflight=false;syncEmptyLayout();if(target===scoutTarget()&&mode===scoutMode()){paintScout();s.poll();}}
  }
}
// </scout-feed>

// <branches-feed>
// Branches: open state persists in localStorage; "+N more" lists all branches of that repo until the next reload.
let branchOpen={};
try{const v=JSON.parse(localStorage.getItem('mc.branches.open')||'{}');if(v&&typeof v==='object'&&!Array.isArray(v))branchOpen=v;}catch{}
const branchAll=new Set();
const branchesFeed=addPollFeed('branches','Branches',30000,async(s,epoch)=>{
  const m=await feedRequest('branches');if(!feedShown('branches')||epoch!==s.epoch)return;
  s.last=m;s.paint=()=>{
    s.body.replaceChildren();
    const rows=branchRows(s.last&&s.last.repos,branchOpen,paths[session]||'',branchAll);
    if(!rows.length){node('div','No repos (no live tmux sessions).',s.body).className='muted';return;}
    for(const r of rows){
      const el=node('div',undefined,s.body);
      if(r.kind==='repo'){
        el.className='br-repo'+(r.open?' open':'')+(r.error?' error':'');el.tabIndex=0;el.title=r.key;
        node('span',r.error?'·':r.open?'▾':'▸',el).className='br-chev';node('b',r.name,el);
        if(r.error){node('span',r.error,el).className='br-tag gone';continue;}
        node('span',r.branch,el).className='br-head';
        if(r.dirty){const d=node('span','',el);d.className='br-dirty';d.title='uncommitted changes';}
        if(r.ahead)node('span','↑'+r.ahead,el).className='br-count';
        if(r.behind)node('span','↓'+r.behind,el).className='br-count';
        if(r.worktrees>1)node('span',r.worktrees+' wt',el).className='br-count muted';
        el.onclick=()=>{branchOpen[r.key]=!r.open;
          try{localStorage.setItem('mc.branches.open',JSON.stringify(branchOpen));}catch{}
          s.paint();};
        el.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();el.onclick();}};
      }else if(r.kind==='branch'){
        el.className='br-branch'+(r.current?' current':'')+(!r.ahead&&!r.behind&&!r.gone&&!r.noUpstream?' quiet':'');
        node('span',r.name,el).className='br-name';
        if(r.ahead)node('span','↑'+r.ahead,el).className='br-count';
        if(r.behind)node('span','↓'+r.behind,el).className='br-count';
        if(r.gone)node('span','gone',el).className='br-tag gone';
        else if(r.noUpstream)node('span','no upstream',el).className='br-tag';
        if(r.upstream)el.title=r.upstream;
      }else if(r.kind==='worktree'){
        el.className='br-wt'+(r.detached?' detached':'');el.title=r.path;
        node('span',(r.detached?'detached '+String(r.head||'').slice(0,8)+' ':'')+r.path,el).className='br-path';
        if(r.locked)node('span','locked',el).className='br-tag';
        if(r.prunable)node('span','prunable',el).className='br-tag gone';
      }else if(r.kind==='more'){
        el.className='br-more';el.tabIndex=0;
        node('span',r.all?r.count+' more beyond the cap':'+'+r.count+' more',el);
        if(!r.all){el.onclick=()=>{branchAll.add(r.repo);s.paint();};
          el.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();el.onclick();}};}
      }
    }
  };
  s.paint();
});
branchesRepaint=()=>{if(feedShown('branches')&&branchesFeed.paint&&branchesFeed.last)branchesFeed.paint();};
// </branches-feed>
// Elapsed times tick between polls.
setInterval(()=>{if(feedShown('agenttree')&&treeFeed.paint&&treeFeed.last)treeFeed.paint();},1000);
node('pre','',diffFeed.body).className='diff-stat';const diffSelect=node('select',undefined,diffFeed.body);
diffSelect.onchange=()=>{diffFile=diffSelect.value;diffFeed.poll();};node('pre','',diffFeed.body).className='diff-code';
const runsFeed=addPollFeed('runs','Runs',3000,async(s,epoch)=>{
  const m=await feedRequest('runs');if(!feedShown('runs')||epoch!==s.epoch)return;
  const list=s.body.querySelector('.runs-list');list.replaceChildren();
  if(!m.runs.length)node('p','No run logs',list);
  for(const row of m.runs){const button=node('button',`${row.cmd} · ${new Date(row.time*1000).toLocaleString()}${row.running?' · running':''}\n${row.last_line}`,list);
    button.title=row.path;button.classList.toggle('active',row.path===s.path);
    button.onclick=()=>{s.path=row.path;s.section.dataset.path=s.path;feedRequest('tailrun',{path:row.path}).catch(e=>show(String(e)));};}
  if(m.runs.length&&!m.runs.some(r=>r.path===s.path)){s.path=m.runs[0].path;s.section.dataset.path=s.path;await feedRequest('tailrun',{path:s.path});}
});
node('div',undefined,runsFeed.body).className='runs-list';node('pre','',runsFeed.body).id='runs-log';
const activitySignatures={};let activityBusy=false;
setInterval(async()=>{
  if(!online||activityBusy)return;activityBusy=true;
  try{const m=await feedRequest('activity');for(const [id,value] of Object.entries(m.signatures)){
    const signature=JSON.stringify(value);if(activitySignatures[id]!==undefined&&activitySignatures[id]!==signature)feedActivity(id);activitySignatures[id]=signature;
  }}catch(e){}finally{activityBusy=false;}
},10000);
}

const PICK_GRACE_MS=120000;
let ownerPick={session:'',name:''},pickMissingSince=0;
try{const v=JSON.parse(localStorage.getItem('mc.session.pick')||'{}');if(v&&typeof v.session==='string')ownerPick={session:v.session,name:typeof v.name==='string'?v.name:''};}catch{}
function open(s,keepFeed=false,why='click'){
  if(why==='click'){ownerPick={session:s,name:names[s]||''};pickMissingSince=0;
    try{localStorage.setItem('mc.session.pick',JSON.stringify(ownerPick));}catch{}}
  stopReattach();closeSearch(false);
  if(!keepFeed)selectFeed(null);
  const gitChanged=session!==s;
  if(gitChanged)coreScene?.setSelected(false);
  // The old screen stays until the new snapshot paints over it in one frame (term.reset() here showed a blank
  // frame, then the scrollback scrolling in); a switch that gets no snapshot clears it after 1.5 s.
  session=s;pane=null;opening=true;loadZoom();teleProject();
  clearTimeout(openTimer);openTimer=setTimeout(()=>{if(opening&&session===s&&!pane)term.reset();},1500);
  if(gitChanged&&branchesRepaint)branchesRepaint();
  if(gitChanged&&feedShown('core'))showCore();
  if(gitChanged){document.getElementById('git').classList.add('loading');renderFleet(fleetSessions);}
  teleUsage();
  openSession(gitChanged?why:'re'+why).then(()=>{if(gitChanged)refreshGit();}).catch(e=>show(String(e)));
}
// The terminal area's size in cells, sent with 'open' so tmux is resized before the snapshot: a snapshot at the
// old size, then a resize, then a second snapshot after the layout change drew every switch twice.
function termSize(){
  if(!terminalShown())return {};
  const area=document.getElementById('terminal'),cell=cellSize(term.options.fontSize);
  if(!area.clientWidth||!area.clientHeight)return {};
  return {cols:Math.max(2,Math.min(1000,Math.floor((area.clientWidth-20)/cell.w))),rows:Math.max(2,Math.min(500,Math.floor((area.clientHeight-16)/cell.h)+(window.HX?.footRows||0)))};
}
// `why` goes to the backend's redraw log (state/console_redraw.log) so a flicker can be traced to its trigger.
function openSession(why){return send('open',{...termSize(),why});}
function fit(){
  fitLogs();
  if(!pane||!online||!terminalShown())return;
  const {cols,rows}=termSize();if(!cols)return;
  // Only ask tmux for this size; xterm takes the pane's real size from the next snapshot. With another client
  // attached (window-size latest) tmux can keep a different size, and output drawn for it overlaps in a resized view.
  send('resize',{cols,rows}).catch(e=>show(String(e)));
}
let logTerm=null,logAI=null,logStarted=false,logJob=null,logSources=[],logOpen=false;
try{logOpen=localStorage.getItem('logs-collapsed')==='0';}catch(e){}
// Until the Logs pane adopts #logterm, the open state also unfolds a legacy wrapper around it.
function setLogOpen(on){logOpen=!!on;document.getElementById('logterm')?.closest('#logs')?.classList.toggle('collapsed',!logOpen);}
function ensureLogTerm(){
  if(logTerm)return;
  logTerm=new Terminal({fontFamily:FONT_FAMILY,fontSize:Math.max(8,Math.round(term.options.fontSize*13/FONT_SIZE)),theme:CAMPBELL,convertEol:true,disableStdin:true,scrollback:5000});
  logTerm.open(document.getElementById('logterm'));installLinks(logTerm);installClipboard(logTerm);snapCells(logTerm);useWebgl(logTerm);logTerm.parser.registerOscHandler(52,()=>true);fitLogs();
}
function fitLogs(){
  if(!logTerm||!logOpen)return;
  const area=document.getElementById('logterm'),cell=cellSize(logTerm.options.fontSize);
  logTerm.resize(Math.max(2,Math.floor((area.clientWidth-12)/cell.w)),Math.max(2,Math.floor((area.clientHeight-8)/cell.h)));
}
function setLogs(collapsed){
  // Pane mode: the log is one of the tail panes; show it, then ask the layout to bring its pane forward.
  if(paneOn){if(collapsed)hideFeed('logs');else{showFeed('logs');feedEvent('logs','summon');}return;}
  setLogOpen(!collapsed);
  try{localStorage.setItem('logs-collapsed',collapsed?'1':'0');}catch(e){}
  if(collapsed){logStarted=false;if(online)send('untail').catch(()=>{});}
  else{ensureLogTerm();if(online&&logAI&&!logStarted){logStarted=true;send('tail',{ai:logAI,job:logJob||undefined}).catch(e=>{logStarted=false;show(String(e));});}}
  clearTimeout(timer);timer=setTimeout(fit,50);
}
function openLog(name,job=null){
  if(logAI!==name||logJob!==job){logAI=name;logJob=job;logStarted=false;}
  setLogs(false);
}
setLogOpen(logOpen);
function systemRow(name,percent,detail){
  const el=document.createElement('div');el.className='urow';
  el.innerHTML='<div><div class="name"></div><div class="when"></div></div><div class="ubar"><div></div></div><div class="pct"></div>';
  el.querySelector('.name').textContent=name;el.querySelector('.when').textContent=detail||'';
  const p=typeof percent==='number'&&Number.isFinite(percent)?percent:null;
  const bar=el.querySelector('.ubar');bar.classList.add(p!=null&&p>=90?'red':p!=null&&p>=75?'amber':'blue');
  bar.firstChild.style.width=Math.max(0,Math.min(100,p||0))+'%';
  el.querySelector('.pct').textContent=allowanceText(p==null?null:Math.round(p));return el;
}
let alertList=[];
function recordAlert(a){const next=alertAdd(alertList,a,Date.now()/1000);if(next!==alertList){alertList=next;renderAlerts();}}
function pruneAlerts(activeKeys,prefix){
  const keep=alertList.filter(a=>!a.key.startsWith(prefix)||!a.cond||activeKeys.includes(a.key));
  if(keep.length!==alertList.length){alertList=keep;renderAlerts();}
}
function renderAlerts(){
  const box=document.getElementById('alert-list'),n=alertCount(alertList);
  const count=document.getElementById('alerts-count'),clear=document.getElementById('alerts-clear');
  if(count)count.textContent=n?String(n):'';if(clear)clear.hidden=!n;
  box.replaceChildren();
  const shown=alertList.filter(a=>!a.dismissed);
  if(!shown.length){box.innerHTML='<div class="muted">No alerts.</div>';syncEmptyLayout();return;}
  for(const a of shown){
    const row=document.createElement('div');row.className='alert-row '+(a.kind||'');
    const time=document.createElement('span');time.className='alert-time';time.textContent=new Date(a.time*1000).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',hour12:false});
    const text=document.createElement('span');text.className='alert-text';text.textContent=a.text;
    const x=document.createElement('button');x.type='button';x.className='mini';x.textContent='✕';x.setAttribute('aria-label','Dismiss alert');x.title='Dismiss';
    x.onclick=e=>{e.stopPropagation();alertList=alertDismiss(alertList,a.key);renderAlerts();};
    // An alert about a session opens that session on click (or Enter/Space); the alert stays until the
    // condition clears, like the fleet dot.
    if(a.session){
      row.classList.add('go');row.tabIndex=0;row.setAttribute('role','button');row.title='Open '+(names[a.session]||'session');
      row.onclick=()=>open(a.session);
      row.onkeydown=e=>{if(e.target===row&&(e.key==='Enter'||e.key===' ')){e.preventDefault();open(a.session);}};
    }
    row.append(time,text,x);box.appendChild(row);
  }
  syncEmptyLayout();
}
{const clear=document.getElementById('alerts-clear');if(clear)clear.onclick=()=>{alertList=alertClear(alertList);renderAlerts();};}

const revealedPanes=new Set();
const EMPTY_CHIP_LABELS={alerts:'Alerts 0',scout:'Proposer idle'};
let mcLayoutMod=null,mcLayoutLoading=null,lastEmptySet=null,lastActiveLayout=null,lastMaximised=null,mcBootHooked=false;
function loadMcLayout(){
  if(mcLayoutMod)return Promise.resolve(mcLayoutMod);
  if(!mcLayoutLoading)mcLayoutLoading=import('./mc_layout.js').then(m=>(mcLayoutMod=m)).catch(()=>null);
  return mcLayoutLoading;
}
function emptyPanes(){
  const out=new Set();
  if(!alertCount(alertList))out.add('alerts');
  const v=scoutView||{},m=v.snapshot||{};
  const proposals=Array.isArray(m.proposals)?m.proposals:[];
  // Collapse only a loaded Proposer that has never run in this view: no proposals, no worker state (running or a
  // last step), nothing in flight. A pass that cycles running/idle, or any state, keeps the pane open; before this
  // it flipped between the chip and the full pane (drive manual is the owner's setting, so drive is no gate).
  if(v.snapshot&&!proposals.length&&!v.inflight&&!m.worker?.running&&!m.worker?.last&&!m.worker?.pausing&&!m.worker?.stopping)out.add('scout');
  return out;
}
function sameEmptySet(a,b){
  if(!a||!b||a.size!==b.size)return false;
  for(const k of a)if(!b.has(k))return false;
  return true;
}
function renderEmptyStrip(strip){
  let el=document.getElementById('mc-empty-strip');
  if(!strip||!strip.length){if(el)el.remove();return;}
  if(!el){
    el=document.createElement('div');
    el.id='mc-empty-strip';
    el.className='mc-empty-strip';
    const tray=document.getElementById('tray');
    if(tray&&tray.parentNode)tray.parentNode.insertBefore(el,tray.nextSibling);
    else{const ws=document.getElementById('ws');if(ws&&ws.parentNode)ws.parentNode.insertBefore(el,ws);else document.body.appendChild(el);}
  }
  el.replaceChildren();
  for(const paneName of strip){
    const chip=document.createElement('button');
    chip.type='button';
    chip.className='mc-empty-chip';
    chip.setAttribute('data-pane',paneName);
    chip.textContent=EMPTY_CHIP_LABELS[paneName]||paneName;
    chip.onclick=()=>{
      revealedPanes.add(paneName);
      renderCollapsedGrid();
    };
    el.appendChild(chip);
  }
}
function renderCollapsedGrid(){
  if(!mcLayoutMod){loadMcLayout().then(m=>{if(m)renderCollapsedGrid();});return;}
  const cur=!lastActiveLayout&&window.HX?.panes?.current?window.HX.panes.current():null;
  const activeCells=lastActiveLayout||cur?.layout||null;
  const maximised=lastActiveLayout?lastMaximised:(cur?.maximised||null);
  if(!Array.isArray(activeCells)||!activeCells.length||maximised){renderEmptyStrip([]);return;}
  const curEmpty=emptyPanes();
  for(const id of [...revealedPanes])if(!curEmpty.has(id))revealedPanes.delete(id);
  const emptySet=new Set();
  for(const id of curEmpty)if(!revealedPanes.has(id))emptySet.add(id);
  lastEmptySet=emptySet;
  const {cells,strip}=mcLayoutMod.collapseEmpty(activeCells,emptySet);
  const ws=document.getElementById('ws');
  if(ws){
    const byPane=new Map(cells.map(c=>[c.pane,c]));
    for(const orig of activeCells){
      const rec=window.HX?.panes?.get?.(orig.pane);
      const paneEl=rec?.pane||ws.querySelector(`section.pane[data-pane="${orig.pane}"]`);
      if(!paneEl)continue;
      const cell=byPane.get(orig.pane);
      if(cell){
        paneEl.style.gridArea=mcLayoutMod.gridArea(cell);
        paneEl.classList.remove('hidden');
      }else{
        paneEl.classList.add('hidden');
        paneEl.style.gridArea='';
      }
    }
  }
  renderEmptyStrip(strip);
  if(typeof fit==='function'&&typeof requestAnimationFrame==='function')requestAnimationFrame(()=>fit());
}
function syncEmptyLayout(){
  const curEmpty=emptyPanes();
  for(const id of [...revealedPanes])if(!curEmpty.has(id))revealedPanes.delete(id);
  const nextEmpty=new Set();
  for(const id of curEmpty)if(!revealedPanes.has(id))nextEmpty.add(id);
  if(sameEmptySet(nextEmpty,lastEmptySet))return;
  renderCollapsedGrid();
}
document.addEventListener('hx:layout',e=>{
  const d=e.detail||{};
  lastActiveLayout=Array.isArray(d.layout)?d.layout:null;
  lastMaximised=d.maximised||null;
  if(!mcBootHooked&&window.__mcBoot&&typeof window.__mcBoot.then==='function'){
    mcBootHooked=true;
    window.__mcBoot.then(()=>renderCollapsedGrid());
  }
  renderCollapsedGrid();
});
loadMcLayout();
let fleetSessions=[];
function renderFleet(sessions){
  fleetSessions=sessions||[];
  const box=document.getElementById('fleet');box.replaceChildren();
  const rows=fleetRows(sessions,Date.now()/1000);
  if(!rows.length){box.innerHTML='<div class="muted">No sessions.</div>';return;}
  for(const r of rows){
    const el=document.createElement('button');el.type='button';el.className='fleet-row'+(r.session===session?' active':'');
    el.innerHTML='<span class="fleet-dot"></span><span class="fleet-name"></span><div class="ubar fleet-bar"><div></div></div><span class="fleet-meta"></span>';
    el.querySelector('.fleet-name').textContent=r.name;
    const dot=el.querySelector('.fleet-dot');dot.classList.toggle('busy',r.busy);if(r.attention)dot.classList.add('attn-'+r.attention);
    dot.title=r.attention?`needs ${r.attention}`:r.busy?'busy':'idle';
    const bar=el.querySelector('.ubar');bar.classList.add(/over|hard/.test(r.zone)?'red':/near/.test(r.zone)?'amber':'blue');
    bar.firstChild.style.width=(r.pct??0)+'%';
    if(r.stale)el.classList.add('stale');
    el.querySelector('.fleet-meta').textContent=[r.tokens==null?meterText(r.tokens):Math.round(r.tokens/1000)+'k',r.zone,r.model,r.age,r.cp?'CP '+r.cp:'no CP'].filter(Boolean).join(' · ');
    el.title=`${r.name} · ${r.tokens??'unknown'} tokens${r.pct==null?'':' ('+r.pct+'% of ceiling)'} · ${r.model||'unknown model'}${r.stale?' · stale':''}`;
    el.onclick=()=>open(r.session);box.appendChild(el);
  }
}
function renderBanners(entries){
  const strip=document.getElementById('banners');
  const before=strip.offsetHeight;
  strip.replaceChildren();spendBanner=null;const active=[];
  for(const entry of entries||[]){
    if(entry.kind!=='spend'&&!(entry.kind==='gpu'&&entry.state==='held'))continue;
    const row=document.createElement('div');row.className=entry.kind;
    const since=Number.isInteger(entry.since)?' since '+new Date(entry.since*1000).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',hour12:false}):'';
    row.textContent=entry.kind==='spend'?`${entry.title}: ${entry.detail}${since} · ${entry.hint}`:`GPU lock held by ${entry.holder} (pid ${entry.pid??'unknown'})${since}`;
    strip.appendChild(row);
    if(entry.kind==='spend')spendBanner=`${entry.title}: ${entry.detail}`;
    const key='banner:'+entry.kind+':'+(entry.title||entry.holder||'');active.push(key);recordAlert({key,text:row.textContent,kind:entry.kind,cond:true});
  }
  pruneAlerts(active,'banner:');
  renderAllowance();
  strip.hidden=!strip.childElementCount;
  if(before!==strip.offsetHeight)fit();
}
function refreshGit(){
  if(!online||!session||document.visibilityState!=='visible'||document.getElementById('git-section')?.hidden)return;
  // Poll errors stay in the Git section so a slow repository does not flood the status line.
  const asked=session;
  send('git').catch(e=>{if(asked===session&&!String(e).includes('git busy')){const box=document.getElementById('git');box.classList.remove('loading');box.textContent=String(e);}});
}
function renderGit(m){
  if(m.session!==session)return;
  hxGit=m;
  const box=document.getElementById('git');box.classList.remove('loading');box.replaceChildren();
  if(m.top===null){box.textContent='Not a Git repository';return;}
  const summary=document.createElement('div');
  summary.textContent=`${m.branch} · ${m.dirty} dirty · ${m.ahead===null?'no upstream':`↑${m.ahead} ↓${m.behind}`}`;
  box.appendChild(summary);
  for(const commit of m.commits){const line=document.createElement('div');line.textContent=commit;box.appendChild(line);}
}
setInterval(refreshGit,10000);
document.addEventListener('visibilitychange',refreshGit);

let hxGit=null,hxSystem=null;
function renderSystem(m){
  hxSystem=m;renderBanners(m.banners);
  const box=document.getElementById('system');box.replaceChildren();
  const fin=v=>typeof v==='number'&&Number.isFinite(v);
  const gb=v=>fin(v)?(v/1024**3).toFixed(1):'--';
  const pct=v=>v&&fin(v.used)&&fin(v.total)&&v.total>0?100*v.used/v.total:null;
  const memory=(name,v)=>box.appendChild(systemRow(name,pct(v),v&&fin(v.used)&&fin(v.total)?`${gb(v.used)} / ${gb(v.total)} GB`:''));
  const gpuName=document.getElementById('gpu-name');
  if(gpuName){const t=m.gpu?meterText(m.gpu.temperature):'--';gpuName.textContent=m.gpu?`${m.gpu.name} · ${t}${t==='--'?'':'°C'}`:'';}
  teleCore({gpu:m.gpu||null,vram:pct(m.gpu),ram:pct(m.ram),cpu:fin(m.cpu)?m.cpu:null});
  memory('GPU VRAM',m.gpu);box.appendChild(systemRow('GPU use',m.gpu?m.gpu.percent:null));memory('RAM',m.ram);box.appendChild(systemRow('CPU',m.cpu));
  const ai=document.getElementById('ai');ai.replaceChildren();
  for(const entry of m.ai||[]){
    const row=document.createElement('button');row.className='airow '+entry.state;
    row.innerHTML='<span class="dot"></span><span class="ai-name"></span><span class="detail"></span><span class="pill"></span>';
    row.querySelector('.ai-name').textContent=entry.name;row.querySelector('.detail').textContent=entry.detail;row.querySelector('.pill').textContent=entry.state;
    row.disabled=!entry.log;row.onclick=()=>openLog(entry.name);ai.appendChild(row);
  }
  logSources=logSourcesModel(m);
  if(!logAI){const first=logSources.find(x=>x.log);if(first)logAI=first.name;}
  if(paneOn)tailClaim();else if(logOpen)setLogs(false);
}
let forecastMap={},forecastAt=0;
let limitsData=null;
function windowName(min){return min===300?'5-hour limit':min===10080?'Weekly limit':min%1440===0?`${min/1440}-day limit`:min%60===0?`${min/60}-hour limit`:`${min}-minute limit`;}
function until(sec){
  if(sec<=0)return 'reset; waiting for a newer Codex run';
  const d=Math.floor(sec/86400),h=Math.floor(sec%86400/3600),m=Math.floor(sec%3600/60);
  return 'Resets in '+(d?`${d}d ${h}h`:h?`${h}h ${m}m`:`${m}m`);
}
function renderLimits(){renderAllowance();}
let claudeData=null,geminiData=null,geminiPlan=null,spendBanner=null;
const meterStore=new MeterStore(),pollRequests=new Map();
function applyMeterChanges(names){
  if(!names||!names.length)return;
  const set=new Set(names);
  if(set.has('claude')||set.has('codex')||set.has('gemini')||set.has('gemini_plan')||set.has('colab')){
    claudeData=meterStore.get('claude');limitsData=meterStore.get('codex');
    geminiData=meterStore.get('gemini');geminiPlan=meterStore.get('gemini_plan');
    renderAllowance();teleUsage();
  }
  if(set.has('system')){const sys=meterStore.get('system');if(sys)renderSystem(sys);}
  if(set.has('comfy')){const c=meterStore.get('comfy');if(c)renderComfy(c);}
  if(set.has('status')){
    const rows=meterStore.get('status');
    if(Array.isArray(rows)){for(const s of rows)statusBy[s.session]=s.status;renderFleet(rows);teleUsage();}
  }
}
function expireMeters(nowMs=Date.now()){applyMeterChanges(meterStore.expire(nowMs));}
function failMeters(names){
  const changed=[];
  for(const n of names)if(meterStore.fail(n))changed.push(n);
  applyMeterChanges(changed);
}
function pollMeter(type,meters){
  const id=++request;
  pollRequests.set(id,meters);
  if(pollRequests.size>64)pollRequests.delete(pollRequests.keys().next().value);
  return send(type,{id}).catch(e=>{pollRequests.delete(id);failMeters(meters);throw e;});
}
function renderClaude(){teleUsage();renderAllowance();}
function renderAllowance(){
  const box=document.getElementById('allow-bars'),asof=document.getElementById('allow-asof'),now=Date.now()/1000;
  const plan=document.getElementById('claude-plan');if(plan)plan.textContent=claudeData&&claudeData.plan||'';
  const rows=allowanceModel(claudeData,limitsData,now,geminiData,geminiPlan,meterStore.get('colab'));
  box.replaceChildren();
  if(!rows.length)box.innerHTML='<div class="muted">No usage data yet (Claude /usage capture, Codex session log, Gemini request log).</div>';
  // Pairs: each group is one card of paired 5h / weekly bars.
  for(const group of ['Claude','Codex','Gemini Pro','Gemini','Colab']){
    const items=rows.filter(r=>r.group===group);if(!items.length)continue;
    const card=document.createElement('div');card.className='allow-card';
    const head=document.createElement('div');head.className='allow-head';head.textContent=group;card.appendChild(head);
    for(const r of items){
      const el=document.createElement('div');el.className='allow-row';
      el.innerHTML='<span class="allow-label"></span><div class="ubar"><div></div></div><span class="pct"></span><span class="allow-reset"></span>';
      el.querySelector('.allow-label').textContent=r.label;
      const bar=el.querySelector('.ubar');bar.classList.add(r.tone);bar.firstChild.style.width=(r.pct==null?0:r.pct)+'%';
      bar.setAttribute('role','progressbar');bar.setAttribute('aria-label',`${group} ${r.label} used`);
      if(r.pct==null)bar.removeAttribute('aria-valuenow');else bar.setAttribute('aria-valuenow',String(r.pct));
      bar.setAttribute('aria-valuemin','0');bar.setAttribute('aria-valuemax','100');
      const pct=el.querySelector('.pct');pct.textContent=allowanceText(r.pct);pct.classList.toggle('red',r.tone==='red');
      el.querySelector('.allow-reset').textContent=r.reset;card.appendChild(el);
    }
    box.appendChild(card);
  }
  const g=document.getElementById('allow-guard');
  g.textContent=spendBanner?`Spend guard: ${spendBanner}`:'Spend guard: clear';g.classList.toggle('red',!!spendBanner);
  const t=limitsData?new Date(limitsData.as_of):(claudeData?new Date(claudeData.as_of*1000):null);
  asof.textContent=!t||isNaN(t)?'':`As of ${t.toLocaleString([], {month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'})}`;
}
setInterval(()=>{expireMeters(Date.now());renderAllowance();},30000);
function bytes(data){return Uint8Array.from(atob(data),c=>c.charCodeAt(0));}
term.onData(data=>{
  if(!online||!pane){show('detached; input discarded');return;}
  if(!terminalShown()||overlayFocus())return;
  const target={session,pane};const dataBytes=new TextEncoder().encode(data);
  for(let i=0;i<dataBytes.length;i+=4096){
    const encoded=btoa(String.fromCharCode(...dataBytes.subarray(i,i+4096)));
    send('input',{...target,data:encoded}).catch(e=>show(String(e)));
  }
});
// Comforts use only the vendored xterm 6 public APIs.
let searchOpen=false, searchTerminal=term, lastTerminal=term;
const searchBar=document.createElement('div'), searchInput=document.createElement('input'), searchCount=document.createElement('span');
searchBar.style.cssText='position:fixed;right:24px;top:48px;z-index:1000;background:#222;padding:6px;color:white';
searchBar.classList.add('console-overlay');
searchInput.placeholder='Search scrollback';searchInput.setAttribute('aria-label','Search scrollback');
searchCount.setAttribute('aria-live','polite');searchBar.append(searchInput,searchCount);searchBar.hidden=true;document.body.appendChild(searchBar);
let searchMatches=[], searchIndex=0;
function closeSearch(focus=true){if(!searchOpen)return;searchOpen=false;searchBar.hidden=true;searchTerminal.clearSelection();if(focus)searchTerminal.focus();}
function displayMatch(){
  const m=searchMatches[searchIndex];searchCount.textContent=m?` ${searchIndex+1}/${searchMatches.length}`:' no match';
  searchTerminal.clearSelection();if(m){searchTerminal.select(m.col,m.row,m.len);searchTerminal.scrollToLine(m.row);}
}
function scanSearch(){
  searchMatches=[];searchIndex=0;const query=searchInput.value.toLowerCase(), t=searchTerminal, b=t.buffer.active;
  if(query){
    let text='',cells=[];
    const flush=()=>{let at=0;while((at=text.toLowerCase().indexOf(query,at))!==-1){
      const start=cells[at],end=cells[at+query.length-1];
      if(start&&end)searchMatches.push({col:start.col,row:start.row,len:(end.row-start.row)*t.cols+end.col+end.width-start.col});at++;
    }text='';cells=[];};
    for(let row=0;row<b.length;row++){
      const line=b.getLine(row);if(!line)continue;if(!line.isWrapped)flush();
      // translateToString trims hard-line ends; wrapped rows retain their cell positions.
      let value=line.translateToString(true);
      if(b.getLine(row+1)?.isWrapped)value=line.translateToString(false);
      let offset=0;
      for(let col=0;col<line.length&&offset<value.length;col++){
        const cell=line.getCell(col);if(!cell||cell.getWidth()===0)continue;
        const chars=cell.getChars()||' ';for(let j=0;j<chars.length;j++)cells.push({row,col,width:cell.getWidth()});offset+=chars.length;
      }
      text+=value;
    }flush();searchMatches.reverse();
  }displayMatch();
}
searchInput.addEventListener('input',scanSearch);
searchInput.addEventListener('keydown',e=>{
  if(e.key==='Escape'){e.preventDefault();e.stopPropagation();closeSearch();}
  if(e.key==='Enter'){e.preventDefault();if(searchMatches.length)searchIndex=(searchIndex+(e.shiftKey?-1:1)+searchMatches.length)%searchMatches.length;displayMatch();}
});
function zoom(size,save=true){
  size=Math.max(8,Math.min(32,Math.round(size)));term.options.fontSize=size;
  if(logTerm)logTerm.options.fontSize=Math.max(8,Math.round(size*13/FONT_SIZE));
  if(save&&names[session])try{localStorage.setItem('font:'+names[session],String(size));}catch(e){}
  fit();
}
function loadZoom(){let size=FONT_SIZE;try{const saved=Number(localStorage.getItem('font:'+names[session]));if(saved>=8&&saved<=32)size=saved;}catch(e){}zoom(size,false);}
for(const id of ['terminal','logterm']){
  const el=document.getElementById(id);
  el.addEventListener('focusin',()=>{lastTerminal=id==='terminal'?term:logTerm;});
  el.addEventListener('wheel',e=>{if(e.ctrlKey){e.preventDefault();e.stopPropagation();if(e.deltaY)zoom(term.options.fontSize+(e.deltaY<0?1:-1));}},{passive:false,capture:true});
}
window.addEventListener('keydown',e=>{
  if(document.querySelector('.overlay:not([hidden])'))return;
  if(!e.ctrlKey||e.altKey)return;
  if(e.shiftKey&&e.key.toLowerCase()==='f'){
    e.preventDefault();e.stopImmediatePropagation();
    searchTerminal=logTerm&&logOpen&&(lastTerminal===logTerm||!terminalShown())?logTerm:term;
    searchOpen=true;searchBar.hidden=false;searchInput.focus();searchInput.select();scanSearch();
  }else if(['=','+','-','0'].includes(e.key)&&document.activeElement!==searchInput){
    e.preventDefault();e.stopImmediatePropagation();zoom(e.key==='0'?FONT_SIZE:term.options.fontSize+(e.key==='-'?-1:1));
  }
},true);
// A click opens the link in the browser (Firefox when installed, see open_url in main.rs). Hyperlinks the
// program marks itself (OSC 8, e.g. Claude Code) go through linkHandler; plain-text URLs through the provider.
function openLink(url){url=String(url||'').replace(/[).,;:]+$/,'');if(/^https?:\/\//i.test(url))invoke('open_url',{url}).catch(e=>show(String(e)));}
function installLinks(t){
  t.options.linkHandler={activate:(event,uri)=>openLink(uri),allowNonHttpProtocols:false};
  t.registerLinkProvider({provideLinks(row,callback){
    const line=t.buffer.active.getLine(row-1);if(!line){callback([]);return;}
    const text=line.translateToString(true), links=[];
    for(const match of text.matchAll(/https?:\/\/[^\s"'<>]+/g)){
      const url=match[0].replace(/[).,;:]+$/,'');if(!url)continue;
      // Buffer columns differ from string offsets for wide and combining cells.
      let offset=0,start=0,end=0;
      for(let col=0;col<line.length;col++){
        const cell=line.getCell(col);if(!cell||!cell.getWidth())continue;
        const next=offset+(cell.getChars()||' ').length;
        if(offset<=match.index&&next>match.index)start=col;
        if(offset<match.index+url.length)end=col+cell.getWidth();offset=next;
      }
      links.push({text:url,range:{start:{x:start+1,y:row},end:{x:end,y:row}},
        decorations:{underline:true,pointerCursor:true},activate(){openLink(url);}});
    }callback(links);
  }});
}
// xterm turns Ctrl+C and Ctrl+V into ^C and ^V and cancels the key, so the browser never copies or pastes.
// Windows Terminal keys: Ctrl+C with a selection or Ctrl+Shift+C copies; Ctrl+V or Ctrl+Shift+V goes to the
// browser's own paste event (text to xterm, screenshots to the paste listener). Ctrl+C without a selection stays ^C.
function clipboardAction(e,hasSelection){
  if(!e.ctrlKey||e.altKey||e.metaKey)return null;
  const key=e.key.toLowerCase();
  if(key==='c'&&(e.shiftKey||hasSelection))return 'copy';
  if(key==='v')return 'paste';
  return null;
}
function installClipboard(t){
  t.attachCustomKeyEventHandler(e=>{
    const action=clipboardAction(e,t.hasSelection());
    if(!action)return true;
    if(action==='copy'&&e.type==='keydown'){
      e.preventDefault();
      const text=t.getSelection();
      if(text)(navigator.clipboard?.writeText(text)??Promise.reject(new Error('clipboard unavailable')))
        .then(()=>{t.clearSelection();show('copied');setTimeout(()=>{if(connMsg==='copied')show();},1500);})
        .catch(err=>show('copy failed: '+err.message));
    }
    return false;
  });
}
installLinks(term);installClipboard(term);
let reattachTimer=null, reattachDelay=1, reattaching=false, inventorySessions=new Set();
function stopReattach(){clearTimeout(reattachTimer);reattachTimer=null;reattaching=false;reattachDelay=1;}
function retryAttach(){
  if(reattachTimer||!online||!session||!inventorySessions.has(session))return;
  reattaching=true;const target=session,delay=reattachDelay;reattachDelay=Math.min(30,delay*2);
  show(`reattaching ${names[target]||target} in ${delay}s · input discarded`);
  reattachTimer=setTimeout(()=>{
    reattachTimer=null;if(session!==target||!online||!inventorySessions.has(target))return;
    openSession('reattach').catch(()=>{});retryAttach();
  },delay*1000);
}
// Global keys: Alt+1..9 sessions, Ctrl+Tab feeds, '?' help. Everything else stays with the terminal.
const helpEl=document.getElementById('help');
function setHelp(on){helpEl.hidden=!on;if(on)helpEl.querySelector('button')?.focus();else if(!overlayFocus())term.focus();}
window.addEventListener('keydown',e=>{
  if(!helpEl.hidden&&(e.key==='Escape'||e.key==='?')){e.preventDefault();e.stopImmediatePropagation();setHelp(false);return;}
  const t=e.target,el=t&&t.closest?t:null;
  const act=keymapAction(e,{
    inTerminal:!!el?.closest('#terminal,#logterm,.xterm'),
    inInput:!!el&&(['INPUT','TEXTAREA','SELECT'].includes(el.tagName)||el.isContentEditable),
    overlayOpen:!!document.querySelector('.overlay:not([hidden])')});
  if(!act)return;
  e.preventDefault();e.stopImmediatePropagation();
  if(act.type==='session'){const s=hxSessions[act.index];if(s)open(s.session);}
  else if(act.type==='feed'){const ids=[...feeds.keys()],i=cycleIndex(ids.indexOf(paneOn?paneFeed:selectedFeed),ids.length,act.dir);if(i>=0)selectFeed(ids[i]);}
  else setHelp(true);
},true);
helpEl.querySelector('button')?.addEventListener('click',()=>setHelp(false));
// Ctrl+Shift+R, not Ctrl+R: Ctrl+R is history search in bash and Claude Code inside the panes.
window.addEventListener('keydown',e=>{if(e.ctrlKey&&e.shiftKey&&!e.altKey&&e.key.toLowerCase()==='r'){e.preventDefault();e.stopPropagation();location.reload();}},true);
window.addEventListener('resize',()=>{clearTimeout(timer);timer=setTimeout(fit,120);});
// Last decision strip (#lastdecision, top of the window, collapses upwards into its bar): the newest of the
// session's last AskUserQuestion (with the owner's answer) and the last "## CP" block of its RESUME.
const ld={el:document.getElementById('lastdecision'),data:null,session:null,at:0,busy:false,view:null,sig:'',seen:''};
try{ld.seen=localStorage.getItem('ld-seen')||'';}catch(e){}
function ldCollapsed(){if(!ld.el)return false;try{return localStorage.getItem('ld-collapsed')==='1';}catch(e){return false;}}
function ldClock(t){return t?new Date(t*1000).toLocaleString([],{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}):'';}
function ldPicked(q,answer){
  if(typeof answer!=='string')return[];
  const labels=q.options.map(o=>o.label);
  if(labels.includes(answer))return[answer];
  return q.multiSelect?answer.split(/,\s*/).filter(a=>labels.includes(a)):[];
}
function ldSummary(d,kind){
  if(kind==='checkpoint'||kind==='timeline'){
    const cp=d.checkpoint||{},title=cp.title||'';
    return typeof cp.latest==='string'&&cp.latest?title+' · '+cp.latest:title;
  }
  const q=d.question;
  if(q.state==='pending')return 'Waiting for your choice: '+q.questions.map(x=>x.header||x.question).join(' · ');
  if(q.state==='declined')return 'Not answered: '+q.questions.map(x=>x.header||x.question).join(' · ');
  return q.questions.map(x=>`${x.header||'Answer'}: ${(q.answers||{})[x.question]??'?'}`).join(' · ');
}
function renderLastDecision(){
  const d=ld.data,el=ld.el,bodyEl=document.getElementById('ld-body');if(!el&&!bodyEl)return;
  const kinds=d?['question','checkpoint'].filter(k=>d[k]&&!d[k].error):[];
  if(!kinds.length){if(el)el.hidden=true;bodyEl?.replaceChildren();return;}
  const hasTimeline=!!(d.timeline&&d.timeline.length);
  const kind=ld.view==='timeline'&&hasTimeline?'timeline':kinds.includes(ld.view)?ld.view:(kinds.includes(d.newest)?d.newest:kinds[0]);
  const item=kind==='timeline'?(d.checkpoint||{}):d[kind];
  if(el){el.hidden=false;el.classList.toggle('collapsed',ldCollapsed());}
  const bar=document.getElementById('ld-bar')||document.createElement('div'),body=bodyEl||document.createElement('div');
  bar.replaceChildren();body.replaceChildren();
  node('span',ldCollapsed()?'▾':'▴',bar).id='ld-arrow';
  const k=node('span',kind==='checkpoint'||kind==='timeline'?'Checkpoint':'Decision',bar);k.id='ld-kind';
  if(kind==='question'&&item.state==='pending')k.className='pending';
  node('span',ldClock(item.time),bar).id='ld-time';
  node('span',ldSummary(d,kind),bar).id='ld-sum';
  if(ld.sig!==ld.seen&&ldCollapsed())node('span',undefined,bar).id='ld-new';
  bar.title=(ldCollapsed()?'Show':'Hide')+' the last decision or checkpoint · '+(d.project||'');
  if(kinds.length>1||hasTimeline){
    const views=node('div',undefined,body);views.className='ld-views';
    for(const v of hasTimeline?[...kinds,'timeline']:kinds){const b=node('button',v==='timeline'?'Timeline':v==='checkpoint'?'Last checkpoint':'Last decision',views);
      b.className=v===kind?'active':'';b.onclick=e=>{e.stopPropagation();ld.view=v;renderLastDecision();};}
    if(d.newest)node('span',`newest: ${d.newest==='checkpoint'?'checkpoint':'decision'}`,views).className='muted';
  }
  if(kind==='timeline'){
    const cur=fleetSessions.find(x=>x.session===ld.session),ceil=(cur&&cur.ceiling)||d.ceiling||CTX_CEILING;
    const tl=cpTimeline(d.timeline,cur&&cur.status,Date.now()/1000,ceil);
    const since=node('div',tl.since.tokens==null?'Context since last CP: unknown':`Context ${Math.round(tl.since.tokens/1000)}k (${tl.since.pct}% of ceiling) · last CP ${tl.since.age==='none'?'none':tl.since.age+' ago'}${tl.since.warn?' · checkpoint overdue':''}`,body);
    since.className='cp-since'+(tl.since.warn?' warn':'');
    const list=node('div',undefined,body);list.className='cp-list';list.tabIndex=0;
    for(const r of tl.rows){const row=node('div',undefined,list);row.className='cp-row';
      node('span',r.title,row).className='cp-title';node('span',(r.time?ldClock(r.time)+' · ':'')+r.age,row).className='muted';}
    return;
  }
  if(kind==='checkpoint'){
    node('pre',item.body+(item.truncated?'\n…':''),body).className='ld-pre';
    node('p',`${item.path} · updated ${ldClock(item.updated)}`,body).className='muted';
    return;
  }
  if(item.text)node('div',item.text,body).className='ld-text';
  for(const q of item.questions){
    const box=node('div',undefined,body);box.className='ld-q';
    node('h3',(q.header?q.header+' · ':'')+q.question,box);
    const answer=(item.answers||{})[q.question],picked=ldPicked(q,answer);
    for(const o of q.options){const row=node('div',(picked.includes(o.label)?'✓ ':'')+o.label,box);row.className='ld-opt'+(picked.includes(o.label)?' chosen':'');
      if(o.description)node('small',o.description,row);}
    if(typeof answer==='string'&&!picked.length)node('div','Answer: '+answer,box).className='ld-answer';
    const note=((item.notes||{})[q.question]||{}).notes;if(note)node('div','Note: '+note,box).className='ld-answer';
  }
  if(item.state==='pending')node('p','Waiting for your answer in the session.',body).className='ld-answer pending';
  if(item.state==='declined')node('p','No answer: '+(item.reply||''),body).className='muted';
  if(item.answered_at)node('p','Answered '+ldClock(item.answered_at),body).className='muted';
}
function refreshLastDecision(){
  if(!online||!session||ld.busy)return;
  ld.busy=true;ld.at=Date.now();const asked=session;
  feedRequest('lastdecision').then(m=>{
    if(asked!==session)return;
    const fresh=ld.session!==asked;ld.session=asked;
    const sig=JSON.stringify([m.project,m.newest,m.timeline&&m.timeline.length&&m.timeline[0].title,m.question&&[m.question.time,m.question.state],m.checkpoint&&[m.checkpoint.title,m.checkpoint.updated]]);
    if(sig===ld.sig&&!fresh)return;
    if(sig!==ld.sig)ld.view=null;
    ld.sig=sig;ld.data=m;if(!ldCollapsed()){ld.seen=sig;try{localStorage.setItem('ld-seen',sig);}catch(e){}}
    renderLastDecision();
  }).catch(()=>{}).finally(()=>{ld.busy=false;});
}
document.getElementById('ld-bar')?.addEventListener('click',()=>{
    const c=!ldCollapsed();try{localStorage.setItem('ld-collapsed',c?'1':'0');}catch(e){}
    if(!c){ld.seen=ld.sig;try{localStorage.setItem('ld-seen',ld.sig);}catch(e){}}
    renderLastDecision();
});
setInterval(()=>{if(online&&session&&(session!==ld.session||Date.now()-ld.at>=5000))refreshLastDecision();},1000);
if(ld.el&&window.ResizeObserver){let ldHeight=-1;new ResizeObserver(([e])=>{const h=e.contentRect.height;if(h!==ldHeight){ldHeight=h;clearTimeout(timer);timer=setTimeout(fit,120);}}).observe(ld.el);}
async function connect(g){
  const info=await launchInfo;preferred=info.session;
  if(g===generation&&online)return;
  for(const pending of feedReplies.values()){clearTimeout(pending.timeout);pending.reject(new Error('backend restarted'));}
  feedReplies.clear();
  statusRequests.clear();
  pollRequests.clear();
  stopReattach();generation=g;online=true;pane=null;logStarted=false;comfyStarted=false;show();
  await send('hello');
  sendNotifyPrefs();
  pollMeter('limits',['claude','codex','gemini','gemini_plan','colab']).catch(()=>{});
  pollMeter('system',['system']).catch(()=>{});
  for(const id of shownFeeds()){const feed=feeds.get(id);if(feed)feed.onShow();}
  if(paneOn){tailClaim(true);return;}
  if(logAI&&logOpen){logStarted=true;send('tail',{ai:logAI,job:logJob||undefined}).catch(()=>{logStarted=false;});}
  if(feedShown('hunyuan'))send('tail',{ai:'Hunyuan3D'}).catch(()=>{});
  if(feedShown('runs')){const path=document.getElementById('runs').dataset.path;if(path)send('tailrun',{path}).catch(()=>{});}
}
// The one API for the mc_* modules (loaded by mc_boot.js after this script). Modules also listen on `document`
// for hx:frame {detail: frame}, hx:feed {detail: {id, action:'summon'|'fresh'|'busy'}} (id null: the terminal; read
// HX.feeds.get(id).fresh / .busy) and hx:conn {detail: HX.conn()} on every connection-line change.
let hxSessions=[],hxStatus=null;
window.HX={
  permissionRequest:feedRequest,generation:()=>generation,
  paneMode,showFeed,hideFeed,feedShown,feeds,terminalEl:document.getElementById('terminal'),terminalShown,tailOwner:()=>paneOn?feedSet.tailOwner():null,
  fit,fitLogs,send,feedRequest,open,session:()=>session,sessions:()=>hxSessions,statusBy,names,online:()=>online,
  forecast:()=>Date.now()-forecastAt>300000?{}:forecastMap,
  allowance:()=>{expireMeters(Date.now());return allowanceModel(claudeData,limitsData,Date.now()/1000,geminiData,geminiPlan,meterStore.get('colab'));},fleet:()=>{expireMeters(Date.now());return fleetRows(fleetSessions,Date.now()/1000);},
  colab:()=>{expireMeters(Date.now());return meterStore.get('colab');},
  colabRequest:()=>feedRequest('colab'),
  colabAct:(kind,job)=>feedRequest('colab'+kind,{job}),
  alerts:()=>alertList.slice(),alertCount:()=>alertCount(alertList),recordAlert,lastDecision:()=>ld.data,
  get commands(){return commandCatalog;},typeCommand,openSettings,setHelp,setLogs,openLog,
  tmuxWindows:()=>hxStatus,bootState,spendGuard:()=>spendBanner,
  logSources:()=>logSources.slice(),system:()=>hxSystem,git:()=>hxGit,
  conn:()=>connModel({online,session,name:names[session]||'',text:connMsg}),
  menu:()=>menuModel(commandCatalog,{type:typeCommand,terminal:()=>selectFeed(null),route:()=>{const v=window.HX&&window.HX.routeView;if(v&&typeof v.open==='function')v.open();},logs:()=>setLogs(logOpen),palette:openPalette,settings:openSettings}),
  logState:()=>({name:logAI,job:logJob,open:logOpen})};
window.HX.term=term;
// mc_boot.js is a deferred module, so its boot promise exists by DOMContentLoaded. mc_footer sets footRows on mount.
document.addEventListener('DOMContentLoaded',()=>{window.__mcBoot?.then(()=>{if(window.HX.footRows)fit();});});
// <status-gone>
const goneSessions = new Set();
function markSessionGone(name){if(name)goneSessions.add(name);}
function clearSessionGone(name){goneSessions.delete(name);}
function shouldPollStatus(name){return Boolean(name)&&!goneSessions.has(name);}
// </status-gone>
// <ui-view>
// 'ui' frame {type:'ui', view} -> actions. Layout views use the #layouts data-l names; route/colab close the other first, office closes both.
const UI_VIEW_LAYOUTS={terminal:'focus',ops:'ops',voice:'voice',night:'night'};
function uiFrameToActions(m){
  if(!m||typeof m!=='object'||m.type!=='ui'||typeof m.view!=='string')return [];
  const v=m.view;
  if(Object.prototype.hasOwnProperty.call(UI_VIEW_LAYOUTS,v))return [{kind:'layout',name:UI_VIEW_LAYOUTS[v]}];
  if(v==='route')return [{kind:'colab',op:'close'},{kind:'route',op:'open'}];
  if(v==='office')return [{kind:'colab',op:'close'},{kind:'route',op:'close'},{kind:'office',op:'open'}];
  if(v==='colab')return [{kind:'route',op:'close'},{kind:'colab',op:'open'}];
  return [];
}
function applyUiActions(actions,HX){
  if(!HX)return;
  for(const a of actions){
    if(a.kind==='layout'){const p=HX.panes;if(p&&typeof p.setLayout==='function')p.setLayout(a.name);}
    else{const v=a.kind==='route'?HX.routeView:a.kind==='office'?HX.officeView:a.kind==='colab'?HX.colabView:null;if(v&&typeof v[a.op]==='function')v[a.op]();}
  }
}
// </ui-view>
const statusRequests = new Map();
(async()=>{
  await listen('bridge-status',({payload:m})=>{
    if(m.online)connect(m.generation).catch(e=>show(String(e)));
    else{stopReattach();online=false;pane=null;logStarted=false;coreScene?.setSelected(false);voiceLoading?.then(v=>v?.stop());failMeters(['claude','codex','gemini','gemini_plan','colab','system','comfy','status']);show();}
  });
  await listen('backend-frame',({payload:m})=>{
    if(m.generation===generation){
      const waiter=pasteWaiters.get(m.id);
      if(waiter&&['pasteack','pasted','error'].includes(m.type)){
        clearTimeout(waiter.timer);pasteWaiters.delete(m.id);
        if(m.type==='error')waiter.reject(new Error(m.message));else waiter.resolve(m);
      }
      if(m.type==='pasted')show('pasted '+m.path.split('/').pop());
    }

    if(m.generation!==generation)return;
    if(m.type==='reload'){location.reload();return;}
    if(m.type==='ui'){applyUiActions(uiFrameToActions(m),window.HX);return;}
    if(m.type==='restart'){stopReattach();online=false;pane=null;coreScene?.setSelected(false);voiceLoading?.then(v=>v?.stop());failMeters(['claude','codex','gemini','gemini_plan','colab','system','comfy','status']);show('backend restarting');return;}
    if(m.type==='updating'){if(m.active)bootState('Updating console');else if(booted)bootState(null);return;}
    receiveFeed(m);
    if(m.type==='voice_ready'&&voiceWanted)voiceLoading?.then(v=>{if(voiceWanted)v?.start(m.port,m.token);});
    if(m.type==='voice_error'&&voiceWanted)voiceLoading?.then(v=>v?.fail(m.message));
    if(m.type==='core_graph'||m.type==='core_activity')coreScene?.receive(m);
    if(m.type==='inventory'){
      if(m.id!=null)pollRequests.delete(m.id);
      inventorySessions=new Set(m.sessions.map(s=>s.session));
      if(session&&!inventorySessions.has(session))stopReattach();
      enableComfy(m.comfy);initB2Feeds();
      applyHarnessVersion(m.harness_version);
      const freshSessions=meterStore.receive('status',m.sessions,Date.now());
      for(const s of freshSessions){clearSessionGone(s.session);names[s.session]=s.name;paths[s.session]=s.path||'';statusBy[s.session]=s.status;}
      teleUsage();teleProject();renderFleet(freshSessions);
      {const active=[];for(const s of m.sessions)if(s.attention){const key='attn:'+s.session+':'+s.attention;active.push(key);recordAlert({key,text:`${s.name}: ${s.attention==='permission'?'waiting for permission':'waiting for input'}`,kind:s.attention,cond:true,session:s.session});}pruneAlerts(active,'attn:');}
      if(!booted){booted=true;bootState(null);}
      // Owner 2026-11-23: focus moved to another session after a harness update or restart. The owner's own pick is kept
      // in localStorage (a web reload clears `session`), and while that session is missing from the inventory (its
      // Claude Code restarting) focus waits up to PICK_GRACE_MS for it instead of jumping to another session.
      const picked=m.sessions.find(s=>s.session===session)||m.sessions.find(s=>s.session===ownerPick.session)||m.sessions.find(s=>ownerPick.name&&s.name===ownerPick.name);
      if(picked)pickMissingSince=0;else if(ownerPick.session&&!pickMissingSince)pickMissingSince=Date.now();
      const waiting=!picked&&ownerPick.session&&Date.now()-pickMissingSince<PICK_GRACE_MS;
      const chosen=waiting?null:picked||m.sessions.find(s=>s.name===preferred)||m.sessions[0];
      if(chosen&&((!pane&&!reattaching)||chosen.session!==session))open(chosen.session,true,pane?'inventory':'nopane');
    }else if(m.type==='changed'&&m.session===session&&!reattaching&&!opening){
      clearTimeout(changeTimer);changeTimer=setTimeout(()=>{if(online)openSession('changed').catch(e=>show(String(e)));},200);
    }else if(m.type==='limits'){
      if(m.id!=null)pollRequests.delete(m.id);
      const nowMs=Date.now();
      limitsData=meterStore.receive('codex',m.codex||null,nowMs);
      claudeData=meterStore.receive('claude',m.claude||null,nowMs);
      geminiData=meterStore.receive('gemini',m.gemini||null,nowMs);
      geminiPlan=meterStore.receive('gemini_plan',m.gemini_plan||null,nowMs);
      meterStore.receive('colab',m.colab,nowMs);
      forecastMap=m.forecast&&typeof m.forecast==='object'?m.forecast:{};forecastAt=nowMs;
      renderLimits();renderClaude();
    }else if(m.type==='git'){renderGit(m);
    }else if(m.type==='system'){if(m.id!=null)pollRequests.delete(m.id);renderSystem(meterStore.receive('system',m,Date.now()));
    }else if(m.type==='comfy'){if(m.id!=null)pollRequests.delete(m.id);if(m.available!==false)renderComfy(meterStore.receive('comfy',m,Date.now()));
    }else if(m.type==='tail'){if(m.ai===logAI&&logOpen){ensureLogTerm();if(m.reset)logTerm.reset();logTerm.write(bytes(m.data));}
    }else if(m.type==='error'){
      const failedMeters=pollRequests.get(m.id);
      if(failedMeters){pollRequests.delete(m.id);failMeters(failedMeters);}
      const statusSess=statusRequests.get(m.id);
      statusRequests.delete(m.id);
      if(statusSess!==undefined&&m.message==='tmux command failed: display-message'){
        const target=statusSess||session;
        const alreadyGone=goneSessions.has(target);
        markSessionGone(target);
        if(!alreadyGone)show(m.message);
      }else{
        show(m.message);
      }
    }
    else if(m.type==='offline'&&m.session===session){pane=null;clearTimeout(changeTimer);if(online&&inventorySessions.has(session))retryAttach();else show('offline · '+(names[session]||session));}
    else if(m.type==='paused'){
      resumeGate.paused(m.session,m.pane,m.session===session&&m.pane===pane,cb=>term.write('',cb));
    }else if(m.session===session&&m.type==='snapshot'){
      stopReattach();pane=m.pane;opening=false;clearTimeout(openTimer);
      // Synchronized output (DEC 2026) holds the renderer from the reset (ESC c) to the cursor move, so the switch
      // is one frame: no blank screen, no scrollback scrolling in, no frame at the old size.
      const prefix=new TextEncoder().encode('\x1bc\x1b[?2026h');
      const data=bytes(m.data),suffix=new TextEncoder().encode(`\x1b[${m.y+1};${m.x+1}H\x1b[?2026l`);
      const frame=new Uint8Array(prefix.length+data.length+suffix.length);
      frame.set(prefix);frame.set(data,prefix.length);frame.set(suffix,prefix.length+data.length);
      term.resize(m.cols,m.rows);
      term.write(frame,()=>{if(m.generation!==generation||m.session!==session||m.pane!==pane)return;fit();show();});
    }else if(m.type==='output'){
      const ack=()=>{if(m.generation===generation)send('ack',{session:m.session,pane:m.pane,output:m.id}).catch(()=>{});};
      if(m.session===session&&m.pane===pane)term.write(bytes(m.data),ack);
      else ack();
    }else if(m.type==='status'){
      statusRequests.delete(m.id);
      applyHarnessVersion(m.harness_version);
      if(m.gone===true){markSessionGone(m.session);if(m.session===session)hxStatus=null;return;}
      if(m.session===session)hxStatus=m;
    }
    if(!palette.hidden&&['inventory','snapshot','offline'].includes(m.type))renderPalette();
    if(m.type==='inventory')hxSessions=m.sessions;
    document.dispatchEvent(new CustomEvent('hx:frame',{detail:m}));
  });
  const info=await launchInfo;preferred=info.session;
  if(info.generation!==null)await connect(info.generation);
  setInterval(()=>{expireMeters(Date.now());if(online){pollMeter('inventory',['status']).catch(()=>{});pollMeter('system',['system']).catch(()=>{});}},5000);
  setInterval(()=>{expireMeters(Date.now());if(online)pollMeter('limits',['claude','codex','gemini','gemini_plan','colab']).catch(()=>{});},60000);
  setInterval(()=>{if(online&&shouldPollStatus(session)){const id=++request,target=session;statusRequests.set(id,target);if(statusRequests.size>64)statusRequests.delete(statusRequests.keys().next().value);send('status',{id}).catch(()=>statusRequests.delete(id));}},2000);
})().catch(e=>show(String(e)));


// Shared focus guard for the palette, settings and existing scrollback search.
function overlayFocus(target){
  return !!document.querySelector('.overlay:not([hidden])') ||
    [target,document.activeElement].some(el=>el instanceof Element&&el.closest('.overlay,.console-overlay'));
}
const palette=document.getElementById('palette'), settings=document.getElementById('settings');
const paletteFilter=document.getElementById('palette-filter'), paletteList=document.getElementById('palette-list');
const notifyKinds=['waiting','permission','review','spend','run'];
function storedList(key){try{const value=JSON.parse(localStorage.getItem(key));return Array.isArray(value)?value.filter(v=>typeof v==='string'):[];}catch(e){return [];}}
function storeList(key,value){try{localStorage.setItem(key,JSON.stringify(value));}catch(e){}}
let hiddenSections=storedList('sections-hidden'), notifyOff=storedList('notify-off').filter(k=>notifyKinds.includes(k));
const sideSections=Array.from(document.querySelectorAll('#side-body h2')).map(h=>({name:Array.from(h.childNodes).filter(n=>n.nodeType===Node.TEXT_NODE).map(n=>n.textContent).join('').trim(),section:h.closest('section')}));
function applySections(){for(const {name,section} of sideSections)section.hidden=hiddenSections.includes(name);refreshGit();}
applySections();
function sendNotifyPrefs(){if(online)send('notifyprefs',{off:notifyOff}).catch(e=>show(String(e)));}
function closeOverlays(){palette.hidden=true;settings.hidden=true;if(typeof helpEl!=='undefined')helpEl.hidden=true;term.focus();}
function checkbox(parent,label,checked,change){const row=document.createElement('label'),input=document.createElement('input');input.type='checkbox';input.checked=checked;input.onchange=()=>change(input.checked);row.append(input,document.createTextNode(' '+label));parent.appendChild(row);}
function openSettings(){
  closeSearch(false);palette.hidden=true;settings.hidden=false;
  const font=document.getElementById('settings-font');font.value=term.options.fontSize;font.disabled=!names[session];
  font.onchange=()=>{const value=Number(font.value);if(Number.isInteger(value)&&value>=8&&value<=32)zoom(value);else font.value=term.options.fontSize;};
  for(const id of ['settings-sections','settings-notify']){const box=document.getElementById(id);while(box.children.length>1)box.lastChild.remove();}
  for(const {name} of sideSections)checkbox(document.getElementById('settings-sections'),name,!hiddenSections.includes(name),on=>{hiddenSections=hiddenSections.filter(n=>n!==name);if(!on)hiddenSections.push(name);storeList('sections-hidden',hiddenSections);applySections();});
  for(const kind of notifyKinds)checkbox(document.getElementById('settings-notify'),kind,!notifyOff.includes(kind),on=>{notifyOff=notifyOff.filter(k=>k!==kind);if(!on)notifyOff.push(kind);storeList('notify-off',notifyOff);sendNotifyPrefs();});
  (font.disabled?document.getElementById('settings-close'):font).focus();
}
document.getElementById('settings-close').onclick=closeOverlays;
const commandCatalog=['./hx status','./hx codex status','./hx codex list','./hx spend status','./hx mode','./hx compact','./hx verify','./hx updates','./hg help','./hg test','./hg level'];
let paletteRows=[],paletteIndex=0;
function targetLabel(){return pane&&online?`types into ${names[session]||session} pane ${pane}, no Enter`:'No active pane';}
function renderPalette(){
  const entries=[];
  for(const s of hxSessions)entries.push({label:'Session: '+s.name,pick:()=>open(s.session)});
  for(const feed of feeds.values())entries.push({label:'Feed: '+feed.label,pick:()=>selectFeed(feed.id)});
  entries.push({label:'Toggle log pane',pick:()=>setLogs(logOpen)},{label:'Settings...',pick:openSettings});
  for(const command of commandCatalog)entries.push({label:command+(command.startsWith('./hg')?' (project)':''),command,disabled:!pane||!online,pick:()=>typeCommand(command)});
  paletteRows=entries.filter(row=>row.label.toLowerCase().includes(paletteFilter.value.toLowerCase()));
  paletteIndex=Math.max(0,Math.min(paletteIndex,paletteRows.length-1));paletteList.replaceChildren();
  paletteRows.forEach((row,i)=>{const b=document.createElement('button');b.type='button';b.disabled=!!row.disabled;b.textContent=row.label;b.classList.toggle('active',i===paletteIndex);b.setAttribute('role','option');b.setAttribute('aria-selected',String(i===paletteIndex));if(row.command){const hint=document.createElement('small');hint.textContent=targetLabel();b.appendChild(hint);}b.onclick=()=>pickPalette(i);paletteList.appendChild(b);});
  document.getElementById('palette-target').textContent=targetLabel();
}
function pickPalette(i){const row=paletteRows[i];if(!row||row.disabled)return;closeOverlays();row.pick();}
function openPalette(){closeSearch(false);settings.hidden=true;palette.hidden=false;paletteFilter.value='';paletteIndex=0;renderPalette();paletteFilter.focus();}
paletteFilter.oninput=()=>{paletteIndex=0;renderPalette();};
window.addEventListener('keydown',e=>{
  if(e.ctrlKey&&!e.altKey&&((e.shiftKey&&e.key.toLowerCase()==='p')||e.key===',')){
    e.preventDefault();e.stopImmediatePropagation();if(e.key===',')openSettings();else openPalette();return;
  }
  const overlay=!palette.hidden?palette:!settings.hidden?settings:null;if(!overlay)return;
  e.stopImmediatePropagation();
  if(e.key==='Escape'){e.preventDefault();closeOverlays();}
  else if(overlay===palette&&['ArrowDown','ArrowUp','Enter'].includes(e.key)){
    e.preventDefault();if(e.key==='Enter')pickPalette(paletteIndex);else{paletteIndex=(paletteIndex+(e.key==='ArrowDown'?1:-1)+paletteRows.length)%Math.max(1,paletteRows.length);renderPalette();paletteList.children[paletteIndex]?.scrollIntoView({block:'nearest'});}
  }else if(e.key==='Tab'){
    const items=Array.from(overlay.querySelectorAll('input:not(:disabled),button:not(:disabled)'));const i=items.indexOf(document.activeElement);e.preventDefault();items[(i+(e.shiftKey?-1:1)+items.length)%items.length]?.focus();
  }
},true);

function typeCommand(command){if(!pane||!online){show('No active pane');return;}const data=btoa(String.fromCharCode(...new TextEncoder().encode(command)));send('input',{data}).catch(e=>show(String(e)));}
// Jarvis HUD usage numbers (the header gauges read HX.allowance()).
function teleUsage(){
  const st=statusBy[session];
  const groups=[];
  const claudeShort=n=>/session/i.test(n)?'5h':/^this week$/i.test(n)?'wk':n.replace(/\s*only$/i,'')+' wk';
  const cw=((claudeData&&claudeData.windows)||[]).filter(w=>w.used_percent!=null);
  if(cw.length)groups.push(['Claude',cw.map(w=>[claudeShort(w.name),w.used_percent])]);
  const now=Date.now()/1000,xw=limitsData?[limitsData.primary,limitsData.secondary].filter(Boolean):[];
  if(xw.length)groups.push(['Codex',xw.map(w=>[w.window_minutes===300?'5h':w.window_minutes===10080?'wk':windowName(w.window_minutes),Number.isFinite(w.resets_at)&&w.resets_at<=now?0:(typeof w.used_percent==='number'&&Number.isFinite(w.used_percent)?Math.round(w.used_percent):null)])]);
  teleCore({ctx:st?{tokens:st.tokens,zone:st.zone,model:st.model,cap:(fleetSessions.find(x=>x.session===session)||{}).ceiling||CTX_CEILING}:null,
    usage:groups.flatMap(([label,items])=>items.map(([name,pct])=>[`${label==='Claude'?'CL':'CX'} ${name.toUpperCase()}`,pct]))});
}
teleUsage();
