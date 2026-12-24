// Live header: orb, last-decision ticker + popover, 8 allowance gauges, alert badge, Ctrl K button.
// Pure logic is exported by name; mount(HX) fills the static header.glass markup from index.html.
// No static import, no top-level DOM access.

export const PRESET_ORDER=['focus','ops','voice','night'];

// Header meters only: amber from 70%, red from 90% (allowanceModel keeps its own thresholds).
export function toneOf(pct){
  if(pct==null||!Number.isFinite(pct))return 'none';
  return pct>=90?'red':pct>=70?'amber':'blue';
}

const clampPct=p=>{const n=Number(p);return p==null||!Number.isFinite(n)?null:Math.max(0,Math.min(100,Math.round(n)));};

const METERS=[
  {key:'ctx',label:'Context',pick:null},
  {key:'claude5h',label:'Claude 5h',pick:r=>r.group==='Claude'&&r.label==='5h'},
  {key:'claudewk',label:'Claude week',pick:r=>r.group==='Claude'&&r.label==='wk'},
  {key:'fablewk',label:'Fable week',pick:r=>r.group==='Claude'&&/fable/i.test(String(r.label||''))},
  {key:'codex5h',label:'Codex 5h',pick:r=>r.group==='Codex'&&r.label==='5h'},
  {key:'codexwk',label:'Codex week',pick:r=>r.group==='Codex'&&r.label==='wk'},
  {key:'geminipro5h',label:'Gemini Pro 5h',pick:r=>r.group==='Gemini Pro'&&r.label==='5h'},
  {key:'geminiprowk',label:'Gemini Pro week',pick:r=>r.group==='Gemini Pro'&&r.label==='wk'},
  {key:'geminilite',label:'Gemini Lite day',pick:r=>r.group==='Gemini'&&r.label==='Lite'},
  {key:'geminiflash',label:'Gemini Flash day',pick:r=>r.group==='Gemini'&&r.label==='Flash'},
];

function ctxPct(ctx){
  if(ctx==null)return null;
  if(typeof ctx==='number')return clampPct(ctx);
  if(typeof ctx!=='object')return null;
  if(ctx.pct!=null)return clampPct(ctx.pct);
  if(Number.isFinite(ctx.tokens)&&Number.isFinite(ctx.ceiling)&&ctx.ceiling>0)return clampPct(100*ctx.tokens/ctx.ceiling);
  return null;
}

// Short countdown under a gauge (owner 2026-11-20: "add the timer resets"): seconds to a reset epoch.
export function countdown(resetAt,now){
  const at=Number(resetAt),t=Number(now);
  if(resetAt==null||!Number.isFinite(at)||!Number.isFinite(t))return '';
  const sec=Math.floor(at-t);
  if(sec<=0)return 'reset due';
  const d=Math.floor(sec/86400),h=Math.floor(sec%86400/3600),m=Math.floor(sec%3600/60);
  return 'resets in '+(d?d+'d '+h+'h':h?h+'h '+m+'m':Math.max(1,m)+'m');
}

// allowance: rows from HX.allowance() ({group,label,pct,tone,reset,resetAt}); ctx: a fleet row ({pct,tokens}), a number
// or null; now: epoch seconds (default: the clock). Each row's sub is the line under the bar.
// forecast (optional): {key:{state,eta_s,rate_per_h}} by meter key; watch forces amber, hard forces red.
export function meterRows(allowance,ctx,now,forecast){
  if(now==null)now=Date.now()/1000;
  const rows=Array.isArray(allowance)?allowance.filter(r=>r&&typeof r==='object'):[];
  return METERS.map(m=>{
    if(!m.pick){
      const pct=ctxPct(ctx);
      const tokens=ctx&&typeof ctx==='object'&&Number.isFinite(ctx.tokens)?ctx.tokens:null;
      const tip=pct==null?'Context: no data'
        :'Context: '+pct+'% of ceiling'+(tokens!=null?' ('+Math.round(tokens/1000)+'k tokens)':'');
      return {key:m.key,label:m.label,pct,tone:toneOf(pct),tip,sub:tokens!=null?Math.round(tokens/1000)+'k tokens':''};
    }
    const r=rows.find(m.pick);
    const pct=r?clampPct(r.pct):null;
    const reset=r&&r.reset?String(r.reset):'';
    // Codex since 2026-12-10 logs only its weekly window: say there is no 5h limit, not a bare dash.
    if(!r&&m.key==='codex5h'&&rows.some(x=>x.group==='Codex'))
      return {key:m.key,label:m.label,pct:null,tone:'none',tip:'Codex 5h: Codex reports no 5-hour limit now, only its weekly one',sub:'no 5h limit'};
    const tip=pct==null?m.label+': no data':m.label+': '+pct+'% used'+(reset?' · '+reset:'');
    return {key:m.key,label:m.label,pct,tone:toneOf(pct),tip,sub:r?countdown(r.resetAt,now):''};
  }).map(row=>{
    const f=forecast&&typeof forecast==='object'?forecast[row.key]:null;
    if(!f||f.eta_s==null||!Number.isFinite(Number(f.eta_s)))return {...row,forecast:''};
    // countdown() says "resets in 2h 10m"; the tip wants only the compact time. At least 1 s, so it never says "reset due".
    const left=countdown(Math.max(1,Number(f.eta_s)),0).replace('resets in ','').replace(' ','');
    const state=f.state==='watch'||f.state==='hard'?f.state:'';
    const tone=state==='hard'?'red':state==='watch'?'amber':row.tone;
    return {...row,tone,tip:row.tip+' · runs out '+left,forecast:state};
  });
}

// Short chip labels for the inline quota trigger (the popover keeps the full METERS labels).
const SHORT={ctx:'Ctx',claude5h:'Claude 5h',claudewk:'Claude wk',fablewk:'Fable wk',codex5h:'Codex 5h',codexwk:'Codex wk',
  geminipro5h:'Gem Pro 5h',geminiprowk:'Gem Pro wk',geminilite:'Gem Lite',geminiflash:'Gem Flash'};

// Quota popover sections (redesign spec 5.1): four groups over the ten meterRows keys.
export const QUOTA_SECTIONS=Object.freeze([
  {title:'Active session',keys:['ctx']},
  {title:'Claude',keys:['claude5h','claudewk','fablewk']},
  {title:'Codex',keys:['codex5h','codexwk']},
  {title:'Gemini',keys:['geminipro5h','geminiprowk','geminilite','geminiflash']},
]);

// Provider entry of each meter key in the popover. The Gemini section holds two: the plan (gemini) and the API key's free
// lane (gemini_free). Only the providers in SWITCHES have an on/off switch; claude has none.
const PROVIDER_OF={claude5h:'claude',claudewk:'claude',fablewk:'claude',codex5h:'codex',codexwk:'codex',
  geminipro5h:'gemini',geminiprowk:'gemini',geminilite:'gemini_free',geminiflash:'gemini_free'};
const SWITCHES={codex:'Codex',gemini:'Gemini plan',gemini_free:'Gemini free'};

// Inline quota trigger from meterRows output. Context is not a quota: it has its own pill.
// ok: no provider meter is at 70% or more. chips: the two highest elevated meters. more: how many meters sit behind them
// (the other provider meters, or, with three or more elevated, the remaining alerts).
export function quotaSummary(rows){
  const list=(Array.isArray(rows)?rows:[]).filter(r=>r&&r.key!=='ctx');
  const hot=list.filter(r=>r.tone==='amber'||r.tone==='red').sort((a,b)=>(b.pct||0)-(a.pct||0));
  const chips=hot.slice(0,2).map(r=>({key:r.key,label:SHORT[r.key]||r.label,pct:r.pct,tone:r.tone}));
  const alerts=hot.length>2;
  return {ok:hot.length===0,chips,alerts,more:alerts?hot.length-2:list.length-chips.length};
}

const qTitles=q=>(Array.isArray(q&&q.questions)?q.questions:[]).map(x=>(x&&(x.header||x.question))||'').filter(Boolean).join(' · ');

// One line for the ticker from HX.lastDecision() (the lastdecision reply: {question, checkpoint, newest}).
export function tickerText(d){
  const EMPTY='No decision yet';
  if(!d||typeof d!=='object')return EMPTY;
  const kinds=['question','checkpoint'].filter(k=>d[k]&&typeof d[k]==='object'&&!d[k].error);
  if(!kinds.length)return EMPTY;
  const kind=kinds.includes(d.newest)?d.newest:kinds[0];
  const item=d[kind];
  if(kind==='checkpoint'){const t=String(item.title||'').trim();return t?'Checkpoint: '+t:'Checkpoint';}
  const titles=qTitles(item);
  if(item.state==='pending')return 'Waiting for your choice'+(titles?': '+titles:'');
  if(item.state==='declined')return 'Not answered'+(titles?': '+titles:'');
  const qs=Array.isArray(item.questions)?item.questions:[];
  const parts=qs.filter(x=>x&&typeof x==='object').map(x=>{
    const a=(item.answers||{})[x.question];
    return (x.header||'Answer')+': '+(a==null?'?':String(a));
  });
  return parts.length?'Decision: '+parts.join(' · '):'Decision';
}

export function pillIndex(name){return PRESET_ORDER.indexOf(name);}

export function bellText(n){const k=Number.isFinite(n)&&n>0?Math.floor(n):0;return k>99?'99+':String(k);}

// Click handlers, resolved against HX when clicked (HX.panes may be set after the header mounts).
export function actions(HX,emit){
  const hx=HX&&typeof HX==='object'?HX:{};
  const fire=typeof emit==='function'?emit:()=>{};
  const panes=()=>hx.panes&&typeof hx.panes==='object'?hx.panes:null;
  const preset=n=>{const p=panes();if(p&&typeof p.setLayout==='function')return p.setLayout(n)!==false;return false;};
  return {
    preset,
    orb:()=>preset('voice'),
    bell:()=>{
      const p=panes();
      if(p&&typeof p.show==='function')return p.show('alerts')!==false;
      if(typeof hx.showFeed==='function'){hx.showFeed('alerts');return true;}
      return false;
    },
    kbtn:()=>{fire('hx:palette');return true;},
  };
}

export function mount(HX){
  if(typeof document==='undefined'||typeof window==='undefined')return null;
  const hx=HX&&typeof HX==='object'?HX:null;
  if(!hx)return null;
  const doc=document,win=window;
  const header=doc.querySelector('header.glass');
  if(!header)return null;
  if(header.__mcHeader)return header;
  header.__mcHeader=true;

  const call=(fn,...a)=>{try{return typeof fn==='function'?fn.apply(hx,a):undefined;}catch(e){console.warn('[mc_header]',e);return undefined;}};
  const make=(tag,cls,text)=>{const n=doc.createElement(tag);if(cls)n.className=cls;if(text!=null)n.textContent=text;return n;};
  const act=actions(hx,name=>{
    try{
      const ev=typeof CustomEvent==='function'?new CustomEvent(name):{type:name};
      doc.dispatchEvent(ev);
    }catch(e){console.warn('[mc_header]',e);}
  });

  const orb=doc.getElementById('orb');
  if(orb)orb.addEventListener('click',()=>act.orb());

  const tickerWrap=(typeof header.querySelector==='function'&&header.querySelector('.brand .ticker'))||doc.querySelector('.brand .ticker');
  const ticker=doc.getElementById('ticker');
  if(ticker&&tickerWrap){
    ticker.setAttribute('aria-haspopup','dialog');
    ticker.setAttribute('aria-expanded','false');
    const pop=make('div','ld-pop glass');
    pop.hidden=true;
    pop.setAttribute('role','dialog');
    pop.setAttribute('aria-label','Last decision or checkpoint');
    const emptyNote=make('p','muted','No decision yet.');
    const setPop=open=>{
      if(open){
        // Look up #ld-body at open time (never cache: console.js fills it and mc_panes may move timeline nodes).
        const ldBody=doc.getElementById('ld-body');
        if(ldBody){
          if(emptyNote.parentNode===pop)emptyNote.remove();
          if(ldBody.parentNode!==pop)pop.appendChild(ldBody);
        }else if(emptyNote.parentNode!==pop){
          pop.appendChild(emptyNote);
        }
      }
      pop.hidden=!open;
      ticker.setAttribute('aria-expanded',open?'true':'false');
    };
    ticker.addEventListener('click',e=>{if(e&&typeof e.stopPropagation==='function')e.stopPropagation();setPop(pop.hidden);});
    doc.addEventListener('pointerdown',e=>{if(!pop.hidden&&!(tickerWrap.contains&&tickerWrap.contains(e.target)))setPop(false);},true);
    win.addEventListener('keydown',e=>{if(e&&e.key==='Escape'&&!pop.hidden)setPop(false);});
    tickerWrap.appendChild(pop);
  }

  const gauges=doc.getElementById('gauges');
  const meterEls=new Map();
  let trigger=null,pop=null,ctxPill=null,ctxText=null,guardLine=null,guardTxt=null,qOpen=false;
  // Provider switches: name -> {btn, on, busy}; on is null until the backend has reported it (the button is disabled then).
  const switches=new Map();
  let switchErr=null,switchEpoch=0,switchLoading=false;
  // One backend call over the console's frame channel; resolves to the route's JSON result.
  async function api(method,path,body){
    if(typeof hx.feedRequest!=='function')throw new Error('backend not connected');
    const reply=await hx.feedRequest('api',body===undefined?{method,path}:{method,path,body});
    if(!reply||reply.type==='error')throw new Error((reply&&reply.message)||'no reply from the backend');
    return reply.result;
  }
  function paintSwitch(s){
    const known=typeof s.on==='boolean';
    s.btn.textContent=known?(s.on?'On':'Off'):'–';
    s.btn.setAttribute('aria-checked',s.on===true?'true':'false');
    s.btn.disabled=!known||s.busy;
    s.btn.title=known?SWITCHES[s.name]+' is '+(s.on?'on':'off')+'; click to turn it '+(s.on?'off':'on'):'State not known yet';
    s.btn.style.color=s.on?'var(--ok)':'var(--ink-secondary)';
    s.btn.style.opacity=s.btn.disabled?'.5':'1';
  }
  function showSwitchError(text){
    if(!switchErr)return;
    switchErr.textContent=text;switchErr.hidden=!text;
  }
  // Read only. A reply that overlaps a click is dropped: it may hold the state from before the change.
  async function loadSwitches(){
    if(switchLoading||!switches.size)return;
    switchLoading=true;
    const epoch=switchEpoch;
    try{
      const got=await api('GET','/api/providers/switches');
      if(epoch!==switchEpoch)return;
      for(const s of switches.values()){
        const on=got&&got[s.name]&&got[s.name].on;
        if(typeof on==='boolean'&&on!==s.on){s.on=on;paintSwitch(s);}
      }
    }catch{/* offline: keep the last known state; the next open or poll asks again */}
    finally{switchLoading=false;}
  }
  // The only sender of a provider change; called from the switch's click listener alone.
  async function clickSwitch(s){
    if(s.busy||typeof s.on!=='boolean')return;
    const on=!s.on;
    s.busy=true;switchEpoch++;showSwitchError('');paintSwitch(s);
    try{
      const got=await api('POST','/api/provider/switch',{name:s.name,on});
      if(!got||got.ok!==true)throw new Error((got&&got.error)||'provider switch failed');
      s.on=on;
    }catch(e){showSwitchError(String((e&&e.message)||e));}
    finally{s.busy=false;switchEpoch++;paintSwitch(s);}
  }
  // One provider entry: the switch line (switchable providers only) above that provider's meters.
  function providerEntry(name){
    const entry=make('div');entry.dataset.provider=name;
    if(!Object.hasOwn(SWITCHES,name))return entry;
    const line=make('div'),btn=make('button','mini');
    Object.assign(line.style,{display:'flex',alignItems:'center',justifyContent:'space-between',marginBottom:'4px',font:'500 12px var(--sans)'});
    btn.type='button';btn.setAttribute('role','switch');btn.setAttribute('aria-label',SWITCHES[name]+' provider');
    const s={name,btn,on:null,busy:false};
    btn.addEventListener('click',()=>clickSwitch(s));
    switches.set(name,s);paintSwitch(s);
    line.appendChild(make('span',null,SWITCHES[name]));line.appendChild(btn);
    entry.appendChild(line);
    return entry;
  }
  if(gauges){
    gauges.setAttribute('role','group');
    gauges.setAttribute('aria-label','Allowance');
    // Context pill and the quota trigger stay in the bar; the ten meters live in the popover.
    ctxPill=make('div','ctxpill');ctxPill.id='ctx-pill';
    ctxText=make('span','ctxtxt','Ctx –');
    ctxPill.appendChild(ctxText);
    trigger=make('button','quota-trigger');trigger.id='quota-trigger';trigger.type='button';
    trigger.setAttribute('aria-haspopup','dialog');trigger.setAttribute('aria-expanded','false');
    pop=make('div','quota-pop');pop.id='quota-pop';pop.hidden=true;
    pop.setAttribute('role','dialog');pop.setAttribute('aria-label','Allowance meters');
    const byKey=new Map(meterRows([],null).map(r=>[r.key,r]));
    for(const sec of QUOTA_SECTIONS){
      const box=make('section','qsec');
      box.appendChild(make('h4',null,sec.title));
      let entry=null;
      for(const key of sec.keys){
        const r=byKey.get(key);if(!r)continue;
        const g=make('div','gauge');g.dataset.key=r.key;
        const row=make('div','row');
        const lab=make('span',null,r.label),sub=make('span','sub',''),val=make('b',null,'–');
        row.appendChild(lab);row.appendChild(sub);row.appendChild(val);
        const trk=make('div','trk'),fill=make('div','val');
        trk.appendChild(fill);
        g.appendChild(row);g.appendChild(trk);
        const name=PROVIDER_OF[key];
        if(name&&(!entry||entry.dataset.provider!==name)){entry=providerEntry(name);box.appendChild(entry);}
        (name?entry:box).appendChild(g);
        meterEls.set(r.key,{g,val,fill,sub});
      }
      pop.appendChild(box);
    }
    switchErr=make('div',null,'');switchErr.hidden=true;switchErr.setAttribute('role','alert');
    Object.assign(switchErr.style,{color:'var(--crit)',font:'500 12px var(--sans)',overflowWrap:'anywhere'});
    pop.appendChild(switchErr);
    guardLine=make('div','qfoot');guardTxt=make('span','qguard','Spend guard: –');guardLine.appendChild(guardTxt);
    const more=make('button','qmore','Usage details');more.type='button';
    more.addEventListener('click',()=>{const s=doc.getElementById('menustatus');if(s)s.click();});
    guardLine.appendChild(more);
    pop.appendChild(guardLine);
    gauges.appendChild(ctxPill);gauges.appendChild(trigger);gauges.appendChild(pop);
    const setQ=open=>{
      qOpen=!!open;pop.hidden=!qOpen;
      trigger.setAttribute('aria-expanded',qOpen?'true':'false');
      if(qOpen)loadSwitches();
    };
    trigger.addEventListener('click',e=>{if(e&&typeof e.stopPropagation==='function')e.stopPropagation();setQ(pop.hidden);});
    doc.addEventListener('pointerdown',e=>{if(!pop.hidden&&!(gauges.contains&&gauges.contains(e.target)))setQ(false);},true);
    win.addEventListener('keydown',e=>{if(e&&e.key==='Escape'&&!pop.hidden)setQ(false);});
  }

  const bell=doc.getElementById('bell');
  const bellN=doc.getElementById('bellN');
  if(bell)bell.addEventListener('click',()=>act.bell());

  const kbtn=doc.getElementById('kbtn');
  if(kbtn)kbtn.addEventListener('click',()=>act.kbtn());

  function ctxRow(){
    const rows=call(hx.fleet)||[],s=call(hx.session);
    return Array.isArray(rows)?rows.find(r=>r&&r.session===s)||null:null;
  }
  function renderMeters(){
    if(!gauges)return;
    const rows=meterRows(call(hx?.allowance),ctxRow(),undefined,hx?.forecast);
    for(const r of rows){
      const e=meterEls.get(r.key);if(!e)continue;
      e.g.classList.toggle('tone-amber',r.tone==='amber');
      e.g.classList.toggle('tone-red',r.tone==='red');
      e.g.classList.toggle('tone-none',r.tone==='none');
      e.g.classList.toggle('hot',r.tone==='red');
      e.g.classList.toggle('fc-watch',r.forecast==='watch');
      e.g.classList.toggle('fc-hard',r.forecast==='hard');
      e.val.textContent=r.pct==null?'–':r.pct+'%';
      e.fill.style.width=(r.pct==null?0:r.pct)+'%';
      e.g.title=r.tip;
      if(e.sub.textContent!==r.sub)e.sub.textContent=r.sub;
    }
    const c=rows.find(r=>r.key==='ctx');
    if(ctxPill&&c){
      const t='Ctx '+(c.pct==null?'–':c.pct+'%')+(c.sub?' · '+c.sub:'');
      if(ctxText.textContent!==t)ctxText.textContent=t;
      ctxPill.classList.toggle('tone-amber',c.tone==='amber');
      ctxPill.classList.toggle('tone-red',c.tone==='red');
      ctxPill.classList.toggle('tone-none',c.tone==='none');
      ctxPill.title=c.tip;
    }
    if(trigger){
      // Glance strip (owner 2026-12-22): every provider meter stays visible in the bar; the popover adds reset timers.
      const list=rows.filter(r=>r.key!=='ctx');
      // The tip and forecast are part of the key so the clock mark and "runs out" text never go stale.
      const key=list.map(r=>r.key+':'+r.pct+r.tone+r.forecast+r.tip).join(',');
      if(trigger.__key!==key){
        trigger.__key=key;
        trigger.textContent='';
        trigger.classList.toggle('ok',!list.some(r=>r.tone==='amber'||r.tone==='red'));
        for(const r of list){
          const chip=make('span','qm tone-'+r.tone);chip.title=r.tip;
          if(r.forecast==='watch')chip.classList.add('fc-watch');
          if(r.forecast==='hard')chip.classList.add('fc-hard');
          chip.appendChild(make('span','qml',SHORT[r.key]||r.label));
          chip.appendChild(make('b',null,r.pct==null?'–':r.pct+'%'));
          const bar=make('i','qbar'),fill=make('i','qfill');fill.style.width=(r.pct==null?0:r.pct)+'%';
          bar.appendChild(fill);chip.appendChild(bar);
          trigger.appendChild(chip);
        }
        trigger.appendChild(make('span','qcaret','▾'));
      }
    }
    if(guardLine){
      const b=call(hx.spendGuard);
      const t='Spend guard: '+(b?b:'OK');
      if(guardTxt.textContent!==t)guardTxt.textContent=t;
      guardLine.classList.toggle('red',!!b);
    }
  }
  function renderTicker(){
    if(!ticker)return;
    const t=tickerText(call(hx.lastDecision));
    if(ticker.textContent!==t)ticker.textContent=t;
    ticker.title=t;
  }
  function renderBell(){
    const raw=Number(call(hx.alertCount))||0;
    const n=Number.isFinite(raw)&&raw>0?Math.floor(raw):0;
    if(bellN){
      bellN.textContent=bellText(n);
      bellN.hidden=n===0;
    }
    if(bell){
      bell.classList.toggle('has-alerts',n>0);
      bell.title=n?n+' alert'+(n===1?'':'s'):'No alerts';
    }
  }
  function refresh(){renderMeters();renderTicker();renderBell();}

  doc.addEventListener('hx:frame',e=>{const t=e.detail&&e.detail.type;if(t==='limits'||t==='inventory')refresh();});
  // Ticker and bell have no frame of their own; a slow poll keeps them current (skipped while hidden).
  const schedule=typeof win.setInterval==='function'?win.setInterval.bind(win):setInterval;
  // The meters re-render too so the reset countdowns tick between limits frames.
  const poll=schedule(()=>{if(!doc.hidden){renderMeters();renderTicker();renderBell();if(qOpen)loadSwitches();}},2000);
  if(poll&&typeof poll.unref==='function')poll.unref();
  refresh();
  loadSwitches();
  return header;
}
