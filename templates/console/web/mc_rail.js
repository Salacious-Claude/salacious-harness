// Left column: mounts inside aside#sessions from index.html.
// Session cards (.sess.glass with context ring, state border, hover peek), System .mini.glass (GPU sparkline,
// VRAM, RAM, CPU, Local AI, spend guard), Git .mini.glass, and a collapsible Details area (HX.fleet + HX.allowance).
// Pure logic is exported by name; mount(HX) does all DOM work. No static import, no top-level DOM access.

export const CTX_CEILING=120000;
export const STALE_SEC=900;
export const SPARK_MAX=60;
export const SECTIONS=Object.freeze(['Sessions','System','Git','Details']);
const ZONES={'NEAR CEILING':'near','OVER CEILING':'over','HARD CAP':'hard'};
const RING_R=21;
const RING_C=2*Math.PI*RING_R;

const fin=v=>typeof v==='number'&&Number.isFinite(v);
const agoText=sec=>sec<60?sec+'s':sec<3600?Math.floor(sec/60)+'m':Math.floor(sec/3600)+'h';
const pctTone=p=>p==null||!fin(p)?'':p>=90?'red':p>=70?'amber':'';

// session: an inventory row ({session,name,attention,ceiling,status}); status: its status (defaults to session.status).
// tone: blue | amber | red | none. dot: attn | busy | stale | idle | none. stateClass: need | working | idle.
export function cardModel(session,status,now){
  const s=session&&typeof session==='object'?session:{};
  const st=status&&typeof status==='object'?status:s.status&&typeof s.status==='object'?s.status:null;
  const t=fin(now)?now:Date.now()/1000;
  const id=String(s.session||s.name||'');
  const name=String(s.name||s.session||'');
  const zone=st?ZONES[st.zone]||String(st.zone||'').toLowerCase():'';
  const limit=fin(s.ceiling)&&s.ceiling>0?s.ceiling:CTX_CEILING;
  const tokens=st&&fin(st.tokens)?st.tokens:null;
  let ringPct=tokens==null?0:Math.max(0,Math.min(100,Math.round(100*tokens/limit)));
  if(zone==='hard'||zone==='over')ringPct=Math.max(ringPct,zone==='hard'?100:90);
  const ring=ringPct/100;
  const tone=zone==='hard'||zone==='over'?'red':zone==='near'?'amber'
    :tokens==null?'none':ringPct>=90?'red':ringPct>=70?'amber':'blue';
  const age=st&&fin(st.time)?Math.max(0,Math.floor(t-st.time)):null;
  const stale=!!(st&&(st.stale||(age!=null&&age>STALE_SEC)));
  const attention=s.attention?String(s.attention):'';
  const needsOwner=!!attention;
  const busy=!!st&&(st.busy==='busy'||st.busy==='compacting');
  const dot=needsOwner?'attn':busy?'busy':!st?'none':stale?'stale':'idle';
  const stateClass=needsOwner?'need':busy?'working':'idle';
  const stateLabel=needsOwner?'needs you':busy?'working':stale?'stale':'idle';
  return {id,name,ring,ringPct,tone,dot,stateClass,stateLabel,needsOwner,stale,attention,zone,tokens,busy,
    model:st&&st.model?String(st.model):'',age:age==null?'':agoText(age),harness:!!s.harness};
}

// SVG path of a sparkline over 0..max(100, largest sample). Always finite, also for 0 and 1 samples.
export function sparkPath(values,w,h){
  const W=fin(w)&&w>0?w:100,H=fin(h)&&h>0?h:20;
  const vals=(Array.isArray(values)?values:[]).filter(fin);
  const top=Math.max(100,...vals);
  const y=v=>+(H-Math.max(0,Math.min(top,v))/top*H).toFixed(2);
  if(!vals.length)return `M0 ${H} L${W} ${H}`;
  if(vals.length===1){const k=y(vals[0]);return `M0 ${k} L${W} ${k}`;}
  const step=W/(vals.length-1);
  return vals.map((v,i)=>(i?'L':'M')+(+(i*step).toFixed(2))+' '+y(v)).join(' ');
}

// Append a finite sample and drop the oldest ones beyond max. Returns the (same) buffer.
export function pushSample(buffer,value,max){
  const buf=Array.isArray(buffer)?buffer:[];
  const cap=fin(max)&&max>0?Math.floor(max):SPARK_MAX;
  const v=Number(value);
  if(value!=null&&Number.isFinite(v))buf.push(v);
  if(buf.length>cap)buf.splice(0,buf.length-cap);
  return buf;
}

// Last n non-blank lines of text, ANSI escapes and control characters removed.
export function peekLines(text,n){
  if(typeof text!=='string'||!text)return [];
  const k=fin(n)&&n>0?Math.floor(n):3;
  const clean=text.replace(/\x1b\[[0-9;?]*[ -\/]*[@-~]/g,'').replace(/\x1b\][^\x07\x1b]*(\x07|\x1b\\)/g,'')
    .replace(/\r\n?/g,'\n').replace(/\t/g,' ').replace(/[\x00-\x08\x0b-\x1f\x7f]/g,'');
  return clean.split('\n').map(l=>l.replace(/\s+$/,'')).filter(l=>l.trim()).slice(-k);
}

// System mini panel from an hx:frame of type system ({gpu,ram,cpu,ai,banners}) and optional HX.spendGuard().
export function sysModel(m,spendGuard){
  const f=m&&typeof m==='object'?m:{};
  const g=f.gpu&&typeof f.gpu==='object'?f.gpu:null;
  const r=f.ram&&typeof f.ram==='object'?f.ram:null;
  const gpuPct=g&&fin(g.percent)?Math.max(0,Math.min(100,g.percent)):null;
  const cpuPct=fin(f.cpu)?Math.max(0,Math.min(100,Math.round(f.cpu))):null;
  const gb=v=>Math.round(v/1024**3*10)/10;
  const mem=v=>v&&fin(v.used)&&fin(v.total)&&v.total>0
    ?{used:gb(v.used),total:gb(v.total),pct:Math.round(100*v.used/v.total)}:null;
  const vram=mem(g);
  const ram=mem(r);
  const ai=(Array.isArray(f.ai)?f.ai:[]).filter(e=>e&&typeof e==='object').map(e=>({
    name:String(e.name||''),
    probe:e.probe?String(e.probe):'',
    state:String(e.state||'stopped'),
    detail:e.detail?String(e.detail):'',
    log:!!e.log,
  }));
  const o=ai.find(e=>e.probe==='ollama')||ai.find(e=>/ollama/i.test(e.name));
  const ollama=!o?{state:'absent',text:'not configured'}
    :{state:o.state,text:o.detail||o.state};
  const banners=Array.isArray(f.banners)?f.banners:[];
  const sp=banners.find(b=>b&&b.kind==='spend');
  const guard=typeof spendGuard==='string'&&spendGuard.trim()?spendGuard.trim():'';
  const spend=guard?{tripped:true,text:guard}
    :sp?{tripped:true,text:String(sp.title||'Spend guard tripped')+(sp.detail?': '+sp.detail:'')}
    :{tripped:false,text:'ok'};
  return {gpuName:g&&g.name?String(g.name):'',temp:g&&fin(g.temperature)?g.temperature:null,
    gpuPct,vram,ram,cpuPct,ai,ollama,spend};
}

// Git mini panel from an hx:frame of type git ({top,branch,dirty,ahead,behind,commits}; modified/untracked when sent).
export function gitModel(m){
  const f=m&&typeof m==='object'?m:{};
  if(f.top===null)return {repo:false,branch:'',head:'',modified:null,untracked:null,ahead:null,behind:null};
  const commits=Array.isArray(f.commits)?f.commits:[];
  const n=v=>fin(v)?v:typeof v==='string'&&v?v:null;
  return {repo:true,branch:String(f.branch||''),head:String(f.head||commits[0]||''),
    modified:n(f.modified!=null?f.modified:f.dirty),untracked:n(f.untracked),ahead:n(f.ahead),behind:n(f.behind)};
}

// Console-only session nicknames (owner 2026-11-22: right-click Rename changes the display label only; tmux and the
// harness keep the real session name). labels: {tmux session name: label}; a blank or missing label shows the name.
export function sessionLabel(name,labels){
  const n=String(name||'');
  const v=labels&&typeof labels==='object'&&Object.prototype.hasOwnProperty.call(labels,n)?labels[n]:'';
  const t=typeof v==='string'?v.trim():'';
  return t||n;
}
export function setSessionLabel(labels,name,label){
  const out=Object.assign({},labels&&typeof labels==='object'?labels:{});
  const n=String(name||''),t=String(label==null?'':label).trim().slice(0,60);
  if(!n)return out;
  if(!t||t===n)delete out[n];else out[n]=t;
  return out;
}
// Session rows in the saved order (matching session id or name); unknown ones keep their place at the end.
export function orderSessions(sessions,order){
  const list=Array.isArray(sessions)?sessions.filter(s=>s&&typeof s==='object'):[];
  const ids=Array.isArray(order)?order:[];
  const rank=s=>{
    const i=ids.indexOf(s.session);
    if(i>=0)return i;
    const j=s.name?ids.indexOf(s.name):-1;
    return j<0?1e9:j;
  };
  return list.map((s,i)=>[s,i]).sort((a,b)=>rank(a[0])-rank(b[0])||a[1]-b[1]).map(x=>x[0]);
}

const easeOut=(from,to,t)=>{const k=Math.min(1,Math.max(0,t));return k===1?to:from+(to-from)*(1-(1-k)**3);};

export function canonicalHiddenIds(ids){
  return [...new Set(ids.map(id=>id==='images'?'review':id))];
}

export function mount(HX){
  if(typeof document==='undefined'||typeof window==='undefined')return null;
  const hx=HX&&typeof HX==='object'?HX:null;
  if(!hx)return null;
  const doc=document,win=window,body=doc.body;
  const rail=doc.getElementById('sessions');
  if(!rail)return null;
  if(rail.__mcRail)return rail;
  rail.__mcRail=true;

  const call=(fn,...a)=>{try{return typeof fn==='function'?fn.apply(hx,a):undefined;}catch(e){console.warn('[mc_rail]',e);return undefined;}};
  const make=(tag,cls,text)=>{const n=doc.createElement(tag);if(cls)n.className=cls;if(text!=null)n.textContent=text;return n;};
  const SVG='http://www.w3.org/2000/svg';
  const svg=(tag,attrs)=>{
    const n=typeof doc.createElementNS==='function'?doc.createElementNS(SVG,tag):doc.createElement(tag);
    for(const k in attrs)n.setAttribute(k,attrs[k]);
    return n;
  };
  const store=(()=>{try{return win.localStorage||null;}catch(e){return null;}})();
  const loadList=key=>{
    try{const v=JSON.parse(store?store.getItem(key):'null');return Array.isArray(v)?v.filter(x=>typeof x==='string'):[];}
    catch(e){return [];}
  };
  const saveList=(key,val)=>{try{if(store)store.setItem(key,JSON.stringify(val));}catch(e){}};
  const loadLabels=()=>{
    try{const v=JSON.parse(store?store.getItem('mc-session-labels'):'null');return v&&typeof v==='object'&&!Array.isArray(v)?v:{};}
    catch(e){return {};}
  };
  let labels=loadLabels();

  // Count-up on the shared frame clock (HX.fx.ticker); immediate when fx is absent or motion is reduced.
  const anims=new Map();
  function countTo(el,to,fmt){
    const f=typeof fmt==='function'?fmt:v=>String(Math.round(v));
    if(!fin(to)){anims.get(el)?.();anims.delete(el);el.dataset.v='';el.textContent=to==null?'–':String(to);return;}
    const from=fin(parseFloat(el.dataset.v))?parseFloat(el.dataset.v):null;
    el.dataset.v=String(to);
    const fx=hx.fx,reduced=!fx||!fx.ticker||typeof fx.ticker.subscribe!=='function'||call(fx.reduced);
    anims.get(el)?.();anims.delete(el);
    if(reduced||from==null||from===to||doc.hidden){el.textContent=f(to);return;}
    const lerp=typeof fx.countUp==='function'?fx.countUp:easeOut,start=Date.now(),DUR=450;
    const stop=fx.ticker.subscribe(()=>{
      const t=(Date.now()-start)/DUR;
      el.textContent=f(t>=1?to:lerp(from,to,t));
      if(t>=1){stop();anims.delete(el);}
    });
    anims.set(el,stop);
  }

  rail.setAttribute('aria-label','Sessions and status');

  // --- Sessions section ---
  const sessSec=make('div','rail-sec');sessSec.dataset.section='Sessions';
  sessSec.appendChild(make('div','side-h','Sessions'));
  const cards=make('div','rail-cards');cards.setAttribute('role','list');
  sessSec.appendChild(cards);
  const newSession=make('button','rail-new-session','+ New session');
  newSession.type='button';
  newSession.addEventListener('click',()=>doc.dispatchEvent(new CustomEvent('hx:newsession')));
  sessSec.appendChild(newSession);

  const peek=make('div','rail-peek glass');peek.hidden=true;peek.setAttribute('role','tooltip');
  if(body)body.appendChild(peek);

  // --- System mini panel ---
  const sysSec=make('div','rail-sec');sysSec.dataset.section='System';
  sysSec.appendChild(make('div','side-h','System'));
  const sysCard=make('div','mini glass');sysCard.dataset.panel='system';sysCard.setAttribute('aria-label','System');
  const miniRow=(label,cls)=>{
    const r=make('div','row'+(cls?' '+cls:''));
    const k=make('span',null,label),v=make('b',null,'–');
    r.append(k,v);return {r,k,v};
  };
  const gpuRow=miniRow('GPU');
  const spark=svg('svg',{class:'spark',viewBox:'0 0 120 34',preserveAspectRatio:'none','aria-hidden':'true'});
  const sparkFill=svg('path',{class:'spark-fill',d:''});
  const sparkLine=svg('path',{class:'spark-line',d:sparkPath([],120,34)});
  spark.append(sparkFill,sparkLine);
  const vramRow=miniRow('VRAM');
  const ramRow=miniRow('RAM');
  const cpuRow=miniRow('CPU');
  const aiBox=make('div','rail-ai');
  const spRow=miniRow('Spend guard','guard-ok');spRow.v.textContent='ok';
  sysCard.append(gpuRow.r,spark,vramRow.r,ramRow.r,cpuRow.r,aiBox,spRow.r);
  sysSec.appendChild(sysCard);

  // --- Git mini panel ---
  const gitSec=make('div','rail-sec');gitSec.dataset.section='Git';
  const gitCard=make('div','mini glass');gitCard.dataset.panel='git';gitCard.setAttribute('aria-label','Git');
  const branchRow=miniRow('git');
  const modRow=miniRow('modified','git-stat');
  const untRow=miniRow('untracked','git-stat');
  const aheadRow=miniRow('ahead','git-stat');
  gitCard.append(branchRow.r,modRow.r,untRow.r,aheadRow.r);
  gitSec.appendChild(gitCard);

  // --- Details collapsible panel (drawn from HX.fleet() and HX.allowance()) ---
  const details=make('details','mini glass rail-details');details.dataset.section='Details';
  details.appendChild(make('summary','side-h','Details'));
  const detailsBody=make('div','rail-details-body');
  const fleetBox=make('div','rail-fleet');
  const allowBox=make('div','rail-allow');
  detailsBody.append(make('div','rail-sub-h','Fleet'),fleetBox,make('div','rail-sub-h','Allowance'),allowBox);
  details.appendChild(detailsBody);
  try{details.open=!!(store&&store.getItem('mc-rail-details')==='1');}catch(e){}
  details.addEventListener('toggle',()=>{
    try{if(store)store.setItem('mc-rail-details',details.open?'1':'0');}catch(e){}
    if(details.open)renderDetails();
  });

  rail.replaceChildren(sessSec,sysSec,gitSec,details);

  // --- Left column sections setting ---
  const sectionNodes={Sessions:sessSec,System:sysSec,Git:gitSec,Details:details};
  const loadHidden=()=>{
    const saved=loadList('sections-hidden'),ids=canonicalHiddenIds(saved);
    if(JSON.stringify(saved)!==JSON.stringify(ids))saveList('sections-hidden',ids);
    return ids;
  };
  let hiddenSections=loadHidden();
  function applySections(){
    for(const name of SECTIONS){
      const el=sectionNodes[name];
      if(el)el.hidden=hiddenSections.includes(name);
    }
  }
  function syncSettings(){
    const box=doc.getElementById('settings-sections');
    if(!box)return;
    while(box.children.length>1)box.children[box.children.length-1].remove();
    for(const name of SECTIONS){
      const row=make('label','rail-sec-opt');
      const input=make('input');input.type='checkbox';
      input.checked=!hiddenSections.includes(name);
      input.dataset.section=name;
      input.addEventListener('change',()=>{
        hiddenSections=hiddenSections.filter(n=>n!==name);
        if(!input.checked)hiddenSections.push(name);
        saveList('sections-hidden',hiddenSections);
        applySections();
      });
      row.append(input,make('span',null,' '+name));
      box.appendChild(row);
    }
  }
  applySections();
  syncSettings();
  const settingsEl=doc.getElementById('settings');
  if(settingsEl&&typeof MutationObserver==='function'){
    new MutationObserver(()=>{if(!settingsEl.hidden)syncSettings();})
      .observe(settingsEl,{attributes:true,attributeFilter:['hidden']});
  }
  win.addEventListener('storage',e=>{
    if(e&&e.key==='sections-hidden'){hiddenSections=loadHidden();applySections();syncSettings();}
  });

  // --- Session cards ---
  const cardEls=new Map();
  let drag=null,dragged=false;

  function openSession(id){
    call(hx.open,id);
    renderCards();
  }

  function buildCard(id){
    const c=make('div','sess glass');
    c.dataset.session=id;c.setAttribute('role','listitem');c.tabIndex=0;
    const ringWrap=make('div','ring');
    const ringSvg=svg('svg',{width:'48',height:'48',viewBox:'0 0 48 48','aria-hidden':'true'});
    const track=svg('circle',{class:'ring-track',cx:'24',cy:'24',r:String(RING_R)});
    const arc=svg('circle',{class:'ring-arc',cx:'24',cy:'24',r:String(RING_R),
      'stroke-dasharray':RING_C.toFixed(2),'stroke-dashoffset':RING_C.toFixed(2)});
    ringSvg.append(track,arc);
    const dot=make('div','dot');
    ringWrap.append(ringSvg,dot);
    const text=make('div','sess-text');
    const name=make('b');
    const meta=make('small');
    text.append(name,meta);
    c.append(ringWrap,text);
    c.addEventListener('click',e=>{if(dragged){if(e&&e.preventDefault)e.preventDefault();return;}openSession(id);});
    c.addEventListener('keydown',e=>{
      if(e&&(e.key==='Enter'||e.key===' ')){if(e.preventDefault)e.preventDefault();openSession(id);}
    });
    c.addEventListener('contextmenu',e=>{if(e&&e.preventDefault)e.preventDefault();showMenu(id,e);});
    c.addEventListener('pointerdown',e=>{if(e&&e.button===0)drag={c,y:e.clientY,id:e.pointerId,moved:false};});
    c.addEventListener('pointerenter',()=>{if(!drag)showPeek(c);});
    c.addEventListener('pointerleave',hidePeek);
    c.addEventListener('focus',()=>showPeek(c));
    c.addEventListener('blur',hidePeek);
    const rec={c,arc,dot,name,meta,tmux:'',editing:false};cardEls.set(id,rec);return rec;
  }

  // Right-click menu on a session card: Rename (inline edit of the console label) and Reset name.
  let menu=null;
  const closeMenu=()=>{if(menu){menu.remove();menu=null;}};
  doc.addEventListener('pointerdown',e=>{if(menu&&!(e&&e.target&&menu.contains(e.target)))closeMenu();});
  doc.addEventListener('keydown',e=>{if(e&&e.key==='Escape')closeMenu();});
  win.addEventListener('blur',closeMenu);
  function showMenu(id,e){
    closeMenu();const rec=cardEls.get(id);if(!rec||!body)return;
    hidePeek();
    menu=make('div','rail-menu glass');menu.setAttribute('role','menu');
    const item=(text,fn)=>{const b=make('button','rail-menu-item',text);b.type='button';b.setAttribute('role','menuitem');
      b.addEventListener('click',()=>{closeMenu();fn();});menu.appendChild(b);return b;};
    item('Rename',()=>startRename(id));
    if(rec.tmux&&sessionLabel(rec.tmux,labels)!==rec.tmux)item('Reset name ('+rec.tmux+')',()=>saveLabel(rec.tmux,''));
    if(rec.tmux&&hx.projectActions){
      item('Close project',()=>hx.projectActions.close(rec.tmux,rec.c.dataset.state==='working'));
      item('Delete project…',()=>hx.projectActions.remove(rec.tmux));
    }
    const r=rec.c.getBoundingClientRect?rec.c.getBoundingClientRect():{left:0,bottom:0};
    const x=e&&Number.isFinite(e.clientX)?e.clientX:r.left,y=e&&Number.isFinite(e.clientY)?e.clientY:r.bottom;
    menu.style.left=Math.max(4,Math.min(x,(win.innerWidth||x+180)-180))+'px';
    menu.style.top=Math.max(4,Math.min(y,(win.innerHeight||y+80)-80))+'px';
    body.appendChild(menu);
    const first=menu.querySelector('button');if(first&&first.focus)first.focus();
  }
  function saveLabel(tmuxName,label){
    labels=setSessionLabel(labels,tmuxName,label);
    try{if(store)store.setItem('mc-session-labels',JSON.stringify(labels));}catch(e){}
    renderCards();
  }
  function startRename(id){
    const rec=cardEls.get(id);if(!rec||!rec.tmux||rec.editing)return;
    rec.editing=true;
    const input=make('input','sess-rename');input.type='text';input.maxLength=60;
    input.value=sessionLabel(rec.tmux,labels);input.setAttribute('aria-label','Rename '+rec.tmux+' (blank resets)');
    input.title='Console label only; the tmux session stays '+rec.tmux+'. Enter saves, Esc cancels, blank resets.';
    let done=false;
    const finish=save=>{
      if(done)return;done=true;rec.editing=false;input.remove();rec.name.hidden=false;
      if(save)saveLabel(rec.tmux,input.value);else renderCards();
      if(rec.c.focus)rec.c.focus();
    };
    // Keys and clicks inside the field must not open the session or start a drag.
    input.addEventListener('keydown',e=>{if(e.stopPropagation)e.stopPropagation();
      if(e.key==='Enter'){e.preventDefault();finish(true);}else if(e.key==='Escape'){e.preventDefault();finish(false);}});
    for(const t of ['click','pointerdown'])input.addEventListener(t,e=>{if(e.stopPropagation)e.stopPropagation();});
    input.addEventListener('blur',()=>finish(true));
    rec.name.hidden=true;rec.name.parentNode.insertBefore(input,rec.meta);
    if(input.focus)input.focus();if(input.select)input.select();
  }

  function renderCards(){
    const raw=call(hx.sessions);
    const list=orderSessions(raw,loadList('tab-order'));
    const by=hx.statusBy&&typeof hx.statusBy==='object'?hx.statusBy:null;
    const cur=call(hx.session),now=Date.now()/1000;
    const seen=new Set();
    if(!list.length){
      if(!cards.querySelector('.rail-empty'))cards.replaceChildren(make('div','rail-empty','No sessions.'));
      cardEls.clear();return;
    }
    cards.querySelector('.rail-empty')?.remove();
    list.forEach((s,i)=>{
      const id=s.session||s.name;if(!id||seen.has(id))return;seen.add(id);
      const e=cardEls.get(id)||buildCard(id);
      const st=(by&&by[id])||s.status;
      e.tmux=String(s.name||'');
      const m=cardModel(Object.assign({},s,{name:sessionLabel(s.name,labels)}),st,now);
      e.name.textContent=m.name+(m.harness?' ◆':'');
      e.name.title=m.name!==e.tmux&&e.tmux?'tmux session: '+e.tmux:'';
      const tok=m.tokens==null?'':Math.round(m.tokens/1000)+'k ctx';
      e.meta.textContent=[tok,m.stateLabel].filter(Boolean).join(' · ');
      const frac=m.tokens==null?0:Math.max(m.ring,0.02);
      e.arc.setAttribute('stroke-dashoffset',(RING_C*(1-frac)).toFixed(2));
      e.c.dataset.tone=m.tone;
      e.c.dataset.state=m.stateClass;
      e.c.classList.toggle('on',id===cur);
      e.c.classList.toggle('working',m.stateClass==='working');
      e.c.classList.toggle('need',m.stateClass==='need');
      e.c.classList.toggle('idle',m.stateClass==='idle');
      e.c.classList.toggle('stale',m.stale);
      e.c.setAttribute('aria-current',id===cur?'true':'false');
      e.c.setAttribute('aria-label',m.name+(m.needsOwner?', needs '+m.attention:', '+m.stateLabel)+(m.tokens==null?'':', context '+m.ringPct+'%'));
      if(cards.children[i]!==e.c)cards.insertBefore(e.c,cards.children[i]||null);
    });
    for(const [id,e] of cardEls)if(!seen.has(id)){e.c.remove();cardEls.delete(id);}
  }

  function peekContent(id){
    const sessions=call(hx.sessions),fleet=call(hx.fleet);
    const s=Array.isArray(sessions)?sessions.find(x=>x&&(x.session===id||x.name===id)):null;
    const r=Array.isArray(fleet)?fleet.find(x=>x&&(x.session===id||x.name===id)):null;
    const src=(r&&(r.peek||r.lines||r.last||r.tail))||(s&&(s.peek||s.lines||s.last||s.tail));
    const lines=peekLines(Array.isArray(src)?src.join('\n'):src,4);
    if(lines.length)return {lines,pre:true};
    const by=hx.statusBy&&typeof hx.statusBy==='object'?hx.statusBy:null;
    const m=cardModel(s||{session:id,name:r?r.name:id},(by&&by[id])||(s&&s.status),Date.now()/1000);
    const out=[];
    out.push([m.name,m.model||(r&&r.model)||'',m.tokens==null?'':Math.round(m.tokens/1000)+'k ('+m.ringPct+'%)'].filter(Boolean).join(' · '));
    if(m.needsOwner)out.push('waiting for '+m.attention);
    const sub=[m.zone,r&&r.cp?'CP '+r.cp:'',m.age?m.age+' ago':''].filter(Boolean).join(' · ');
    if(sub)out.push(sub);
    return {lines:out.length?out:[id],pre:false};
  }
  function showPeek(c){
    const p=peekContent(c.dataset.session);
    peek.replaceChildren(...p.lines.map(l=>make('div',p.pre?'rail-peek-line':'rail-peek-line sans',l)));
    if(typeof c.getBoundingClientRect==='function'){
      const r=c.getBoundingClientRect();
      const maxTop=Math.max(8,(win.innerHeight||800)-120);
      peek.style.left=Math.round((r.right||0)+12)+'px';
      peek.style.top=Math.round(Math.max(8,Math.min(r.top||0,maxTop)))+'px';
    }
    peek.hidden=false;
  }
  function hidePeek(){peek.hidden=true;}
  rail.addEventListener('scroll',hidePeek,{passive:true});

  // Drag reorder: persists saved session names in localStorage ('tab-order').
  doc.addEventListener('pointermove',e=>{
    if(!drag)return;const d=drag;
    if(!d.moved){
      if(Math.abs(e.clientY-d.y)<6)return;
      d.moved=true;hidePeek();d.c.classList.add('dragging');
      try{d.c.setPointerCapture(d.id);}catch(_){}
    }
    const kids=Array.from(cards.children).filter(k=>k!==d.c&&k.classList&&k.classList.contains('sess'));
    const before=kids.find(k=>{
      if(typeof k.getBoundingClientRect!=='function')return false;
      const r=k.getBoundingClientRect();return e.clientY<r.top+r.height/2;
    })||null;
    if(d.c.nextSibling!==before)cards.insertBefore(d.c,before);
  });
  const endDrag=commit=>{
    const d=drag;drag=null;if(!d||!d.moved)return;
    d.c.classList.remove('dragging');
    if(!commit){renderCards();return;}
    dragged=true;
    const defer=typeof win.setTimeout==='function'?win.setTimeout.bind(win):setTimeout;
    const dt=defer(()=>{dragged=false;},0);if(dt&&typeof dt.unref==='function')dt.unref();
    const ids=Array.from(cards.children).map(k=>k.dataset&&k.dataset.session).filter(Boolean);
    const list=call(hx.sessions)||[],nm=new Map((Array.isArray(list)?list:[]).map(s=>[s&&s.session,s&&s.name]));
    saveList('tab-order',ids.map(id=>nm.get(id)||id).filter(Boolean));
  };
  doc.addEventListener('pointerup',()=>endDrag(true));
  doc.addEventListener('pointercancel',()=>endDrag(false));

  // --- System mini panel ---
  const gpuBuf=[];
  function renderSys(m){
    const s=sysModel(m,call(hx.spendGuard));
    pushSample(gpuBuf,s.gpuPct,SPARK_MAX);
    const d=sparkPath(gpuBuf,120,34);
    sparkLine.setAttribute('d',d);
    sparkFill.setAttribute('d',gpuBuf.length?d+' L120 34 L0 34 Z':'');
    const gLabel=s.gpuName?'GPU · '+s.gpuName+(s.temp!=null?' · '+s.temp+'°C':''):'GPU';
    gpuRow.k.textContent=gLabel;gpuRow.k.title=gLabel;
    countTo(gpuRow.v,s.gpuPct,v=>Math.round(v)+'%');
    gpuRow.r.dataset.tone=pctTone(s.gpuPct);
    vramRow.v.textContent=s.vram?`${s.vram.used.toFixed(1)} / ${s.vram.total.toFixed(1)} GB`:'–';
    vramRow.r.dataset.tone=s.vram?pctTone(s.vram.pct):'';
    ramRow.v.textContent=s.ram?`${s.ram.used.toFixed(1)} / ${s.ram.total.toFixed(1)} GB`:'–';
    ramRow.r.dataset.tone=s.ram?pctTone(s.ram.pct):'';
    countTo(cpuRow.v,s.cpuPct,v=>Math.round(v)+'%');
    cpuRow.r.dataset.tone=pctTone(s.cpuPct);
    aiBox.replaceChildren();
    const aiRows=s.ai.length?s.ai:[{name:'Ollama',state:s.ollama.state,detail:s.ollama.text,log:false}];
    for(const entry of aiRows){
      const row=miniRow(entry.name||'AI',entry.log?'ai-log':'');
      row.r.dataset.state=entry.state;
      row.v.textContent=entry.detail||entry.state;
      row.v.title=entry.detail||entry.state;
      if(entry.log){
        row.r.tabIndex=0;row.r.setAttribute('role','button');
        row.r.title='Open '+entry.name+' log';
        row.r.addEventListener('click',()=>call(hx.openLog,entry.name));
        row.r.addEventListener('keydown',e=>{if(e&&(e.key==='Enter'||e.key===' ')){if(e.preventDefault)e.preventDefault();call(hx.openLog,entry.name);}});
      }
      aiBox.appendChild(row.r);
    }
    spRow.v.textContent=s.spend.tripped?'tripped':'ok';
    spRow.v.title=s.spend.text;
    spRow.r.classList.toggle('guard-tripped',s.spend.tripped);
    spRow.r.classList.toggle('guard-ok',!s.spend.tripped);
  }

  // --- Git mini panel ---
  function renderGit(m){
    const g=gitModel(m);
    gitCard.classList.toggle('no-repo',!g.repo);
    branchRow.k.textContent=g.repo?(g.branch?'git · '+g.branch:'git'):'git';
    branchRow.k.title=g.branch||'';
    const shortHead=g.head?g.head.split(/\s+/)[0]:'';
    branchRow.v.textContent=g.repo?(shortHead||'–'):'Not a Git repo';
    branchRow.v.title=g.head||branchRow.v.textContent;
    countTo(modRow.v,g.modified);
    countTo(untRow.v,g.untracked);
    countTo(aheadRow.v,g.ahead);
    aheadRow.v.title=g.ahead==null?'no upstream':'↑'+g.ahead+' ↓'+(g.behind==null?'?':g.behind);
  }

  // --- Details: HX.fleet() and HX.allowance() ---
  function renderDetails(){
    const fleet=call(hx.fleet);
    const cur=call(hx.session);
    fleetBox.replaceChildren();
    if(!Array.isArray(fleet)||!fleet.length){
      fleetBox.appendChild(make('div','muted','No sessions.'));
    }else{
      for(const r of fleet){
        if(!r||typeof r!=='object')continue;
        const item=make('div','rail-fleet-item'+(r.session===cur?' on':''));
        item.tabIndex=0;item.setAttribute('role','button');
        const top=make('div','rail-fleet-top');
        top.append(make('span',null,r.name||r.session||''),make('b',null,r.pct==null?'–':r.pct+'%'));
        const metaText=[r.tokens==null?'?':Math.round(r.tokens/1000)+'k',r.zone,r.model,r.age,r.cp?'CP '+r.cp:''].filter(Boolean).join(' · ');
        item.append(top,make('div','rail-fleet-meta',metaText||'idle'));
        const id=r.session||r.name;
        item.addEventListener('click',()=>openSession(id));
        item.addEventListener('keydown',e=>{if(e&&(e.key==='Enter'||e.key===' ')){if(e.preventDefault)e.preventDefault();openSession(id);}});
        fleetBox.appendChild(item);
      }
    }

    const allowance=call(hx.allowance);
    allowBox.replaceChildren();
    if(!Array.isArray(allowance)||!allowance.length){
      allowBox.appendChild(make('div','muted','No usage data yet.'));
    }else{
      const groups=[];
      const byGroup=new Map();
      for(const r of allowance){
        if(!r||typeof r!=='object')continue;
        const g=String(r.group||'Usage');
        if(!byGroup.has(g)){byGroup.set(g,[]);groups.push(g);}
        byGroup.get(g).push(r);
      }
      for(const g of groups){
        const grp=make('div','rail-allow-group');
        grp.appendChild(make('div','rail-allow-h',g));
        for(const r of byGroup.get(g)){
          const pct=fin(r.pct)?Math.max(0,Math.min(100,Math.round(r.pct))):0;
          const row=miniRow(String(r.label||''));
          row.v.textContent=pct+'%';
          row.r.dataset.tone=r.tone==='red'||r.tone==='amber'?r.tone:'';
          const bar=make('div','rail-allow-bar'+(r.tone==='red'?' red':r.tone==='amber'?' amber':''));
          const fill=make('i');fill.style.width=pct+'%';
          bar.appendChild(fill);
          grp.append(row.r,bar);
          if(r.reset)grp.appendChild(make('div','rail-allow-reset',String(r.reset)));
        }
        allowBox.appendChild(grp);
      }
    }
    const guard=call(hx.spendGuard);
    const guardRow=miniRow('Spend guard',guard?'guard-tripped':'guard-ok');
    guardRow.v.textContent=guard?'tripped':'clear';
    guardRow.v.title=guard||'Spend guard: clear';
    allowBox.appendChild(guardRow.r);
  }

  doc.addEventListener('hx:frame',e=>{
    const m=e&&e.detail;if(!m||typeof m!=='object')return;
    if(m.type==='inventory'||m.type==='snapshot'||m.type==='status'){
      renderCards();
      renderDetails();
    }else if(m.type==='system'){
      const cur=call(hx.system);
      renderSys(cur&&typeof cur==='object'?cur:m);
      renderDetails();
    }else if(m.type==='git'){
      const curSess=call(hx.session);
      if(m.session&&curSess&&m.session!==curSess)return;
      const curGit=call(hx.git);
      renderGit(curGit&&typeof curGit==='object'?curGit:m);
    }else if(m.type==='limits'){
      renderDetails();
    }
  });

  // Refresh ages and active card slowly while visible.
  const schedule=typeof win.setInterval==='function'?win.setInterval.bind(win):setInterval;
  const poll=schedule(()=>{if(!doc.hidden&&!drag){renderCards();if(details.open)renderDetails();}},5000);
  if(poll&&typeof poll.unref==='function')poll.unref();

  renderCards();
  renderSys(call(hx.system));
  renderGit(call(hx.git));
  renderDetails();
  const defer=typeof win.setTimeout==='function'?win.setTimeout.bind(win):setTimeout;
  const ft=defer(()=>call(hx.fit),0);
  if(ft&&typeof ft.unref==='function')ft.unref();
  return rail;
}
