// Route runs view and SVG graph builder; pure helpers plus DOM-scoped render and mount.
export const POLL_MS=5000;
const CELL_W=180,CELL_H=92,NODE_W=152,NODE_H=72,PAD_X=16,PAD_Y=16;
const GRAPH_AGENTS=new Set(['router','brief_check','planner','worker','judge']);
const VALID_STATUS=new Set(['pass','fail','held','none']);
const boundBodies=new WeakMap();

function str(v){
  return v===null||v===undefined?'':String(v);
}

function num(v){
  const n=Number(v);
  return Number.isFinite(n)?n:0;
}

function normStatus(value){
  if(value===null||value===undefined)return 'none';
  const s=String(value).trim().toLowerCase();
  if(!s)return 'none';
  if(s==='budget_stop'||s==='needs_fallback_approval'||s==='stopped')return 'held';
  if(s.startsWith('pass')||s==='ok'||s==='done'||s==='applied')return 'pass';
  if(s.startsWith('fail')||s==='error'||s==='rejected')return 'fail';
  return 'none';
}

function sliceIdOf(slice,index){
  const a=slice?.slice_id;
  if(a!==null&&a!==undefined&&String(a)!=='')return String(a);
  const b=slice?.id;
  if(b!==null&&b!==undefined&&String(b)!=='')return String(b);
  return 's'+(index+1);
}

export function esc(text){
  if(text===null||text===undefined)return '';
  return String(text).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function fmtDuration(sec){
  const s=Math.max(0,Math.floor(Number.isFinite(sec)?sec:0));
  if(s<60)return `${s} s`;
  if(s<3600)return `${Math.floor(s/60)} min`;
  const h=Math.floor(s/3600);
  const m=Math.floor((s%3600)/60);
  return `${h}h ${m}m`;
}

export function fmtRunTime(started,ended,live,now=Date.now()){
  if(typeof started!=='number'||!Number.isFinite(started))return '';
  const months=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const d=new Date(started*1000);
  const hh=String(d.getHours()).padStart(2,'0');
  const mm=String(d.getMinutes()).padStart(2,'0');
  let out=`${months[d.getMonth()]} ${d.getDate()} ${hh}:${mm}`;
  if(d.getFullYear()!==new Date(now).getFullYear())out+=` ${d.getFullYear()}`;
  if(live)out+=` \u00b7 running ${fmtDuration(now/1000-started)}`;
  else if(typeof ended==='number'&&Number.isFinite(ended))out+=` \u00b7 ${fmtDuration(ended-started)}`;
  return out;
}

export function runRows(reply){
  if(!reply||!Array.isArray(reply.runs))return [];
  return reply.runs.map(r=>({
    run:str(r?.run),
    status:str(r?.status),
    request:str(r?.request),
    slices:num(r?.slices),
    attempts:num(r?.attempts),
    tokens:num(r?.tokens),
    live:r?.live===true,
    started:typeof r?.started==='number'&&Number.isFinite(r.started)?r.started:null,
    ended:typeof r?.ended==='number'&&Number.isFinite(r.ended)?r.ended:null,
  }));
}

function isNodePicked(node,applied,meta){
  if(!Array.isArray(applied)||!applied.length||!node)return false;
  const nid=str(node.id);
  const kind=str(node.kind);
  const sid=str(meta?.sid);
  const att=num(meta?.att);
  const matchStr=raw=>{
    const s=str(raw).trim();
    if(!s)return false;
    if(s===nid)return true;
    const low=s.toLowerCase();
    if(kind==='planner'&&low==='planner')return true;
    if(kind==='judge'&&(low==='judge'||s===`judge:${sid}`||s===`j:${sid}`))return true;
    if(kind==='worker'){
      if(low==='worker')return true;
      if(att>0&&(low===`worker:${att}`||low===`worker#${att}`||low===`worker.${att}`))return true;
      if(sid&&att>0&&(s===`worker:${sid}:${att}`||s===`w:${sid}:${att}`||s===`${sid}:${att}`))return true;
    }
    return false;
  };
  for(const entry of applied){
    if(typeof entry==='string'){
      if(matchStr(entry))return true;
      continue;
    }
    if(!entry||typeof entry!=='object')continue;
    if(str(entry.id||entry.node)===nid)return true;
    const rawStep=str(entry.agent||entry.step||entry.kind).trim();
    const agent=rawStep.toLowerCase();
    if(agent==='planner'){
      if(kind==='planner')return true;
    }else if(agent==='judge'){
      const es=str(entry.slice??entry.slice_id).trim();
      if(kind==='judge'&&(!es||es===sid))return true;
    }else if(agent==='worker'){
      const es=str(entry.slice??entry.slice_id).trim();
      const hasAtt=entry.attempt!==null&&entry.attempt!==undefined&&entry.attempt!=='';
      const ea=hasAtt?num(entry.attempt):0;
      if(kind==='worker'&&(!es||es===sid)&&(!hasAtt||ea===att))return true;
    }else if(matchStr(rawStep)){
      return true;
    }
  }
  return false;
}

export function graphModel(detail){
  const d=detail&&typeof detail==='object'?detail:{};
  const slices=Array.isArray(d.slices)?d.slices:[];
  const planSlices=Array.isArray(d.plan_slices)?d.plan_slices:[];
  const calls=Array.isArray(d.calls)?d.calls:[];
  const verdicts=Array.isArray(d.verdicts)?d.verdicts:[];
  const picksApplied=Array.isArray(d.picks?.applied)?d.picks.applied:[];

  const planGoals=new Map();
  for(const ps of planSlices){
    if(ps&&typeof ps==='object'&&ps.id!==null&&ps.id!==undefined){
      planGoals.set(String(ps.id),str(ps.goal));
    }
  }

  const verdictMap=new Map();
  for(const v of verdicts){
    if(!v||typeof v!=='object')continue;
    const key=str(v.slice)+'\0'+num(v.attempt);
    verdictMap.set(key,v);
  }

  const fixed={
    router:{id:'router',kind:'router',label:'router',model:'',effort:'',tokens:0,status:'none',picked:false,col:0,row:0},
    brief_check:{id:'brief_check',kind:'brief_check',label:'brief_check',model:'',effort:'',tokens:0,status:'none',picked:false,col:1,row:0},
    planner:{id:'planner',kind:'planner',label:'planner',model:'',effort:'',tokens:0,status:'none',picked:false,col:2,row:0},
  };
  const fixedMeta={
    router:{seen:false,err:false},
    brief_check:{seen:false,err:false},
    planner:{seen:false,err:false},
  };
  const nodeMeta=new Map();

  const sliceSpecs=slices.map((s,r)=>{
    const sid=sliceIdOf(s,r);
    const models=Array.isArray(s?.models)?s.models:[];
    const rawAtt=s?.attempts!==null&&s?.attempts!==undefined&&s?.attempts!==''?Number(s.attempts):NaN;
    const attempts=Math.max(1,Number.isFinite(rawAtt)&&rawAtt>0?Math.floor(rawAtt):models.length);
    return {s,r,sid,models,attempts};
  });

  const maxAttempts=sliceSpecs.reduce((m,x)=>Math.max(m,x.attempts),0);
  const nodes=[fixed.router,fixed.brief_check,fixed.planner];
  const edges=[
    {from:'router',to:'brief_check'},
    {from:'brief_check',to:'planner'},
  ];

  const attemptWorkers=[];
  const attemptJudges=[];

  for(const {s,r,sid,models,attempts} of sliceSpecs){
    const goal=planGoals.get(sid)||'';
    const testNode={
      id:'t:'+sid,
      kind:'test',
      label:sid+' test',
      model:str(s?.tests_status)||'not run',
      effort:'',
      tokens:0,
      status:normStatus(s?.tests_status),
      picked:false,
      col:3+maxAttempts,
      row:r,
    };
    const judgeNode={
      id:'j:'+sid,
      kind:'judge',
      label:sid+' judge',
      model:str(s?.judge)||'no judge',
      effort:str(s?.status),
      tokens:0,
      status:normStatus(s?.status),
      picked:false,
      col:4+maxAttempts,
      row:r,
    };
    nodeMeta.set(judgeNode.id,{sid});

    let prev='planner';
    for(let i=0;i<attempts;i++){
      const att=i+1;
      const v=verdictMap.get(sid+'\0'+att);
      const status=v?normStatus(v.verdict):(i===attempts-1?normStatus(s?.status):'fail');
      const workerNode={
        id:'w:'+sid+':'+att,
        kind:'worker',
        label:i===0&&goal?`${sid} #${att}: ${goal}`:`${sid} #${att}`,
        model:str(models[i]),
        effort:'',
        tokens:0,
        status,
        picked:false,
        col:3+i,
        row:r,
      };
      nodeMeta.set(workerNode.id,{sid,att});
      nodes.push(workerNode);
      attemptWorkers.push(workerNode);
      attemptJudges.push(judgeNode);
      edges.push({from:prev,to:workerNode.id});
      prev=workerNode.id;
    }

    nodes.push(testNode,judgeNode);
    edges.push({from:prev,to:testNode.id});
    edges.push({from:testNode.id,to:judgeNode.id});
    edges.push({from:judgeNode.id,to:'apply'});
  }

  const applyNode={
    id:'apply',
    kind:'apply',
    label:'apply',
    model:d.applied?'applied':'not applied',
    effort:d.applied?'':str(d.status),
    tokens:0,
    status:d.applied?'pass':normStatus(d.status),
    picked:false,
    col:5+maxAttempts,
    row:0,
  };
  nodes.push(applyNode);
  if(sliceSpecs.length===0){
    edges.push({from:'planner',to:'apply'});
  }

  let workerIdx=0,judgeIdx=0;
  for(const call of calls){
    if(!call||typeof call!=='object')continue;
    const agent=str(call.agent);
    if(agent==='router'||agent==='brief_check'||agent==='planner'){
      const node=fixed[agent];
      const meta=fixedMeta[agent];
      meta.seen=true;
      if(call.error)meta.err=true;
      node.tokens+=num(call.tokens);
      node.model=str(call.model);
      node.effort=str(call.effort);
    }else if(agent==='worker'){
      if(workerIdx<attemptWorkers.length){
        const node=attemptWorkers[workerIdx++];
        node.tokens+=num(call.tokens);
        if(!node.model&&call.model)node.model=str(call.model);
        if(call.effort)node.effort=str(call.effort);
      }
    }else if(agent==='judge'){
      if(judgeIdx<attemptJudges.length){
        const node=attemptJudges[judgeIdx++];
        node.tokens+=num(call.tokens);
        if(call.model)node.model=str(call.model);
        if(call.effort)node.effort=str(call.effort);
      }
    }
  }

  for(const name of ['router','brief_check','planner']){
    const meta=fixedMeta[name];
    fixed[name].status=meta.err?'fail':meta.seen?'pass':'none';
  }

  if(picksApplied.length){
    for(const n of nodes){
      if(isNodePicked(n,picksApplied,nodeMeta.get(n.id))){
        n.picked=true;
      }
    }
  }

  return {nodes,edges};
}

export function graphSvg(model){
  const nodes=Array.isArray(model?.nodes)?model.nodes:[];
  const edges=Array.isArray(model?.edges)?model.edges:[];
  const maxCol=nodes.reduce((m,n)=>Math.max(m,num(n?.col)),0);
  const maxRow=nodes.reduce((m,n)=>Math.max(m,num(n?.row)),0);
  const width=PAD_X*2+maxCol*CELL_W+NODE_W;
  const height=PAD_Y*2+maxRow*CELL_H+NODE_H;

  const pos=new Map();
  for(const n of nodes){
    if(!n||typeof n!=='object')continue;
    pos.set(str(n.id),{x:PAD_X+num(n.col)*CELL_W,y:PAD_Y+num(n.row)*CELL_H});
  }

  const edgeParts=[];
  for(const e of edges){
    const a=pos.get(str(e?.from)),b=pos.get(str(e?.to));
    if(!a||!b)continue;
    const x1=a.x+NODE_W,y1=a.y+NODE_H/2,x2=b.x,y2=b.y+NODE_H/2;
    const mx=Math.round((x1+x2)/2);
    const d=`M${x1} ${y1} C${mx} ${y1} ${mx} ${y2} ${x2} ${y2}`;
    edgeParts.push(`<path class="rt-edge" d="${esc(d)}"/>`);
  }

  const nodeParts=[];
  for(const n of nodes){
    if(!n||typeof n!=='object')continue;
    const id=str(n.id);
    const st=VALID_STATUS.has(n.status)?n.status:'none';
    const picked=n.picked===true;
    const p=pos.get(id)||{x:PAD_X,y:PAD_Y};
    const lines=[];
    const label=str(n.label),modelName=str(n.model),effort=str(n.effort),tokens=num(n.tokens);
    if(label)lines.push({cls:'rt-label',text:label});
    if(modelName)lines.push({cls:'rt-meta',text:modelName});
    if(effort)lines.push({cls:'rt-meta',text:effort});
    if(tokens>0)lines.push({cls:'rt-tok',text:`${tokens} tok`});
    // Clip each line to the node width (11px sans label ~6.5px/char, 10px mono ~6px/char); the badge takes 44px of the first line.
    const fit=(text,idx,cls)=>{
      const room=NODE_W-16-(picked&&idx===0?46:0);
      const max=Math.max(4,Math.floor(room/(cls==='rt-label'?6.5:6.1)));
      return text.length>max?text.slice(0,max-1)+'\u2026':text;
    };
    const tip=lines.length?`<title>${esc(lines.map(l=>l.text).join('\n'))}</title>`:'';
    const texts=tip+lines.map((line,idx)=>`<text class="${esc(line.cls)}" x="${esc(p.x+8)}" y="${esc(p.y+18+idx*15)}">${esc(fit(line.text,idx,line.cls))}</text>`).join('');
    const badge=picked
      ?`<rect class="rt-picked-bg" x="${esc(p.x+NODE_W-44)}" y="${esc(p.y+4)}" width="40" height="14" rx="4"/><text class="rt-picked-badge" x="${esc(p.x+NODE_W-24)}" y="${esc(p.y+14)}" text-anchor="middle">picked</text>`
      :'';
    nodeParts.push(`<g class="rt-node rt-${esc(st)}${picked?' rt-picked':''}" data-node="${esc(id)}"${picked?' data-picked="1"':''}><rect x="${esc(p.x)}" y="${esc(p.y)}" width="${esc(NODE_W)}" height="${esc(NODE_H)}" rx="8"/>${texts}${badge}</g>`);
  }

  // Scales to the pane width (centred), at most 1.5x and at least 0.75x of natural size; wider graphs scroll.
  return `<svg class="rt-svg" width="${esc(width)}" height="${esc(height)}" style="max-width:${esc(Math.round(width*1.5))}px;min-width:${esc(Math.round(width*0.75))}px" viewBox="${esc(`0 0 ${width} ${height}`)}" xmlns="http://www.w3.org/2000/svg">${edgeParts.join('')}${nodeParts.join('')}</svg>`;
}

function formatValue(v){
  if(v===null||v===undefined||v===''||v===false)return '';
  if(typeof v==='string'||typeof v==='number'||typeof v==='boolean')return String(v);
  if(Array.isArray(v))return v.map(formatValue).filter(Boolean).join(', ');
  if(typeof v==='object'){
    return Object.entries(v)
      .filter(([,val])=>val!==null&&val!==undefined&&val!=='')
      .map(([k,val])=>`${k}: ${typeof val==='object'?JSON.stringify(val):val}`)
      .join(', ');
  }
  return '';
}

function evidenceNames(ev){
  if(!ev)return [];
  if(Array.isArray(ev)){
    return ev.map(item=>{
      if(typeof item==='string')return item;
      if(item&&typeof item==='object')return str(item.name||item.file||item.path);
      return '';
    }).filter(Boolean);
  }
  if(typeof ev==='object')return Object.keys(ev).filter(Boolean);
  if(typeof ev==='string')return [ev];
  return [];
}

function detailsHtml(detail){
  const d=detail&&typeof detail==='object'?detail:{};
  const parts=[];
  const why=str(d.decision?.why);
  if(why)parts.push(`<div class="rt-detail-row"><span class="rt-k">why</span> ${esc(why)}</div>`);
  if(d.error)parts.push(`<div class="rt-error">${esc(d.error)}</div>`);

  const slices=Array.isArray(d.slices)?d.slices:[];
  for(let r=0;r<slices.length;r++){
    const s=slices[r];
    if(!s||typeof s!=='object')continue;
    const sid=sliceIdOf(s,r);
    const defs=Array.isArray(s.defects)?s.defects.map(formatValue).filter(Boolean):(s.defects?[formatValue(s.defects)].filter(Boolean):[]);
    if(defs.length){
      parts.push(`<div class="rt-detail-row"><span class="rt-k">${esc(sid)} defects</span> ${defs.map(x=>esc(x)).join('; ')}</div>`);
    }
    const sfb=formatValue(s.fallback);
    if(sfb){
      parts.push(`<div class="rt-detail-row"><span class="rt-k">${esc(sid)} fallback</span> ${esc(sfb)}</div>`);
    }
  }

  const fb=formatValue(d.fallback);
  if(fb)parts.push(`<div class="rt-detail-row"><span class="rt-k">fallback</span> ${esc(fb)}</div>`);

  const dropped=Array.isArray(d.picks?.dropped)?d.picks.dropped.map(formatValue).filter(Boolean):[];
  if(dropped.length){
    const items=dropped.map(item=>`<li>${esc(item)}</li>`).join('');
    parts.push(`<div class="rt-detail-row"><span class="rt-k">picks dropped</span><ul class="rt-list rt-picks-dropped">${items}</ul></div>`);
  }

  const calls=Array.isArray(d.calls)?d.calls:[];
  const extraCalls=calls.filter(c=>c&&typeof c==='object'&&!GRAPH_AGENTS.has(str(c.agent)));
  if(extraCalls.length){
    const items=extraCalls.map(c=>`<li>${esc(str(c.agent))} / ${esc(str(c.model)||'-')} / ${esc(num(c.tokens))} tok</li>`).join('');
    parts.push(`<div class="rt-detail-row"><span class="rt-k">calls</span><ul class="rt-list">${items}</ul></div>`);
  }

  const files=evidenceNames(d.evidence);
  if(files.length){
    const items=files.map(name=>`<li>${esc(name)}</li>`).join('');
    parts.push(`<div class="rt-detail-row"><span class="rt-k">evidence</span><ul class="rt-list">${items}</ul></div>`);
  }

  return `<div class="rt-details">${parts.join('')}</div>`;
}

function encodePick(model,effort){
  return encodeURIComponent(str(model))+'|'+encodeURIComponent(str(effort));
}

function decodePick(val){
  const s=str(val);
  if(!s)return null;
  const i=s.indexOf('|');
  if(i<0)return {model:s,effort:''};
  try{
    return {model:decodeURIComponent(s.slice(0,i)),effort:decodeURIComponent(s.slice(i+1))};
  }catch{
    return {model:s.slice(0,i),effort:s.slice(i+1)};
  }
}

function readOnTable(item){
  if(!item||typeof item!=='object')return false;
  if(typeof item.on_table==='boolean')return item.on_table;
  if(typeof item.onTable==='boolean')return item.onTable;
  if(typeof item.off_table==='boolean')return !item.off_table;
  if(typeof item.offTable==='boolean')return !item.offTable;
  if(typeof item.needs_fallback==='boolean')return !item.needs_fallback;
  if(typeof item.needsFallback==='boolean')return !item.needsFallback;
  if(typeof item.table==='boolean')return item.table;
  const mark=str(item.mark||item.table||item.kind||item.class).trim().toLowerCase();
  if(mark==='on-table'||mark==='on_table'||mark==='on')return true;
  if(mark==='off-table'||mark==='off_table'||mark==='off'||mark==='fallback')return false;
  return false;
}

function formatOptionLabel(model,effort,onTable,isPlanner){
  const pair=effort?`${model} (${effort})`:model;
  const mark=onTable?'on-table':'off-table';
  if(isPlanner&&!onTable)return `${pair} — ${mark} (needs typed fallback)`;
  return `${pair} — ${mark}`;
}

function normOptionList(raw,globalEfforts,isPlanner){
  let list=null;
  let localEfforts=Array.isArray(globalEfforts)?globalEfforts:[];
  if(Array.isArray(raw)){
    list=raw;
  }else if(raw&&typeof raw==='object'){
    if(Array.isArray(raw.efforts))localEfforts=raw.efforts.map(e=>str(e).trim()).filter(Boolean);
    list=Array.isArray(raw.options)?raw.options
      :Array.isArray(raw.choices)?raw.choices
      :Array.isArray(raw.models)?raw.models
      :Array.isArray(raw.items)?raw.items:null;
  }
  if(!Array.isArray(list))return [];
  const out=[];
  const seen=new Set();
  const pushOpt=(model,effort,onTable)=>{
    const m=str(model).trim();
    const e=str(effort).trim();
    if(!m)return;
    const value=encodePick(m,e);
    if(seen.has(value))return;
    seen.add(value);
    out.push({
      model:m,
      effort:e,
      onTable:Boolean(onTable),
      value,
      label:formatOptionLabel(m,e,Boolean(onTable),isPlanner),
      selected:false,
    });
  };
  for(const item of list){
    if(!item||typeof item!=='object')continue;
    const model=str(item.model).trim();
    if(!model)continue;
    const onTable=readOnTable(item);
    if(Array.isArray(item.efforts)&&item.efforts.length){
      for(const ef of item.efforts)pushOpt(model,ef,onTable);
    }else if(item.effort!==null&&item.effort!==undefined&&str(item.effort).trim()!==''){
      pushOpt(model,item.effort,onTable);
    }else if(localEfforts.length){
      for(const ef of localEfforts)pushOpt(model,ef,onTable);
    }else{
      pushOpt(model,'',onTable);
    }
  }
  return out;
}

function extractWorkerRaw(worker,selectedRow){
  const empty={'1':[],'2':[],'3':[]};
  if(!worker||typeof worker!=='object')return empty;
  let src=worker;
  if(src.attempts&&typeof src.attempts==='object')src=src.attempts;
  if(!Array.isArray(src)&&selectedRow&&Object.prototype.hasOwnProperty.call(src,selectedRow)){
    const byRow=src[selectedRow];
    if(byRow&&typeof byRow==='object')src=byRow;
  }
  if(Array.isArray(src)){
    const hasAttemptField=src.some(x=>x&&typeof x==='object'&&x.attempt!==undefined&&x.attempt!==null);
    if(hasAttemptField){
      const grouped={'1':[],'2':[],'3':[]};
      for(const item of src){
        if(!item||typeof item!=='object')continue;
        const k=String(num(item.attempt));
        if(k!=='1'&&k!=='2'&&k!=='3')continue;
        if(Array.isArray(item.options)||Array.isArray(item.choices)||Array.isArray(item.models)){
          grouped[k]=item;
        }else if(Array.isArray(grouped[k])){
          grouped[k].push(item);
        }
      }
      return grouped;
    }
    return {'1':src[0]||[],'2':src[1]||[],'3':src[2]||[]};
  }
  return {
    '1':src['1']??src[1]??[],
    '2':src['2']??src[2]??[],
    '3':src['3']??src[3]??[],
  };
}

function extractJudgeRaw(judge,selectedRow){
  if(!judge||typeof judge!=='object')return [];
  if(Array.isArray(judge))return judge;
  if(Array.isArray(judge.options)||Array.isArray(judge.choices)||Array.isArray(judge.models)||Array.isArray(judge.items)){
    return judge;
  }
  if(selectedRow&&Object.prototype.hasOwnProperty.call(judge,selectedRow)){
    return judge[selectedRow];
  }
  return [];
}

function normStepSpec(spec){
  if(!spec||typeof spec!=='object')return null;
  const m=str(spec.model).trim();
  if(!m)return null;
  return {model:m,effort:str(spec.effort).trim()};
}

function normPending(pending){
  if(!pending||typeof pending!=='object')return null;
  const rawSteps=pending.steps&&typeof pending.steps==='object'?pending.steps:null;
  if(!rawSteps)return null;
  const row=str(pending.row).trim();
  const typed=str(pending.typed);
  const at=num(pending.at);
  const steps={};
  const summaryParts=[];
  const p=normStepSpec(rawSteps.planner);
  if(p){
    steps.planner=p;
    summaryParts.push(`planner: ${p.effort?`${p.model} (${p.effort})`:p.model}`);
  }
  if(rawSteps.worker&&typeof rawSteps.worker==='object'){
    for(const a of ['1','2','3']){
      const w=normStepSpec(rawSteps.worker[a]??rawSteps.worker[Number(a)]);
      if(w){
        if(!steps.worker)steps.worker={};
        steps.worker[a]=w;
        const rowTag=row?` [${row}]`:'';
        summaryParts.push(`worker #${a}${rowTag}: ${w.effort?`${w.model} (${w.effort})`:w.model}`);
      }
    }
  }
  const j=normStepSpec(rawSteps.judge);
  if(j){
    steps.judge=j;
    summaryParts.push(`judge: ${j.effort?`${j.model} (${j.effort})`:j.model}`);
  }
  if(!summaryParts.length)return null;
  return {
    row,
    typed,
    at,
    steps,
    summary:summaryParts.join(', '),
    notice:'applies to the next run only',
  };
}

function emptySelections(){
  return {planner:null,worker:{'1':null,'2':null,'3':null},judge:null};
}

function selectionsFromPending(normPend,selectedRow){
  const sel=emptySelections();
  if(!normPend)return sel;
  if(normPend.steps.planner)sel.planner={...normPend.steps.planner};
  if(normPend.steps.judge)sel.judge={...normPend.steps.judge};
  if(normPend.steps.worker&&(!normPend.row||normPend.row===selectedRow)){
    for(const a of ['1','2','3']){
      if(normPend.steps.worker[a])sel.worker[a]={...normPend.steps.worker[a]};
    }
  }
  return sel;
}

function resolveSelected(sel,opts){
  const spec=normStepSpec(sel);
  if(!spec)return null;
  let match=opts.find(o=>o.model===spec.model&&o.effort===spec.effort);
  if(!match&&!spec.effort)match=opts.find(o=>o.model===spec.model);
  if(match){
    match.selected=true;
    return {model:match.model,effort:match.effort,onTable:match.onTable,value:match.value};
  }
  return {model:spec.model,effort:spec.effort,onTable:false,value:encodePick(spec.model,spec.effort)};
}

export function pickerModel(options,pending,row,uiState){
  const optObj=options&&typeof options==='object'?options:{};
  const raw=(optObj.options&&typeof optObj.options==='object'&&!Array.isArray(optObj.rows))?optObj.options:optObj;
  const rows=Array.isArray(raw.rows)?raw.rows.map(r=>str(r).trim()).filter(Boolean):[];
  const globalEfforts=Array.isArray(raw.efforts)?raw.efforts.map(e=>str(e).trim()).filter(Boolean):[];
  const normPend=normPending(pending);

  const hasRow=r=>r&&(rows.length===0||rows.includes(r));
  const rowArg=str(row).trim();
  const rawRow=str(raw.row).trim();
  const selectedRow=hasRow(rowArg)?rowArg
    :hasRow(normPend?.row)?normPend.row
    :hasRow(rawRow)?rawRow
    :(rows[0]||rowArg||'');

  const plannerOpts=normOptionList(raw.planner,globalEfforts,true);
  const wRaw=extractWorkerRaw(raw.worker,selectedRow);
  const workerOpts={
    '1':normOptionList(wRaw['1'],globalEfforts,false),
    '2':normOptionList(wRaw['2'],globalEfforts,false),
    '3':normOptionList(wRaw['3'],globalEfforts,false),
  };
  const judgeOpts=normOptionList(extractJudgeRaw(raw.judge,selectedRow),globalEfforts,false);

  const hasUiSel=Boolean(uiState&&typeof uiState==='object'&&uiState.selections);
  const selSrc=hasUiSel?uiState.selections:selectionsFromPending(normPend,selectedRow);

  const plannerSel=resolveSelected(selSrc?.planner,plannerOpts);
  const workerSel={
    '1':resolveSelected(selSrc?.worker?.['1'],workerOpts['1']),
    '2':resolveSelected(selSrc?.worker?.['2'],workerOpts['2']),
    '3':resolveSelected(selSrc?.worker?.['3'],workerOpts['3']),
  };
  const judgeSel=resolveSelected(selSrc?.judge,judgeOpts);

  const steps={};
  const offTableSteps=[];
  if(plannerSel){
    steps.planner={model:plannerSel.model,effort:plannerSel.effort};
    if(!plannerSel.onTable)offTableSteps.push('planner');
  }
  for(const a of ['1','2','3']){
    const ws=workerSel[a];
    if(ws){
      if(!steps.worker)steps.worker={};
      steps.worker[a]={model:ws.model,effort:ws.effort};
      if(!ws.onTable)offTableSteps.push('worker:'+a);
    }
  }
  if(judgeSel){
    steps.judge={model:judgeSel.model,effort:judgeSel.effort};
    if(!judgeSel.onTable)offTableSteps.push('judge');
  }

  const needsFallback=offTableSteps.length>0;
  // Never prefill typed from pending; only explicit live input state populates it.
  const typed=(uiState&&typeof uiState==='object'&&typeof uiState.typed==='string')?uiState.typed:'';
  const phraseOk=!needsFallback||typed==='fallback';
  const busy=Boolean(uiState&&typeof uiState==='object'&&uiState.busy);
  const setDisabled=busy||!phraseOk;
  const error=(uiState&&typeof uiState==='object')?str(uiState.error):'';

  return {
    rows,
    row:selectedRow,
    planner:{
      lockedText:'Fable - locked',
      options:plannerOpts,
      selected:plannerSel,
    },
    worker:{
      '1':{attempt:1,options:workerOpts['1'],selected:workerSel['1']},
      '2':{attempt:2,options:workerOpts['2'],selected:workerSel['2']},
      '3':{attempt:3,options:workerOpts['3'],selected:workerSel['3']},
    },
    judge:{
      options:judgeOpts,
      selected:judgeSel,
    },
    steps,
    offTableSteps,
    needsFallback,
    typed,
    phraseOk,
    setDisabled,
    busy,
    error,
    pending:normPend,
  };
}

function selectOptionsHtml(opts,selected,isPlanner){
  const list=Array.isArray(opts)?opts:[];
  const parts=['<option value="">Table default</option>'];
  let matched=false;
  for(const o of list){
    if(!o||typeof o!=='object')continue;
    const isSel=Boolean(o.selected||(selected&&o.value===selected.value));
    if(isSel)matched=true;
    parts.push(`<option value="${esc(o.value)}"${isSel?' selected':''}>${esc(o.label)}</option>`);
  }
  if(selected&&!matched){
    const lbl=formatOptionLabel(selected.model,selected.effort,Boolean(selected.onTable),Boolean(isPlanner));
    parts.push(`<option value="${esc(selected.value)}" selected>${esc(lbl)}</option>`);
  }
  return parts.join('');
}

export function pickerHtml(model){
  const m=model&&typeof model==='object'&&model.planner&&model.worker&&model.judge
    ?model
    :pickerModel(null,null,'');
  const pendingHtml=m.pending
    ?`<div class="rt-pick-pending"><span class="rt-k">Pending</span><span class="rt-pick-summary">${esc(m.pending.summary)}</span><span class="rt-pick-note">${esc(m.pending.notice||'applies to the next run only')}</span></div>`
    :'';
  const errHtml=m.error?`<div class="rt-error rt-pick-error">${esc(m.error)}</div>`:'';
  const rowOpts=(Array.isArray(m.rows)?m.rows:[]).map(r=>`<option value="${esc(r)}"${r===m.row?' selected':''}>${esc(r)}</option>`).join('');
  const rowSelect=rowOpts||(m.row?`<option value="${esc(m.row)}" selected>${esc(m.row)}</option>`:'');
  const plannerRow=`<div class="rt-pick-row"><span class="rt-pick-label">Planner</span><span class="rt-pick-locked">${esc(m.planner.lockedText||'Fable - locked')}</span><select class="rt-pick-select" data-pick-step="planner" aria-label="Planner override">${selectOptionsHtml(m.planner.options,m.planner.selected,true)}</select></div>`;
  const rowPicker=`<div class="rt-pick-row"><span class="rt-pick-label">Row</span><select class="rt-pick-row-select" data-pick-row="1" aria-label="Worker row">${rowSelect}</select></div>`;
  const workerRows=['1','2','3'].map(a=>{
    const w=m.worker[a]||{options:[],selected:null};
    return `<div class="rt-pick-row"><span class="rt-pick-label">Worker #${esc(a)}</span><select class="rt-pick-select" data-pick-step="worker:${esc(a)}" aria-label="Worker attempt ${esc(a)}">${selectOptionsHtml(w.options,w.selected)}</select></div>`;
  }).join('');
  const judgeRow=`<div class="rt-pick-row"><span class="rt-pick-label">Judge</span><select class="rt-pick-select" data-pick-step="judge" aria-label="Judge">${selectOptionsHtml(m.judge.options,m.judge.selected)}</select></div>`;
  const fallbackRow=m.needsFallback
    ?`<div class="rt-pick-fallback-row"><label class="rt-pick-fallback-label">Off-table step selected</label><input type="text" class="rt-pick-fallback" placeholder="type fallback" value="${esc(m.typed)}" autocomplete="off" spellcheck="false"></div>`
    :'';
  const actions=`<div class="rt-pick-actions"><button type="button" class="rt-pick-set"${m.setDisabled?' disabled':''}>Set</button><button type="button" class="rt-pick-clear"${m.busy?' disabled':''}>Clear</button></div>`;
  return `<section class="rt-picker" data-row="${esc(m.row)}"><div class="rt-pick-head"><span class="rt-pick-title">Next run</span></div>${pendingHtml}${errHtml}<div class="rt-pick-rows">${plannerRow}${rowPicker}${workerRows}${judgeRow}</div>${fallbackRow}${actions}</section>`;
}

export function filterRuns(rows,filter){
  const f=filter||{};
  const q=str(f.q).trim().toLowerCase();
  const group=str(f.status)||'all';
  return rows.filter(r=>{
    const st=normStatus(r.status);
    if(group==='live'&&!r.live)return false;
    if(group==='ok'&&st!=='ok'&&st!=='applied'&&st!=='pass')return false;
    if(group==='fail'&&(st==='ok'||st==='applied'||st==='pass'||r.live))return false;
    if(q&&!(r.run+' '+r.request+' '+r.status).toLowerCase().includes(q))return false;
    return true;
  });
}

const FILTER_GROUPS=[['all','All'],['live','Live'],['ok','Done'],['fail','Failed']];

function toolbarHtml(filter){
  const f=filter||{};
  const group=str(f.status)||'all';
  const chips=FILTER_GROUPS.map(([k,l])=>`<button type="button" class="rt-chip${k===group?' on':''}" data-filter="${k}">${l}</button>`).join('');
  return `<div class="rt-toolbar"><input type="search" class="rt-filter-q" placeholder="Filter runs" value="${esc(str(f.q))}">${chips}</div>`;
}

function rowsHtml(rows){
  if(!rows.length)return '<div class="rt-empty">no matching runs</div>';
  return rows.map(r=>runRowHtml(r)).join('');
}

function listHtml(reply,filter){
  const rows=runRows(reply);
  if(!rows.length)return '<div class="rt-empty">no route runs</div>';
  return toolbarHtml(filter)+'<div class="rt-rows">'+rowsHtml(filterRuns(rows,filter))+'</div>';
}

function runRowHtml(r){
  {
    const st=normStatus(r.status);
    const cls=r.live?'rt-run rt-live-row':'rt-run';
    const badge=r.live?'<span class="rt-live">live</span>':'';
    const time=r.started!==null
      ?`<span class="rt-time" title="${esc(new Date(r.started*1000).toISOString())}">${esc(fmtRunTime(r.started,r.ended,r.live,Date.now()))}</span>`
      :'';
    return `<button type="button" class="${cls}" data-run="${esc(r.run)}">`
      +`<span class="rt-id">${esc(r.run)}</span>`
      +time
      +`<span class="rt-status rt-${esc(st)}">${esc(r.status)}</span>`
      +badge
      +`<span class="rt-req">${esc(r.request)}</span>`
      +`<span class="rt-counts">${esc(r.slices)} slices · ${esc(r.attempts)} attempts · ${esc(r.tokens)} tok</span>`
      +`</button>`;
  }
}

function isDetailError(detail){
  return !detail||typeof detail!=='object'||detail.type==='error'
    ||(Boolean(detail.error)&&!detail.status&&!Array.isArray(detail.slices)&&!Array.isArray(detail.calls));
}

function detailViewHtml(detail){
  const back='<button type="button" class="rt-back">Back</button>';
  const started=typeof detail?.started==='number'&&Number.isFinite(detail.started)?detail.started:null;
  const ended=typeof detail?.ended==='number'&&Number.isFinite(detail.ended)?detail.ended:null;
  const isLive=detail?.live===true;
  const time=started!==null
    ?`<div class="rt-time" title="${esc(new Date(started*1000).toISOString())}">${esc(fmtRunTime(started,ended,isLive,Date.now()))}</div>`
    :'';
  const live=isLive?'<div class="rt-live">live, refreshing every 5 s</div>':'';
  return back+time+live+`<div class="rt-graph">${graphSvg(graphModel(detail))}</div>`+detailsHtml(detail);
}

function findMatch(target,cls,attr){
  if(!target)return null;
  if(typeof target.closest==='function'){
    const m=target.closest('.'+cls);
    if(m)return m;
  }
  let cur=target;
  while(cur){
    const cn=typeof cur.className==='string'?cur.className:'';
    const hasCls=(typeof cur.classList?.contains==='function'&&cur.classList.contains(cls))||cn.split(/\s+/).includes(cls);
    const hasAttr=attr&&(typeof cur.getAttribute==='function'?cur.getAttribute(attr)!=null:cur.dataset&&cur.dataset[attr.replace(/^data-/,'')]!=null);
    if(hasCls||hasAttr)return cur;
    cur=cur.parentElement||cur.parentNode||null;
  }
  return null;
}

export function shortReason(x){
  try{
    if(x!==null&&x!==undefined){
      const m=x.message;
      if(typeof m==='string'&&m.length>0)return m.slice(0,120);
    }
  }catch{}
  try{
    if(x!==null&&x!==undefined){
      const e=x.error;
      if(typeof e==='string'&&e.length>0)return e.slice(0,120);
    }
  }catch{}
  try{
    if(x!==null&&x!==undefined){
      const r=x.reason;
      if(typeof r==='string'&&r.length>0)return r.slice(0,120);
    }
  }catch{}
  try{
    const s=String(x);
    if(typeof s==='string'&&s.length>0)return s.slice(0,120);
  }catch{}
  return 'unknown error';
}

export function makeReq(HX){
  return function req(type,data){
    return Promise.resolve().then(()=>{
      if(!HX||typeof HX!=='object')throw 'feedRequest unavailable';
      const fn=HX.feedRequest;
      if(typeof fn!=='function')throw 'feedRequest unavailable';
      return data===undefined?fn.call(HX,type):fn.call(HX,type,data);
    }).then(reply=>{
      if(!reply||typeof reply!=='object')throw 'invalid reply';
      if(reply.type==='error')throw reply;
      return reply;
    }).catch(err=>{
      throw new Error(shortReason(err));
    });
  };
}

function getAttr(el,attr){
  if(!el)return '';
  if(typeof el.getAttribute==='function'){
    const v=el.getAttribute(attr);
    if(v!==null&&v!==undefined)return String(v);
  }
  const key=attr.replace(/^data-/,'').replace(/-([a-z])/g,(_,c)=>c.toUpperCase());
  if(el.dataset&&el.dataset[key]!==undefined&&el.dataset[key]!==null)return String(el.dataset[key]);
  return '';
}

function firstSliceTag(detail){
  if(!detail||typeof detail!=='object')return '';
  const s0=Array.isArray(detail.slices)?detail.slices[0]:null;
  const p0=Array.isArray(detail.plan_slices)?detail.plan_slices[0]:null;
  return str(s0?.tag||p0?.tag||detail.decision?.tag).trim();
}

function makePickerState(){
  return {
    loaded:false,
    options:null,
    pending:null,
    row:'',
    rowTouched:false,
    userEdited:false,
    selections:emptySelections(),
    typed:'',
    busy:false,
    error:'',
    seq:0,
  };
}

function currentPickerModel(state){
  const p=state.picker;
  return pickerModel(p.options,p.pending,p.row,{
    selections:p.selections,
    typed:p.typed,
    busy:p.busy,
    error:p.error,
  });
}

function getSlots(body){
  if(!body||typeof body.querySelector!=='function')return null;
  const pickSlot=body.querySelector('.rt-pick-slot');
  const viewSlot=body.querySelector('.rt-view-slot');
  const detailSlot=body.querySelector('.rt-detail-slot');
  if(pickSlot&&viewSlot&&typeof pickSlot.innerHTML==='string'&&typeof viewSlot.innerHTML==='string'){
    return {pickSlot,viewSlot,detailSlot:detailSlot&&typeof detailSlot.innerHTML==='string'?detailSlot:null};
  }
  return null;
}

function composeHtml(pickHtml,viewHtml){
  if(!pickHtml)return viewHtml;
  return `<button type="button" class="rt-next-toggle" aria-label="Collapse next run">Next run</button><div class="rt-pick-slot">${pickHtml}</div><div class="rt-view-slot">${viewHtml}</div><div class="rt-detail-slot"></div>`;
}

function writeView(body,state,viewHtml){
  state.viewHtml=viewHtml;
  const slots=getSlots(body);
  if(slots){
    const det=slots.detailSlot;
    // A run detail opens in its own slide-over slot so the run list stays visible beside it.
    if(det&&typeof viewHtml==='string'&&viewHtml.includes('rt-back')){det.innerHTML=viewHtml;return;}
    slots.viewSlot.innerHTML=viewHtml;
    if(det)det.innerHTML='';
    return;
  }
  const pickHtml=state.picker.loaded?pickerHtml(currentPickerModel(state)):'';
  body.innerHTML=composeHtml(pickHtml,viewHtml);
}

function writePicker(body,state){
  const pickHtml=state.picker.loaded?pickerHtml(currentPickerModel(state)):'';
  const slots=getSlots(body);
  if(slots){
    slots.pickSlot.innerHTML=pickHtml;
    return;
  }
  body.innerHTML=composeHtml(pickHtml,state.viewHtml);
}

function syncSetButton(body,state,model){
  const slots=getSlots(body);
  if(slots&&typeof slots.pickSlot.querySelector==='function'){
    const btn=slots.pickSlot.querySelector('.rt-pick-set');
    if(btn){
      btn.disabled=model.setDisabled;
      if(model.setDisabled){
        if(typeof btn.setAttribute==='function')btn.setAttribute('disabled','');
      }else if(typeof btn.removeAttribute==='function'){
        btn.removeAttribute('disabled');
      }
      return;
    }
  }
  writePicker(body,state);
}

function loadPickerForBody(body,state,rowOpt,isAlive){
  if(!body||!state||typeof state.request!=='function')return Promise.resolve();
  const p=state.picker;
  const mySeq=++p.seq;
  const rowStr=str(rowOpt).trim();
  const payload=rowStr?{row:rowStr}:undefined;
  return Promise.resolve()
    .then(()=>payload===undefined?state.request('routepick'):state.request('routepick',payload))
    .then(reply=>{
      if(typeof isAlive==='function'&&!isAlive())return;
      if(mySeq!==p.seq)return;
      if(!reply||typeof reply!=='object')return;
      if(reply.type==='error'){
        p.loaded=true;
        p.error=shortReason(reply);
        writePicker(body,state);
        return;
      }
      if(!reply.options||typeof reply.options!=='object')return;
      p.loaded=true;
      p.options=reply.options;
      p.pending=reply.pending!==undefined?reply.pending:null;
      p.error='';
      const rows=Array.isArray(p.options.rows)?p.options.rows.map(r=>str(r).trim()).filter(Boolean):[];
      const valid=r=>r&&(rows.length===0||rows.includes(r));
      const candidate=valid(rowStr)?rowStr
        :valid(p.row)?p.row
        :valid(str(p.pending?.row).trim())?str(p.pending?.row).trim()
        :valid(str(p.options?.row).trim())?str(p.options?.row).trim()
        :(rows[0]||rowStr||'');
      p.row=candidate;
      if(!p.userEdited){
        p.selections=selectionsFromPending(normPending(p.pending),p.row);
      }
      writePicker(body,state);
    },err=>{
      if(typeof isAlive==='function'&&!isAlive())return;
      if(mySeq!==p.seq)return;
      p.loaded=true;
      p.error=shortReason(err);
      writePicker(body,state);
    });
}

export function render(body,reply,request){
  if(!body)return;
  let state=boundBodies.get(body);
  if(!state){
    state={reply,request,seq:0,detailRun:null,detailLive:false,viewHtml:'',picker:makePickerState(),filter:{status:'all',q:''},nextOpen:true};
    boundBodies.set(body,state);
    if(typeof body.addEventListener==='function'){
      body.addEventListener('click',ev=>{
        if(findMatch(ev?.target,'rt-pick-set',null)){
          const p=state.picker;
          const model=currentPickerModel(state);
          if(p.busy||(model.needsFallback&&model.typed!=='fallback'))return;
          if(typeof state.request!=='function'){
            p.error='No request handler';
            writePicker(body,state);
            return;
          }
          const mySeq=++p.seq;
          p.busy=true;
          p.error='';
          const payload={
            row:model.row||null,
            steps:model.steps,
            typed:model.needsFallback?model.typed:'',
          };
          writePicker(body,state);
          return Promise.resolve().then(()=>state.request('routepickset',payload)).then(res=>{
            if(mySeq!==p.seq)return;
            p.busy=false;
            p.typed='';
            if(!res||typeof res!=='object'||res.type==='error'||res.ok===false){
              p.error=shortReason(res||'Pick request failed');
            }else{
              p.error='';
              p.pending=res.pending!==undefined?res.pending:null;
            }
            writePicker(body,state);
          },err=>{
            if(mySeq!==p.seq)return;
            p.busy=false;
            p.typed='';
            p.error=shortReason(err||'Pick request failed');
            writePicker(body,state);
          });
        }
        if(findMatch(ev?.target,'rt-pick-clear',null)){
          const p=state.picker;
          if(p.busy)return;
          if(typeof state.request!=='function'){
            p.error='No request handler';
            writePicker(body,state);
            return;
          }
          const mySeq=++p.seq;
          p.busy=true;
          p.error='';
          writePicker(body,state);
          return Promise.resolve().then(()=>state.request('routepickclear')).then(res=>{
            if(mySeq!==p.seq)return;
            p.busy=false;
            if(!res||typeof res!=='object'||res.type==='error'||res.ok===false){
              p.error=shortReason(res||'Clear pick failed');
            }else{
              p.error='';
              p.pending=null;
              p.selections=emptySelections();
              p.typed='';
              p.userEdited=false;
            }
            writePicker(body,state);
          },err=>{
            if(mySeq!==p.seq)return;
            p.busy=false;
            p.error=shortReason(err||'Clear pick failed');
            writePicker(body,state);
          });
        }
        const chip=findMatch(ev?.target,'rt-chip','data-filter');
        if(chip){
          state.filter.status=getAttr(chip,'data-filter')||'all';
          writeView(body,state,listHtml(state.reply,state.filter));
          return;
        }
        if(findMatch(ev?.target,'rt-next-toggle',null)){
          state.nextOpen=!state.nextOpen;
          const slot=typeof body.querySelector==='function'?body.querySelector('.rt-pick-slot'):null;
          const tg=typeof body.querySelector==='function'?body.querySelector('.rt-next-toggle'):null;
          if(slot&&slot.classList)slot.classList.toggle('rt-collapsed',!state.nextOpen);
          if(tg&&tg.classList)tg.classList.toggle('closed',!state.nextOpen);
          return;
        }
        if(findMatch(ev?.target,'rt-back',null)){
          state.seq++;
          state.detailRun=null;
          state.detailLive=false;
          writeView(body,state,listHtml(state.reply,state.filter));
          return;
        }
        const row=findMatch(ev?.target,'rt-run','data-run');
        if(!row)return;
        const run=(typeof row.getAttribute==='function'?row.getAttribute('data-run'):null)??row.dataset?.run??'';
        if(!run)return;
        const seq=++state.seq;
        state.detailRun=null;
        state.detailLive=false;
        const back='<button type="button" class="rt-back">Back</button>';
        if(typeof state.request!=='function'){
          writeView(body,state,back+'<div class="rt-error">No request handler</div>');
          return;
        }
        return Promise.resolve().then(()=>state.request('routerun',{run})).then(detail=>{
          if(seq!==state.seq)return;
          if(isDetailError(detail)){
            state.detailRun=null;
            state.detailLive=false;
            const r=shortReason(detail||'Route run request failed');
            const msg=r==='[object Object]'?'Route run request failed':r;
            writeView(body,state,back+`<div class="rt-error routeerr">${esc(msg)}</div>`);
            return;
          }
          state.detailRun=run;
          state.detailLive=detail.live===true;
          writeView(body,state,detailViewHtml(detail));
          const p=state.picker;
          const tag=firstSliceTag(detail);
          const rows=Array.isArray(p.options?.rows)?p.options.rows:[];
          const validTag=tag&&(rows.length===0||rows.includes(tag));
          if(p.loaded&&!p.rowTouched&&validTag&&tag!==p.row){
            p.row=tag;
            if(!p.userEdited){
              p.selections=selectionsFromPending(normPending(p.pending),tag);
            }else{
              p.selections.worker={'1':null,'2':null,'3':null};
            }
            writePicker(body,state);
            return loadPickerForBody(body,state,tag,()=>seq===state.seq);
          }
        },err=>{
          if(seq!==state.seq)return;
          state.detailRun=null;
          state.detailLive=false;
          const msg=shortReason(err||'Route run request failed');
          writeView(body,state,back+`<div class="rt-error routeerr">${esc(msg)}</div>`);
        });
      });
      body.addEventListener('change',ev=>{
        const rowSel=findMatch(ev?.target,'rt-pick-row-select','data-pick-row');
        if(rowSel){
          const p=state.picker;
          const nextRow=str(rowSel.value).trim();
          p.row=nextRow;
          p.rowTouched=true;
          p.userEdited=true;
          p.selections.worker={'1':null,'2':null,'3':null};
          p.typed='';
          p.error='';
          writePicker(body,state);
          return loadPickerForBody(body,state,nextRow,()=>p.row===nextRow);
        }
        const stepSel=findMatch(ev?.target,'rt-pick-select','data-pick-step');
        if(!stepSel)return;
        const p=state.picker;
        const step=getAttr(stepSel,'data-pick-step');
        const val=decodePick(stepSel.value);
        p.userEdited=true;
        p.error='';
        if(step==='planner'){
          p.selections.planner=val;
        }else if(step==='judge'){
          p.selections.judge=val;
        }else if(step==='worker:1'||step==='worker:2'||step==='worker:3'){
          p.selections.worker[step.slice(7)]=val;
        }else{
          return;
        }
        if(!currentPickerModel(state).needsFallback)p.typed='';
        writePicker(body,state);
      });
      body.addEventListener('input',ev=>{
        const fq=findMatch(ev?.target,'rt-filter-q',null);
        if(fq){
          state.filter.q=str(fq.value);
          const rowsEl=typeof body.querySelector==='function'?body.querySelector('.rt-rows'):null;
          if(rowsEl&&typeof rowsEl.innerHTML==='string'){
            rowsEl.innerHTML=rowsHtml(filterRuns(runRows(state.reply),state.filter));
          }
          return;
        }
        const inp=findMatch(ev?.target,'rt-pick-fallback',null);
        if(!inp)return;
        const p=state.picker;
        p.typed=str(inp.value);
        syncSetButton(body,state,currentPickerModel(state));
      });
    }
  }else{
    state.reply=reply;
    state.request=request;
    state.seq++;
    state.detailRun=null;
    state.detailLive=false;
  }
  const typing=typeof body.querySelector==='function'?body.querySelector('.rt-filter-q'):null;
  const rowsEl=typing&&typeof body.querySelector==='function'?body.querySelector('.rt-rows'):null;
  if(typing&&rowsEl&&body.ownerDocument&&body.ownerDocument.activeElement===typing&&typeof rowsEl.innerHTML==='string'){
    state.viewHtml=listHtml(reply,state.filter);
    rowsEl.innerHTML=rowsHtml(filterRuns(runRows(reply),state.filter));
    return;
  }
  writeView(body,state,listHtml(reply,state.filter));
}

export function load(body,HX){
  if(!body)return Promise.resolve();
  const req=makeReq(HX);
  return req('routeruns').then(reply=>{
    render(body,reply,req);
  }).catch(err=>{
    const reason=shortReason(err);
    try{
      body.innerHTML=`<div class="routeerr">Route runs unavailable: ${esc(reason)}</div>`;
    }catch{}
  });
}

function hasEditableFlag(el){
  if(!el||typeof el!=='object')return false;
  if(el.isContentEditable===true)return true;
  const ce=el.contentEditable;
  if(ce===true)return true;
  if(typeof ce==='string'){
    const v=ce.trim().toLowerCase();
    if(v===''||v==='true'||v==='plaintext-only')return true;
  }
  if(typeof el.getAttribute==='function'){
    const attr=el.getAttribute('contenteditable');
    if(attr!==null&&attr!==undefined){
      const v=String(attr).trim().toLowerCase();
      if(v===''||v==='true'||v==='plaintext-only')return true;
    }
  }
  return false;
}

function isEditableTarget(target){
  if(!target||typeof target!=='object')return false;
  const tag=String(target.tagName||target.nodeName||'').toUpperCase();
  if(tag==='INPUT'||tag==='TEXTAREA'||tag==='SELECT')return true;
  if(hasEditableFlag(target))return true;
  if(typeof target.closest==='function'){
    const ceEl=target.closest('[contenteditable]');
    if(ceEl&&hasEditableFlag(ceEl))return true;
  }
  return false;
}

function hasBackButton(section){
  if(!section||typeof section!=='object')return false;
  if(typeof section.querySelector==='function'){
    return Boolean(section.querySelector('.rt-back'));
  }
  const html=typeof section.innerHTML==='string'?section.innerHTML:'';
  return /\bclass\s*=\s*(?:"[^"]*\brt-back\b[^"]*"|'[^']*\brt-back\b[^']*')/.test(html);
}

export function mount(HX,opts){
  const o=opts&&typeof opts==='object'?opts:{};
  const doc=o.doc!==undefined?o.doc:(typeof document!=='undefined'?document:null);
  const win=o.win!==undefined?o.win:(typeof globalThis!=='undefined'?globalThis:null);
  const byId=id=>(doc&&typeof doc.getElementById==='function'?doc.getElementById(id):null);
  const setInt=typeof o.setInterval==='function'
    ?o.setInterval
    :(win&&typeof win.setInterval==='function'
      ?win.setInterval.bind(win)
      :(typeof globalThis!=='undefined'&&typeof globalThis.setInterval==='function'
        ?globalThis.setInterval.bind(globalThis)
        :null));
  const clrInt=typeof o.clearInterval==='function'
    ?o.clearInterval
    :(win&&typeof win.clearInterval==='function'
      ?win.clearInterval.bind(win)
      :(typeof globalThis!=='undefined'&&typeof globalThis.clearInterval==='function'
        ?globalThis.clearInterval.bind(globalThis)
        :null));
  const req=makeReq(HX);

  let opened=false;
  let epoch=0;
  let pollTimer=null;
  let inFlight=0;
  let reqSeq=0;

  function bumpBodySeq(section){
    const st=section?boundBodies.get(section):null;
    if(st){
      st.seq++;
      st.detailRun=null;
      st.detailLive=false;
      st.viewHtml='';
      st.picker=makePickerState();
    }
  }

  function pollTick(){
    if(!opened||inFlight)return;
    const myEpoch=epoch;
    const myReq=++reqSeq;
    inFlight=myReq;
    const section=byId('routeview');
    const st=section?boundBodies.get(section):null;
    if(section&&hasBackButton(section)&&st&&st.detailLive&&st.detailRun){
      const run=st.detailRun;
      const mySeq=st.seq;
      return req('routerun',{run}).then(detail=>{
        if(inFlight===myReq)inFlight=0;
        if(!opened||epoch!==myEpoch)return;
        const cur=byId('routeview')||section;
        if(!cur)return;
        const curSt=boundBodies.get(cur);
        if(!curSt||curSt!==st||curSt.seq!==mySeq)return;
        if(!hasBackButton(cur))return;
        if(isDetailError(detail))return;
        curSt.detailRun=run;
        curSt.detailLive=detail.live===true;
        if(!getSlots(cur)&&isEditableTarget(doc?.activeElement))return;
        writeView(cur,curSt,detailViewHtml(detail));
      }).catch(()=>{
        if(inFlight===myReq)inFlight=0;
      });
    }
    return req('routeruns').then(reply=>{
      if(inFlight===myReq)inFlight=0;
      if(!opened||epoch!==myEpoch)return;
      const cur=byId('routeview')||section;
      if(!cur)return;
      if(hasBackButton(cur)){
        const curSt=boundBodies.get(cur);
        if(curSt)curSt.reply=reply;
      }else if(!getSlots(cur)&&isEditableTarget(doc?.activeElement)){
        const curSt=boundBodies.get(cur);
        if(curSt)curSt.reply=reply;
      }else{
        render(cur,reply,req);
      }
    }).catch(()=>{
      if(inFlight===myReq)inFlight=0;
    });
  }

  function open(){
    if(opened)return Promise.resolve();
    HX?.officeView?.close();
    opened=true;
    const myEpoch=++epoch;
    doc?.body?.classList?.add?.('route-on');
    const section=byId('routeview');
    if(section){
      bumpBodySeq(section);
      section.hidden=false;
      section.innerHTML='<div class="rt-empty">Loading route runs...</div>';
    }
    const ws=byId('ws');
    if(ws)ws.hidden=true;
    const btn=byId('routebtn');
    btn?.classList?.add?.('on');
    if(btn&&typeof btn.setAttribute==='function')btn.setAttribute('aria-pressed','true');

    const myReq=++reqSeq;
    inFlight=myReq;
    if(pollTimer===null&&setInt){
      pollTimer=setInt(pollTick,POLL_MS);
    }

    return req('routeruns').then(reply=>{
      if(inFlight===myReq)inFlight=0;
      if(!opened||epoch!==myEpoch)return;
      const cur=byId('routeview')||section;
      if(!cur)return;
      render(cur,reply,req);
      const curSt=boundBodies.get(cur);
      return loadPickerForBody(cur,curSt,undefined,()=>opened&&epoch===myEpoch);
    }).catch(err=>{
      if(inFlight===myReq)inFlight=0;
      if(!opened||epoch!==myEpoch)return;
      const cur=byId('routeview')||section;
      if(!cur)return;
      const reason=shortReason(err);
      try{
        cur.innerHTML=`<div class="routeerr">Route runs unavailable: ${esc(reason)}</div>`;
      }catch{}
    });
  }

  function close(){
    if(!opened)return;
    opened=false;
    epoch++;
    inFlight=0;
    if(pollTimer!==null){
      const id=pollTimer;
      pollTimer=null;
      if(clrInt)clrInt(id);
    }
    doc?.body?.classList?.remove?.('route-on');
    const section=byId('routeview');
    if(section){
      bumpBodySeq(section);
      section.hidden=true;
    }
    const ws=byId('ws');
    if(ws)ws.hidden=false;
    const btn=byId('routebtn');
    btn?.classList?.remove?.('on');
    if(btn&&typeof btn.setAttribute==='function')btn.setAttribute('aria-pressed','false');
    const Ev=(win&&typeof win.Event==='function')?win.Event:(typeof Event==='function'?Event:null);
    if(win&&typeof win.dispatchEvent==='function'&&Ev){
      win.dispatchEvent(new Ev('resize'));
    }
  }

  function isOpen(){
    return opened;
  }

  const btn=byId('routebtn');
  if(btn&&typeof btn.addEventListener==='function'){
    btn.addEventListener('click',()=>{
      if(opened)close();
      else open();
    });
  }

  const layouts=byId('layouts');
  if(layouts&&typeof layouts.addEventListener==='function'){
    layouts.addEventListener('click',ev=>{
      const t=ev?.target;
      if(t&&typeof t.closest==='function'&&t.closest('button[data-l]')){
        close();
      }
    });
  }

  if(doc&&typeof doc.addEventListener==='function'){
    doc.addEventListener('keydown',ev=>{
      if(!opened||ev?.key!=='Escape')return;
      if(isEditableTarget(ev?.target))return;
      close();
    });
  }

  const view={render,load:body=>load(body,HX),open,close,isOpen};
  if(HX&&typeof HX==='object')HX.routeView=view;
  return view;
}
