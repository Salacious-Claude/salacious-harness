const TICKET_ID_RE=/^T-\d{4,}$/;
const STATUSES=['open','working','waiting','fixed','closed','wontfix'];
const KINDS=['bug','task','request','decision'];
const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const isObj=value=>Boolean(value)&&typeof value==='object'&&!Array.isArray(value);
const str=value=>typeof value==='string'?value:(typeof value==='number'&&Number.isFinite(value)?String(value):'');
const normTs=value=>typeof value==='number'&&Number.isFinite(value)?value:(typeof value==='string'?value:'');

function toSeconds(value){
  if(typeof value==='number'&&Number.isFinite(value))return Math.abs(value)>1e12?value/1000:value;
  if(typeof value==='string'&&value.trim()!==''){
    const num=Number(value);
    if(Number.isFinite(num))return Math.abs(num)>1e12?num/1000:num;
    const parsed=Date.parse(value);
    if(Number.isFinite(parsed))return parsed/1000;
  }
  return null;
}

function clip(text,max=140){
  const clean=str(text).replace(/\s+/g,' ').trim();
  return clean.length>max?`${clean.slice(0,max-1)}…`:clean;
}

function firstLine(text){
  const value=str(text);
  const idx=value.search(/[\r\n]/);
  return (idx>=0?value.slice(0,idx):value).trim();
}

function joinParts(parts,sep=' · '){
  return clip(parts.map(part=>str(part).trim()).filter(Boolean).join(sep));
}

function summarizeEvent(type,data){
  if(!isObj(data))return '';
  switch(type){
    case 'filed':
      return joinParts([data.kind,data.title||data.detail],': ')||joinParts([data.status]);
    case 'triaged':
      return joinParts([data.kind,data.title,data.note||data.status]);
    case 'status':{
      const on=str(data.on)?`on ${str(data.on)}`:'';
      return joinParts([data.status||data.to,on,data.note]);
    }
    case 'route_run':{
      const wall=typeof data.wall_s==='number'&&Number.isFinite(data.wall_s)?`${data.wall_s}s`:'';
      const sha=str(data.sha)?str(data.sha).slice(0,7):'';
      return joinParts([data.run||data.run_id,data.status,wall,sha]);
    }
    case 'route_decision':
      return joinParts([data.slice,data.phase,data.pick||data.model,data.status,data.reason||data.review]);
    case 'fallback_ask':
      return joinParts([data.question,data.answer],' -> ')||joinParts([data.prompt,data.text]);
    case 'owner_message':
      return clip(data.text||data.message||data.content||'');
    case 'decision':
      return clip(data.decision||data.rule||data.summary||data.text||data.title||data.note||data.answer||'');
    case 'commit':{
      const sha=str(data.sha).slice(0,7);
      const msg=firstLine(data.message);
      const files=Array.isArray(data.files)&&data.files.length?`${data.files.length} file${data.files.length===1?'':'s'}`:'';
      return joinParts([sha,msg,msg?'':files],' ');
    }
    case 'fix_released':
      return joinParts([data.version||data.tag||data.release,data.note]);
    case 'closed':{
      const fixedIn=str(data.fixed_in)?`fixed in ${str(data.fixed_in)}`:'';
      return joinParts([data.status,data.note||data.reason,fixedIn]);
    }
    default:
      return clip(data.summary||data.message||data.text||'');
  }
}

function normalizeTicket(raw){
  const r=isObj(raw)?raw:{};
  return {
    id:str(r.id),
    title:str(r.title),
    kind:str(r.kind),
    status:str(r.status),
    project:str(r.project),
    ts:normTs(r.ts??r.updated_at??r.created_at),
    age:str(r.age),
  };
}

function normalizeEvent(raw){
  const r=isObj(raw)?raw:{};
  const type=str(r.type);
  return {
    ts:normTs(r.ts),
    type,
    session:str(r.session),
    summary:summarizeEvent(type,r.data),
  };
}

export function ticketsModel(reply){
  if(!isObj(reply)||reply.available!==true){
    return {available:false,mode:'unavailable',tickets:[],ticket:null};
  }
  if(isObj(reply.ticket)){
    const base=normalizeTicket(reply.ticket);
    const rawEvents=Array.isArray(reply.ticket.events)
      ?reply.ticket.events
      :(reply.ticket.events===undefined&&Array.isArray(reply.ticket.timeline)?reply.ticket.timeline:[]);
    return {
      available:true,
      mode:'detail',
      tickets:[],
      ticket:{...base,events:rawEvents.map(normalizeEvent)},
    };
  }
  if(Array.isArray(reply.tickets)){
    // Newest ticket first. The list reply carries no timestamps, so order by ticket number.
    const num=t=>Number(t.id.replace(/\D/g,''))||0;
    const tickets=reply.tickets.map(normalizeTicket).sort((a,b)=>num(b)-num(a));
    return {available:true,mode:tickets.length?'list':'empty',tickets,ticket:null};
  }
  return {available:true,mode:'empty',tickets:[],ticket:null};
}

function formatAge(ts,now){
  const t=toSeconds(ts);
  const n=toSeconds(now);
  if(t===null||n===null)return '';
  const seconds=Math.max(0,Math.floor(n-t));
  if(seconds<60)return `${seconds}s`;
  const minutes=Math.floor(seconds/60);
  if(minutes<60)return `${minutes}m`;
  const hours=Math.floor(minutes/60);
  if(hours<24)return `${hours}h`;
  return `${Math.floor(hours/24)}d`;
}

function formatTime(ts){
  if(typeof ts==='string')return ts;
  const sec=toSeconds(ts);
  if(sec===null)return '';
  const d=new Date(sec*1000);
  if(isNaN(d.getTime()))return '';
  return d.toISOString().replace(/\.\d{3}Z$/,'Z');
}

function selectOptions(values,selected,allLabel){
  const sel=str(selected);
  const list=sel&&!values.includes(sel)?[...values,sel]:values;
  return [
    `<option value=""${sel===''?' selected':''}>${esc(allLabel)}</option>`,
    ...list.map(v=>`<option value="${esc(v)}"${v===sel?' selected':''}>${esc(v)}</option>`),
  ].join('');
}

function listMessage(filters){
  const msg={};
  if(!isObj(filters))return msg;
  for(const key of ['status','project','kind']){
    const value=filters[key];
    if(typeof value==='string'&&value.length>0)msg[key]=value;
  }
  return msg;
}

export function render(body,reply,act,now=Date.now()/1000){
  if(!body||typeof body!=='object')return;
  const model=ticketsModel(reply);
  const notice='<p class="tickets-notice" role="status"></p>';
  if(!model.available){
    body.innerHTML=`${notice}<p class="tickets-unavailable">ticket log unavailable</p>`;
    body.onclick=null;
    body.onchange=null;
    return;
  }
  if(model.mode==='detail'){
    const t=model.ticket;
    const events=t.events.map(ev=>`<li class="tickets-event"><span class="tickets-event-time">${esc(formatTime(ev.ts))}</span><span class="tickets-event-type">${esc(ev.type)}</span>${ev.session?`<span class="tickets-event-session">${esc(ev.session)}</span>`:''}<span class="tickets-event-summary">${esc(ev.summary)}</span></li>`);
    body.innerHTML=`${notice}<div class="tickets-detail">
      <div class="tickets-toolbar"><button type="button" class="tickets-back" data-ticket-act="back">Back</button></div>
      <div class="tickets-header">
        <div class="tickets-header-meta"><span class="tickets-id">${esc(t.id)}</span><span class="tickets-status" data-status="${esc(t.status)}">${esc(t.status)}</span><span class="tickets-kind">${esc(t.kind)}</span><span class="tickets-project">${esc(t.project)}</span></div>
        <h3 class="tickets-detail-title">${esc(t.title)}</h3>
      </div>
      <section class="tickets-timeline"><h3>Timeline</h3>${events.length?`<ul class="tickets-events">${events.join('')}</ul>`:'<p class="tickets-meta">No events</p>'}</section>
    </div>`;
    body.onchange=null;
    body.onclick=event=>{
      const target=event?.target?.closest?.('[data-ticket-act]');
      if(target?.dataset?.ticketAct==='back'&&typeof act==='function')return act('back');
    };
    return;
  }
  const filters=isObj(reply?.filters)?reply.filters:{};
  const filterBar=`<div class="tickets-filters">
    <label>Status <select data-ticket-filter="status" aria-label="Filter by status">${selectOptions(STATUSES,filters.status,'All')}</select></label>
    <label>Kind <select data-ticket-filter="kind" aria-label="Filter by kind">${selectOptions(KINDS,filters.kind,'All')}</select></label>
  </div>`;
  if(model.mode==='empty'){
    body.innerHTML=`${notice}${filterBar}<p class="tickets-empty">No tickets</p>`;
  }else{
    const rows=model.tickets.map(t=>`<li class="tickets-item"><button type="button" class="tickets-row" data-ticket-act="ticket" data-ticket-id="${esc(t.id)}"><span class="tickets-id">${esc(t.id)}</span><span class="tickets-title">${esc(t.title)}</span><span class="tickets-kind">${esc(t.kind)}</span><span class="tickets-status" data-status="${esc(t.status)}">${esc(t.status)}</span><span class="tickets-project">${esc(t.project)}</span><span class="tickets-age">${esc(formatAge(t.ts,now)||t.age)}</span></button></li>`);
    body.innerHTML=`${notice}${filterBar}<ul class="tickets-list">${rows.join('')}</ul>`;
  }
  body.onchange=event=>{
    const target=event?.target?.closest?.('select[data-ticket-filter]')||(event?.target?.dataset?.ticketFilter?event.target:null);
    if(target&&typeof act==='function')return act('filter',{name:target.dataset.ticketFilter,value:target.value??''});
  };
  body.onclick=event=>{
    const target=event?.target?.closest?.('[data-ticket-act]');
    if(target?.dataset?.ticketAct==='ticket'&&typeof act==='function')return act('ticket',target.dataset.ticketId??'');
  };
}

export function mount(HX,{doc=globalThis.document}={}){
  const routeButton=doc?.getElementById('routebtn');
  const routeView=doc?.getElementById('routeview');
  if(!routeButton||!routeView)return null;
  const win=doc.defaultView;
  const tab=doc.createElement('button');
  tab.id='ticketsbtn';
  tab.className='viewbtn';
  tab.type='button';
  tab.textContent='Tickets';
  tab.setAttribute('aria-pressed','false');
  tab.setAttribute('aria-controls','ticketsview');
  const anchorButton=doc.getElementById('colabbtn')||routeButton;
  anchorButton.after(tab);

  const view=doc.createElement('section');
  view.id='ticketsview';
  view.className='ticketsview';
  view.hidden=true;
  view.setAttribute('aria-label','Tickets');
  const main=doc.querySelector?.('main');
  if(main)main.append(view);
  else routeView.after(view);

  let timer,pending;
  let reqSeq=0;
  let selectedId=null;
  let filters={status:'',project:'',kind:''};

  function showError(error){
    if(!view.hidden){
      const status=view.querySelector?.('[role="status"]');
      if(status)status.textContent=error?.message||String(error);
    }
  }
  function refresh({force=false}={}){
    if(view.hidden)return;
    if(!force&&pending)return pending;
    const seq=++reqSeq;
    const id=selectedId;
    const snap={...filters};
    const p=Promise.resolve().then(()=>{
      if(id)return HX.feedRequest('ticket',{id});
      return HX.feedRequest('tickets',listMessage(snap));
    }).then(reply=>{
      if(!view.hidden&&seq===reqSeq){
        const next=!id&&isObj(reply)?{...reply,filters:snap}:reply;
        render(view,next,act);
      }
    },error=>{
      if(seq===reqSeq)showError(error);
    }).finally(()=>{if(pending===p)pending=null;});
    pending=p;
    return p;
  }
  function act(kind,value){
    if(view.hidden)return;
    if(kind==='filter'){
      const name=value?.name;
      if(name==='status'||name==='project'||name==='kind'){
        filters={...filters,[name]:typeof value?.value==='string'?value.value:''};
        selectedId=null;
        return refresh({force:true});
      }
      return;
    }
    if(kind==='ticket'){
      if(typeof value!=='string'||!TICKET_ID_RE.test(value))return;
      selectedId=value;
      return refresh({force:true});
    }
    if(kind==='back'){
      selectedId=null;
      return refresh({force:true});
    }
  }

  function open(opts){
    if(!view.hidden)return;
    if(isObj(opts)){
      for(const key of ['status','project','kind']){
        if(key in opts)filters={...filters,[key]:typeof opts[key]==='string'?opts[key]:''};
      }
    }
    HX.routeView?.close();
    HX.colabView?.close();
    HX.officeView?.close();
    view.hidden=false;
    doc.body?.classList?.add('tickets-on');
    tab.setAttribute('aria-pressed','true');
    view.innerHTML='<p role="status">Loading Tickets…</p>';
    timer=win?.setInterval?.(()=>refresh(),30000);
    return refresh({force:true});
  }
  function close(){
    if(view.hidden)return;
    win?.clearInterval?.(timer);
    selectedId=null;
    view.hidden=true;
    view.onclick=null;
    view.onchange=null;
    doc.body?.classList?.remove('tickets-on');
    tab.setAttribute('aria-pressed','false');
    if(win?.Event)win.dispatchEvent?.(new win.Event('resize'));
  }
  tab.onclick=()=>view.hidden?open():close();
  doc.getElementById('layouts')?.addEventListener('click',event=>{
    if(event.target.closest('button[data-l]'))close();
  });
  doc.addEventListener?.('keydown',event=>{if(event.key==='Escape')close();});
  if(win?.MutationObserver){
    new win.MutationObserver(()=>{if(!routeView.hidden)close();})
      .observe(routeView,{attributes:true,attributeFilter:['hidden']});
    const colabView=doc.getElementById('colabview');
    if(colabView){
      new win.MutationObserver(()=>{if(!colabView.hidden)close();})
        .observe(colabView,{attributes:true,attributeFilter:['hidden']});
    }
  }
  HX.ticketsView={open,close,isOpen:()=>!view.hidden};
  return HX.ticketsView;
}
