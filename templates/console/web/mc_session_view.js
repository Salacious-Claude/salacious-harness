// Session view: a second renderer over the session transcript. Claude Code keeps running in tmux; the terminal host
// is only hidden by a class while View is shown. Transcript and tool text reaches the DOM through textContent or
// the injected markdown renderer, nothing else.
const POLL_MS=1500;
const FLIP_WAITS=Object.freeze(['permission','question','menu','trust','login']);
const READY_WAITS=Object.freeze(['input','busy']);
const MODE_KEY='mc.sessionview.mode.';
const SUMMARY_MAX=160;
const MAX_DIFF_CELLS=250000;
const STYLESHEET='mc_session_view.css';
const HIDDEN='mc-sv-hidden';
const DIFF_CLASS=Object.freeze({'+':'mc-sv-diff-add','-':'mc-sv-diff-del',' ':'mc-sv-diff-ctx'});
const CELLS=Object.freeze([['model','Model'],['effort','Effort'],['context','Context'],['five_hour','5h'],['week','Week'],
  ['tokens','Tokens'],['permission_mode','Permissions'],['bg_shells','Shells'],['park','Park'],['wait','Wait']]);

const asText=value=>typeof value==='string'?value:JSON.stringify(value,null,2)??'';

// One bounded line for a tool card: the tool name and what it does.
export function cardSummary(item){
  const line=value=>value==null?'':asText(value).replace(/[\s\u0085]+/g,' ').trim();
  const name=line(item?.name)||'Tool',detail=line(item?.summary)||line(item?.input);
  const text=detail&&detail!==name?name+' · '+detail:name;
  return text.length<=SUMMARY_MAX?text:text.slice(0,SUMMARY_MAX-1).replace(/[\uD800-\uDBFF]$/,'')+'…';
}

// One entry per line, removed lines before added ones. A very large change falls back to whole-block replace.
export function diffLines(oldText,newText){
  const split=text=>{const lines=String(text??'').split('\n');if(lines.at(-1)==='')lines.pop();return lines;};
  const a=split(oldText),b=split(newText),out=[],put=(sign,lines)=>{for(const text of lines)out.push({sign,text});};
  let start=0,endA=a.length,endB=b.length;
  while(start<endA&&start<endB&&a[start]===b[start])start++;
  while(endA>start&&endB>start&&a[endA-1]===b[endB-1]){endA--;endB--;}
  const x=a.slice(start,endA),y=b.slice(start,endB);
  put(' ',a.slice(0,start));
  if(x.length*y.length>MAX_DIFF_CELLS){put('-',x);put('+',y);}
  else{
    // Longest common subsequence: common[i*w+j] is its length for x[i..] and y[j..].
    const w=y.length+1,common=new Uint32Array((x.length+1)*w);
    for(let i=x.length-1;i>=0;i--)for(let j=y.length-1;j>=0;j--)
      common[i*w+j]=x[i]===y[j]?common[(i+1)*w+j+1]+1:Math.max(common[(i+1)*w+j],common[i*w+j+1]);
    let i=0,j=0;
    while(i<x.length||j<y.length){
      if(i<x.length&&j<y.length&&x[i]===y[j]){put(' ',[x[i]]);i++;j++;}
      else if(i<x.length&&(j===y.length||common[(i+1)*w+j]>=common[i*w+j+1]))put('-',[x[i++]]);
      else put('+',[y[j++]]);
    }
  }
  put(' ',a.slice(endA));
  return out;
}

function factText(value){
  if(value==null||(typeof value==='number'&&!Number.isFinite(value)))return '';
  if(Array.isArray(value))return value.map(factText).filter(Boolean).join(', ');
  if(typeof value==='object')return Object.entries(value).map(([k,v])=>[k,factText(v)]).filter(([,v])=>v).map(([k,v])=>k+' '+v).join(', ');
  return String(value);
}

// Selected from facts, never guessed: a null or absent fact is a blank cell.
export function headerCells(facts){
  return CELLS.map(([key,label])=>({key,label,text:factText(facts?.[key])}));
}

// DOM-free controller. ask(kind, payload) resolves to the reply; storage has getItem/setItem.
export function createSessionView(HX,{ask,markdown,storage}={}){
  const states=new Map(),replyFns=new Set(),changeFns=new Set();
  let lastSession=null,timer=null;
  const remembered=id=>{try{return storage?.getItem(MODE_KEY+id)==='view'?'view':'terminal';}catch(e){return 'terminal';}};

  // The record of the attached session. `fresh` is false until a reply arrives after View was opened or the
  // session was attached again: a wait read before that says nothing about now.
  function state(){
    const id=HX?.session?.()||'';
    let s=states.get(id);
    if(!s){s={id,mode:id?remembered(id):'terminal',auto:false,items:[],lastId:null,facts:{},wait:null,unknown:false,fresh:false,polling:false,error:''};states.set(id,s);}
    if(id!==lastSession){lastSession=id;s.fresh=false;}
    return s;
  }
  const autoPending=s=>s.mode==='terminal'&&s.auto;
  const shouldPoll=(s=state())=>!!s.id&&(s.mode==='view'||autoPending(s));
  const tell=(fns,...args)=>{for(const fn of [...fns])try{fn(...args);}catch(e){console.warn('[mc_session_view]',e);}};

  // An automatic flip only leaves View, and only returns from a Terminal that an automatic flip chose; so a manual
  // choice of Terminal always stays. Only manual choices are stored.
  function setMode(mode,{auto=false}={}){
    if(mode!=='view'&&mode!=='terminal')return;
    const s=state();
    if(auto){
      if(mode==='terminal'?s.mode!=='view':!autoPending(s))return;
      s.mode=mode;s.auto=true;
    }else{
      if(!shouldPoll(s))s.fresh=false;
      s.mode=mode;s.auto=false;
      if(s.id)try{storage?.setItem(MODE_KEY+s.id,mode);}catch(e){}
    }
    tell(changeFns);
  }

  function merge(s,reply){
    const items=reply.reset===true?[]:s.items.slice(),at=new Map(items.map((item,i)=>[item.id,i]));
    for(const item of reply.items||[]){
      if(item?.id==null)continue;
      if(at.has(item.id))items[at.get(item.id)]=item;
      else{at.set(item.id,items.length);items.push(item);}
    }
    s.items=items;s.lastId=items.at(-1)?.id??null;s.facts=reply.facts||{};
  }
  // A wait kind this view does not know counts as unknown: it never flips and never opens the input.
  function setWait(s,wait){
    s.wait=FLIP_WAITS.includes(wait)||READY_WAITS.includes(wait)?wait:'unknown';
    s.unknown=s.wait==='unknown';
    if(FLIP_WAITS.includes(s.wait))setMode('terminal',{auto:true});
    else if(READY_WAITS.includes(s.wait))setMode('view',{auto:true});
  }

  // One poll step. Resolves true when a reply was merged.
  async function poll(){
    const s=state();
    if(!shouldPoll(s)||s.polling)return false;
    s.polling=true;
    let reply=null,error='';
    try{
      reply=await ask('aug_view',{session:s.id,after:s.lastId});
      if(!reply||reply.error||reply.type==='error')throw Error(reply?.error||reply?.message||'Request failed');
    }catch(e){error=e?.message||String(e);}
    finally{s.polling=false;}
    // The owner moved to another session: `after` did not advance, so the next poll there reads this again.
    if(state()!==s)return false;
    s.error=error;
    if(error){s.fresh=false;setWait(s,'unknown');tell(changeFns);return false;}
    merge(s,reply);s.fresh=true;setWait(s,reply.wait);
    tell(changeFns);tell(replyFns,reply);
    return true;
  }

  const subscribe=fns=>fn=>{fns.add(fn);return ()=>fns.delete(fn);};
  return {
    state,setMode,poll,mode:()=>state().mode,shouldPoll:()=>shouldPoll(),
    blocked:()=>{const s=state();return s.unknown||!s.fresh;},
    replyMarkup:item=>markdown(String(item?.text??'')),
    onReply:subscribe(replyFns),onChange:subscribe(changeFns),
    start(){if(timer==null)timer=setInterval(()=>{poll();},POLL_MS);},
    stop(){clearInterval(timer);timer=null;},
  };
}

export async function mount(HX){
  if(typeof document==='undefined'||!HX?.panes||!HX.feedRequest)return null;
  if(HX.sessionView)return HX.sessionView;
  const doc=document,pane=HX.panes.get('terminal')?.pane,head=pane?.querySelector('h3'),termEl=HX.terminalEl||doc.getElementById('terminal');
  if(!head||!termEl)return null;
  const {renderMarkdown}=await import('./mc_compose.js');
  let storage=null;try{storage=globalThis.localStorage;}catch(e){}
  const ask=(kind,payload)=>HX.feedRequest(kind,payload);
  const view=createSessionView(HX,{ask,markdown:renderMarkdown,storage});
  const make=(tag,cls,text)=>{const n=doc.createElement(tag);if(cls)n.className=cls;if(text!=null)n.textContent=text;return n;};

  if(![...doc.querySelectorAll('link[rel="stylesheet"]')].some(l=>String(l.href||'').endsWith(STYLESHEET))){
    const link=make('link');link.rel='stylesheet';link.href=STYLESHEET;doc.head.appendChild(link);
  }

  // A mode change reads the session at once instead of waiting for the next timer tick.
  const setMode=(mode,options)=>{view.setMode(mode,options);view.poll();};
  const toggle=make('span','mc-sv-toggle'),buttons=new Map();
  toggle.setAttribute('role','group');toggle.setAttribute('aria-label','Session display');
  for(const [mode,label] of [['view','View'],['terminal','Terminal']]){
    const b=make('button','',label);b.type='button';b.addEventListener('click',()=>setMode(mode));
    buttons.set(mode,b);toggle.append(b);
  }
  head.insertBefore(toggle,head.querySelector('.act')||null);

  const host=make('div','mc-sv-host '+HIDDEN),header=make('div','mc-sv-header'),badge=make('span','mc-sv-unknown','state unknown');
  const list=make('div','mc-sv-list'),slot=make('div','mc-sv-slot');
  badge.setAttribute('role','status');list.setAttribute('role','log');list.setAttribute('aria-live','off');
  host.append(header,badge,list,slot);termEl.after(host);

  // Images: one request at a time, and only while View is shown.
  const queue=[];let loading=false;
  async function loadImages(){
    if(loading)return;
    loading=true;
    try{
      while(queue.length&&view.mode()==='view'){
        const {session,ref,holder}=queue.shift();
        let reply=null;try{reply=await ask('aug_view_image',{session,ref});}catch(e){}
        const type=reply?.media_type||ref.media_type;
        if(!reply||reply.error||typeof reply.data!=='string'||!/^image\/(png|jpeg|gif|webp)$/.test(type||'')){
          holder.textContent='Image not available';continue;
        }
        const img=make('img');img.alt='Image from the session';img.src=`data:${type};base64,${reply.data}`;
        holder.replaceChildren(img);
      }
    }finally{loading=false;}
  }
  function imageHolder(ref){
    const holder=make('span','mc-sv-image','Loading image…');
    queue.push({session:view.state().id,ref,holder});
    return holder;
  }

  function toolCard(item){
    const card=make('details','mc-sv-card'+(item.is_error===true?' mc-sv-error':''));
    card.append(make('summary','',cardSummary(item)));
    if(item.input!=null&&item.input!=='')card.append(make('pre','mc-sv-input',asText(item.input)));
    if(item.diff)for(const hunk of item.diff.hunks?.length?item.diff.hunks:[item.diff]){
      const block=make('div','mc-sv-diff');
      block.append(...diffLines(hunk.old,hunk.new).map(({sign,text})=>make('div',DIFF_CLASS[sign],sign+text)));
      card.append(block);
    }
    if(item.result!=null&&item.result!=='')card.append(make('pre','mc-sv-result',asText(item.result)));
    return card;
  }
  function render(item){
    let node;
    if(item.kind==='tool')node=toolCard(item);
    else if(item.kind==='reply'){node=make('div','mc-sv-reply');node.insertAdjacentHTML('beforeend',view.replyMarkup(item));}
    else node=make('div','mc-sv-owner',item.text??'');
    if(item.truncated===true)node.append(make('small','mc-sv-truncated','truncated'));
    if(item.images?.length)node.append(...item.images.map(imageHolder));
    return node;
  }

  // Unchanged items keep their node, so an open card stays open and an image is read once.
  const nodes=new Map();let drawn=null,follow=true;
  function paintItems(items){
    const keep=new Set(items.map(item=>item.id));
    for(const id of [...nodes.keys()])if(!keep.has(id))nodes.delete(id);
    const want=items.map(item=>{
      const old=nodes.get(item.id);if(old?.item===item)return old.node;
      const node=render(item);if(old?.node.open)node.open=true;
      nodes.set(item.id,{item,node});return node;
    });
    let same=0;while(same<list.children.length&&list.children[same]===want[same])same++;
    if(same===list.children.length)list.append(...want.slice(same));
    else{const top=list.scrollTop;list.replaceChildren(...want);list.scrollTop=top;}
  }
  function paint(){
    const s=view.state(),shown=s.mode==='view',wasHidden=termEl.classList.contains(HIDDEN);
    if(s!==drawn){drawn=s;nodes.clear();queue.length=0;list.replaceChildren();follow=true;}
    else if(list.clientHeight>0)follow=list.scrollHeight-list.scrollTop-list.clientHeight<40;
    termEl.classList.toggle(HIDDEN,shown);host.classList.toggle(HIDDEN,!shown);
    for(const [mode,b] of buttons)b.setAttribute('aria-pressed',String(mode===s.mode));
    badge.classList.toggle(HIDDEN,!s.unknown);badge.title=s.error;
    // Before the first fresh reply the state is unread, so the slot is blocked then too.
    const blocked=view.blocked();
    slot.inert=blocked;slot.classList.toggle('mc-sv-slot-blocked',blocked);slot.setAttribute('aria-disabled',String(blocked));
    // The pane may have been resized while the terminal was hidden (fit does nothing then).
    if(wasHidden&&!shown)HX.fit?.();
    if(!shown)return;
    header.replaceChildren(...headerCells(s.fresh?s.facts:{...s.facts,wait:null}).map(c=>{
      const cell=make('span','mc-sv-cell');cell.append(make('small','',c.label),make('b','',c.text));return cell;}));
    paintItems(s.items);
    if(follow)list.scrollTop=list.scrollHeight;
    loadImages();
  }
  view.onChange(paint);
  // A session switch shows that session's own mode at once.
  const sync=()=>{if(view.state()!==drawn){paint();view.poll();}};
  doc.addEventListener('hx:conn',sync);doc.addEventListener('hx:frame',sync);
  sync();view.start();
  return HX.sessionView={mode:view.mode,setMode,slot,onReply:view.onReply};
}
