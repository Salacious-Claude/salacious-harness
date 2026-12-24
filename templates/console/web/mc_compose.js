// DOM-free controller; the model is injected in tests and loaded at mount in the browser.
export function createComposer(HX, model, changed=()=>{}) {
  const identity=()=>JSON.stringify([HX.session?.(),(HX.statusBy?.[HX.session?.()]||HX.sessions?.().find(s=>s.session===HX.session?.())?.status)?.session_id,(HX.statusBy?.[HX.session?.()]||HX.sessions?.().find(s=>s.session===HX.session?.())?.status)?.transcript]);
  let storage=model.store(undefined,HX.session?.()||''), draftIdentity=identity(), epoch=identity(), after=null, idleSince=Date.now(), busy=false,sending=false;
  const state={text:storage.loadDraft(),intent:'ask',refs:[],chips:[],queue:model.queueModel(storage.loadQueue()),events:[],status:{state:'unknown'},lease:{},error:'',auto:false};
  for(const item of state.queue.items)if(item.pending){item.pending=false;item.uncertain=true;}
  const save=()=>storage.saveQueue(state.queue.items);
  const message=()=>model.buildMessage(state);
  async function ask(type,data={}){const r=await HX.feedRequest(type,{session:HX.session?.(),after_uuid:after,...data});if(r?.error||r?.type==='error')throw Error(r.error||r.message||'Request failed');return r;}
  function draft(text){if(!state.text)draftIdentity=identity();state.text=text;storage.saveDraft(text);changed(state);}
  const refusal=reason=>({generation:'Take control',owner:'Take control',busy:'Wait until the session is ready',permission:'Resolve the permission request first',empty:'Enter a message',tmux:'Could not send to Terminal',uncertain:'Check Terminal before sending again'}[reason]||'Could not send the message');
  function accept(r){
    if(state.status.state!==r.state?.state)idleSince=Date.now();
    state.status=r.state||{state:'unknown'};state.lease=r.lease||{};
    if(state.lease.owner==='composer'&&state.lease.generation&&HX.generation?.()!=null&&String(state.lease.generation)!==String(HX.generation())){state.lease={...state.lease,owner:null};state.error='Take control';}
    if(r.events?.some(e=>e.kind==='reset'))state.events=[];
    state.events.push(...(r.events||[]));state.events=state.events.slice(-300);
    after=r.events?.at(-1)?.uuid||after;
    for(const item of [...state.queue.items]){const delivery=r.deliveries?.[item.client_id];if(delivery==='uncertain'){item.uncertain=true;item.pending=false;}if(delivery==='delivered')state.queue.cancel(item.id);}
    save();changed(state);
  }
  let refreshing=null;
  function refresh(){return refreshing ||= refreshOnce().finally(()=>{refreshing=null;});}
  async function refreshOnce(){
    const current=identity();
    if(current!==epoch){epoch=current;after=null;state.events=[];state.status={state:'unknown'};state.lease={};state.auto=false;}
    try{const r=await ask('aug_stream',{after_uuid:after});if(current!==identity())return;accept(r);
      if(model.autoSendDue(state.status.state,state.auto,idleSince,Date.now()))await sendNext(true);
    }catch(e){state.error=e.message;state.status={state:'unknown'};changed(state);}
  }
  const allowed=()=>state.status.state==='idle'&&state.lease.owner==='composer';
  async function deliver(item){
    busy=true;item.client_id ||= globalThis.crypto?.randomUUID?.()||String(Date.now())+Math.random();item.uncertain=true;save();changed(state);
    try{const current=identity(),r=await ask('aug_send',{text:item.text,client_id:item.client_id});if(current!==identity())return;
      if(r.ok!==true){item.uncertain=!!r.uncertain||r.pasted===true;state.error=refusal(r.reason);item.error=state.error;item.autoHeld=true;}
      else {
        item.error='';item.autoHeld=false;state.error='';
        if(r.uncertain||r.deliveries?.[item.client_id]==='uncertain')item.uncertain=true;
        else if(r.deliveries?.[item.client_id]==='pending'){item.pending=true;}else state.queue.cancel(item.id);
      }
      accept(r);
    }catch(e){state.error=e.message;}finally{busy=false;save();changed(state);}
  }
  async function send(){
    if(sending||busy||!state.text.trim())return;
    state.error='';
    if(draftIdentity!==identity()){state.error='session changed';changed(state);return;}
    sending=true;
    const text=state.text, payload=message(), context=identity();
    draft('');
    // Put the taken text back in front of anything typed during refresh(), so no draft is lost.
    const restore=()=>draft(state.text?text+'\n'+state.text:text);
    try{
      await refresh();
      if(context!==identity()){state.error='session changed';restore();draftIdentity=context;changed(state);return;}
      if(state.status.state==='permission'||state.status.state==='unknown'){state.error='Send held';restore();changed(state);return;}
      const item=state.queue.add({text:payload,context});save();storage.pushHistory(text);
      if(state.lease.owner!=='composer'){state.error='Take control';changed(state);return;}
      if(allowed())await deliver(item);
    }finally{sending=false;changed(state);}
  }
  async function sendNext(automatic=false){if(busy)return;const current=identity();try{const r=await ask('aug_state');if(current!==identity())return;accept(r);}catch(e){state.error=e.message;changed(state);return;}const item=state.queue.items[0];if(!item||item.uncertain||item.pending||(automatic&&item.autoHeld))return;
    if(item.context!==identity()){state.error='session changed';changed(state);return;}
    if(allowed())await deliver(item);
  }
  return {state,draft,message,refresh,send,sendNext,save,history:()=>storage.loadHistory(),missing:()=>model.missingRefs(state.text,new Set(state.refs.map(r=>r.id))),
    addChip(chip){state.chips.push({label:String(chip.label),text:String(chip.text)});changed(state);},
    async action(type){try{const current=identity(),r=await ask(type);if(current===identity()){if(r.reason)state.error=refusal(r.reason);accept(r);}}catch(e){state.error=e.message;changed(state);}},
    async complete(query){return (await ask('aug_refs',{query})).refs||[];}};
}

export function formatElapsed(value) {
  if(value==null||value===''||!Number.isFinite(Number(value))||Number(value)<0)return '';
  const seconds=Math.round(Number(value));
  return seconds<60?`${seconds}s`:`${Math.floor(seconds/60)}m ${String(seconds%60).padStart(2,'0')}s`;
}

export function toolLabel(event) {
  const isId=value=>/^toolu_/.test(value||'');
  const name=event.name||event.tool_name||(!isId(event.tool)&&event.tool)||'Tool result';
  const input=event.input||{};
  const target=event.summary||input.command||input.file_path||event.target;
  const summary=typeof target==='string'&&!isId(target)&&target!==name?target.replace(/\s+/g,' ').slice(0,120):'';
  return [name,summary,event.outcome].filter(Boolean).join(' · ');
}

// Escape source before inserting our own fixed markup. Code spans and links are
// tokenized so emphasis never rewrites code or generated href attributes.
export function renderMarkdown(text) {
  const escape=value=>String(value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const inline=source=>{
    const tokens=[];
    const token=html=>`\u0000${tokens.push(html)-1}\u0000`;
    let value=source.replace(/`([^`]+)`|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g,(match,code,label,url)=>
      token(code!=null?`<code>${code}</code>`:`<a href="${url}" rel="noopener noreferrer">${inline(label)}</a>`));
    value=value.replace(/\*\*(.+?)\*\*/g,'<strong>$1</strong>').replace(/\*([^*]+)\*/g,'<em>$1</em>').replace(/_([^_]+)_/g,'<em>$1</em>');
    return value.replace(/\u0000(\d+)\u0000/g,(_,i)=>tokens[Number(i)]);
  };
  const lines=escape(String(text??'').replace(/\u0000/g,'')).split(/\r?\n/),out=[];
  let code=null,list='';
  const closeList=()=>{if(list){out.push(`</${list}>`);list='';}};
  for(const line of lines){
    if(/^\s*```/.test(line)){closeList();if(code){out.push(`<pre><code>${code.join('\n')}</code></pre>`);code=null;}else code=[];continue;}
    if(code){code.push(line);continue;}
    const item=line.match(/^\s*(?:([-+*])|\d+[.)])\s+(.+)$/);
    if(item){const type=item[1]?'ul':'ol';if(list!==type){closeList();out.push(`<${type}>`);list=type;}out.push(`<li>${inline(item[2])}</li>`);continue;}
    closeList();
    const heading=line.match(/^(#{1,6})\s+(.+)$/);
    if(heading)out.push(`<h${heading[1].length}>${inline(heading[2])}</h${heading[1].length}>`);
    else if(line)out.push(`<p>${inline(line)}</p>`);
  }
  closeList();if(code)out.push(`<pre><code>${code.join('\n')}</code></pre>`);
  return out.join('');
}

export function mount(HX, options={}) {
  if(typeof document==='undefined'||!HX?.panes||!HX.feedRequest)return null;
  if(!options.model)return import('./mc_compose_model.js').then(model=>mount(HX,{...options,model}));
  const model=options.model;
  const doc=document,el=(tag,text)=>{const n=doc.createElement(tag);if(text!=null)n.textContent=text;return n;};
  const button=(text,fn)=>{const n=el('button',text);n.type='button';n.className='compose-button';n.title=text;n.addEventListener('click',fn);return n;};
  const root=el('section');root.className='mc-compose';
  const strip=el('div'),stream=el('div'),queue=el('div'),chips=el('div'),input=el('textarea'),suggestions=el('div'),error=el('p'),preview=el('details'),pre=el('pre');
  stream.className='compose-stream';queue.className='compose-queue';chips.className='compose-chips';input.setAttribute('aria-label','Composer');error.setAttribute('role','status');
  preview.append(el('summary','What will be sent'),pre);
  const send=button('Send',()=>composer.send()),auto=el('input');auto.type='checkbox';auto.addEventListener('change',()=>{composer.state.auto=auto.checked;});
  const autoLabel=el('label','Auto-send when idle');autoLabel.append(auto);
  // One footer row (owner 2026-11-24: no stacked rows of empty space under Send).
  const foot=el('div');foot.className='compose-foot';send.classList.add('compose-send');
  foot.append(autoLabel,preview,error,send);
  root.append(strip,stream,queue,chips,input,suggestions,foot);
  let shown=false,timer=null,historyIndex=0,completionEpoch=0;
  const composer=createComposer(HX,model,render);
  let permissionView=null,permissionLoading=false;
  async function permissionCard(){
    // mc_boot already mounts the global mc_permissions card; a second instance would show a duplicate overlay.
    if(permissionView||permissionLoading||globalThis.window?.__mcBoot||doc.querySelector?.('.mp-overlay'))return;
    permissionLoading=true;
    try{const module=await import('./mc_permissions.js');
      if(composer.state.status.state==='permission'&&!doc.querySelector?.('.mp-overlay'))permissionView=module.mount(HX);
    }finally{permissionLoading=false;}
  }
  function render(s){
    if(s.status.state==='permission')void permissionCard();
    else if(permissionView){permissionView.dispose();permissionView=null;}
    const compact=options.compact??(HX.panes.current?.().name==='voice');root.classList.toggle('compact',compact);input.rows=compact?1:4;chips.hidden=compact;
    strip.replaceChildren(el('span',['●',s.status.state==='unknown'?'':s.status.state,s.status.tool==='unknown'?'':s.status.tool,formatElapsed(s.status.age)].filter(Boolean).join(' ')),button('Interrupt',()=>composer.action('aug_interrupt')),button(s.lease.owner==='composer'?'Input: here':'Take control',()=>composer.action('aug_take')));
    error.textContent=s.error||(['terminal','outside'].includes(s.lease.owner)?'Terminal has the input':'');send.disabled=s.status.state==='permission'||s.status.state==='unknown';
    auto.checked=s.auto;input.value=s.text;pre.textContent=composer.message()+(composer.missing().length?'\nMissing references: '+composer.missing().join(', '):'');
    chips.replaceChildren();for(const [intent,label] of [['ask','Ask'],['task','Task'],['bug','Bug'],['rule','Standing rule']]){const b=button(label,()=>{s.intent=intent;render(s);});b.setAttribute('aria-pressed',String(s.intent===intent));chips.append(b);}
    for(const chip of s.chips)chips.append(button(chip.label+' ×',()=>{s.chips=s.chips.filter(c=>c!==chip);render(s);}));
    // Follow the newest output unless the reader has scrolled up (owner 2026-11-24).
    const follow=!(stream.scrollHeight>0)||stream.scrollHeight-stream.scrollTop-stream.clientHeight<48;
    stream.replaceChildren();for(const event of s.events){if(event.kind==='tool'){const d=el('details');d.title=event.tool_use_id||event.id||event.tool||'';d.append(el('summary',toolLabel(event)),el('pre',JSON.stringify(event,null,2)));stream.append(d);}else if(event.kind==='text'||event.kind==='assistant'){const body=el('div');body.className='compose-markdown';body.innerHTML=renderMarkdown(event.text||'');stream.append(body);}else stream.append(el('p',event.text||'Raw output: '+JSON.stringify(event)));}
    if(follow)stream.scrollTop=stream.scrollHeight;
    queue.replaceChildren();for(const item of s.queue.items){const row=el('div');row.append(el('p',item.text+(item.pending?' · awaiting delivery':item.uncertain?' · check Terminal':item.error?' · Failed: '+item.error:'')),...(item.uncertain||item.pending?[]:[button('Edit',()=>{const edit=el('textarea');edit.value=item.text;row.append(edit,button('Save edit',()=>{if(!item.uncertain&&!item.pending)s.queue.edit(item.id,edit.value);composer.save();render(s);}));})]),button('↑',()=>{s.queue.move(item.id,-1);composer.save();render(s);}),button('↓',()=>{s.queue.move(item.id,1);composer.save();render(s);}),button('Cancel',()=>{s.queue.cancel(item.id);composer.save();render(s);}));queue.append(row);}
    if(s.status.state==='idle'&&s.queue.items.length)queue.append(button('Send next',()=>composer.sendNext()));
  }
  // Auto-grow up to 160px (redesign Phase 5); resets when the draft is cleared.
  const grow=()=>{if(!input.style)return;input.style.height='auto';input.style.height=Math.min(input.scrollHeight||0,160)+'px';};
  input.addEventListener('input',async()=>{grow();composer.draft(input.value);historyIndex=0;const version=++completionEpoch;const match=input.value.match(/(?:^|\s)([@#][^\s]*)$/);suggestions.replaceChildren();
    if(match)try{const refs=await composer.complete(match[1]);if(version!==completionEpoch)return;for(const ref of refs)suggestions.append(button(ref.id+' '+ref.summary,()=>{composer.state.refs.push(ref);composer.draft(input.value.replace(/[@#][^\s]*$/,(ref.id.startsWith(match[1][0])?ref.id:match[1][0]+ref.id)+' '));suggestions.replaceChildren();}));}catch(e){error.textContent=e.message;}
    if(/^(\/|\.\/)/.test(input.value))await palette(input.value);
  });
  input.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();composer.send();}if(e.ctrlKey&&e.key==='ArrowUp'){e.preventDefault();const h=composer.history();composer.draft(h[Math.max(0,h.length-1-historyIndex++)]||'');}if(e.altKey&&/^[1-4]$/.test(e.key)){e.preventDefault();composer.state.intent=['ask','task','bug','rule'][Number(e.key)-1];render(composer.state);}});
  async function palette(query){
    const module=options.palette||await import('./mc_palette.js');
    const overlay=doc.getElementById('palette'),filter=doc.getElementById('palette-filter'),list=doc.getElementById('palette-list');if(!overlay||!filter||!list)return;
    overlay.__mcPalette?.close(false);
    const commands=['/help','/compact','/clear','/status','./hx status','./hx test','./hx harness-bug "<title>" --detail "<text>"'];
    let rows=[],index=0;
    const close=()=>{doc.body.classList.remove('mc-pal-open');overlay.hidden=true;filter.removeEventListener('input',update,true);filter.removeEventListener('keydown',key,true);input.focus();};
    const pick=()=>{if(rows[index])composer.draft(rows[index].label);close();};
    const update=e=>{e?.stopImmediatePropagation();rows=module.rank(filter.value,commands.map(label=>({label})));index=0;list.replaceChildren();rows.forEach((r,i)=>list.append(button(r.label,()=>{index=i;pick();})));};
    const key=e=>{e.stopImmediatePropagation();if(e.key==='Enter'){e.preventDefault();pick();}else if(e.key==='Escape')close();else if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault();index=(index+(e.key==='ArrowDown'?1:rows.length-1))%Math.max(1,rows.length);}};
    overlay.hidden=true;doc.body.classList.add('mc-pal-open');filter.value=query;filter.addEventListener('input',update,true);filter.addEventListener('keydown',key,true);update();filter.focus();
  }
  const sync=()=>{render(composer.state);if(shown)composer.refresh();};
  HX.panes.register({id:'compose',title:'Composer',el:root,onShow(){shown=true;sync();if(!timer)timer=setInterval(()=>composer.refresh(),1500);},onHide(){shown=false;clearInterval(timer);timer=null;}});
  // Not hx:frame: every reply (aug_stream included) is a frame, so refreshing on it loops; the 1.5 s poll covers updates.
  for(const name of ['hx:conn','hx:layout'])doc.addEventListener(name,sync);
  render(composer.state);return composer;
}
