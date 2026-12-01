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
export function meterRows(allowance,ctx,now){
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
    const tip=pct==null?m.label+': no data':m.label+': '+pct+'% used'+(reset?' · '+reset:'');
    return {key:m.key,label:m.label,pct,tone:toneOf(pct),tip,sub:r?countdown(r.resetAt,now):''};
  });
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
  if(kind==='checkpoint'){const t=String(item.title||'').trim(),l=typeof item.latest==='string'?item.latest.trim():'',s=t&&l?t+' · '+l:t||l;return s?'Checkpoint: '+s:'Checkpoint';}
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
  if(gauges){
    gauges.setAttribute('role','group');
    gauges.setAttribute('aria-label','Allowance');
    for(const r of meterRows([],null)){
      const g=make('div','gauge');g.dataset.key=r.key;
      const row=make('div','row');
      const lab=make('span',null,r.label),val=make('b',null,'–');
      row.appendChild(lab);row.appendChild(val);
      const trk=make('div','trk'),fill=make('div','val');
      trk.appendChild(fill);
      const sub=make('div','sub','');
      g.appendChild(row);g.appendChild(trk);g.appendChild(sub);
      gauges.appendChild(g);
      meterEls.set(r.key,{g,val,fill,sub});
    }
    gauges.addEventListener('click',()=>{const s=doc.getElementById('menustatus');if(s)s.click();});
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
    for(const r of meterRows(call(hx.allowance),ctxRow())){
      const e=meterEls.get(r.key);if(!e)continue;
      e.g.classList.toggle('tone-amber',r.tone==='amber');
      e.g.classList.toggle('tone-red',r.tone==='red');
      e.g.classList.toggle('tone-none',r.tone==='none');
      e.g.classList.toggle('hot',r.tone==='red');
      e.val.textContent=r.pct==null?'–':r.pct+'%';
      e.fill.style.width=(r.pct==null?0:r.pct)+'%';
      e.g.title=r.tip;
      if(e.sub.textContent!==r.sub)e.sub.textContent=r.sub;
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
  const poll=schedule(()=>{if(!doc.hidden){renderMeters();renderTicker();renderBell();}},2000);
  if(poll&&typeof poll.unref==='function')poll.unref();
  refresh();
  return header;
}
