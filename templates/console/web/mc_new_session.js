// New-session workflow. No DOM access at import time; jobs survive closing the dialog.
export function nameFromURL(url){
  return String(url||'').trim().replace(/[?#].*$/,'').replace(/\/+$/,'').split(/[/:]/).pop().replace(/\.git$/,'');
}
export function nameFromPath(path){
  return String(path||'').trim().replace(/[/\\]+$/,'').split(/[/\\]/).pop().replace(/[^A-Za-z0-9_-]/g,'-').replace(/^-+|-+$/g,'');
}
export function pathHint(path){
  return /^(\/mnt\/|[A-Za-z]:[/\\])/.test(String(path||'').trim())?'Windows-drive folders are slower from WSL.':'';
}
export function targetPath(root,name){
  const label=typeof root==='string'?root:root?.label||'';
  return label?label.replace(/\/+$/,'')+'/'+String(name||''):'';
}
export function rootOptions(roots){
  return (roots||[]).map(root=>({value:root.id,label:root.label+(root.exists?'':' (will be created)')}));
}
export function validate(fields){
  if(fields.mode==='open')return fields.scan_id&&fields.folder_id?'':'Choose a folder.';
  if(!['new','clone','import'].includes(fields.mode))return 'Choose a mode.';
  if(fields.mode==='import'&&!String(fields.path||'').trim())return 'Enter a folder path.';
  if(!/^[A-Za-z0-9_-]+$/.test(fields.name||''))return 'Name must contain only letters, numbers, _ or -.';
  if(fields.mode==='clone'&&!/^(https:\/\/[^\s]+|git@[A-Za-z0-9_.-]+:[^\s]+)$/.test(fields.url||''))return 'Use an https:// or git@host:path URL.';
  return '';
}
export const STEP_LABELS=Object.freeze({folder:'creating folder','git init':'initializing git',clone:'cloning',update:'updating harness',install:'installing harness',launch:'starting'});
export function buttonsFor(status={}){
  const retry=status.state==='failed'&&status.retryable===true,send=status.state==='done'&&status.prompt==='not_sent';
  return {launch:!status.state,retry,send,discard:retry||send};
}
export function blockedNotice(status={}){
  if(status.blocked==='trust')return `Claude is asking you to trust ${status.path||''}. Answer it in the session.`;
  if(status.blocked==='login')return 'Claude needs you to sign in in the session.';
  return '';
}
export function statusModel(status={}){
  return {state:status.state||'',error:status.error||'',steps:(status.steps||[]).map(step=>({name:step.name,label:STEP_LABELS[step.name]||step.name,state:step.state,mark:step.state==='done'?'✓':step.state==='failed'?'✕':step.state==='running'?'◌':'·'})),buttons:buttonsFor(status)};
}
// The backend names sessions by tmux name; HX.sessions()/HX.open use the session id ($N).
export function sessionId(sessions,name){
  const row=(sessions||[]).find(s=>s.name===name||s.session===name);return row?row.session:null;
}
export function mount(HX){
  if(typeof document==='undefined'||!HX)return null;
  const doc=document;
  if(doc.__mcNewSession)return doc.__mcNewSession;
  const el=(tag,text,cls)=>{const node=doc.createElement(tag);if(text)node.textContent=text;if(cls)node.className=cls;return node;};
  const dialog=el('dialog',null,'mc-new-session');dialog.setAttribute('aria-labelledby','new-session-title');
  const head=el('header'),title=el('h2','New session');title.id='new-session-title';
  const closeButton=el('button','Close');closeButton.type='button';head.append(title,closeButton);
  const tabs=el('div',null,'ns-tabs');tabs.setAttribute('role','tablist');
  const form=el('form'),fields=el('fieldset'),folders=el('div',null,'ns-folders'),imported=el('div',null,'ns-folders');
  const labelInput=(label,tag='input')=>{const wrap=el('label',label),input=el(tag);wrap.append(input);fields.append(wrap);return {wrap,input};};
  const location=labelInput('Location','select'),url=labelInput('Repository URL'),path=labelInput('Path'),name=labelInput('Name'),prompt=labelInput('First prompt (optional)','textarea');
  const hint=el('div',null,'ns-hint');hint.setAttribute('aria-live','polite');path.wrap.append(hint);
  const target=el('div',null,'ns-target');target.setAttribute('aria-live','polite');name.wrap.append(target);
  function updateHint(){const text=pathHint(path.input.value);hint.textContent=text;hint.hidden=!text;}
  function updateTarget(){target.textContent=mode==='import'?'':targetPath(scan?.roots?.find(r=>r.id===location.input.value),name.input.value);}
  location.input.addEventListener('change',updateTarget);
  path.input.autocomplete='off';name.input.autocomplete='off';prompt.input.rows=4;
  fields.prepend(folders,imported);form.append(fields);
  const progress=el('div');progress.setAttribute('role','status');progress.setAttribute('aria-live','polite');
  const error=el('p',null,'ns-error');error.setAttribute('role','alert');
  const actions=el('div',null,'ns-actions'),launch=el('button','Launch'),retry=el('button','Retry'),send=el('button','Send'),discard=el('button','Start new');
  launch.type='submit';retry.type=send.type=discard.type='button';actions.append(launch,retry,send,discard);form.append(progress,error,actions);dialog.append(head,tabs,form);doc.body.append(dialog);
  let mode='open',scan=null,selected=null,listing=false,nameEdited=false,submitting=false,job=null,previousFocus=null,scanGeneration=0;
  const jobs=new Set(),tabButtons=[];
  function close(){dialog.close();previousFocus?.focus?.();}
  closeButton.addEventListener('click',close);
  dialog.addEventListener('cancel',e=>{e.preventDefault();close();});
  // Keep keyboard focus inside the modal, including browsers with incomplete dialog support.
  dialog.addEventListener('keydown',e=>{if(e.key!=='Tab')return;const nodes=[...dialog.querySelectorAll('button,input,textarea,select')].filter(n=>!n.disabled&&!n.hidden&&!n.closest('[hidden]'));const first=nodes[0],last=nodes[nodes.length-1];if(e.shiftKey&&doc.activeElement===first){e.preventDefault();last?.focus();}else if(!e.shiftKey&&doc.activeElement===last){e.preventDefault();first?.focus();}});
  async function request(type,data={}){const reply=await HX.feedRequest(type,data);if(reply?.type==='error')throw new Error(reply.message);return reply;}
  const launchBlocked=()=>mode==='open'?!selected:mode==='import'?!path.input.value.trim():!location.input.value;
  function render(){
    const status=job?.status||{},model=statusModel(status);
    fields.disabled=submitting||!!job;tabs.hidden=!!job;
    location.wrap.hidden=mode==='open'||mode==='import';updateTarget();updateHint();
    folders.hidden=mode!=='open';imported.hidden=mode!=='import'||!imported.childElementCount;url.wrap.hidden=mode!=='clone';path.wrap.hidden=mode!=='import';name.wrap.hidden=mode==='open';
    for(const [key,button] of tabButtons){button.setAttribute('aria-selected',String(key===mode));button.tabIndex=key===mode?0:-1;}
    launch.hidden=!model.buttons.launch;launch.disabled=submitting||listing||launchBlocked();retry.hidden=!model.buttons.retry;send.hidden=!model.buttons.send;discard.hidden=!model.buttons.discard;retry.disabled=send.disabled=discard.disabled=submitting;
    progress.replaceChildren();
    if(status.state){progress.append(el('p',status.state==='done'?'Session ready; waiting for inventory…':status.state));for(const step of model.steps){const row=el('div',step.mark+' '+step.label,'ns-step');row.dataset.state=step.state;progress.append(row);}if(status.prompt==='pending')progress.append(el('p','Waiting to send first prompt…'));if(status.prompt==='not_sent')progress.append(el('p','First prompt was not sent.'));}
    const notice=blockedNotice(status);
    if(notice){const box=el('div',null,'ns-blocked'),button=el('button','Open session');button.type='button';button.addEventListener('click',()=>{const id=sessionId(HX.sessions(),status.session);if(id)HX.open(id);});box.append(el('p',notice),button);progress.append(box);}
    error.textContent=model.error||'';
  }
  async function load(){
    const generation=++scanGeneration;listing=true;selected=null;scan=null;folders.replaceChildren(el('p','Loading folders…'));imported.replaceChildren();render();
    try{const reply=await request('newprojectlist');if(generation!==scanGeneration)return;scan=reply;location.input.replaceChildren();for(const option of rootOptions(reply.roots)){const node=el('option',option.label);node.value=option.value;location.input.append(node);}updateTarget();folders.replaceChildren();for(const folder of reply.folders||[]){const b=el('button',folder.name+' — '+(reply.roots?.find(r=>r.id===folder.root_id)?.label||'')+(folder.session?' — already open in '+folder.session:''));b.type='button';b.className=folder.session?'ns-live':'';b.addEventListener('click',()=>{if(folder.session){const id=sessionId(HX.sessions(),folder.session);if(id)HX.open(id);close();return;}selected=folder.id;for(const button of folders.querySelectorAll('button'))button.setAttribute('aria-pressed',String(button===b));render();});folders.append(b);}if(!reply.folders?.length)folders.append(el('p','No existing projects found.'));imported.replaceChildren();for(const item of reply.imported||[]){const b=el('button',item.name+' — '+item.path+(item.session?' — already open in '+item.session:''));b.type='button';b.className=item.session?'ns-live':'';b.addEventListener('click',()=>{if(item.session){const id=sessionId(HX.sessions(),item.session);if(id)HX.open(id);close();return;}path.input.value=item.path;name.input.value=item.name;for(const button of imported.querySelectorAll('button'))button.setAttribute('aria-pressed',String(button===b));render();});imported.append(b);}imported.hidden=mode!=='import'||!imported.childElementCount;}
    catch(e){if(generation===scanGeneration)error.textContent=String(e.message||e);}
    finally{if(generation===scanGeneration){listing=false;launch.disabled=submitting||launchBlocked();}}
  }
  for(const [key,label] of [['open','Open existing'],['new','New folder'],['clone','Clone'],['import','Import folder']]){const b=el('button',label);b.type='button';b.setAttribute('role','tab');b.addEventListener('click',()=>{mode=key;render();});b.addEventListener('keydown',e=>{if(!['ArrowLeft','ArrowRight'].includes(e.key))return;e.preventDefault();const i=tabButtons.findIndex(([k])=>k===mode),next=tabButtons[(i+(e.key==='ArrowRight'?1:tabButtons.length-1))%tabButtons.length][1];next.click();next.focus();});tabButtons.push([key,b]);tabs.append(b);}
  name.input.addEventListener('input',()=>{nameEdited=true;updateTarget();});url.input.addEventListener('input',()=>{if(!nameEdited)name.input.value=nameFromURL(url.input.value);updateTarget();});
  path.input.addEventListener('input',()=>{if(!nameEdited)name.input.value=nameFromPath(path.input.value);updateHint();launch.disabled=submitting||listing||launchBlocked();});
  function alertPrompt(j){if(j.status.prompt==='not_sent'&&!j.alerted){j.alerted=true;HX.recordAlert?.({key:'new-session-prompt:'+j.id,text:'First prompt was not sent'+(j.status.session?' for '+j.status.session:''),kind:'error',session:j.status.session});}}
  async function poll(j){
    try{
      j.status=await request('newprojectstatus',{job_id:j.id});
      if(job===j)render();
      if(j.status.state==='done'){
        if(j.status.prompt==='not_sent')alertPrompt(j);
        const id=j.opened?null:sessionId(HX.sessions(),j.status.session);
        if(id){j.opened=true;HX.open(id);if(job===j&&dialog.open)close();}
        // Give the inventory 60 s to show the new session, then stop waiting.
        else if(!j.opened&&(j.waits=(j.waits||0)+1)>60)j.opened=true;
      }
      const again=j.status.state==='running'||j.status.prompt==='pending'||(j.status.state==='done'&&!j.opened);
      if(again)j.timer=setTimeout(()=>poll(j),1000);else jobs.delete(j);
    }catch(e){if(job===j&&dialog.open)error.textContent=String(e.message||e);j.timer=setTimeout(()=>poll(j),1000);}
  }
  async function start(retrying=false){
    if(submitting)return;
    const data=retrying?{...job.fields,retry_job:job.id}:mode==='import'?{mode:'import',path:path.input.value,name:name.input.value,first_prompt:prompt.input.value}:{mode,root_id:location.input.value,scan_id:scan?.scan_id,folder_id:selected,name:name.input.value,url:url.input.value,first_prompt:prompt.input.value};
    const invalid=validate(data);if(invalid){error.textContent=invalid;return;}
    data.request_key=globalThis.crypto?.randomUUID?.()||Date.now().toString(36)+'-'+Math.random().toString(36).slice(2);
    submitting=true;render();
    try{const reply=await request('newproject',data);job={id:reply.job_id,fields:data,status:{state:'running',steps:[],prompt:'none'}};jobs.add(job);render();poll(job);}
    catch(e){error.textContent=String(e.message||e);}
    finally{submitting=false;fields.disabled=!!job;launch.disabled=launchBlocked();retry.disabled=send.disabled=false;}
  }
  form.addEventListener('submit',e=>{e.preventDefault();if(!job)start();});retry.addEventListener('click',()=>start(true));
  // Drop a kept job (e.g. a prompt the owner already typed by hand) and show a fresh form.
  discard.addEventListener('click',()=>{if(submitting||!job)return;clearTimeout(job.timer);jobs.delete(job);job=null;render();load();});
  send.addEventListener('click',async()=>{if(submitting||!job)return;submitting=true;render();try{await request('newprojectsend',{job_id:job.id});clearTimeout(job.timer);job.alerted=false;job.status.prompt='pending';jobs.add(job);poll(job);}catch(e){error.textContent=String(e.message||e);}finally{submitting=false;send.disabled=false;}});
  function open(event){if(dialog.open)return;previousFocus=doc.activeElement;// Keep a running job, a retryable failure and an unsent prompt; anything else starts a fresh form.
    const st=job?.status||{};if(job&&!(st.state==='running'||(st.state==='failed'&&st.retryable)||(st.state==='done'&&st.prompt==='not_sent')))job=null;const requested=event?.detail?.mode;if(!job&&tabButtons.some(([k])=>k===requested))mode=requested;dialog.showModal();render();if(!job)load();closeButton.focus();}
  doc.addEventListener('hx:newsession',open);
  render();const api={open,close};doc.__mcNewSession=api;return api;
}
