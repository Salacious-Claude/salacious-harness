// Review state and geometry; DOM is confined to mount. Assets use the stdio bridge only.
const IMAGE_MIMES=['image/png','image/jpeg','image/webp'];
const AUDIO_MIMES=['audio/mpeg','audio/ogg','audio/wav','audio/x-wav','audio/flac','audio/mp4'];
const THUMB_LIMIT=40;
export function queueFeeds(request){
  const queues=new Map();
  return (type,data)=>{
    if(!['image','images'].includes(type))return request(type,data);
    const run=(queues.get(type)||Promise.resolve()).then(()=>request(type,data));
    queues.set(type,run.catch(()=>{}));return run;
  };
}
const clamp=v=>Math.max(0,Math.min(1,v));
export function normalizePin(x,y,rect){
  return {x:clamp((x-rect.left)/rect.width),y:clamp((y-rect.top)/rect.height)};
}
export function denormalizePin(pin,rect){
  return {x:rect.left+pin.x*rect.width,y:rect.top+pin.y*rect.height};
}
export function groupImages(images){
  const groups=new Map();
  for(const image of [...images].sort((a,b)=>String(a.source).localeCompare(String(b.source))||b.mtime-a.mtime||a.path.localeCompare(b.path))){
    if(!groups.has(image.source))groups.set(image.source,[]);
    groups.get(image.source).push(image);
  }
  return [...groups].map(([source,images])=>({source,images}));
}
export function markComments(comments,images){
  const known=new Map(images.map(i=>[i.path,i.sha256]));
  return comments.map(c=>({...c,missing:!known.has(c.asset||c.image),stale:known.has(c.asset||c.image)&&known.get(c.asset||c.image)!==c.sha256}));
}
export function createReview({request,session,context=session,changed=()=>{},uuid=()=>globalThis.crypto.randomUUID(),queueRows=rows=>rows}){
  let generation=0,imageGeneration=0,listGeneration=0,currentContext;
  const projectDrafts=new Map();
  const state={session:null,images:[],completed:[],range:null,text:null,comments:[],selected:null,data:null,drafts:[],error:'',imageError:'',setup:'',truncated:false,loading:false,deciding:false};
  const notify=()=>changed(state);
  const live=(g,i=null)=>g===generation&&state.session===session()&&currentContext===context()&&(i===null||i===imageGeneration);
  async function ask(type,data){
    const r=await request(type,data);
    if(r?.error||r?.type==='error')throw Error(r.error||r.message||'Review request failed');
    return r;
  }
  function sync(){
    const next=session(),nextContext=context();
    if(next===state.session&&nextContext===currentContext)return false;
    if(currentContext!==undefined)projectDrafts.set(currentContext,state.drafts);
    currentContext=nextContext;
    generation++;imageGeneration++;listGeneration++;
    Object.assign(state,{session:next,images:[],completed:[],range:null,text:null,comments:[],selected:null,data:null,drafts:projectDrafts.get(nextContext)||[],error:'',imageError:'',setup:'',truncated:false,loading:false,deciding:false});notify();return true;
  }
  async function refresh(){
    sync();if(!state.session)return;
    const g=generation,l=++listGeneration;
    state.error='';state.loading=true;notify();
    try{
      const [a,b,c]=await Promise.all([ask('review_queue',{session:state.session}),ask('review_comments',{session:state.session}),ask('review_completed',{session:state.session})]);
      if(!live(g)||l!==listGeneration)return;
      state.images=(a.assets||[]).map(row=>({...row,source:row.source??'',kind:row.kind||'image'}));
      state.completed=(c.assets||[]).map(row=>({...row,source:row.source??'',kind:row.kind||'image',completed:true}));
      state.comments=markComments(b.comments||[],[...state.images,...state.completed]);
      const selected=[...state.images,...state.completed].find(row=>row.path===state.selected?.path);
      if(selected&&selected.sha256===state.selected.sha256)state.selected=selected;
      state.setup=a.setup||c.setup||'';state.truncated=!!(a.truncated||b.truncated||c.truncated);
    }catch(e){if(!live(g)||l!==listGeneration)return;state.error=e.message;}
    if(live(g)&&l===listGeneration){state.loading=false;notify();}
  }
  async function open(image){
    sync();const g=generation,i=++imageGeneration;
    state.selected={...image,kind:image.kind||'image'};state.data=null;state.text=null;state.range=null;state.imageError='';state.deciding=false;notify();
    try{
      const r=await ask('review_asset',{session:state.session,path:image.path,sha256:image.sha256});
      if(!live(g,i))return;
      const kind=state.selected.kind;
      if(kind==='image'&&!IMAGE_MIMES.includes(r.mime))throw Error('Unsupported image type');
      if(kind==='audio'&&!AUDIO_MIMES.includes(r.mime))throw Error('Unsupported audio type');
      if(!['image','audio','text'].includes(kind))throw Error('Unsupported asset kind');
      if(r.sha256&&r.sha256!==image.sha256)throw Error('stale');
      if(kind==='text')state.text=new TextDecoder('utf-8').decode(Uint8Array.from(atob(r.data_b64),c=>c.charCodeAt(0)));
      state.data=kind==='text'?'text':`data:${r.mime};base64,${r.data_b64||r.data}`;
    }catch(e){if(!live(g,i))return;state.imageError=e.message==='stale'?'Asset changed since the list was loaded; refresh':e.message;if(e.message==='stale'){
        await refresh();
        if(!live(g,i))return;
        const fresh=state.images.find(row=>row.path===image.path);
        if(fresh&&fresh.sha256!==image.sha256){await open(fresh);return;}
        if(!fresh){state.selected=null;state.data=null;state.text=null;state.range=null;imageGeneration++;notify();return;}
      }}
    if(live(g,i))notify();
  }
  function pin(point){
    sync();
    if(!state.selected||!state.data||state.selected.completed||state.deciding)return;
    const kind=state.selected.kind;
    let anchor;
    if(kind==='image')anchor={x:clamp(point.x),y:clamp(point.y)};
    else if(kind==='audio')anchor={t:Math.max(0,Number(point.t)||0)};
    else {const line=Math.max(1,Math.floor(point.line)),end=Math.max(1,Math.floor(point.end??point.line));if(!Number.isFinite(line)||!Number.isFinite(end))return;anchor={line:Math.min(line,end),end:Math.max(line,end)};}
    state.drafts.push({id:uuid(),asset:state.selected.path,kind,sha256:state.selected.sha256,anchor,text:''});notify();
  }
  function selectLine(line,extend=false){
    const start=extend&&state.range?state.range.start:line;
    state.range={start,line:Math.min(start,line),end:Math.max(start,line)};notify();
  }
  function approveReason(){
    const asset=state.selected;
    if(!asset||asset.completed)return 'Select a queue asset';
    if(state.deciding)return 'Request in progress';
    if(!state.data)return 'Load the asset first';
    if(state.drafts.some(d=>d.asset===asset.path))return 'Unsaved drafts';
    if(asset.open>0||state.comments.some(c=>(c.asset||c.image)===asset.path&&c.sha256===asset.sha256&&['open','claimed'].includes(c.status)))return 'Open or claimed comments';
    return '';
  }
  async function approve(){
    sync();if(approveReason())return;
    const g=generation,i=imageGeneration,asset=state.selected;
    state.deciding=true;state.error='';notify();
    try{
      await ask('review_approve',{session:state.session,asset:asset.path,sha256:asset.sha256});
      if(!live(g))return;
      listGeneration++;if(live(g,i))state.deciding=false;
      const index=queueRows(state.images).findIndex(a=>a.path===asset.path);
      state.images=state.images.filter(a=>a.path!==asset.path);
      state.completed=[{...asset,completed:true},...state.completed.filter(a=>a.path!==asset.path)];
      if(live(g,i)){
        state.selected=null;state.data=null;state.text=null;state.range=null;state.imageError='';imageGeneration++;notify();
        const rows=queueRows(state.images),next=rows[Math.min(Math.max(0,index),rows.length-1)];if(next)await open(next);
      }else notify();
      if(live(g))await refresh();
    }catch(e){if(live(g)){if(live(g,i))state.deciding=false;state.error=e.message;notify();}}
  }
  async function reopen(){
    sync();if(!state.selected?.completed||state.deciding)return;
    const g=generation,i=imageGeneration,asset=state.selected;
    state.deciding=true;state.error='';notify();
    try{
      await ask('review_reopen',{session:state.session,asset:asset.path});
      if(!live(g))return;
      listGeneration++;
      state.completed=state.completed.filter(row=>row.path!==asset.path);
      state.images=[{...asset,completed:false},...state.images.filter(row=>row.path!==asset.path)];
      if(live(g,i)){imageGeneration++;state.deciding=false;state.selected=null;state.data=null;state.text=null;state.range=null;}
      notify();await refresh();
    }catch(e){if(live(g)){if(live(g,i))state.deciding=false;state.error=e.message;notify();}}
  }
  // save/status replies stay valid across an image switch (same session/project): gate on generation only.
  async function save(draft){
    const g=generation;
    draft.error='';draft.saving=true;notify();
    try{
      const r=await ask('review_save',{session:state.session,record:{id:draft.id,asset:draft.asset,kind:draft.kind,sha256:draft.sha256,anchor:draft.anchor,text:draft.text}});
      if(!live(g))return;
      state.comments=[...state.comments.filter(c=>c.id!==r.record.id),...markComments([r.record],[...state.images,...state.completed])];
      state.drafts=state.drafts.filter(d=>d!==draft);
    }catch(e){if(!live(g))return;draft.error=e.message;}
    finally{draft.saving=false;if(live(g))notify();}
  }
  async function status(comment,value){
    const g=generation;
    try{
      const r=await ask('review_status',{session:state.session,id:comment.id,status:value});
      if(!live(g))return;
      state.comments=state.comments.map(c=>c.id===comment.id?markComments([r.record],[...state.images,...state.completed])[0]:c);
      await refresh();
    }catch(e){if(!live(g))return;state.error=e.message;}
    if(live(g))notify();
  }
  return {state,sync,refresh,open,pin,selectLine,approveReason,approve,reopen,save,status,
    discard(draft){state.drafts=state.drafts.filter(d=>d!==draft);notify();}};
}

export function mount(HX){
  if(typeof document==='undefined'||!HX?.panes||!HX.feedRequest)return null;
  const doc=document;
  const el=(tag,text,cls)=>{const n=doc.createElement(tag);if(text)n.textContent=text;if(cls)n.className=cls;return n;};
  const button=(text,fn)=>{const n=el('button',text);n.type='button';n.addEventListener('click',fn);return n;};
  const root=el('section',null,'mc-review'),toolbar=el('div',null,'review-toolbar'),message=el('div'),strip=el('nav',null,'image-strip');
  const content=el('div',null,'review-content'),viewer=el('div',null,'review-viewer'),media=el('div'),details=el('div'),comments=el('aside',null,'review-comments');
  const filter=el('select');filter.setAttribute('aria-label','Asset source');
  strip.setAttribute('aria-label','Review assets');message.setAttribute('role','status');root.tabIndex=0;
  viewer.append(media,details);content.append(viewer,comments);root.append(toolbar,message,strip,content);
  let shown=false,commenting=false,activeDraft=null,source=null,timer=null,contextKey='';
  const cache=new Map(),pending=new Map(),thumbNodes=new Map();
  let stripSignature='',filterSignature='',viewSignature='',liveImage=null,liveAudio=null,audioKey='',thumbnailGeneration=0,restoreImageFocus=false;
  const context=()=>{const sid=HX.session?.()||'';return sid+'\n'+(HX.sessions?.().find(s=>s.session===sid)?.path||'');};
  // The backend serves one 'image' feed request at a time and refuses the rest ("feed probe already in flight"): queue them.
  const feed=queueFeeds((type,data)=>HX.feedRequest(type,data));
  const review=createReview({request:feed,session:()=>HX.session?.()||'',context,changed:render,queueRows:rows=>groupImages(rows).flatMap(g=>g.images).filter(row=>source===null||row.source===source)});
  const toggle=button('Comment',()=>{commenting=!commenting;if(!commenting)activeDraft=null;render(review.state);});
  const draftCount=el('span',null,'image-caption');draftCount.setAttribute('role','status');
  toolbar.append(filter,button('Refresh',refresh));
  const page=direction=>{const list=records(),index=list.findIndex(i=>i.path===review.state.selected?.path);const next=Math.max(0,Math.min(list.length-1,(Math.floor(Math.max(0,index)/THUMB_LIMIT)+direction)*THUMB_LIMIT));if(list[next])review.open(list[next]);};
  const previous=button('Previous thumbnails',()=>page(-1)),next=button('Next thumbnails',()=>page(1));toolbar.append(previous,next);
  filter.addEventListener('change',()=>{source=filter.value===''?null:JSON.parse(filter.value);render(review.state);selectFirst();});
  const records=()=>groupImages(review.state.images).flatMap(group=>group.images).filter(i=>source===null||i.source===source);
  function selectFirst(){
    const list=records(),selected=review.state.selected,current=list.find(i=>i.path===selected?.path);
    if(selected?.completed)return;
    if(!current){if(list.length)review.open(list[0]);else{review.state.selected=null;review.state.data=null;review.state.text=null;review.state.range=null;render(review.state);}}
    else if(current.sha256!==selected.sha256||current.mtime!==selected.mtime)review.open(current);
  }
  async function refresh(){await review.refresh();if(shown)selectFirst();}
  function render(s){
    const focused=doc.activeElement,wasImage=focused&&focused===liveImage;
    const focusKey=focused?.getAttribute?.('data-focus-key');
    const selection=focusKey?[focused.selectionStart,focused.selectionEnd]:null;
    if(contextKey!==context()){contextKey=context();thumbnailGeneration++;restoreImageFocus=false;cache.clear();pending.clear();thumbNodes.clear();stripSignature='';filterSignature='';viewSignature='';activeDraft=null;source=null;}
    toggle.disabled=!!s.selected?.completed;toggle.setAttribute('aria-pressed',String(commenting));root.dataset && (root.dataset.commenting=String(commenting));
    message.replaceChildren();
    if(s.error)message.append(el('span',s.error),button('Retry',refresh));
    // The 3 s poll sets loading too: show the text only before the first list arrives.
    else message.textContent=s.loading&&!s.images.length?'Loading assets…':!s.session?'Select a project.':!s.images.length?(s.setup||'No assets') : '';
    if(s.setup&&s.images.length)message.append(el('p',s.setup));
    if(s.truncated)message.append(el('p','Results truncated; some assets or comments are omitted.'));
    const otherDrafts=s.drafts.filter(d=>d.asset!==s.selected?.path).length;
    draftCount.textContent=otherDrafts?`${otherDrafts} unsaved on other images`:'';
    const groups=groupImages([...s.images,...s.completed]),filters=JSON.stringify(groups.map(g=>g.source));
    if(filters!==filterSignature){
      filterSignature=filters;filter.replaceChildren();const all=el('option','All feeds');all.value='';filter.append(all);
      for(const group of groups){const option=el('option',group.source||'(none)');option.value=JSON.stringify(group.source);filter.append(option);}
    }
    filter.value=source===null?'':JSON.stringify(source);
    const list=records(),selectedIndex=Math.max(0,list.findIndex(i=>i.path===s.selected?.path));
    const start=Math.floor(selectedIndex/THUMB_LIMIT)*THUMB_LIMIT,visible=list.slice(start,start+THUMB_LIMIT);
    previous.disabled=start===0;next.disabled=start+THUMB_LIMIT>=list.length;
    const completed=s.completed.filter(i=>source===null||i.source===source);
    const stripKey=JSON.stringify([visible,completed,s.selected?.path,source]);
    const keyFor=row=>contextKey+'\n'+row.path+':'+(row.sha256||row.mtime);
    if(stripKey!==stripSignature){
      stripSignature=stripKey;strip.replaceChildren();thumbNodes.clear();
      const wanted=new Set([...visible,...completed].map(keyFor));
      // Only remove thumbnails which have left the displayed page.
      for(const key of cache.keys())if(!wanted.has(key))cache.delete(key);
      for(const row of [...visible,...completed]){
        if(row===completed[0])strip.append(el('h4','Completed','review-completed'));
        const b=button('',()=>{activeDraft=null;review.open(row);});b.setAttribute('data-focus-key','thumb:'+row.path);b.title=row.path;b.setAttribute('aria-pressed',String(row.path===s.selected?.path));
        const thumb=el(row.kind==='image'&&!row.completed?'img':'span',row.kind==='image'&&!row.completed?null:row.path);thumb.alt=row.path;thumb.loading='lazy';b.append(thumb,el('span',row.kind||'image','review-kind'));strip.append(b);
        if(row.kind!=='image'||row.completed)continue;
        const key=keyFor(row);thumbNodes.set(key,thumb);
        if(cache.has(key))thumb.src=cache.get(key);
        else if(!pending.has(key)){
          const ctx=contextKey,generation=thumbnailGeneration;
          const request=feed('review_asset',{session:s.session,path:row.path,sha256:row.sha256}).then(r=>{
            const node=thumbNodes.get(key);
            if(ctx!==context()||generation!==thumbnailGeneration||!node||r.error||!IMAGE_MIMES.includes(r.mime)||(r.sha256&&r.sha256!==row.sha256))return;
            const data=`data:${r.mime};base64,${r.data_b64||r.data}`;
            cache.set(key,data);node.src=data;
          }).catch(()=>{}).finally(()=>{if(pending.get(key)===request)pending.delete(key);});
          pending.set(key,request);
        }
      }
    }
    const viewKey=JSON.stringify([s.selected?.path,s.selected?.sha256,s.selected?.completed,s.selected?.open,!!s.data,s.imageError,s.comments,s.drafts,s.range,s.deciding,commenting,activeDraft]);
    if(viewKey===viewSignature){restoreFocus();return;}
    viewSignature=viewKey;
    const nextAudioKey=s.selected?.kind==='audio'&&s.data?`${contextKey}:${s.selected.path}:${s.selected.sha256}`:'';
    if(liveAudio&&audioKey!==nextAudioKey){liveAudio.pause();liveAudio.removeAttribute('src');liveAudio.load();liveAudio=null;audioKey='';}
    if(!liveAudio)media.replaceChildren();details.replaceChildren();comments.replaceChildren();
    const pins=[...s.comments.filter(c=>(c.asset||c.image)===s.selected?.path),...s.drafts.filter(d=>!s.selected?.completed&&d.asset===s.selected?.path)];
    if(s.selected){
      const caption=el('p',`${s.selected.path} · ${s.selected.source||s.selected.feed||''}`,'image-caption');caption.title=caption.textContent;
      if(s.imageError)details.append(el('span',s.imageError),button('Retry image',()=>review.open(s.selected)));
      else if(!s.data)details.append(el('p','Loading image…'));
      else if(s.selected.kind==='audio'){
        const audio=liveAudio||el('audio');
        if(!liveAudio){audio.controls=true;audio.src=s.data;audio.className='review-audio';liveAudio=audio;audioKey=nextAudioKey;media.append(audio);}
        if(!s.selected.completed)details.append(button('Comment at current time',()=>review.pin({t:audio.currentTime})));
      }else if(s.selected.kind==='text'){
        const lines=el('div',null,'review-text');
        (s.text||'').split('\n').forEach((text,index)=>{const line=index+1;
          const row=button('',event=>review.selectLine(line,event.shiftKey));row.className='review-line';
          if(s.range&&line>=s.range.line&&line<=s.range.end)row.className+=' selected';
          if(pins.some(p=>!p.stale&&p.sha256===s.selected.sha256&&p.anchor?.line<=line&&p.anchor.end>=line))row.className+=' commented';
          row.append(el('span',String(line),'review-line-number'),el('span',text||' '));lines.append(row);
        });details.append(lines);
        if(!s.selected.completed){const add=button('Comment on selection',()=>review.pin(s.range));add.disabled=!s.range;details.append(add);}
      }else{
        const panel=el('div',null,'image-panel'),stage=el('div',null,'review-stage'),image=el('img',null,'image-large');image.src=s.data;image.alt=s.selected.path;image.tabIndex=0;liveImage=image;
        const data=s.data;image.addEventListener('error',()=>{if(s.data!==data)return;s.imageError='Could not display image';s.data=null;render(s);});
        image.addEventListener('click',event=>{
          if(!commenting||s.selected.completed)return;
          activeDraft=true;review.pin(normalizePin(event.clientX,event.clientY,image.getBoundingClientRect()));
        });
        stage.append(image);
        pins.forEach((pin,index)=>{
          if(pin.stale||pin.missing||pin.sha256!==s.selected.sha256)return;
          const dot=button(String(index+1),()=>{activeDraft=pin.id;render(s);});dot.className='review-pin';dot.style.left=(pin.anchor?.x??pin.x)*100+'%';dot.style.top=(pin.anchor?.y??pin.y)*100+'%';dot.title=pin.text||'Draft';stage.append(dot);
        });
        const draft=activeDraft===true?s.drafts.at(-1):s.drafts.find(d=>d.id===activeDraft);
        if(!s.selected.completed&&draft&&draft.asset===s.selected.path&&draft.sha256===s.selected.sha256){activeDraft=draft.id;const box=draftCard(draft,pins.indexOf(draft)+1);box.className+=' review-inline';box.style.left=Math.min(draft.anchor.x*100,55)+'%';box.style.top=Math.min(draft.anchor.y*100,65)+'%';stage.append(box);}
        panel.append(stage);details.append(panel);
      }
      details.append(caption);
      if(s.selected.completed)details.append(button(s.deciding?'Reopening…':'Reopen',()=>review.reopen()));
      else {const approve=button('Approve',()=>review.approve());approve.className='review-approve';approve.title=review.approveReason();approve.disabled=!!approve.title;details.append(approve);}
    }
    function draftCard(draft,number){
      const card=el('section',null,'review-comment'),input=el('textarea');input.value=draft.text;input.maxLength=10000;input.setAttribute('aria-label',`Pin ${number} comment draft`);
      input.addEventListener('input',()=>{draft.text=input.value;});
      const save=button(draft.saving?'Saving…':draft.error?'Retry':'Save',()=>review.save(draft));save.disabled=!!draft.saving;
      input.setAttribute('data-focus-key',draft.id);
      card.append(el('strong',`Pin ${number} · Draft`),input,save,button('Discard',()=>review.discard(draft)));
      if(draft.sha256!==s.selected?.sha256)card.append(el('span','stale image','review-badge'));
      if(draft.error){const error=el('p',draft.error);error.setAttribute('role','alert');card.append(error);}return card;
    }
    pins.forEach((pin,index)=>{
      if(s.drafts.includes(pin)){if(pin.id!==activeDraft||pin.sha256!==s.selected?.sha256)comments.append(draftCard(pin,index+1));return;}
      const card=el('section',null,'review-comment');const anchor=pin.anchor||{x:pin.x,y:pin.y};
      const label=pin.kind==='audio'?`${Math.floor(anchor.t/60)}:${String(Math.floor(anchor.t%60)).padStart(2,'0')}`:pin.kind==='text'?`Lines ${anchor.line}–${anchor.end}`:`Pin ${index+1}`;
      card.append(button(label,()=>{if(pin.stale||pin.sha256!==s.selected?.sha256)return;if(pin.kind==='audio'){const audio=viewer.querySelectorAll('audio')[0];if(audio)audio.currentTime=anchor.t;}else if(pin.kind==='text'){s.range={start:anchor.line,...anchor};render(s);}else{activeDraft=pin.id;render(s);}}),el('p',pin.text));
      if(pin.stale||pin.missing)card.append(el('span',pin.missing?'missing':'stale','review-badge'));
      for(const value of ['open','claimed','done']){const b=button(value,()=>review.status(pin,value));b.disabled=s.selected?.completed||value===pin.status;card.append(b);}comments.append(card);
    });
    for(const pin of s.comments.filter(c=>(c.asset||c.image)!==s.selected?.path)){const card=el('section',null,'review-comment');card.append(el('p',pin.asset||pin.image),el('span',pin.missing?'missing':pin.stale?'stale':pin.status,'review-badge'),el('p',pin.text));for(const value of ['open','claimed','done']){const b=button(value,()=>review.status(pin,value));b.disabled=s.selected?.completed||value===pin.status;card.append(b);}comments.append(card);}
    restoreFocus();
    function restoreFocus(){
      if(restoreImageFocus&&focused!==root)restoreImageFocus=false;
      if(wasImage||restoreImageFocus){
        restoreImageFocus=!s.data;
        (s.data?liveImage:root)?.focus?.({preventScroll:true});
      }else if(focusKey){
        const input=[...(root.querySelectorAll?.('[data-focus-key]')||[])].find(n=>n.getAttribute('data-focus-key')===focusKey);
        input?.focus({preventScroll:true});if(input?.setSelectionRange&&selection)input.setSelectionRange(...selection);
      }
    }
  }
  root.addEventListener('keydown',event=>{
    if(event.key==='Escape'&&activeDraft){activeDraft=null;render(review.state);event.stopPropagation();return;}
    if(['INPUT','TEXTAREA','SELECT'].includes(event.target?.tagName))return;
    if(!['ArrowLeft','ArrowRight'].includes(event.key))return;
    const list=records(),index=list.findIndex(i=>i.path===review.state.selected?.path);
    if(list.length){event.preventDefault();event.stopPropagation();activeDraft=null;review.open(list[(index+(event.key==='ArrowRight'?1:-1)+list.length)%list.length]);}
  });
  const registered=HX.panes.register({id:'review',title:'Review',el:root,onShow(){shown=true;refresh();if(!timer)timer=setInterval(()=>{if(!review.state.drafts.length)refresh();},3000);},onHide(){shown=false;clearInterval(timer);timer=null;}});
  // The Comment toggle lives in the toolbar: in the pane header it sat under the expand and minimise buttons.
  void registered;toolbar.append(toggle,draftCount);
  const sync=()=>{if(review.sync()&&shown)refresh();};
  doc.addEventListener('hx:conn',sync);doc.addEventListener('hx:frame',sync);doc.addEventListener('hx:layout',sync);
  sync();return review;
}
