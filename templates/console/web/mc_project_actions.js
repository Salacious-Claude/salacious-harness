export const deleteEnabled=(typed,name)=>typeof name==='string'&&name.length>0&&typed===name;
export const warningLines=preview=>Array.isArray(preview?.warnings)?preview.warnings.map(String):[];
export const closeNeedsConfirm=card=>card===true||card?.state==='working'||card?.dataset?.state==='working';

export function mount(HX){
  if(typeof document==='undefined'||!HX)return null;
  const doc=document;
  const el=(tag,text,cls)=>{const n=doc.createElement(tag);if(text)n.textContent=text;if(cls)n.className=cls;return n;};
  async function request(type,data){const r=await HX.feedRequest(type,data);if(r?.type==='error')throw Error(r.message);return r;}
  function notice(text){
    const n=el('div',text,'pa-toast');n.setAttribute('role','status');doc.body.append(n);setTimeout(()=>n.remove(),8000);
  }
  function modal(title){
    const previous=doc.activeElement,overlay=el('div',null,'pa-overlay'),box=el('section',null,'pa-dialog');
    box.setAttribute('role','dialog');box.setAttribute('aria-modal','true');
    const heading=el('h2',title);heading.id='pa-title';box.setAttribute('aria-labelledby',heading.id);box.append(heading);overlay.append(box);doc.body.append(overlay);
    let stopped=false;
    const close=()=>{if(stopped)return;stopped=true;overlay.remove();previous?.focus?.();};
    const cancel=el('button','Cancel');cancel.type='button';cancel.addEventListener('click',close);
    const actions=el('div',null,'pa-actions');actions.append(cancel);
    box.addEventListener('keydown',e=>{
      if(e.key==='Escape'){e.preventDefault();close();}
      if(e.key==='Tab'){
        const nodes=[...box.querySelectorAll('button,input')].filter(n=>!n.disabled&&!n.hidden),first=nodes[0],last=nodes.at(-1);
        if(e.shiftKey&&doc.activeElement===first){e.preventDefault();last?.focus();}
        else if(!e.shiftKey&&doc.activeElement===last){e.preventDefault();first?.focus();}
      }
    });
    return {box,actions,cancel,close,get stopped(){return stopped;}};
  }
  async function poll(job){
    if(!job.job_id)throw Error('Project action did not start');
    notice('Closing project…');
    for(;;){
      const status=await request('closeprojectstatus',{job_id:job.job_id});
      if(status.state==='failed')throw Error(status.error||'Project action failed');
      if(status.state==='done'){notice(status.trash_path?'Moved to '+status.trash_path:'Project closed');return;}
      await new Promise(resolve=>setTimeout(resolve,500));
    }
  }
  function confirmClose(session){
    const m=modal('Close project'),line=el('p','Claude is working in '+session+'. Close anyway?'),yes=el('button','Close');
    yes.type='button';m.actions.append(yes);m.box.append(line,m.actions);m.cancel.focus();
    yes.addEventListener('click',()=>{m.close();performClose(session,true);});
  }
  async function performClose(session,force=false){
    try{const job=await request('closeproject',{session,force});if(job.needs_confirm==='busy'){confirmClose(session);return;}await poll(job);}
    catch(e){notice(e.message||String(e));}
  }
  async function remove(session){
    const m=modal('Delete project…'),progress=el('p','Checking project…'),error=el('p',null,'pa-warnings');error.setAttribute('role','alert');
    m.box.append(progress,error,m.actions);m.cancel.focus();
    try{
      const preview=await request('deleteprojectpreview',{session});if(m.stopped)return;
      progress.textContent=preview.path;
      const warnings=warningLines(preview),list=el('ul',null,'pa-warnings');
      for(const warning of warnings)list.append(el('li',warning));
      const help=el('p','The folder moves to ~/.harness-trash and can be moved back.');
      const label=el('label','Type '+preview.name+' to delete'),input=el('input');input.type='text';input.autocomplete='off';label.append(input);
      const move=el('button','Move to trash','pa-danger');move.type='button';move.disabled=true;
      input.addEventListener('input',()=>{move.disabled=!deleteEnabled(input.value,preview.name);});
      m.box.insertBefore(warnings.length?list:el('p','No uncommitted or unpushed work found.'),error);
      if(preview.busy)m.box.insertBefore(el('p','Claude is working in '+preview.name+'. Moving to trash will close it.'),error);
      m.box.insertBefore(help,error);m.box.insertBefore(label,error);m.actions.append(move);input.focus();
      move.addEventListener('click',async()=>{
        move.disabled=true;input.disabled=true;
        try{const job=await request('deleteproject',{preview_id:preview.preview_id,confirm_name:input.value});m.close();await poll(job);}
        catch(e){if(m.stopped)notice(e.message||String(e));else{error.textContent=e.message||String(e);input.disabled=false;move.disabled=!deleteEnabled(input.value,preview.name);}}
      });
    }catch(e){error.textContent=e.message||String(e);progress.textContent='Unable to preview project';}
  }
  HX.projectActions={close(session,busy){if(closeNeedsConfirm(busy))confirmClose(session);else performClose(session);},remove};
  return HX.projectActions;
}
