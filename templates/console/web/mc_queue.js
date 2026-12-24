// mc_queue: read-only Queue pane body. One card per job, joined across the GPU and CPU lease queues by ticket id.
// Project, cmd and reason text comes from the lease state, so it is only ever set through textContent.

export const PANE_ID='jobqueue';
const CMD_MAX=80;
const isObj=value=>Boolean(value)&&typeof value==='object'&&!Array.isArray(value);
const num=value=>value==null||typeof value==='boolean'||!Number.isFinite(Number(value))?null:Number(value);
const one=value=>num(value)===null?'—':num(value).toFixed(1);
const text=value=>value==null?'':String(value);

function basename(path){
  const clean=text(path).replace(/[\\/]+$/,'');
  return clean.split(/[\\/]/).pop()||'—';
}

function duration(seconds){
  if(num(seconds)===null)return '';
  const n=Math.max(0,Math.floor(num(seconds)));
  if(n<60)return `${n}s`;
  const h=Math.floor(n/3600),m=Math.floor((n%3600)/60);
  return h?(m?`${h}h${m}m`:`${h}h`):`${m}m`;
}

function readingsOf(gpu,cpu){
  const used=num(gpu?.memory_used_mib),pct=num(cpu?.cpu_pct);
  return {
    gpu:gpu?`${used===null?'—':Math.round(used)} MiB used`:'—',
    cpu:cpu?`${pct===null?'—':Math.round(pct*10)/10}% · ${one(cpu.mem_available_gib)}/${one(cpu.mem_total_gib)} GiB free`:'—',
  };
}

// The waits-for rule. `rows` holds the job's ticket in each list it is in: gpuQueue, gpuHolder, cpuQueue, cpuHolder.
function waitsForOf(rows){
  if(rows.gpuQueue)return rows.gpuQueue.wants_cpu?['gpu','cpu']:['gpu'];
  return rows.cpuQueue?['cpu']:[];
}

function labelOf(rows,waitsFor,holds){
  if(waitsFor.length===1&&waitsFor[0]==='cpu'&&rows.gpuHolder)return 'CPU (holds GPU)';
  return (waitsFor.length?waitsFor:holds).map(side=>side.toUpperCase()).join(' + ');
}

function reasonOf(rows,gpu,cpu){
  const parts=[];
  const add=part=>{if(part&&!parts.some(have=>have.includes(part)))parts.push(part);};
  if(rows.gpuQueue&&gpu.queue_off)add('GPU queue off');
  // With the queue off, gpu.waiting_reason is 'queue off', which the line above already says.
  if(rows.gpuQueue?.next===true)add(text(gpu.waiting_reason));
  if(rows.cpuQueue?.next===true)add(text(cpu.waiting_reason));
  if(rows.cpuHolder?.suspended===true)add('suspended: slot free');
  return parts.join(' · ');
}

function flagsOf(all){
  const flags=[];
  if(all.some(row=>row.overrun===true))flags.push('overrun');
  if(all.some(row=>row.paused===true))flags.push('paused');
  if(all.some(row=>row.pause_asked===true))flags.push('pause asked');
  if(all.some(row=>row.suspended===true))flags.push('suspended');
  if(all.some(row=>row.lease_class==='yield'))flags.push('yield');
  return flags;
}

function jobOf(rows,gpu,cpu,now){
  // The queue ticket describes a waiting job best; the holder tickets fill what it lacks.
  const all=[rows.gpuQueue,rows.cpuQueue,rows.gpuHolder,rows.cpuHolder].filter(Boolean);
  const first=key=>all.find(row=>row[key]!=null&&row[key]!=='')?.[key];
  const waitsFor=waitsForOf(rows);
  const holds=[rows.gpuHolder&&'gpu',rows.cpuHolder&&'cpu'].filter(Boolean);
  const cmd=first('cmd');
  const etaRow=all.find(row=>num(row.eta_s)!==null);
  const holder=rows.gpuHolder||rows.cpuHolder;
  const granted=num(holder?.granted_at);
  let age=num(holder?.age_s);
  if(age===null&&granted!==null&&num(now)!==null)age=Math.max(0,num(now)-granted);
  return {
    id:text(first('id')),
    project:basename(first('project')),
    cmd:(Array.isArray(cmd)?cmd.join(' '):text(cmd)).slice(0,CMD_MAX),
    waitsFor,
    holds,
    label:labelOf(rows,waitsFor,holds),
    next:rows.gpuQueue?.next===true||rows.cpuQueue?.next===true,
    reason:reasonOf(rows,gpu,cpu),
    wait_s:num((rows.gpuQueue||rows.cpuQueue)?.wait_s),
    age_s:age,
    eta_s:num(etaRow?.eta_s),
    eta_source:etaRow?.eta_source??null,
    flags:flagsOf(all),
  };
}

// Pure. `now` (epoch seconds) is optional: it only gives an age to GPU holders, whose tickets carry no age_s.
export function queueModel(reply,now=null){
  const gpu=isObj(reply?.gpu)?reply.gpu:null;
  const cpu=isObj(reply?.cpu)?reply.cpu:null;
  const jobs=new Map();
  const collect=(side,list,slot)=>{
    for(const [index,row] of (Array.isArray(side?.[list])?side[list]:[]).entries()){
      if(!isObj(row))continue;
      // A ticket without an id cannot be joined, so it gets a key of its own.
      const key=row.id==null||row.id===''?`${slot}#${index}`:`id:${row.id}`;
      if(!jobs.has(key))jobs.set(key,{});
      jobs.get(key)[slot]??=row;
    }
  };
  collect(gpu,'queue','gpuQueue');
  collect(gpu,'holders','gpuHolder');
  collect(cpu,'queue','cpuQueue');
  collect(cpu,'holders','cpuHolder');
  const all=[...jobs.values()].map(rows=>jobOf(rows,gpu,cpu,now));
  return {
    errors:(Array.isArray(reply?.errors)?reply.errors:[]).filter(Boolean).map(String),
    readings:readingsOf(gpu,cpu),
    running:all.filter(job=>!job.waitsFor.length),
    waiting:all.filter(job=>job.waitsFor.length),
  };
}

export function render(body,reply,now=Date.now()/1000){
  const doc=body.ownerDocument||globalThis.document;
  const node=(tag,className,content,parent)=>{
    const el=doc.createElement(tag);
    if(className)el.className=className;
    if(content!=null)el.textContent=content;
    parent.append(el);
    return el;
  };
  const model=queueModel(reply,now);
  const hasData=isObj(reply?.gpu)||isObj(reply?.cpu);
  body.replaceChildren();
  for(const error of model.errors)node('p','queue-error',error,body);

  const readings=node('div','queue-readings',null,body);
  for(const [title,reading] of [['GPU',model.readings.gpu],['CPU',model.readings.cpu]]){
    const line=node('div','queue-reading',null,readings);
    node('b','queue-reading-name',title,line);
    node('span','queue-reading-value',reading,line);
  }

  const card=(job,list)=>{
    const waiting=job.waitsFor.length>0;
    const item=node('li','queue-card',null,list);
    const head=node('div','queue-head',null,item);
    node('b','queue-project',job.project,head);
    node('span',waiting?'queue-label queue-waits':'queue-label',`${waiting?'waits for':'holds'} ${job.label}`,head);
    if(job.next)node('span','queue-next','next',head);
    for(const flag of job.flags)node('span','queue-flag',flag,head).setAttribute('data-flag',flag);
    node('div','queue-cmd',job.cmd,item);
    if(job.reason)node('div','queue-reason',job.reason,item);
    const eta=duration(job.eta_s);
    const parts=[
      waiting?`wait ${duration(job.wait_s)||'—'}`:`age ${duration(job.age_s)||'—'}`,
      eta?`eta ${eta}${job.eta_source?` (${job.eta_source})`:''}`:'no eta',
    ];
    node('div','queue-meta',parts.join(' · '),item);
  };
  for(const [title,jobs] of [['Running',model.running],['Waiting',model.waiting]]){
    const section=node('section','queue-section',null,body);
    section.setAttribute('aria-label',title);
    node('h3','queue-title',title,section);
    if(!jobs.length){
      node('p','queue-empty',hasData?'No jobs':'No data',section);
      continue;
    }
    const list=node('ul','queue-list',null,section);
    for(const job of jobs)card(job,list);
  }
}

export function mount(HX){
  // The pane, its 'jobqueue' feed and its poll timer belong to console.js and the layout: a feed polls only
  // while its pane is shown. mount adds no element; it hands the one card renderer to that feed.
  HX.queuePane={id:PANE_ID,render};
  return HX.queuePane;
}
