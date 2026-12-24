const FINISHED=new Set(['done','failed','stopped','cap_stopped','floor_stopped','denied','expired']);
const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const finishedAt=job=>job.finished_at??job.started_at??job.created_at??0;

export function colabModel(reply){
  const available=reply?.available===true&&reply.signed_in!==false;
  const jobs=available&&Array.isArray(reply.jobs)?reply.jobs:[];
  return {
    available,
    balance:available?reply.balance:null,
    rate:available?reply.rate:null,
    tripped:available&&reply.tripped===true,
    requested:jobs.filter(job=>job?.status==='requested'),
    approved:jobs.filter(job=>job?.status==='approved'),
    running:jobs.filter(job=>job?.status==='running'),
    finished:jobs.filter(job=>FINISHED.has(job?.status)).sort((a,b)=>finishedAt(b)-finishedAt(a)).slice(0,10),
  };
}

const units=(value,suffix)=>Number.isFinite(value)?`${value} ${suffix}`:'unknown';
function elapsed(started,now){
  if(!Number.isFinite(started))return 'unknown';
  const seconds=Math.max(0,Math.floor(now-started));
  return `${Math.floor(seconds/60)}m ${seconds%60}s`;
}

function button(kind,label,job){
  const id=job===undefined?'':` data-job="${esc(job)}"`;
  return `<button type="button" data-colab-act="${kind}"${id}>${label}</button>`;
}

function jobGroup(title,jobs,details,actions=()=>''){
  const rows=jobs.map(job=>`<li class="colab-job"><div><strong>${esc(job.id)}</strong> ${esc(job.script)}
    <div class="colab-meta">${esc(job.gpu)} · ${details(job)}</div></div><div class="colab-actions">${actions(job)}</div></li>`);
  return `<section><h3>${title}</h3>${rows.length?`<ul>${rows.join('')}</ul>`:'<p class="colab-meta">None</p>'}</section>`;
}

export function render(body,reply,act,now=Date.now()/1000){
  const model=colabModel(reply);
  const notice='<p class="colab-notice" role="status"></p>';
  if(!model.available){
    body.innerHTML=`${notice}<p>Colab is not set up</p>`;
    body.onclick=null;
    return;
  }
  const guard=model.tripped?`<span class="colab-tripped">Tripped</span> ${button('resume','Release')}`:'Clear';
  const deny=job=>button('deny','Deny',job.id);
  const pending=job=>`${model.tripped?'':button('approve','Approve',job.id)}${deny(job)}`;
  const cap=job=>units(job.cap_min,'min');
  body.innerHTML=`<div class="colab-summary">
    <span>Balance <strong>${units(model.balance,'CU')}</strong></span>
    <span>Rate <strong>${units(model.rate,'CU/h')}</strong></span>
    <span>Guard ${guard}</span>
  </div>${notice}
  ${jobGroup('Requested',model.requested,job=>`Cap ${cap(job)}`,pending)}
  ${model.approved.length?jobGroup('Approved',model.approved,job=>`Cap ${cap(job)}`,deny):''}
  ${jobGroup('Running',model.running,job=>`${elapsed(job.started_at,now)} elapsed / ${cap(job)} cap`,job=>button('stop','Stop',job.id))}
  ${jobGroup('Last finished',model.finished,job=>esc(job.status))}`;
  body.onclick=event=>{
    const target=event.target.closest('button[data-colab-act]');
    if(target)return act(target.dataset.colabAct,target.dataset.job);
  };
}

export function mount(HX,{doc=globalThis.document}={}){
  const routeButton=doc?.getElementById('routebtn');
  const routeView=doc?.getElementById('routeview');
  if(!routeButton||!routeView)return null;
  const win=doc.defaultView;
  const tab=doc.createElement('button');
  tab.id='colabbtn';
  tab.className='viewbtn';
  tab.type='button';
  tab.textContent='Colab';
  tab.setAttribute('aria-pressed','false');
  tab.setAttribute('aria-controls','colabview');
  routeButton.after(tab);

  const view=doc.createElement('section');
  view.id='colabview';
  view.className='colabview';
  view.hidden=true;
  view.setAttribute('aria-label','Colab');
  const main=doc.querySelector?.('main');
  if(main)main.append(view);
  else routeView.after(view);

  let timer,pending;
  let acting=false;
  function showError(error){
    if(!view.hidden)view.querySelector('[role="status"]').textContent=error?.message||String(error);
  }
  function refresh(){
    if(view.hidden||acting)return;
    if(!pending){
      pending=Promise.resolve().then(()=>HX.colabRequest()).then(reply=>{
        if(!view.hidden&&!acting)render(view,reply,act);
      },error=>{
        if(!acting)showError(error);
      }).finally(()=>{pending=null;});
    }
    return pending;
  }
  async function act(kind,job){
    if(acting||view.hidden)return;
    acting=true;
    try{
      await pending;
      const reply=await HX.colabAct(kind,job);
      if(reply?.available===false){
        if(!view.hidden)render(view,reply,act);
        return;
      }
    }catch(error){
      showError(error);
      return;
    }finally{acting=false;}
    return refresh();
  }

  function open(){
    if(!view.hidden)return;
    HX.routeView?.close();
    HX.officeView?.close();
    view.hidden=false;
    doc.body.classList.add('colab-on');
    tab.setAttribute('aria-pressed','true');
    view.innerHTML='<p role="status">Loading Colab…</p>';
    timer=win.setInterval(refresh,30000);
    return refresh();
  }
  function close(){
    if(view.hidden)return;
    win.clearInterval(timer);
    view.hidden=true;
    view.onclick=null;
    doc.body.classList.remove('colab-on');
    tab.setAttribute('aria-pressed','false');
    win.dispatchEvent(new win.Event('resize'));
  }
  tab.onclick=()=>view.hidden?open():close();
  doc.getElementById('layouts')?.addEventListener('click',event=>{
    if(event.target.closest('button[data-l]'))close();
  });
  doc.addEventListener('keydown',event=>{if(event.key==='Escape')close();});
  new win.MutationObserver(()=>{if(!routeView.hidden)close();})
    .observe(routeView,{attributes:true,attributeFilter:['hidden']});
  HX.colabView={open,close,isOpen:()=>!view.hidden};
  return HX.colabView;
}
