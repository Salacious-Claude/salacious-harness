// mc_panes: pane-specific behaviour on top of the generic panes of mc_layout.
// Pure logic as named exports; all DOM work happens inside mount(HX). No static imports, no DOM at top level.
// Feed sections are adopted by mc_layout and never moved here; alerts, logs and the checkpoint timeline borrow
// their host nodes from #hx-hosts and return them when their pane leaves the workspace.

export const TAIL_IDS=Object.freeze(['hunyuan','runs','logs']);
const TITLES=Object.freeze({compose:'Composer',terminal:'Terminal',core:'Jarvis',comfy:'ComfyUI',review:'Review',llm:'LLM',hunyuan:'Hunyuan',
  codexdiff:'Codex diff',codexqueue:'Codex queue',jobqueue:'Queue',agenttree:'Agents',runs:'Runs',alerts:'Alerts',branches:'Branches',logs:'Logs',scout:'Proposer',cptimeline:'Checkpoints'});

// Ownership map for every KNOWN_PANES id: 'feed' (adopted by mc_layout) or its host element id.
export const PANE_SPECS=Object.freeze({
  compose:Object.freeze({owner:'mc_compose',source:'module'}),
  terminal:Object.freeze({owner:'mc_layout',source:'terminal',host:'terminal'}),
  core:Object.freeze({owner:'mc_layout',source:'feed'}),
  comfy:Object.freeze({owner:'mc_layout',source:'feed'}),
  review:Object.freeze({owner:'mc_review',source:'module'}),
  llm:Object.freeze({owner:'mc_layout',source:'feed'}),
  hunyuan:Object.freeze({owner:'mc_layout',source:'feed'}),
  codexdiff:Object.freeze({owner:'mc_layout',source:'feed'}),
  codexqueue:Object.freeze({owner:'mc_layout',source:'feed'}),
  jobqueue:Object.freeze({owner:'mc_layout',source:'feed'}),
  agenttree:Object.freeze({owner:'mc_layout',source:'feed'}),
  runs:Object.freeze({owner:'mc_layout',source:'feed'}),
  alerts:Object.freeze({owner:'mc_panes',source:'alert-list',host:'alert-list',header:Object.freeze(['alerts-count','alerts-clear'])}),
  scout:Object.freeze({owner:'mc_layout',source:'feed'}),
  branches:Object.freeze({owner:'mc_layout',source:'feed'}),
  logs:Object.freeze({owner:'mc_panes',source:'logterm',host:'logterm'}),
  cptimeline:Object.freeze({owner:'mc_panes',source:'ld-body',host:'ld-body',borrow:'nodes'}),
});

const fin=(v,d=0)=>Number.isFinite(v)?v:d;

export function paneSpec(id){
  if(typeof id!=='string'||!id)return null;
  return Object.prototype.hasOwnProperty.call(PANE_SPECS,id)?PANE_SPECS[id]:null;
}

export function paneTitle(id){
  if(typeof id!=='string'||!id)return '';
  if(Object.prototype.hasOwnProperty.call(TITLES,id))return TITLES[id];
  return id[0].toUpperCase()+id.slice(1);
}

// Logs pane title from HX.logState() ({name, job, open}).
export function logPaneTitle(state){
  const name=state&&typeof state.name==='string'?state.name.trim():'';
  if(!name)return paneTitle('logs');
  const job=state&&typeof state.job==='string'?state.job.trim():'';
  return paneTitle('logs')+' · '+name+(job?' · '+job:'');
}

// Unique keys in input order: a repeated base key gets `~2`, `~3`, ...
function uniqueKeys(bases){
  const used=new Set(),count=new Map(),out=[];
  for(const b of bases){
    let k=b,n=count.get(b)||1;
    while(used.has(k)){n++;k=b+'~'+n;}
    count.set(b,n);used.add(k);out.push(k);
  }
  return out;
}

// Stable FLIP key per kanban card. `columns` is an object {col:[cards]} or a list of card lists (or of
// [colName,cards] pairs). A card is an id string or an object with `id`. Keys follow the card id, not the
// column, so a card that changes column keeps its key; a card without id is keyed by column and position.
export function cardKeys(columns){
  const cols=columns==null?[]:Array.isArray(columns)
    ?columns.map((c,i)=>Array.isArray(c)&&c.length===2&&typeof c[0]==='string'&&Array.isArray(c[1])?[c[0],c[1]]:[String(i),c])
    :Object.entries(columns);
  const bases=[];
  for(const [name,cards] of cols){
    (Array.isArray(cards)?cards:[]).forEach((card,i)=>{
      const id=typeof card==='string'||typeof card==='number'?String(card):card&&card.id!=null?String(card.id):'';
      bases.push(id?'card:'+id:'pos:'+name+':'+i);
    });
  }
  return uniqueKeys(bases);
}

// The tail pane that should own the shared tail: the last focused one while it is shown, else the last
// shown tail pane. Ids that are not tail panes are ignored.
export function tailOwner(shownIds,lastFocused){
  const shown=(Array.isArray(shownIds)?shownIds:[]).filter(id=>TAIL_IDS.includes(id));
  if(lastFocused&&shown.includes(lastFocused))return lastFocused;
  return shown.length?shown[shown.length-1]:null;
}

// Per-source recent-tail ring buffer: keeps the last `max` lines of each tail source so a pane that does not own
// the shared tail can still show recent output. Pure; text only.
export function createTailRing(max=12){
  const rings=new Map();
  const cap=Math.max(1,Math.floor(Number(max))||12);
  return {
    push(id,text,reset=false){
      if(!id)return;
      let r=reset||!rings.has(id)?[]:rings.get(id);
      const parts=String(text==null?'':text).replace(/\x1b\[[0-9;]*[A-Za-z]/g,'').replace(/\r/g,'').split('\n');
      if(r.length&&parts.length)r[r.length-1]+=parts.shift();
      for(const l of parts)r.push(l);
      while(r.length>cap+1)r.shift();
      rings.set(id,r);
    },
    lines(id){return (rings.get(id)||[]).filter((l,i,a)=>l!==''||i<a.length-1).slice(-cap);},
    clear(id){if(id)rings.delete(id);else rings.clear();}
  };
}

// Which pane a backend frame belongs to (for the title live dot); null when none.
export function frameTarget(frame,owner=null){
  const t=frame&&frame.type;
  if(t==='output'||t==='snapshot')return 'terminal';
  if(t==='comfy')return 'comfy';
  if(t==='core_graph'||t==='core_activity')return 'core';
  if(t==='tail'){
    if(frame.ai==='Hunyuan3D')return 'hunyuan';
    return owner==='runs'||owner==='logs'?owner:'logs';
  }
  return null;
}

function agentId(a,i){
  if(typeof a==='string'&&a)return a;
  if(a&&a.id!=null&&a.id!=='')return String(a.id);
  if(a&&a.label)return String(a.label);
  return 'agent'+i;
}
function conductorIndex(list){
  if(!list.length)return -1;
  let i=list.findIndex(a=>a&&typeof a==='object'&&a.conductor===true);
  if(i<0)i=list.findIndex((a,k)=>agentId(a,k)==='main'||(a&&a.label==='main'));
  if(i<0){let best=Infinity;list.forEach((a,k)=>{const d=fin(a&&a.depth,0);if(d<best){best=d;i=k;}});}
  return i<0?0:i;
}

// Orbit layout: the conductor sits at the centre, every other agent on one ring that turns slowly with t (ms).
// Deterministic: equal input gives equal output. Every coordinate is finite, even for bad sizes or time.
export function orbitPositions(agents,w,h,t=0){
  const list=Array.isArray(agents)?agents:[];
  if(!list.length)return [];
  const W=Math.max(0,fin(w)),H=Math.max(0,fin(h)),T=fin(t);
  const cx=W/2,cy=H/2,min=Math.min(W,H);
  const R=Math.max(0,min/2-Math.min(34,min/4));
  const ci=conductorIndex(list);
  const ids=uniqueKeys(list.map(agentId));
  const others=list.map((a,i)=>i).filter(i=>i!==ci),n=others.length;
  const spin=(T*0.00004)%(Math.PI*2);
  const out=new Array(list.length);
  out[ci]={id:ids[ci],x:cx,y:cy,r:10,conductor:true,active:!!(list[ci]&&list[ci].active)};
  others.forEach((i,k)=>{
    const a=-Math.PI/2+(Math.PI*2*k)/n+spin;
    out[i]={id:ids[i],x:cx+R*Math.cos(a),y:cy+R*Math.sin(a),r:list[i]&&list[i].active?7:5.5,conductor:false,active:!!(list[i]&&list[i].active)};
  });
  return out;
}

// Links for the orbit: each agent to its parent (by id) when present, else to the conductor.
export function orbitLinks(agents){
  const list=Array.isArray(agents)?agents:[];
  if(list.length<2)return [];
  const ci=conductorIndex(list),ids=uniqueKeys(list.map(agentId)),index=new Map(ids.map((id,i)=>[id,i]));
  const out=[];
  list.forEach((a,i)=>{
    if(i===ci)return;
    const p=a&&a.parent!=null&&index.has(String(a.parent))?index.get(String(a.parent)):ci;
    out.push({from:p===i?ci:p,to:i,active:!!(a&&a.active)});
  });
  return out;
}

// Rows of the rendered agent tree ({label,depth,active,tool}) to agents with parents by depth.
export function treeAgents(rows){
  const list=Array.isArray(rows)?rows:[];
  const ids=uniqueKeys(list.map((r,i)=>r&&r.label?String(r.label):'agent'+i));
  const stack=[],out=[];
  list.forEach((r,i)=>{
    const depth=Math.max(0,Math.floor(fin(r&&r.depth,0)));
    while(stack.length&&stack[stack.length-1].depth>=depth)stack.pop();
    const parent=stack.length?stack[stack.length-1].id:null;
    out.push({id:ids[i],label:r&&r.label?String(r.label):ids[i],depth,active:!!(r&&r.active),tool:r&&r.tool?String(r.tool):'',parent,row:i});
    stack.push({id:ids[i],depth});
  });
  return out;
}

export function mount(HX){
  if(typeof document==='undefined'||typeof window==='undefined')return null;
  const hx=HX&&typeof HX==='object'?HX:null;
  if(!hx||!hx.panes||typeof hx.panes.register!=='function')return null;
  if(hx.panes.__mcPanes)return hx.panes.__mcPanes;
  const doc=document,win=window,panes=hx.panes;
  const call=(fn,...a)=>{try{return typeof fn==='function'?fn(...a):undefined;}catch(e){console.warn('[mc_panes]',e);}};
  const reduced=()=>!!(hx.fx&&typeof hx.fx.reduced==='function'?hx.fx.reduced():
    typeof win.matchMedia==='function'&&win.matchMedia('(prefers-reduced-motion: reduce)').matches);
  const make=(tag,cls,text)=>{const n=doc.createElement(tag);if(cls)n.className=cls;if(text!=null)n.textContent=text;return n;};
  const paneOf=id=>call(panes.get,id)||null;
  const isShown=id=>{const p=paneOf(id);return !!(p&&p.shown);};
  const FLIP_MS=320;

  // Borrow: move an existing element into a pane host and put it back where it was.
  function borrow(el){
    const marker=doc.createComment('mc-panes');
    let home=false;
    return {
      el,
      into(host){
        if(!el||!host)return;
        if(!home&&el.parentNode){el.parentNode.insertBefore(marker,el);home=true;}
        if(el.parentNode!==host)host.appendChild(el);
      },
      back(){if(el&&home&&marker.parentNode&&el.parentNode!==marker.parentNode)marker.parentNode.insertBefore(el,marker);},
    };
  }
  // A pane that was already shown before this module registered it (logs) gets one onShow now;
  // a newly registered placed pane already got it from the layout's sync.
  function registerHosted(id,host,{onShow,onHide}){
    let fired=false;
    const got=call(panes.register,{id,title:paneTitle(id),el:host,onShow:()=>{fired=true;onShow();},onHide});
    if(got&&got.shown&&!fired)call(onShow);
    return got;
  }

  // (1) Jarvis: #core moves whole with the core feed pane (mc_layout adopts it). Its own ResizeObserver
  // handles size; a window resize after FLIP lets the scene and the voice bar settle.
  let coreTimer=0;
  function afterLayout(){
    if(!isShown('core'))return;
    clearTimeout(coreTimer);
    coreTimer=setTimeout(()=>{try{win.dispatchEvent(new Event('resize'));}catch(e){}},reduced()?0:FLIP_MS);
  }

  // (2a) Alerts: #alert-list in body; #alerts-count and #alerts-clear borrowed into the pane header.
  const alertListEl=doc.getElementById('alert-list');
  if(alertListEl){
    const host=make('div','mc-host mc-host-alerts');
    const bList=borrow(alertListEl);
    const countEl=doc.getElementById('alerts-count');
    const clearEl=doc.getElementById('alerts-clear');
    const bCount=countEl?borrow(countEl):null;
    const bClear=clearEl?borrow(clearEl):null;
    const tools=make('span','mc-pane-head-tools');
    const mountTools=()=>{
      const p=paneOf('alerts');
      const head=p&&p.pane&&p.pane.querySelector('h3');
      if(!head)return;
      if(tools.parentNode!==head)head.insertBefore(tools,head.querySelector('.act')||null);
      if(bCount)bCount.into(tools);
      if(bClear)bClear.into(tools);
    };
    registerHosted('alerts',host,{
      onShow:()=>{bList.into(host);mountTools();},
      onHide:()=>{if(bCount)bCount.back();if(bClear)bClear.back();if(tools.parentNode)tools.remove();bList.back();},
    });
  }

  // (2b) Checkpoint timeline: the timeline nodes of #ld-body move into the pane while it is shown.
  const ldBody=doc.getElementById('ld-body');
  if(ldBody){
    const host=make('div','mc-host mc-host-cptimeline');
    const empty=make('div','mc-pane-note');
    const msg=make('p',null,'No checkpoint timeline yet.');
    const pick=make('button','mini','Show timeline');pick.type='button';
    empty.append(msg,pick);host.appendChild(empty);
    let moved=[],autoTried=false;
    const timelineButton=()=>[...ldBody.querySelectorAll('.ld-views button')].find(x=>/timeline/i.test(x.textContent||''));
    const refreshEmpty=()=>{
      const has=moved.some(n=>n.parentNode===host);
      empty.hidden=has;
      const btn=timelineButton();pick.hidden=!btn;
      msg.textContent=btn?'The decision strip shows another view.':'No checkpoint timeline yet.';
    };
    pick.addEventListener('click',()=>{const btn=timelineButton();if(btn)btn.click();});
    const take=()=>{
      if(!isShown('cptimeline'))return;
      const parts=[...ldBody.children].filter(n=>n.classList&&(n.classList.contains('cp-since')||n.classList.contains('cp-list')));
      if(parts.length){for(const n of moved)if(n.parentNode===host)n.remove();moved=parts;host.append(...parts);}
      else if(!autoTried){
        // Night Watch fix: showing this pane switches the decision strip to Timeline once per show.
        const btn=timelineButton();
        if(btn){autoTried=true;btn.click();}
      }
      refreshEmpty();
    };
    if(typeof MutationObserver==='function')new MutationObserver(take).observe(ldBody,{childList:true});
    registerHosted('cptimeline',host,{
      onShow:()=>take(),
      onHide:()=>{
        const live=moved.filter(n=>n.parentNode===host);
        if(live.length&&!ldBody.querySelector('.cp-list'))ldBody.append(...live);
        moved=[];autoTried=false;refreshEmpty();
      },
    });
    refreshEmpty();
  }

  // (2c) Logs: #logterm lives in the pane while it is shown; title shows source/job from HX.logState().
  const logTermEl=doc.getElementById('logterm');
  let logsHost=null;
  function updateLogsTitle(){
    const p=paneOf('logs');
    if(!p||!p.pane)return;
    const title=logPaneTitle(call(hx.logState));
    const label=p.pane.querySelector('.pane-title');
    if(label&&label.textContent!==title)label.textContent=title;
    p.pane.setAttribute('aria-label',title);
  }
  function openCurrentLog(){
    const st=call(hx.logState);
    if(st&&st.name){call(hx.openLog,st.name,st.job||null);return;}
    const srcs=call(hx.logSources);
    const first=Array.isArray(srcs)?srcs.find(s=>s&&s.log):null;
    if(first)call(hx.openLog,first.name);
    else call(hx.setLogs,false);
  }
  if(logTermEl){
    logsHost=make('div','mc-host mc-host-logs');
    const b=borrow(logTermEl);
    let fitTimer=0;
    const fitLogs=(ms=0)=>{clearTimeout(fitTimer);fitTimer=setTimeout(()=>call(hx.fitLogs),ms);};
    registerHosted('logs',logsHost,{
      onShow:()=>{
        b.into(logsHost);
        openCurrentLog();
        updateLogsTitle();
        call(hx.fitLogs);
        fitLogs(reduced()?0:FLIP_MS);
      },
      onHide:()=>{
        call(hx.setLogs,true);
        b.back();
        updateLogsTitle();
      },
    });
    if(typeof win.ResizeObserver==='function')new win.ResizeObserver(()=>{if(isShown('logs'))fitLogs(60);}).observe(logsHost);
    doc.addEventListener('hx:layout',()=>{if(isShown('logs')){updateLogsTitle();fitLogs(reduced()?0:FLIP_MS);}});
    updateLogsTitle();
  }

  // (3) Codex queue: FLIP the kanban cards after each render, measured relative to the feed body.
  const queue={body:null,rects:new Map(),timer:0};
  function queueCards(){
    const body=queue.body;if(!body)return new Map();
    const cols=[...body.querySelectorAll('.kan-col')];
    const lists=cols.length?cols.map(c=>[...c.querySelectorAll('.kan-card')]):[[...body.querySelectorAll('.kan-card')]];
    const keys=cardKeys(lists.map(l=>l.map(c=>c.dataset.id||'')));
    const flat=lists.flat(),out=new Map();
    flat.forEach((el,i)=>out.set(keys[i],el));
    return out;
  }
  function measureQueue(cards=queueCards()){
    const out=new Map(),body=queue.body;if(!body)return out;
    const b=body.getBoundingClientRect();
    for(const [k,el] of cards){
      const r=el.getBoundingClientRect();
      if(!r.width&&!r.height)continue;
      out.set(k,{el,x:r.left-b.left+body.scrollLeft,y:r.top-b.top+body.scrollTop,w:r.width,h:r.height});
    }
    return out;
  }
  function onQueueMutation(){
    const cards=queueCards(),now=measureQueue(cards),prev=queue.rects;
    queue.rects=now;
    if(!isShown('codexqueue')||reduced()||!prev.size||!hx.fx||typeof hx.fx.flip!=='function')return;
    const moved=[];
    for(const [k,r] of now){
      const p=prev.get(k);
      if(!p){r.el.classList.add('mc-card-in');setTimeout(()=>r.el.classList.remove('mc-card-in'),600);continue;}
      const dx=p.x-r.x,dy=p.y-r.y;
      if(Math.abs(dx)<1&&Math.abs(dy)<1)continue;
      r.el.style.transform=`translate(${dx}px,${dy}px)`;moved.push(r.el);
    }
    if(!moved.length)return;
    try{hx.fx.flip(moved,()=>{for(const el of moved)el.style.transform='';});}
    catch(e){for(const el of moved)el.style.transform='';}
  }
  function attachQueue(){
    if(queue.body)return;
    const body=doc.querySelector('#codexqueue .feed-body');if(!body)return;
    queue.body=body;queue.rects=measureQueue();
    if(typeof MutationObserver==='function')new MutationObserver(onQueueMutation).observe(body,{childList:true,subtree:true});
    const recache=()=>{clearTimeout(queue.timer);queue.timer=setTimeout(()=>{queue.rects=measureQueue();},reduced()?0:FLIP_MS);};
    if(typeof win.ResizeObserver==='function')new win.ResizeObserver(recache).observe(body);
    doc.addEventListener('hx:layout',recache);
  }

  // (4) Agents: an orbit canvas over the agenttree pane, fed from the rendered tree rows.
  const orbit={attached:false,mode:'orbit',agents:[],rows:[],wrap:null,canvas:null,toggle:null,unsub:null,w:0,h:0,colors:null,pos:[]};
  function readRows(){
    const body=doc.querySelector('#agenttree .feed-body');if(!body)return [];
    return [...body.querySelectorAll('.tree-row')].map(el=>{
      const m=/(?:^|\s)depth(\d+)/.exec(el.className||'');
      const b=el.querySelector('b'),tool=el.querySelector('.tree-tool');
      return {el,label:b?b.textContent:'',depth:m?Number(m[1]):0,active:el.classList.contains('active'),tool:tool?tool.textContent:''};
    });
  }
  function colors(){
    const alert=!!(doc.body&&doc.body.classList&&doc.body.classList.contains('alert'));
    if(orbit.colors&&orbit.colors.alert===alert)return orbit.colors;
    const cs=win.getComputedStyle?win.getComputedStyle(doc.body||doc.documentElement):null;
    const v=(n,d)=>{const x=cs&&cs.getPropertyValue(n).trim();return x||d;};
    orbit.colors={alert,accent:v('--accent','#5ee7ff'),ok:v('--lime','#7dffa8'),idle:v('--faint','#4a5675'),fg:v('--ink','#e8eefc')};
    return orbit.colors;
  }
  function draw(t){
    const c=orbit.canvas;if(!c||orbit.mode!=='orbit')return;
    const ctx=c.getContext&&c.getContext('2d');if(!ctx)return;
    const dpr=fin(win.devicePixelRatio,1)||1,w=orbit.w,h=orbit.h;
    ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,w,h);
    if(!orbit.agents.length){orbit.pos=[];return;}
    const col=colors(),pos=orbitPositions(orbit.agents,w,h,reduced()?0:t);orbit.pos=pos;
    const links=orbitLinks(orbit.agents);
    ctx.lineWidth=1;
    for(const l of links){
      const a=pos[l.from],b=pos[l.to];if(!a||!b)continue;
      ctx.strokeStyle=l.active?col.accent:col.idle;ctx.globalAlpha=l.active?0.55:0.3;
      ctx.beginPath();ctx.moveTo(a.x,a.y);ctx.lineTo(b.x,b.y);ctx.stroke();
    }
    ctx.globalAlpha=1;
    if(!reduced()){
      ctx.fillStyle=col.accent;
      links.forEach((l,i)=>{
        if(!l.active)return;
        const a=pos[l.from],b=pos[l.to];if(!a||!b)return;
        for(let k=0;k<2;k++){
          const f=((fin(t)/1400)+k/2+i*0.137)%1;
          ctx.globalAlpha=0.35+0.65*Math.sin(Math.PI*f);
          ctx.beginPath();ctx.arc(a.x+(b.x-a.x)*f,a.y+(b.y-a.y)*f,1.8,0,Math.PI*2);ctx.fill();
        }
      });
      ctx.globalAlpha=1;
    }
    ctx.font='10px sans-serif';ctx.textAlign='center';ctx.textBaseline='top';
    pos.forEach((p,i)=>{
      const a=orbit.agents[i];
      ctx.fillStyle=p.active?col.ok:p.conductor?col.accent:col.idle;
      if(p.active&&!reduced()){ctx.globalAlpha=0.25;ctx.beginPath();ctx.arc(p.x,p.y,p.r+3+2*Math.sin(fin(t)/300+i),0,Math.PI*2);ctx.fill();ctx.globalAlpha=1;}
      ctx.beginPath();ctx.arc(p.x,p.y,p.r,0,Math.PI*2);ctx.fill();
      ctx.fillStyle=col.fg;
      const label=a.label.length>16?a.label.slice(0,15)+'…':a.label;
      ctx.fillText(label,p.x,p.y+p.r+3);
    });
  }
  function resizeOrbit(){
    const c=orbit.canvas;if(!c)return;
    const w=c.clientWidth,h=c.clientHeight,dpr=fin(win.devicePixelRatio,1)||1;
    orbit.w=w;orbit.h=h;
    const W=Math.max(1,Math.round(w*dpr)),H=Math.max(1,Math.round(h*dpr));
    if(c.width!==W)c.width=W;if(c.height!==H)c.height=H;
    draw(performance.now());
  }
  function runOrbit(){
    const want=orbit.attached&&orbit.mode==='orbit'&&isShown('agenttree')&&orbit.agents.some(a=>a.active)&&!reduced();
    if(want&&!orbit.unsub&&hx.fx&&hx.fx.ticker&&typeof hx.fx.ticker.subscribe==='function')orbit.unsub=hx.fx.ticker.subscribe(t=>draw(t));
    else if(!want&&orbit.unsub){orbit.unsub();orbit.unsub=null;}
  }
  function readOrbit(){
    const rows=readRows();orbit.rows=rows;orbit.agents=treeAgents(rows);
    if(orbit.canvas){
      const active=orbit.agents.filter(a=>a.active).length;
      orbit.canvas.setAttribute('aria-label',`Agent orbit: ${orbit.agents.length} agents, ${active} active`);
    }
    if(orbit.wrap)orbit.wrap.classList.toggle('mc-orbit-empty',!orbit.agents.length);
    draw(performance.now());runOrbit();
  }
  function setOrbitMode(mode){
    orbit.mode=mode==='list'?'list':'orbit';
    if(orbit.wrap)orbit.wrap.hidden=orbit.mode!=='orbit';
    const p=paneOf('agenttree');
    if(p&&p.pane)p.pane.classList.toggle('mc-orbit-on',orbit.mode==='orbit');
    if(orbit.toggle){
      orbit.toggle.textContent=orbit.mode==='orbit'?'List':'Graph';
      orbit.toggle.title=orbit.mode==='orbit'?'Show the agent list':'Show the agent orbit';
      orbit.toggle.setAttribute('aria-pressed',orbit.mode==='orbit'?'true':'false');
    }
    if(orbit.mode==='orbit')resizeOrbit();
    runOrbit();
  }
  function attachOrbit(){
    if(orbit.attached)return;
    const p=paneOf('agenttree'),body=doc.querySelector('#agenttree .feed-body');
    if(!p||!p.registered||!p.body||!body)return;
    orbit.attached=true;
    const wrap=make('div','mc-orbit');const canvas=make('canvas','mc-orbit-canvas');canvas.setAttribute('role','img');
    wrap.appendChild(canvas);wrap.appendChild(make('p','mc-orbit-none','No agent runs found.'));
    p.body.appendChild(wrap);orbit.wrap=wrap;orbit.canvas=canvas;
    const toggle=make('button','mc-pane-tool');toggle.type='button';
    toggle.addEventListener('click',e=>{e.stopPropagation();setOrbitMode(orbit.mode==='orbit'?'list':'orbit');});
    toggle.addEventListener('dblclick',e=>e.stopPropagation());
    const head=p.pane&&p.pane.querySelector('h3'),before=head&&head.querySelector('.act');
    if(head)head.insertBefore(toggle,before||null);else p.body.appendChild(toggle);
    orbit.toggle=toggle;
    canvas.addEventListener('click',e=>{
      const r=canvas.getBoundingClientRect(),x=e.clientX-r.left,y=e.clientY-r.top;
      let hit=-1,best=Infinity;
      orbit.pos.forEach((q,i)=>{const d=Math.hypot(q.x-x,q.y-y);if(d<=q.r+8&&d<best){best=d;hit=i;}});
      if(hit<0)return;
      const a=orbit.agents[hit],row=orbit.rows[a.row];
      if(row&&row.el&&row.el.isConnected&&typeof row.el.onclick==='function')row.el.click();
    });
    canvas.addEventListener('mousemove',e=>{
      const r=canvas.getBoundingClientRect(),x=e.clientX-r.left,y=e.clientY-r.top;
      const i=orbit.pos.findIndex(q=>Math.hypot(q.x-x,q.y-y)<=q.r+8);
      const a=i>=0?orbit.agents[i]:null;
      canvas.title=a?a.label+(a.tool?' · '+a.tool:''):'';
      canvas.style.cursor=a&&a.label!=='main'?'pointer':'';
    });
    if(typeof MutationObserver==='function')new MutationObserver(readOrbit).observe(body,{childList:true});
    if(typeof win.ResizeObserver==='function')new win.ResizeObserver(resizeOrbit).observe(wrap);
    setOrbitMode(orbit.mode);readOrbit();
  }

  // (5) Tail arbitration: one shared tail, the last shown (or last clicked) tail pane owns it.
  let lastFocused=null;const tailVeils=new Map();const tailPins=new Map();const ring=createTailRing(12);
  const ringId=m=>m.ai==='Hunyuan3D'?'hunyuan':m.ai==='Runs'?'runs':'logs';
  function ringText(m){
    try{return new TextDecoder().decode(Uint8Array.from(win.atob(m.data||''),c=>c.charCodeAt(0)));}catch(e){return '';}
  }
  function currentOwner(){
    const shown=TAIL_IDS.filter(isShown);
    const real=call(hx.tailOwner);
    if(typeof real==='string'&&shown.includes(real))return real;
    return tailOwner(shown,lastFocused);
  }
  function paintTail(){
    const owner=currentOwner();
    for(const id of TAIL_IDS){
      const p=paneOf(id);
      if(!p||!p.registered||!p.body)continue;
      let v=tailVeils.get(id);
      const want=p.shown&&owner!==null&&owner!==id;
      // Header-placed Pin live tail button (spec 6.1), beside the veil's own button.
      let pin=tailPins.get(id);
      if(want&&!pin&&p.pane&&typeof p.pane.querySelector==='function'){
        const head=p.pane.querySelector('h3');
        if(head){
          pin=make('button','mc-pane-tool mc-tail-pin','Pin live tail');pin.type='button';
          pin.addEventListener('click',e=>{e.stopPropagation();claim(id);});
          pin.addEventListener('dblclick',e=>e.stopPropagation());
          head.insertBefore(pin,head.querySelector('.act')||null);
          tailPins.set(id,pin);
        }
      }
      if(pin&&!want){pin.remove();tailPins.delete(id);}
      if(want&&!v){
        v=make('button','mc-tail-claim');v.type='button';
        v.appendChild(make('span','mc-tail-text'));v.appendChild(make('pre','mc-tail-cache'));v.appendChild(make('b',null,'Pin live tail'));
        v.addEventListener('click',e=>{e.stopPropagation();claim(id);});
        tailVeils.set(id,v);
      }
      if(!v)continue;
      if(want){
        v.firstChild.textContent='Recent output · live tail is on '+paneTitle(owner);
        const cached=ring.lines(id);
        v.querySelector('.mc-tail-cache').textContent=cached.length?cached.join('\n'):'No recent output cached.';
        v.setAttribute('aria-label','Tail '+paneTitle(id)+' (now on '+paneTitle(owner)+')');
        if(v.parentNode!==p.body)p.body.appendChild(v);
      }else if(v.parentNode)v.remove();
    }
  }
  function claim(id){
    lastFocused=id;
    if(id==='logs'){openCurrentLog();updateLogsTitle();setTimeout(()=>call(hx.fitLogs),0);}
    else call(hx.showFeed,id);
    paintTail();
  }
  let tailTimer=0;
  const scheduleTail=()=>{clearTimeout(tailTimer);tailTimer=setTimeout(paintTail,0);};

  // (6) Title live dot pulses on feed freshness and on frames for the pane.
  const watched=new WeakSet(),lastPulse=new Map();
  function pulse(id){
    const p=paneOf(id);if(!p||!p.pane)return;
    const now=Date.now();if(now-(lastPulse.get(id)||0)<900)return;
    lastPulse.set(id,now);
    const dot=p.pane.querySelector('.live');if(!dot)return;
    dot.classList.remove('mc-pulse');void dot.offsetWidth;dot.classList.add('mc-pulse');
    setTimeout(()=>dot.classList.remove('mc-pulse'),900);
  }
  function watchFeeds(){
    if(!(hx.feeds instanceof Map)||typeof MutationObserver!=='function')return;
    for(const [id,feed] of hx.feeds){
      const btn=feed&&feed.button;if(!btn||watched.has(btn))continue;
      watched.add(btn);
      let was=btn.classList.contains('fresh');
      new MutationObserver(()=>{const on=btn.classList.contains('fresh');if(on&&!was)pulse(id);was=on;})
        .observe(btn,{attributes:true,attributeFilter:['class']});
    }
  }

  function attachLate(){attachQueue();attachOrbit();watchFeeds();}

  doc.addEventListener('hx:layout',()=>{afterLayout();attachLate();scheduleTail();if(orbit.attached){resizeOrbit();runOrbit();}});
  doc.addEventListener('hx:feed',e=>{
    const d=e.detail||{};
    if(d.action==='summon'&&TAIL_IDS.includes(d.id))lastFocused=d.id;
    if(d.action==='fresh'&&d.id){
      const feed=hx.feeds instanceof Map?hx.feeds.get(d.id):null;
      if(!feed||feed.fresh)pulse(d.id);
    }
    if(d.id==='logs')updateLogsTitle();
    scheduleTail();
  });
  doc.addEventListener('hx:frame',e=>{
    const m=e.detail;if(!m)return;
    // mc_layout adopts new feeds on inventory frames (its listener runs first), so late panes attach here.
    if(m.type==='inventory')attachLate();
    if(m.type==='system'||m.type==='tail')updateLogsTitle();
    if(m.type==='tail'){ring.push(ringId(m),ringText(m),!!m.reset);if(tailVeils.size)scheduleTail();}
    const id=frameTarget(m,call(hx.tailOwner)||null);
    if(id)pulse(id);
  });
  win.addEventListener('resize',()=>{if(orbit.attached&&orbit.mode==='orbit')resizeOrbit();});

  attachLate();paintTail();
  const api={ring,orbit:()=>({mode:orbit.mode,agents:orbit.agents.slice()}),setOrbitMode,claim,tailOwner:currentOwner,pulse};
  panes.__mcPanes=api;
  return api;
}
