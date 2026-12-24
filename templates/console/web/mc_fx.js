// mc_fx: motion primitives, button ripple/magnetic/spotlight (.btn and .kbd), flying toasts and boot overlay text.
// No static imports and no DOM/window access at top level. Pure logic is exported; all DOM work happens inside mount(HX).

const num=(v,d=0)=>Number.isFinite(v)?v:d;
const clamp01=v=>Math.min(1,Math.max(0,num(v)));

// One frame clock for every mc module.
export function frameInterval({focused=true,visible=true,reduced=false}={}){
  if(reduced||!visible)return Infinity;
  return focused?33:1000;
}

const rectOf=r=>({
  left:num(r&&(r.left??r.x)),
  top:num(r&&(r.top??r.y)),
  width:num(r&&r.width),
  height:num(r&&r.height),
});

// FLIP: transform that maps the element's last box back onto its first box.
export function flipDelta(first,last){
  const a=rectOf(first),b=rectOf(last);
  return {
    dx:a.left-b.left,
    dy:a.top-b.top,
    sx:b.width?a.width/b.width:1,
    sy:b.height?a.height/b.height:1,
  };
}

// Pull toward the pointer: offset of (x,y) from the rect centre, scaled by strength.
export function magnetOffset(rect,x,y,strength=0.2){
  const r=rectOf(rect),s=num(strength);
  return {x:(num(x)-(r.left+r.width/2))*s,y:(num(y)-(r.top+r.height/2))*s};
}

// Eased (cubic ease-out) value between from and to; t is clamped to [0,1].
export function countUp(from,to,t){
  const k=clamp01(t);
  if(k===1)return to;
  return from+(to-from)*(1-(1-k)**3);
}

export function gaugeTone(pct){
  const p=num(Number(pct));
  if(p>=90)return 'red';
  if(p>=70)return 'amber';
  return 'ok';
}

const centreOf=r=>{
  if(!r)return {x:0,y:0};
  if(Number.isFinite(r.width)||Number.isFinite(r.height)){
    const left=num(r.left??r.x),top=num(r.top??r.y);
    return {x:left+num(r.width)/2,y:top+num(r.height)/2};
  }
  return {x:num(r.x),y:num(r.y)};
};

// Quadratic flight from a point (or rect centre) to the centre of toRect,
// arcing upward by a lift that grows with distance.
export function toastPath(from,toRect){
  const start=centreOf(from),end=centreOf(toRect);
  const dist=Math.hypot(end.x-start.x,end.y-start.y);
  const lift=Math.min(220,Math.max(40,dist*0.3));
  const control={x:(start.x+end.x)/2,y:Math.min(start.y,end.y)-lift};
  return {start,control,end};
}

export function bezierPoint(path,k){
  const t=clamp01(k),u=1-t,{start:s,control:c,end:e}=path;
  return {x:u*u*s.x+2*u*t*c.x+t*t*e.x,y:u*u*s.y+2*u*t*c.y+t*t*e.y};
}

const KIND_TARGET=Object.freeze({
  permission:'terminal',input:'terminal',attention:'terminal',
  spend:'alerts',limits:'alerts',gpu:'comfy',
  scout:'scout',
  run:'runs',runs:'runs',tailrun:'runs',log:'logs',logs:'logs',
  hunyuan:'hunyuan',comfy:'comfy',images:'review',review:'review',llm:'llm',
  codexdiff:'codexdiff',codexqueue:'codexqueue',jobqueue:'jobqueue',agents:'agenttree',agenttree:'agenttree',
  checkpoint:'cptimeline',cptimeline:'cptimeline',core:'core',core_activity:'core',
});

// Pane id for a frame, an alert or a bare kind string. Unknown input goes to 'alerts'.
export function toastTarget(frame){
  const keys=typeof frame==='string'?[frame]:frame&&typeof frame==='object'?[frame.kind,frame.attention,frame.type]:[];
  for(const k of keys)if(typeof k==='string'&&Object.prototype.hasOwnProperty.call(KIND_TARGET,k))return KIND_TARGET[k];
  return 'alerts';
}

// True when an HX.conn() payload carries a transient status message rather than the steady connected/offline line.
export function isTransientConn(conn){
  const raw=typeof conn==='string'?conn:conn&&typeof conn==='object'&&typeof conn.text==='string'?conn.text:'';
  const text=raw.trim();
  if(!text)return false;
  if(/^(?:connected|offline)(?:\s*·.*)?$/i.test(text))return false;
  return true;
}

export function connToastTarget(text){
  const s=String(text||'').toLowerCase();
  if(/\bspend\b/.test(s))return 'alerts';
  if(/\bcomfy\b/.test(s))return 'comfy';
  if(/\b(?:log|tail)\b/.test(s))return 'logs';
  return 'terminal';
}

export function bootText(text){
  const clean=String(text??'').trim().replace(/[.…]+$/,'').trim();
  if(!clean)return 'MISSION CONTROL · ONLINE';
  if(/^mission control\b/i.test(clean))return clean;
  return 'MISSION CONTROL · '+clean;
}

function unref(h){if(h&&typeof h.unref==='function')h.unref();return h;}

// Shared ticker. Subscribers get (now, dt) at frameInterval(state()).
// When the interval is Infinity (hidden or reduced) no subscriber runs, and the
// ticker polls state again after 1000 ms. It runs only while it has subscribers.
export function createTicker({now=()=>Date.now(),schedule=(fn,ms)=>unref(setTimeout(fn,ms)),cancel=h=>clearTimeout(h),state=()=>({})}={}){
  const subs=new Set();
  let handle=null,running=false,last=null;
  const interval=()=>frameInterval(state()||{});
  const arm=()=>{
    const ms=interval();
    handle=schedule(step,Number.isFinite(ms)?ms:1000);
  };
  const tick=()=>{
    if(!Number.isFinite(interval())){last=null;return false;}
    const t=now(),dt=last==null?0:t-last;last=t;
    for(const fn of [...subs]){try{fn(t,dt);}catch(e){/* one bad subscriber must not stop the clock */}}
    return true;
  };
  function step(){
    handle=null;
    if(!running)return;
    tick();
    if(running)arm();
  }
  const start=()=>{if(running)return;running=true;last=null;arm();};
  const stop=()=>{running=false;last=null;if(handle!=null){try{cancel(handle);}catch(e){}handle=null;}};
  const subscribe=fn=>{
    if(typeof fn!=='function')return ()=>{};
    subs.add(fn);start();
    return ()=>{subs.delete(fn);if(!subs.size)stop();};
  };
  return {subscribe,start,stop,tick,interval,get running(){return running;},get size(){return subs.size;}};
}

const MAGNET_SEL='.btn, .kbd';
const RIPPLE_SEL='.btn, .kbd, .dk, .layouts button, .sess, button.mini';
const TOAST_HOLD_MS=2600,TOAST_OUT_MS=500,FLY_MS=700,MAX_TOASTS=4,MAX_FLIGHTS=4;

const cssEscape=id=>typeof CSS!=='undefined'&&typeof CSS.escape==='function'?CSS.escape(id):String(id).replace(/[^a-zA-Z0-9_-]/g,'\\$&');
const setVar=(el,k,v)=>{if(!el||!el.style)return;if(typeof el.style.setProperty==='function')el.style.setProperty(k,v);else el.style[k]=v;};
const clearVar=(el,k)=>{if(!el||!el.style)return;if(typeof el.style.removeProperty==='function')el.style.removeProperty(k);else delete el.style[k];};

export function mount(HX,opts={}){
  const hx=HX&&typeof HX==='object'?HX:{};
  const doc=typeof document!=='undefined'?document:null;
  const win=typeof window!=='undefined'?window:null;
  const mq=win&&typeof win.matchMedia==='function'?win.matchMedia('(prefers-reduced-motion: reduce)'):null;
  const reduced=()=>!!(mq&&mq.matches);
  const raf=win&&win.requestAnimationFrame?f=>win.requestAnimationFrame(f):f=>unref(setTimeout(f,16));
  const call=(fn,...a)=>{try{return typeof fn==='function'?fn(...a):undefined;}catch(e){console.warn('[mc_fx]',e);}};

  const ticker=opts&&opts.ticker&&typeof opts.ticker.subscribe==='function'?opts.ticker:createTicker({
    now:()=>(typeof performance!=='undefined'?performance.now():Date.now()),
    state:()=>({
      focused:doc&&typeof doc.hasFocus==='function'?doc.hasFocus():true,
      visible:doc?doc.visibilityState!=='hidden':true,
      reduced:reduced(),
    }),
  });

  function flip(elements,mutate){
    const list=elements==null?[]:typeof elements[Symbol.iterator]==='function'?[...elements]:[elements];
    const els=list.filter(el=>el&&typeof el.getBoundingClientRect==='function');
    if(reduced()||!els.length)return typeof mutate==='function'?mutate():undefined;
    const first=els.map(el=>el.getBoundingClientRect());
    const out=typeof mutate==='function'?mutate():undefined;
    els.forEach((el,i)=>{
      if(el.isConnected===false||typeof el.animate!=='function')return;
      const d=flipDelta(first[i],el.getBoundingClientRect());
      if(Math.abs(d.dx)<0.5&&Math.abs(d.dy)<0.5&&Math.abs(d.sx-1)<0.01&&Math.abs(d.sy-1)<0.01)return;
      el.animate([
        {transformOrigin:'0 0',transform:`translate(${d.dx}px,${d.dy}px) scale(${d.sx},${d.sy})`},
        {transformOrigin:'0 0',transform:'none'},
      ],{duration:260,easing:'cubic-bezier(.2,.8,.2,1)'});
    });
    return out;
  }

  // Ripple is drawn in a fixed overlay over the target so #bellN and other overflow elements are never clipped.
  function ripple(el,ev){
    if(!doc||!el||reduced()||typeof el.getBoundingClientRect!=='function')return null;
    const r=el.getBoundingClientRect();
    if(!r.width||!r.height)return null;
    const box=doc.createElement('span');
    box.className='mc-ripple';
    box.setAttribute('aria-hidden','true');
    const cs=win&&typeof win.getComputedStyle==='function'?win.getComputedStyle(el):null;
    Object.assign(box.style,{left:r.left+'px',top:r.top+'px',width:r.width+'px',height:r.height+'px',borderRadius:cs?cs.borderRadius:''});
    const wave=doc.createElement('span');
    wave.className='mc-ripple-wave';
    const size=Math.hypot(r.width,r.height)*2;
    const x=ev&&Number.isFinite(ev.clientX)?ev.clientX-r.left:r.width/2;
    const y=ev&&Number.isFinite(ev.clientY)?ev.clientY-r.top:r.height/2;
    Object.assign(wave.style,{width:size+'px',height:size+'px',left:x-size/2+'px',top:y-size/2+'px'});
    box.appendChild(wave);
    (doc.body||doc.documentElement).appendChild(box);
    const done=()=>box.remove();
    wave.addEventListener('animationend',done,{once:true});
    unref(setTimeout(done,900));
    return box;
  }

  // Magnetic pull sets --mx/--my (read by console.css .btn and mc_fx.css .kbd).
  const pulled=new WeakSet();
  function magnetic(el,x,y,strength=0.18){
    if(!el||!el.style)return;
    if(reduced()||x==null){
      if(pulled.has(el)){clearVar(el,'--mx');clearVar(el,'--my');pulled.delete(el);}
      return;
    }
    const o=magnetOffset(el.getBoundingClientRect(),x,y,strength);
    const cap=v=>Math.max(-6,Math.min(6,v));
    setVar(el,'--mx',cap(o.x).toFixed(2)+'px');
    setVar(el,'--my',cap(o.y).toFixed(2)+'px');
    pulled.add(el);
  }

  // Spotlight sets --hx/--hy (read by console.css .btn::before and mc_fx.css .kbd::before).
  function spotlight(el,x,y){
    if(!el||!el.style)return;
    if(reduced()||x==null){clearVar(el,'--hx');clearVar(el,'--hy');return;}
    const r=el.getBoundingClientRect();
    setVar(el,'--hx',(x-r.left).toFixed(1)+'px');
    setVar(el,'--hy',(y-r.top).toFixed(1)+'px');
  }

  // ---- boot overlay text ----
  const bootEl=doc?doc.getElementById('boot'):null;
  const bootMsg=doc?doc.getElementById('boot-msg'):null;
  let bootBusy=false;
  function boot(text){
    if(text==null){
      if(bootEl)bootEl.classList.add('gone');
      return '';
    }
    const formatted=bootText(text);
    if(bootMsg&&bootMsg.textContent!==formatted){
      bootBusy=true;
      try{bootMsg.textContent=formatted;}finally{bootBusy=false;}
    }
    return formatted;
  }
  if(bootMsg){
    boot(bootMsg.textContent);
    if(typeof MutationObserver==='function'){
      new MutationObserver(()=>{if(!bootBusy&&bootMsg.textContent)boot(bootMsg.textContent);})
        .observe(bootMsg,{childList:true,characterData:true,subtree:true});
    }
  }

  // ---- toasts that fly to their pane ----
  const flights=new Set();
  let flightUnsub=null;
  const body=doc?(doc.body||doc.documentElement):null;

  function toastHost(){
    if(!doc||!body)return null;
    let host=doc.getElementById('toasts');
    if(!host){
      host=doc.createElement('div');
      host.id='toasts';
      host.className='toasts';
      host.setAttribute('aria-live','polite');
      body.appendChild(host);
    }
    return host;
  }
  const usable=el=>{
    if(!el||typeof el.getBoundingClientRect!=='function'||el.isConnected===false)return null;
    if(el.classList&&el.classList.contains('hidden'))return null;
    const r=el.getBoundingClientRect();
    return r.width>0&&r.height>0?r:null;
  };
  const chipOf=id=>{
    if(!doc||typeof doc.querySelector!=='function')return null;
    try{return doc.querySelector(`#tray .chip[data-pane="${cssEscape(id)}"]`);}catch(e){return null;}
  };
  function targetRect(id){
    if(!id)return null;
    const p=hx.panes&&call(hx.panes.get,id);
    const pr=usable(p&&(p.pane||p.el));
    if(pr)return pr;
    return usable(chipOf(id));
  }
  const flash=id=>{if(id&&hx.panes)call(hx.panes.flash,id);};

  function stepFlights(now){
    for(const f of [...flights]){
      if(f.start==null)f.start=now;
      const k=(now-f.start)/f.dur;
      const e=1-(1-Math.min(1,k))**2;
      const pt=bezierPoint(f.path,e);
      f.el.style.transform=`translate(${pt.x.toFixed(1)}px,${pt.y.toFixed(1)}px) translate(-50%,-50%)`;
      f.el.style.opacity=String(Math.max(0.2,1-0.8*e));
      if(k>=1){flights.delete(f);f.el.remove();flash(f.id);}
    }
    if(!flights.size&&flightUnsub){flightUnsub();flightUnsub=null;}
  }

  function toastTone(text,kind){
    if(kind==='spend'||kind==='permission'||/\b(fail(?:ed)?|error|denied|discarded|too large)\b/i.test(text))return 'err';
    if(kind==='waiting'||kind==='input'||kind==='limits'||kind==='gpu'||/\b(reattach|busy|limit)\b/i.test(text))return 'warn';
    return 'info';
  }

  function toast(alertOrText,targetId,toastOpts={}){
    const host=toastHost();
    if(!host)return null;
    const isStr=typeof alertOrText==='string';
    const obj=!isStr&&alertOrText&&typeof alertOrText==='object'?alertOrText:{};
    const msg=String(isStr?alertOrText:(obj.text||obj.message||'Alert')).trim().slice(0,120);
    if(!msg)return null;
    let id=typeof targetId==='string'&&targetId?targetId:(isStr?connToastTarget(msg):toastTarget(obj));
    const tone=toastOpts.tone||toastTone(msg,obj.kind);

    while(host.children.length>=MAX_TOASTS)host.children[0].remove();
    const el=doc.createElement('div');
    el.className='toast glass'+(tone!=='info'?' '+tone:'');
    el.setAttribute('role','status');
    const dot=doc.createElement('i');dot.setAttribute('aria-hidden','true');
    const span=doc.createElement('span');span.textContent=msg;
    el.appendChild(dot);el.appendChild(span);
    host.appendChild(el);

    const holdMs=Number.isFinite(toastOpts.holdMs)?Math.max(0,toastOpts.holdMs):TOAST_HOLD_MS;
    const flyMs=Number.isFinite(toastOpts.flyMs)&&toastOpts.flyMs>0?toastOpts.flyMs:FLY_MS;

    const launch=()=>{
      let rect=targetRect(id);
      if(!rect&&id!=='alerts'){id='alerts';rect=targetRect(id);}
      const smooth=ticker&&!reduced()&&Number(call(ticker.interval))<=50;
      const tr=typeof el.getBoundingClientRect==='function'?el.getBoundingClientRect():null;
      const from=tr&&tr.width>0?{x:tr.left,y:tr.top+tr.height/2}:{x:(win?.innerWidth||800)-180,y:84};
      if(rect&&tr&&tr.width>0){
        const end=centreOf(rect);
        setVar(el,'--fx',(end.x-from.x).toFixed(0)+'px');
        setVar(el,'--fy',(end.y-from.y).toFixed(0)+'px');
      }
      if(rect&&smooth&&flights.size<MAX_FLIGHTS&&body){
        const flyer=doc.createElement('div');
        flyer.className='flyer mc-flying'+(tone!=='info'?' '+tone:'');
        flyer.setAttribute('aria-hidden','true');
        const path=toastPath(from,rect);
        flyer.style.transform=`translate(${path.start.x.toFixed(1)}px,${path.start.y.toFixed(1)}px) translate(-50%,-50%)`;
        body.appendChild(flyer);
        flights.add({el:flyer,id,path,start:null,dur:flyMs});
        if(!flightUnsub)flightUnsub=ticker.subscribe(stepFlights);
      }else{
        flash(id);
      }
      el.classList.add('out');
      if(reduced()||holdMs===0)el.remove();
      else unref(setTimeout(()=>el.remove(),TOAST_OUT_MS));
    };

    if(holdMs===0)launch();
    else unref(setTimeout(launch,holdMs));
    return el;
  }

  hx.fx={flip,ripple,magnetic,spotlight,countUp,ticker,reduced,toast,boot};

  if(doc&&typeof doc.addEventListener==='function'){
    const matchOf=(t,sel)=>(t&&typeof t.closest==='function'?t.closest(sel):null);
    let current=null,pending=null,queued=false;
    const release=()=>{if(current){magnetic(current,null);spotlight(current,null);current=null;}};

    doc.addEventListener('pointerdown',ev=>{
      const b=matchOf(ev.target,RIPPLE_SEL);
      if(b&&!b.disabled&&!reduced())ripple(b,ev);
    },{passive:true,capture:true});
    doc.addEventListener('pointermove',ev=>{
      if(reduced()){release();return;}
      const b=matchOf(ev.target,MAGNET_SEL);
      if(b!==current)release();
      if(!b||b.disabled)return;
      current=b;pending=ev;
      if(queued)return;
      queued=true;
      raf(()=>{
        queued=false;
        if(!current||!pending||reduced())return;
        magnetic(current,pending.clientX,pending.clientY);
        spotlight(current,pending.clientX,pending.clientY);
      });
    },{passive:true});
    doc.addEventListener('pointerout',ev=>{
      if(current&&!(ev.relatedTarget&&typeof current.contains==='function'&&current.contains(ev.relatedTarget)))release();
    },{passive:true});

    // Transient status text via hx:conn -> toast.
    let lastConnText='',lastConnAt=0;
    doc.addEventListener('hx:conn',e=>{
      const d=e&&e.detail;
      if(!isTransientConn(d))return;
      if(bootEl&&!bootEl.classList.contains('gone')&&!bootEl.classList.contains('done'))return;
      const text=String(d.text).trim(),now=Date.now();
      if(text===lastConnText&&now-lastConnAt<1500)return;
      lastConnText=text;lastConnAt=now;
      toast(text,connToastTarget(text));
    });

    // New alerts on hx:frame -> toast flying to the alert's pane.
    let lastCount=Number(call(hx.alertCount))||0;
    const seenAlerts=new Set();
    const alertId=a=>a&&(a.key||a.text||'');
    for(const a of call(hx.alerts)||[])if(a&&!a.dismissed)seenAlerts.add(alertId(a));

    function pickNewAlert(){
      const list=call(hx.alerts);
      if(!Array.isArray(list))return null;
      const active=list.filter(a=>a&&!a.dismissed);
      const fresh=active.find(a=>!seenAlerts.has(alertId(a)));
      seenAlerts.clear();
      for(const a of active)seenAlerts.add(alertId(a));
      return fresh||active[0]||null;
    }

    doc.addEventListener('hx:frame',e=>{
      const m=e&&e.detail;if(!m)return;
      const n=Number(call(hx.alertCount))||0;
      if(n>lastCount)toast(pickNewAlert()||m);
      else if(n<lastCount)pickNewAlert();
      lastCount=n;
    });

    if(mq){
      const onChange=()=>{
        if(!mq.matches)return;
        release();
        for(const f of flights){f.el.remove();flash(f.id);}
        flights.clear();
        if(flightUnsub){flightUnsub();flightUnsub=null;}
      };
      if(typeof mq.addEventListener==='function')mq.addEventListener('change',onChange);
      else if(typeof mq.addListener==='function')mq.addListener(onChange);
    }
  }
  return hx.fx;
}
