// Session input: the text box under the session view. It sends only while the session waits at its idle input line,
// and only through the `aug_send` feed. No static imports: the tests load this source through a data: URL.
const FLIP_WAITS=Object.freeze(['permission','question','menu','trust','login']);
const READY_WAITS=Object.freeze(['input','busy']);

// DOM-free controller. ask(kind, payload) resolves to the reply. The last known wait comes from the one
// sessionView.onReply callback registered here; changed(reply) runs in that same callback, after the wait is stored.
export function createInput(HX,{ask,changed=()=>{}}={}){
  let wait='unknown',waitSession;
  const session=()=>HX?.session?.();
  HX?.sessionView?.onReply?.(reply=>{wait=reply?.wait??'unknown';waitSession=session();changed(reply);});

  // Pure. An owner's manual Terminal (auto false) always stays; an unknown wait never flips.
  function nextMode({mode,auto,wait}){
    if(mode==='view'&&FLIP_WAITS.includes(wait))return {mode:'terminal',auto:true};
    if(mode==='terminal'&&auto===true&&READY_WAITS.includes(wait))return {mode:'view',auto:false};
    return {mode,auto};
  }
  const canSend=wait=>wait==='input';

  // Resolves to the reply. A result whose `ok` is not true carries the refusal in `reason`.
  async function send(text){
    // A wait read from another session says nothing about the attached one.
    const known=waitSession===session()?wait:'unknown';
    if(!canSend(known))return {ok:false,reason:'wait',wait:known};
    const client_id=globalThis.crypto?.randomUUID?.()||String(Date.now())+Math.random();
    let reply;
    try{reply=await ask('aug_send',{text,client_id});}
    catch(e){return {ok:false,reason:e?.message||String(e)};}
    if(reply?.ok===true||reply?.reason)return reply;
    return {...reply,ok:false,reason:reply?.error||reply?.message||'Request failed'};
  }
  return {nextMode,canSend,send};
}

export async function mount(HX){
  const view=HX?.sessionView;
  if(typeof document==='undefined'||!view?.slot||!HX.feedRequest)return null;
  const {queueFeeds}=await import('./mc_review.js');
  const feed=queueFeeds((kind,payload)=>HX.feedRequest(kind,payload));
  const ask=(kind,payload)=>feed(kind,{session:HX.session?.(),...payload});

  const make=(tag,cls,text)=>{const n=document.createElement(tag);n.className=cls;if(text!=null)n.textContent=text;return n;};
  const badge=make('span','mc-si-unknown','state unknown'),box=make('textarea','mc-si-text');
  const button=make('button','mc-si-send','Send'),refusal=make('p','mc-si-refusal');
  badge.setAttribute('role','status');badge.hidden=true;
  box.rows=2;box.setAttribute('aria-label','Message to the session');
  button.type='button';
  refusal.setAttribute('role','status');refusal.hidden=true;
  // Blocked until the first reply says the session waits for input.
  box.disabled=button.disabled=true;
  view.slot.append(badge,box,button,refusal);

  const showRefusal=reason=>{refusal.textContent=reason?'Not sent: '+reason:'';refusal.hidden=!reason;};

  // Sessions whose Terminal was chosen here by an automatic flip; sessionView publishes the mode only.
  const flipped=new Set();
  function onReply(reply){
    const wait=reply?.wait,id=HX.session?.(),mode=view.mode();
    box.disabled=button.disabled=!input.canSend(wait);
    badge.hidden=wait!=='unknown';
    if(mode!=='terminal')flipped.delete(id);
    const next=input.nextMode({mode,auto:flipped.has(id),wait});
    if(next.mode===mode)return;
    if(next.auto)flipped.add(id);else flipped.delete(id);
    view.setMode(next.mode,{auto:next.auto});
  }
  const input=createInput(HX,{ask,changed:onReply});

  let sending=false;
  async function submit(){
    const text=box.value,id=HX.session?.();
    if(sending||box.disabled||!text.trim())return;
    sending=true;showRefusal('');
    try{
      const result=await input.send(text);
      // Keep anything typed while the request ran.
      if(result.ok===true){if(box.value===text)box.value='';}
      else if(HX.session?.()===id)showRefusal(result.reason);
    }finally{sending=false;}
  }
  button.addEventListener('click',submit);
  box.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();submit();}});
  return input;
}
