// Ctrl+K fuzzy palette. Pure ranking and item building are named exports; mount(HX) does all DOM work.
// Reuses #palette (.overlay > .overlay-card.pal.glass), #palette-filter and #palette-list from index.html.
// Covers every HX.menu() entry, all panes, all four layouts (including 'Layout: Night watch'), sessions, Help and Settings.

export const LAYOUTS=Object.freeze(['focus','ops','voice','night']);
export const LAYOUT_LABELS=Object.freeze({focus:'Terminal',ops:'Ops',voice:'Voice',night:'Night watch'});
export const TITLES=Object.freeze({terminal:'Terminal',core:'Jarvis',comfy:'ComfyUI',review:'Review',llm:'LLM',hunyuan:'Hunyuan',
  codexdiff:'Codex diff',codexqueue:'Codex queue',jobqueue:'Queue',agenttree:'Agents',runs:'Runs',alerts:'Alerts',logs:'Logs',scout:'Proposer',cptimeline:'Checkpoints'});
// Fixed entries always available in the palette (deduplicated against HX.menu() by exact label).
export const FIXED=Object.freeze([
  {label:'New session…',group:'Console',action:{type:'newsession'}},
  {label:'Import folder as session',group:'Console',action:{type:'newsession',mode:'import'}},
  {label:'Terminal',group:'Pane',action:{type:'terminal'}},
  {label:'Route view',group:'View',hint:'Full view',action:{type:'route'}},
  {label:'Office view',group:'View',hint:'Full view',action:{type:'office'}},
  {label:'Settings',group:'Console',hint:'Ctrl+,',action:{type:'settings'}},
  {label:'Help',group:'Console',hint:'Keyboard reference',action:{type:'help'}},
  {label:'Toggle log pane',group:'View',action:{type:'logs'}},
]);
const MENU_LABELS=['Terminal','Route view','Office view','Settings','Help','Toggle log pane'];
const CMD_RE=/^\.\/h[xg]\b/;

function wordStart(text,i){
  if(i===0)return true;
  const prev=text[i-1],cur=text[i];
  if(!/[A-Za-z0-9]/.test(prev))return true;
  return /[a-z]/.test(prev)&&/[A-Z]/.test(cur);
}
function scoreAt(text,lower,q,positions){
  let score=0,prev=-1;
  for(const i of positions){
    score+=1;
    if(wordStart(text,i))score+=8;
    if(prev>=0&&i===prev+1)score+=5;
    if(prev>=0)score-=Math.min(3,(i-prev-1)*0.1);
    prev=i;
  }
  return score-positions[0]*0.05-lower.length*0.01;
}
// Subsequence match. Each start of the first query character is tried twice: next characters taken at the
// nearest place, or at the next word start when there is one. The best scoring placement wins.
export function fuzzyMatch(query,text){
  const q=String(query??'').toLowerCase().replace(/\s+/g,'');
  const t=String(text??''),lower=t.toLowerCase();
  if(!q)return {score:0,positions:[]};
  let best=null;
  for(let s=lower.indexOf(q[0]);s>=0;s=lower.indexOf(q[0],s+1)){
    for(const preferStart of [false,true]){
      const positions=[s];let at=s,ok=true;
      for(let k=1;k<q.length;k++){
        let next=lower.indexOf(q[k],at+1);
        if(next<0){ok=false;break;}
        if(preferStart&&next!==at+1){
          for(let j=next;j>=0;j=lower.indexOf(q[k],j+1))if(wordStart(t,j)){next=j;break;}
        }
        positions.push(next);at=next;
      }
      if(!ok)break;
      const score=scoreAt(t,lower,q,positions);
      if(!best||score>best.score)best={score,positions};
    }
  }
  return best;
}
export function fuzzyScore(query,text){const m=fuzzyMatch(query,text);return m?m.score:null;}

function labelOf(item){return typeof item==='string'?item:item?.label??'';}
// Best first; ties keep input order; items that do not match are dropped. Empty query: input order.
export function rank(query,items){
  const list=Array.isArray(items)?items:[];
  if(!String(query??'').trim())return list.slice();
  return list.map((item,i)=>({item,i,score:fuzzyScore(query,labelOf(item))}))
    .filter(r=>r.score!==null).sort((a,b)=>b.score-a.score||a.i-b.i).map(r=>r.item);
}

function paneEntry(p){
  if(typeof p==='string')return {id:p,title:TITLES[p]||p};
  return p&&p.id?{id:p.id,title:p.title||TITLES[p.id]||p.id}:null;
}
function layoutLabel(name){
  const key=String(name||'');
  if(!key)return '';
  if(Object.prototype.hasOwnProperty.call(LAYOUT_LABELS,key))return LAYOUT_LABELS[key];
  return key[0].toUpperCase()+key.slice(1);
}

export function buildItems({panes=[],layouts=LAYOUTS,sessions=[],commands=[],menu=[]}={}){
  const items=[],seenPanes=new Set(),seenLabels=new Set(),seenCommands=new Set();
  for(const p of panes){
    const e=paneEntry(p);
    if(!e||e.id==='terminal'||seenPanes.has(e.id))continue;
    seenPanes.add(e.id);
    items.push({label:e.title,group:'Pane',hint:'summon',action:{type:'summon',pane:e.id}});
  }
  for(const name of layouts){
    const pretty=layoutLabel(name);
    if(!pretty)continue;
    items.push({label:'Layout: '+pretty,group:'Layout',action:{type:'layout',name}});
  }
  for(const s of sessions){
    if(!s||!s.session)continue;
    items.push({label:'Session: '+(s.name||s.session),group:'Session',action:{type:'session',session:s.session}});
  }
  for(const m of menu){
    if(!m||!m.label)continue;
    const label=String(m.label);
    if(seenLabels.has(label))continue;
    seenLabels.add(label);
    const isCmd=CMD_RE.test(label);
    const command=isCmd?label.replace(/\s*\(project\)$/,''):undefined;
    if(command)seenCommands.add(command);
    const entry={
      label,
      group:String(m.group||'Menu'),
      action:{type:'menu',run:typeof m.run==='function'?m.run:null,label},
    };
    if(command)entry.command=command;
    if(m.hint)entry.hint=String(m.hint);
    else if(isCmd)entry.hint='types into the active pane, no Enter';
    items.push(entry);
  }
  for(const command of commands){
    if(typeof command!=='string'||!command||seenCommands.has(command))continue;
    const label=command+(command.startsWith('./hg')?' (project)':'');
    if(seenLabels.has(label))continue;
    seenLabels.add(label);seenCommands.add(command);
    items.push({label,group:'Command',hint:'types into the active pane, no Enter',command,action:{type:'command',command}});
  }
  for(const f of FIXED){
    if(seenLabels.has(f.label))continue;
    seenLabels.add(f.label);
    items.push({...f,action:{...f.action}});
  }
  return items;
}

// True when every command, menu entry and fixed console action has a palette entry.
export function coversMenus(items,commands,menu){
  const list=Array.isArray(items)?items:[];
  const commandsIn=new Set(list.map(i=>i.action?.type==='command'?i.action.command:i.command).filter(Boolean));
  const labels=new Set(list.map(i=>i.label));
  const cmdsOk=(commands||[]).every(c=>commandsIn.has(c)||labels.has(c)||labels.has(c+' (project)'));
  const menuOk=(menu||[]).every(m=>!m||!m.label||labels.has(String(m.label)));
  return cmdsOk&&menuOk&&MENU_LABELS.every(l=>labels.has(l));
}

export function mount(HX){
  if(typeof document==='undefined'||typeof window==='undefined')return null;
  const doc=document,win=window,body=doc.body;
  const palette=doc.getElementById('palette'),filter=doc.getElementById('palette-filter'),list=doc.getElementById('palette-list');
  if(!palette||!filter||!list||!HX)return null;
  if(palette.__mcPalette)return palette.__mcPalette;
  const target=doc.getElementById('palette-target');
  let open=false,rows=[],index=0,prevFocus=null;
  const call=(fn,...a)=>{try{return typeof fn==='function'?fn(...a):undefined;}catch(e){console.warn('mc_palette',e);}};
  const paneOn=()=>!!call(HX.paneMode);

  function feedTitle(id){
    const f=HX.feeds?.get?.(id);
    return (f&&(f.label||f.button?.textContent))||TITLES[id]||id;
  }
  function panes(){
    const ids=call(HX.panes?.list);
    if(Array.isArray(ids)&&ids.length)return ids.map(id=>({id,title:feedTitle(id)}));
    const out=[];
    if(HX.feeds&&typeof HX.feeds.values==='function'){
      for(const f of HX.feeds.values())out.push({id:f.id,title:f.label||f.button?.textContent||TITLES[f.id]||f.id});
    }
    out.push({id:'logs',title:'Logs'});
    return out;
  }
  function items(){
    const layouts=typeof HX.panes?.setLayout==='function'?LAYOUTS:[];
    const menu=call(HX.menu);
    return buildItems({
      panes:panes(),
      layouts,
      sessions:call(HX.sessions)||[],
      commands:HX.commands||[],
      menu:Array.isArray(menu)?menu:[],
    });
  }
  function summon(id){
    if(paneOn()){
      if(HX.panes&&typeof HX.panes.show==='function')call(HX.panes.show,id||'terminal');
      else if(typeof CustomEvent==='function')doc.dispatchEvent(new CustomEvent('hx:feed',{detail:{id:id||null,action:'summon'}}));
    }
    call(HX.showFeed,id||null);
  }
  function focusTerminal(){HX.terminalEl?.querySelector?.('textarea')?.focus?.();}
  function toggleLogs(){
    if(paneOn()&&HX.panes){
      const shown=!!(call(HX.panes.get,'logs')?.shown||call(HX.feedShown,'logs'));
      if(shown&&typeof HX.panes.hide==='function')call(HX.panes.hide,'logs');
      else call(HX.panes.show,'logs');
      return;
    }
    call(HX.setLogs,!!call(HX.logState)?.open);
  }
  function run(action){
    if(!action)return;
    switch(action.type){
      case 'summon':summon(action.pane);if(!action.pane)focusTerminal();break;
      case 'terminal':summon(null);focusTerminal();break;
      case 'layout':call(HX.panes?.setLayout,action.name);break;
      case 'session':call(HX.open,action.session);break;
      case 'newsession':
        if(action.mode)doc.dispatchEvent(new CustomEvent('hx:newsession',{detail:{mode: action.mode}}));
        else doc.dispatchEvent(new CustomEvent('hx:newsession'));
        break;
      case 'command':call(HX.typeCommand,action.command);focusTerminal();break;
      case 'settings':call(HX.openSettings);break;
      case 'help':call(HX.setHelp,true);break;
      case 'logs':toggleLogs();break;
      case 'route':call(HX.routeView&&HX.routeView.open);break;
      case 'office':call(HX.officeView&&HX.officeView.open);break;
      case 'menu':
        if(action.label==='Toggle log pane')toggleLogs();
        else if(action.label==='Terminal'){summon(null);focusTerminal();}
        else{
          call(action.run);
          if(CMD_RE.test(action.label||''))focusTerminal();
        }
        break;
    }
  }

  function render(){
    const all=items();
    rows=rank(filter.value,all);
    index=Math.max(0,Math.min(index,rows.length-1));
    list.replaceChildren();
    rows.forEach((row,i)=>{
      const b=doc.createElement('button');b.type='button';b.className='mc-pal-row';
      b.setAttribute('role','option');b.setAttribute('aria-selected',String(i===index));
      b.classList.toggle('active',i===index);b.classList.toggle('sel',i===index);
      const group=doc.createElement('span');group.className='k mc-pal-group';group.textContent=row.group||'';
      const label=doc.createElement('span');label.className='mc-pal-label';
      const hit=new Set(fuzzyMatch(filter.value,row.label)?.positions||[]);
      let chunk='',marked=false;
      const flush=()=>{
        if(!chunk)return;
        if(marked){const m=doc.createElement('mark');m.textContent=chunk;label.appendChild(m);}
        else label.appendChild(doc.createTextNode(chunk));
        chunk='';
      };
      Array.from(row.label).forEach((ch,k)=>{const on=hit.has(k);if(on!==marked){flush();marked=on;}chunk+=ch;});flush();
      b.append(group,label);
      if(row.hint){const h=doc.createElement('small');h.className='mc-pal-hint';h.textContent=row.hint;b.appendChild(h);}
      const kbd=doc.createElement('kbd');kbd.className='mc-pal-enter';kbd.textContent='↵';b.appendChild(kbd);
      b.addEventListener('click',()=>pick(i));
      list.appendChild(b);
    });
    if(!rows.length){const p=doc.createElement('p');p.className='mc-pal-empty';p.textContent='No match';list.appendChild(p);}
    if(target)target.textContent=call(HX.online)?'Enter runs · ↑↓ move · Esc closes · commands type into the active pane':'Offline · commands need an active pane';
  }
  function move(step){
    if(!rows.length)return;
    index=(index+step+rows.length)%rows.length;
    for(const [i,b] of [...list.children].entries()){
      b.classList.toggle('active',i===index);
      b.classList.toggle('sel',i===index);
      b.setAttribute('aria-selected',String(i===index));
    }
    list.children[index]?.scrollIntoView?.({block:'nearest'});
  }
  function show(){
    const settings=doc.getElementById('settings');if(settings)settings.hidden=true;
    const help=doc.getElementById('help');if(help)help.hidden=true;
    if(!open)prevFocus=doc.activeElement;
    open=true;palette.hidden=true;body.classList.add('mc-pal-open');
    filter.placeholder='Type a command, a session, a pane…';
    filter.value='';index=0;render();filter.focus();
  }
  function close(refocus=true){
    if(!open)return;
    open=false;body.classList.remove('mc-pal-open');palette.hidden=true;
    if(refocus){if(prevFocus&&prevFocus.isConnected&&prevFocus!==filter)prevFocus.focus?.();else focusTerminal();}
    prevFocus=null;
  }
  function pick(i){const row=rows[i];if(!row)return;close(false);run(row.action);}

  // Legacy opener (Ctrl+Shift+P, HX.menu() 'Command palette...'): take the overlay over at once.
  if(typeof MutationObserver==='function'){
    new MutationObserver(()=>{if(!palette.hidden)show();}).observe(palette,{attributes:true,attributeFilter:['hidden']});
    for(const id of ['settings','help']){
      const el=doc.getElementById(id);
      if(el)new MutationObserver(()=>{if(!el.hidden)close(false);}).observe(el,{attributes:true,attributeFilter:['hidden']});
    }
    new MutationObserver(()=>{if(open&&!ours())render();}).observe(list,{childList:true});
  }
  // Backdrop click closes Help and Settings overlays as well as the palette.
  for(const id of ['settings','help']){
    const el=doc.getElementById(id);
    if(el)el.addEventListener('pointerdown',e=>{
      if(e.target!==el)return;
      e.preventDefault?.();
      if(id==='help')call(HX.setHelp,false);
      else{el.hidden=true;focusTerminal();}
    });
  }
  // Capture at the input so the legacy oninput list never wins; the bubble listener re-renders if it ran anyway.
  filter.addEventListener('input',e=>{if(!open)return;e.stopImmediatePropagation?.();index=0;render();},true);
  const ours=()=>!!list.firstElementChild&&/^mc-pal-/.test(list.firstElementChild.className);
  filter.addEventListener('input',()=>{if(open&&!ours())render();});
  palette.addEventListener('pointerdown',e=>{if(open&&e.target===palette){e.preventDefault?.();close();}});

  win.addEventListener('keydown',e=>{
    const k=String(e.key||'').toLowerCase();
    if(e.ctrlKey&&!e.altKey&&!e.shiftKey&&!e.metaKey&&k==='k'){
      e.preventDefault?.();e.stopImmediatePropagation?.();if(open)close();else show();return;
    }
    if(e.ctrlKey&&e.shiftKey&&!e.altKey&&k==='p'){e.preventDefault?.();e.stopImmediatePropagation?.();show();return;}
    if(!open)return;
    if(e.key==='Escape'){e.preventDefault?.();e.stopImmediatePropagation?.();close();}
    else if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault?.();e.stopImmediatePropagation?.();move(e.key==='ArrowDown'?1:-1);}
    else if(e.key==='Enter'){e.preventDefault?.();e.stopImmediatePropagation?.();pick(index);}
    else if(e.key==='Tab'){
      e.preventDefault?.();e.stopImmediatePropagation?.();
      const els=[...(palette.querySelectorAll?.('input:not(:disabled),button:not(:disabled)')||[])];
      const i=els.indexOf(doc.activeElement);
      els[(i+(e.shiftKey?-1:1)+els.length)%els.length]?.focus?.();
    }
  },true);
  doc.addEventListener('hx:palette',()=>show());
  doc.addEventListener('hx:frame',e=>{if(e?.detail?.type==='inventory'&&open)render();});

  const api={open:show,close,isOpen:()=>open};
  palette.__mcPalette=api;
  return api;
}
