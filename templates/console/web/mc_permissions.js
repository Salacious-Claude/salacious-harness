// Permission details stay in text nodes; capabilities only travel in decision requests.
export function mount(HX){
  if(typeof document==='undefined'||!HX)return null;
  const doc=document, pending=new Map(), resolved=new Set();
  const request=(type,data={})=>Promise.resolve().then(()=> (HX.permissionRequest||HX.feedRequest)(type,data)).then(r=>{if(r?.type==='error')throw Error(r.message);return r;});
  const el=(tag,text,cls)=>{const n=doc.createElement(tag);if(text!=null)n.textContent=String(text);if(cls)n.className=cls;return n;};
  let active=null,view=null,previous=null,connected=false,epoch=0,disposed=false;
  // Owner 2026-11-23: while the approval prompt shows, the keyboard is disabled (mouse only), so typing
  // meant for the terminal can neither reach the pane nor press Allow/Deny.
  const keyEvents=['keydown','keypress','keyup'];
  function swallow(e){e.preventDefault?.();e.stopImmediatePropagation?.();e.stopPropagation?.();}
  function blockKeys(on){for(const k of keyEvents)(on?doc.addEventListener:doc.removeEventListener).call(doc,k,swallow,true);}
  function close(){if(view)blockKeys(false);view?.overlay.remove();view=null;active=null;if(previous?.isConnected!==false)previous?.focus?.();previous=null;}
  function remove(id){resolved.add(id);pending.delete(id);if(active===id)close();render();}
  function render(){
    if(disposed)return;
    if(view){view.count.textContent='1 of '+pending.size;return;}
    const p=pending.values().next().value;if(!p)return;
    active=p.permission;previous=doc.activeElement;
    const overlay=el('div',null,'mp-overlay console-overlay'),box=el('section',null,'mp-dialog');
    box.tabIndex=-1;box.setAttribute('role','dialog');box.setAttribute('aria-modal','true');box.setAttribute('aria-labelledby','mp-title');
    const title=el('h2','Claude wants to use '+p.tool);title.id='mp-title';
    const count=el('p','1 of '+pending.size),clock=el('p'),error=el('p','','mp-error');error.setAttribute('role','alert');
    const detail=el('pre',p.detail,'mp-detail'),actions=el('div',null,'mp-actions');
    const always=el('button','Allow always'),once=el('button','Allow once'),deny=el('button','Deny'),buttons=[always,once,deny];
    for(const b of buttons)b.type='button';always.disabled=!p.forever_ok;
    const hint=el('p',p.forever_ok?'':'Allow always is unavailable for this tool.');hint.id='mp-hint';always.setAttribute('aria-describedby',hint.id);
    actions.append(...buttons);box.append(title,el('p',p.project_name+' · '+String(p.session_id||'').slice(0,8)),count,el('p',p.label),detail,clock,hint,error,actions);overlay.append(box);doc.body.append(overlay);
    const current=view={overlay,count,clock,busy:false};
    async function decide(decision){
      if(current.busy||view!==current)return;current.busy=true;buttons.forEach(b=>b.disabled=true);box.focus();error.textContent='';
      try{await request('permissiondecide',{permission:p.permission,capability:p.capability,decision});remove(p.permission);}
      catch(e){if(view!==current)return;if(/(?:prompt|permission).*(?:gone|no longer pending|not found)/i.test(e.message||'')){remove(p.permission);return;}error.textContent=e.message||String(e);current.busy=false;buttons.forEach(b=>b.disabled=false);always.disabled=!p.forever_ok;box.focus();}
    }
    always.addEventListener('click',()=>decide('forever'));once.addEventListener('click',()=>decide('once'));deny.addEventListener('click',()=>decide('deny'));
    blockKeys(true);
    // Focus the dialog, not a button: a key typed for the terminal must never approve.
    tick();if(view===current)box.focus();
  }
  function add(p){if(!p?.permission||resolved.has(p.permission)||p.deadline*1000<=Date.now())return;pending.set(p.permission,p);}
  function tick(){for(const p of pending.values())if(p.deadline*1000<=Date.now())remove(p.permission);if(view)view.clock.textContent=Math.max(0,Math.ceil((pending.get(active).deadline*1000-Date.now())/1000))+' seconds remaining';}
  function frame(e){const p=e.detail;if(p.type==='permission'){add(p);render();}else if(p.type==='permissionresolved')remove(p.permission);}
  async function refresh(){
    const version=++epoch,known=new Set(pending.keys());
    try{await request('permissionready');const r=await request('permissionsnapshot');if(disposed||version!==epoch||!connected)return;
      const ids=new Set((r.permissions||[]).map(p=>p.permission));
      for(const id of known)if(!ids.has(id))remove(id);
      const live=[...pending.values()];pending.clear();
      for(const p of r.permissions||[])add(p);for(const p of live)if(!pending.has(p.permission))add(p);render();
    }catch(_){/* Reconnect/heartbeat will retry; never decide automatically. */}
  }
  function connection(e){const online=!!e.detail?.online;if(online&&!connected){connected=true;refresh();}else if(!online){connected=false;epoch++;}}
  doc.addEventListener('hx:frame',frame);doc.addEventListener('hx:conn',connection);
  const heartbeat=setInterval(()=>{if(connected)request('permissionready').catch(()=>{});},4000),countdown=setInterval(tick,1000);
  connection({detail:HX.conn?.()||{online:true}});
  return {dispose(){disposed=true;epoch++;clearInterval(heartbeat);clearInterval(countdown);doc.removeEventListener('hx:frame',frame);doc.removeEventListener('hx:conn',connection);close();}};
}
