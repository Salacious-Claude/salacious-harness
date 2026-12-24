// Tests for pure helpers in console.js (a classic script, so the class is cut out by its markers): node web/console_test.mjs
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
const source=await readFile(new URL('./console.js',import.meta.url),'utf8');
const cut=source.match(/\/\/ <resume-gate>\n([\s\S]*?)\/\/ <\/resume-gate>/);
assert(cut,'console.js has no ResumeGate block');
const ResumeGate=new Function(cut[1]+'\nreturn ResumeGate;')();

function rig(){
  let t=0;const sent=[],timers=[],drains=[];
  const gate=new ResumeGate((s,p)=>sent.push(s+p),{minMs:1000,now:()=>t,later:(f,ms)=>timers.push({at:t+ms,f})});
  const tick=ms=>{t+=ms;for(const x of timers.splice(0))if(x.at<=t)x.f();else timers.push(x);};
  const drain=cb=>drains.push(cb);
  return {gate,sent,drains,tick,drain};
}
{
  const {gate,sent,drain}=rig();
  gate.paused('$1','%2',false,drain);
  assert.deepEqual(sent,['$1%2'],'a hidden pane resumes at once');
}
{
  const {gate,sent,drains,tick,drain}=rig();
  gate.paused('$1','%1',true,drain);gate.paused('$1','%1',true,drain);gate.paused('$1','%1',true,drain);
  assert.deepEqual(sent,[],'the shown pane waits for the write backlog');
  assert.equal(drains.length,1,'repeated pauses are merged');
  drains.shift()();tick(0);
  assert.deepEqual(sent,['$1%1'],'first resume once drained');
  gate.paused('$1','%1',true,drain);drains.shift()();tick(0);
  assert.deepEqual(sent,['$1%1'],'no second resnapshot inside 1 s');
  tick(999);assert.equal(sent.length,1);
  tick(1);assert.deepEqual(sent,['$1%1','$1%1'],'second resume after 1 s');
}
{
  const {gate,sent,drains,tick,drain}=rig();
  gate.paused('$1','%1',true,drain);drains.shift()();tick(0);
  gate.paused('$1','%3',true,drain);drains.shift()();tick(0);
  assert.deepEqual(sent,['$1%1','$1%3'],'panes are limited separately');
}
console.log('PASS resume gate: hidden at once, shown after drain, merged, 1 s limit, per pane');

// Keymap: only Alt+digit and Ctrl+Tab are global; '?' only outside the terminal and inputs.
const kcut=source.match(/\/\/ <keymap>\n([\s\S]*?)\/\/ <\/keymap>/);
assert(kcut,'console.js has no keymap block');
const {keymapAction,cycleIndex,rovingIndex}=new Function(kcut[1]+'\nreturn {keymapAction,cycleIndex,rovingIndex};')();
{
  const k=(o,c={})=>keymapAction({key:'',code:'',ctrlKey:false,altKey:false,shiftKey:false,metaKey:false,...o},{inTerminal:false,inInput:false,overlayOpen:false,...c});
  assert.deepEqual(k({altKey:true,code:'Digit3',key:'3'}),{type:'session',index:2});
  assert.deepEqual(k({altKey:true,code:'Digit9',key:'9'},{inTerminal:true}),{type:'session',index:8},'Alt+digit is global');
  assert.equal(k({altKey:true,code:'Digit0',key:'0'}),null,'Alt+0 is not a session key');
  assert.equal(k({altKey:true,ctrlKey:true,code:'Digit1',key:'1'}),null,'Ctrl+Alt+digit is left alone');
  assert.equal(k({altKey:true,shiftKey:true,code:'Digit1',key:'!'}),null);
  assert.deepEqual(k({ctrlKey:true,key:'Tab'},{inTerminal:true}),{type:'feed',dir:1});
  assert.deepEqual(k({ctrlKey:true,shiftKey:true,key:'Tab'}),{type:'feed',dir:-1});
  assert.equal(k({key:'Tab'}),null,'plain Tab is never taken');
  assert.deepEqual(k({key:'?',shiftKey:true}),{type:'help'});
  assert.equal(k({key:'?',shiftKey:true},{inTerminal:true}),null,'? goes to the terminal');
  assert.equal(k({key:'?',shiftKey:true},{inInput:true}),null,'? goes to inputs');
  assert.equal(k({key:'?',ctrlKey:true}),null);
  assert.equal(k({altKey:true,code:'Digit1',key:'1'},{overlayOpen:true}),null,'no global keys under an overlay');
  assert.equal(k({key:'c',ctrlKey:true},{inTerminal:true}),null,'terminal keys untouched');
  assert.equal(cycleIndex(-1,3,1),0);assert.equal(cycleIndex(-1,3,-1),2);
  assert.equal(cycleIndex(2,3,1),0);assert.equal(cycleIndex(0,3,-1),2);assert.equal(cycleIndex(0,0,1),-1);
  assert.equal(rovingIndex('ArrowDown',0,3),1);assert.equal(rovingIndex('ArrowDown',2,3),2);
  assert.equal(rovingIndex('ArrowUp',0,3),0);assert.equal(rovingIndex('Home',2,3),0);assert.equal(rovingIndex('End',0,3),2);
  assert.equal(rovingIndex('x',0,3),-1);assert.equal(rovingIndex('ArrowDown',0,0),-1);
}
console.log('PASS keymap: Alt+digit, Ctrl+Tab, ?, roving index, terminal keys untouched');

// FeedSet: several feeds shown at once; the last shown of hunyuan/runs/logs owns the shared tail.
{
  const fcut=source.match(/\/\/ <feed-set>\n([\s\S]*?)\/\/ <\/feed-set>/);
  assert(fcut,'console.js has no feed-set block');
  const FeedSet=new Function(fcut[1]+'\nreturn FeedSet;')();
  const s=new FeedSet();
  assert.deepEqual(s.list(),[]);assert.equal(s.has('core'),false);assert.equal(s.tailOwner(),null);
  s.show('core');s.show('llm');
  assert.deepEqual(s.list(),['core','llm'],'several feeds are shown together');
  assert(s.has('core')&&s.has('llm'));assert.equal(s.tailOwner(),null,'no tail pane shown, no owner');
  s.show('core');assert.deepEqual(s.list(),['llm','core'],'showing again does not duplicate, it moves to last');
  assert.equal(s.hide('llm'),true);assert.equal(s.hide('llm'),false,'hiding a hidden feed reports false');
  assert.deepEqual(s.list(),['core']);assert.equal(s.has('llm'),false);
  s.show('logs');assert.equal(s.tailOwner(),'logs');
  s.show('runs');assert.equal(s.tailOwner(),'runs','the last shown tail pane owns the tail');
  s.show('agenttree');assert.equal(s.tailOwner(),'runs','a feed without a tail does not take it');
  s.show('hunyuan');assert.equal(s.tailOwner(),'hunyuan');
  s.show('logs');assert.equal(s.tailOwner(),'logs','showing a shown pane again takes the tail back');
  s.hide('logs');assert.equal(s.tailOwner(),'hunyuan','hide returns the tail to the previous owner');
  s.hide('runs');assert.equal(s.tailOwner(),'hunyuan','hiding a non-owner changes nothing');
  s.hide('hunyuan');assert.equal(s.tailOwner(),null);
  assert.deepEqual(s.list(),['core','agenttree']);
  const copy=s.list();copy.push('x');assert.equal(s.has('x'),false,'list() is a copy');
  console.log('PASS feed set: multi show/hide, tail owner follows the last shown, hide returns ownership');
}
{
  const cutV=source.match(/\/\/ <voice-actions>\n([\s\S]*?)\/\/ <\/voice-actions>/);
  assert(cutV,'console.js has no voice-actions block');
  const voiceActionHandler=new Function(cutV[1]+'\nreturn voiceActionHandler;')();
  const rigV=(open,sendImpl)=>{const sent=[],results=[];
    const h=voiceActionHandler({find:n=>open[n]??null,paneOf:s=>'%'+s,send:async(t,f)=>{sent.push([t,f]);return sendImpl?.();},result:(...a)=>results.push(a)});
    return {h,sent,results};};
  {const {h,sent,results}=rigV({shell:'$1'});await h({id:'a1',session:'shell',text:'ls'});
    assert.equal(sent.length,1);assert.equal(sent[0][0],'input');assert.equal(sent[0][1].session,'$1');assert.equal(sent[0][1].pane,'%$1');
    assert.equal(Buffer.from(sent[0][1].data,'base64').toString(),'ls\r');assert.deepEqual(results,[['a1',true,'']]);}
  {const {h,sent,results}=rigV({});await h({id:'a2',session:'nope',text:'x'});
    assert.equal(sent.length,0);assert.deepEqual(results,[['a2',false,'nope is not open in the console']]);}
  {const {h,sent,results}=rigV({shell:'$1'},()=>{throw new Error('boom');});await h({id:'a3',session:'shell',text:'x'});
    assert.equal(sent.length,1);assert.deepEqual(results,[['a3',false,'boom']]);}
  {const {h,sent,results}=rigV({shell:'$1'},()=>Promise.reject('bad'));await h({id:'a4',session:'shell',text:'é'});
    assert.deepEqual(results,[['a4',false,'bad']]);}
  console.log('PASS voice actions: open session gets text+CR, unknown/closed refused, send failure reported');
}

// Batch B: fleet rows, allowance model, alert list (pure helpers between <console-model> markers).
{
  const cut2=source.match(/\/\/ <console-model>\n([\s\S]*?)\/\/ <\/console-model>/);
  assert(cut2,'console.js has no console-model block');
  const M=new Function(cut2[1]+'\nreturn {fleetRows,allowanceModel,alertAdd,alertDismiss,alertClear,alertCount,alertPrune};')();
  const rows=M.fleetRows([{session:'$1',name:'main',attention:'waiting',status:{tokens:108000,zone:'NEAR CEILING',busy:'busy',model:'opus',time:940,stale:false}},{session:'$2',name:'x',status:null}],1000);
  assert.equal(rows.length,2);
  assert.deepEqual([rows[0].pct,rows[0].zone,rows[0].busy,rows[0].attention,rows[0].model,rows[0].age],[90,'near',true,'waiting','opus','1m']);
  assert.equal(rows[1].pct,null);assert.equal(rows[1].zone,'');
  assert.equal(M.fleetRows([{session:'$3',name:'o',status:{tokens:999999,zone:'HARD CAP',busy:'idle',time:1000}}],1000)[0].pct,100);
  const a=M.allowanceModel({windows:[{name:'Current session',used_percent:40,resets:'Resets 9pm (UTC)'}]},{primary:{window_minutes:300,used_percent:80,resets_at:4600},secondary:{window_minutes:10080,used_percent:10,resets_at:500}},1000);
  assert.deepEqual(a.map(r=>[r.group,r.label,r.pct,r.tone]),[['Claude','5h',40,'blue'],['Codex','5h',80,'amber'],['Codex','wk',0,'blue']]);
  assert.equal(a[1].reset,'Resets in 1h 0m');assert.equal(M.allowanceModel(null,null,1).length,0);
  {const g=M.allowanceModel(null,null,1000,null,{rows:[{group:'Gemini Models',window:'5h',used:27,resets:new Date(4600e3).toISOString()},{group:'Claude and GPT models',window:'wk',used:0,resets:'x'}]});
   assert.deepEqual(g.map(r=>[r.group,r.label,r.pct]),[['Gemini Pro','5h',27],['Gemini Pro','Claude and GPT wk',0]]);assert.equal(g[0].reset,'Resets in 1h 0m');}
  const g=M.allowanceModel(null,null,1000,{reset:4600,models:[{model:'gemini-3.5-flash-lite',used:125,limit:500,limited:false},{model:'gemini-3.8-flash',used:3,limit:20,limited:true}]});
  assert.deepEqual(g.map(r=>[r.group,r.label,r.pct,r.tone]),[['Gemini','Lite',25,'blue'],['Gemini','Flash',100,'red']]);
  assert.equal(g[0].reset,'125/500 · Resets in 1h 0m');assert.equal(g[0].resetAt,4600);
  assert.deepEqual(a.map(r=>r.resetAt),[null,4600,500]);
  assert.equal(M.allowanceModel({windows:[{name:'Current session',used_percent:4,resets:'2am (UTC)',resets_at:7000}]},null,1000)[0].resetAt,7000);
  let l=M.alertAdd([],{key:'spend',text:'Guard',cond:true},5);
  l=M.alertAdd(l,{key:'spend',text:'Guard'},9);
  assert.equal(l.length,1);assert.equal(l[0].time,5);assert.equal(M.alertCount(l),1);
  l=M.alertAdd(l,{key:'w:$1',text:'waiting',cond:true},10);assert.equal(M.alertCount(l),2);
  l=M.alertDismiss(l,'spend');assert.equal(M.alertCount(l),1);
  l=M.alertAdd(l,{key:'spend',text:'Guard'},20);assert.equal(M.alertCount(l),1,'dismissed alert stays dismissed while the condition persists');
  l=M.alertPrune(l,['w:$1']);assert.deepEqual(l.map(x=>x.key),['w:$1'],'a ended condition leaves the list so it can alert again');
  assert.equal(M.alertCount(M.alertClear(l)),0);
  console.log('PASS batch B: fleet rows, allowance model, alert list');
}

// Batch C: agent tree, Codex kanban, checkpoint timeline.
{
  const cut3=source.match(/\/\/ <console-model>\n([\s\S]*?)\/\/ <\/console-model>/);
  const M=new Function(cut3[1]+'\nreturn {fleetRows,agentTreeRows,kanbanColumns,kanbanProgress,cpTimeline};')();
  const t=M.agentTreeRows({agents:[{role:'worker',desc:'edit',tool:'Edit: a.js',started:900,updated:995},{role:'main',desc:'',tool:'Bash: ls',started:0,updated:990},{role:'tester',desc:'',tool:'',started:100,updated:200}],
    codex:[{id:'cx-5',title:'slice',state:'RUNNING',elapsed:65,mode:'impl'}]},1000);
  assert.deepEqual(t.map(r=>r.key),['main','worker','tester','cx-5'],'main, roles in order, then Codex');
  assert.deepEqual([t[0].depth,t[1].depth,t[3].depth],[0,1,1]);
  assert.deepEqual([t[1].elapsed,t[1].active,t[2].active,t[3].elapsed,t[1].tool],['1m',true,false,'1m','Edit: a.js']);
  assert.deepEqual(M.agentTreeRows(null,5),[]);
  const k=M.kanbanColumns([{id:'cx-1',state:'QUEUED'},{id:'cx-2',state:'READY'},{id:'cx-3',state:'RUNNING',events:8},{id:'cx-4',state:'WAITING_FOR_REVIEW',has_patch:true},{id:'cx-6',state:'FAILED'}]);
  assert.deepEqual([k.queued.length,k.running.length,k.done.length],[2,1,2]);
  assert.equal(M.kanbanProgress({state:'RUNNING',events:0}),0);
  const p=M.kanbanProgress({state:'RUNNING',events:8});assert(p>0&&p<100);assert(M.kanbanProgress({state:'RUNNING',events:80})>p);
  assert.equal(M.kanbanProgress({state:'WAITING_FOR_REVIEW'}),100);assert.equal(M.kanbanProgress({state:'QUEUED'}),0);
  const c=M.cpTimeline([{n:3,title:'CP3 (x)',time:900},{n:2,title:'CP2',time:100}],{tokens:120000,time:990},1000,150000);
  assert.deepEqual([c.rows.length,c.rows[0].age,c.since.pct,c.since.warn],[2,'1m',80,false]);
  assert.equal(M.cpTimeline([{n:1,title:'CP1',time:1}],{tokens:120000},4000,150000).since.warn,true,'old CP with a big context warns');
  assert.equal(M.cpTimeline([],{tokens:10},10,150000).since.warn,false);
  const f=M.fleetRows([{session:'$1',name:'a',ceiling:200000,cp_time:940,status:{tokens:100000,zone:'',busy:'idle',time:1000}}],1000)[0];
  assert.deepEqual([f.pct,f.cp],[50,'1m']);
  console.log('PASS batch C: agent tree, kanban, checkpoint timeline, per-session ceiling');
}

// Slice s4: Branches pane rows and feed.
{
  const cut4=source.match(/\/\/ <console-model>\n([\s\S]*?)\/\/ <\/console-model>/);
  const {branchRows}=new Function(cut4[1]+'\nreturn {fleetRows,agentTreeRows,branchRows};')();
  const repo={name:'proj',path:'/p',top:'/p',error:null,head:'main',detached:false,dirty:true,more:2,
    branches:[{name:'old',current:false,upstream:'origin/old',ahead:0,behind:0,gone:false,time:50,worktree:null},
      {name:'feat',current:false,upstream:'origin/feat',ahead:3,behind:0,gone:false,time:300,worktree:null},
      {name:'main',current:true,upstream:'origin/main',ahead:1,behind:2,gone:false,time:100,worktree:'/p'},
      {name:'wt-b',current:false,upstream:'origin/wt-b',ahead:0,behind:0,gone:false,time:200,worktree:'/p-wt'},
      {name:'dead',current:false,upstream:'origin/dead',ahead:0,behind:0,gone:true,time:10,worktree:null},
      {name:'local',current:false,upstream:null,ahead:0,behind:0,gone:false,time:20,worktree:null}],
    worktrees:[{path:'/p',branch:'refs/heads/main',head:'aaa',detached:false,locked:false,prunable:false},
      {path:'/p-wt',branch:'refs/heads/wt-b',head:'bbb',detached:false,locked:true,prunable:false},
      {path:'/p-det',branch:null,head:'cccdddeee',detached:true,locked:false,prunable:true}]};
  const bad={name:'gone',path:'/q',top:null,error:'not a repo',branches:[],worktrees:[],more:0};
  const rows=branchRows([repo,bad],{},'/p/src/x');
  assert.deepEqual(rows[0],{kind:'repo',key:'/p',name:'proj',branch:'main',dirty:true,ahead:1,behind:2,worktrees:3,open:true,error:null},'selected path opens its repo');
  assert.deepEqual(rows.map(r=>r.kind+':'+(r.name||r.path||r.count||'')),
    ['repo:proj','branch:main','branch:feat','branch:wt-b','worktree:/p-wt','branch:local','branch:dead','worktree:/p-det','more:3','repo:gone'],
    'current first, then newest; worktree nested; detached worktree after; clean 0/0 hidden and counted with repo.more');
  const wt=rows.find(r=>r.path==='/p-wt');assert.deepEqual([wt.locked,wt.prunable],[true,false]);
  const det=rows.find(r=>r.path==='/p-det');assert.deepEqual([det.detached,det.head,det.prunable],[true,'cccdddeee',true]);
  assert.deepEqual([rows.find(r=>r.name==='dead').gone,rows.find(r=>r.name==='local').noUpstream,rows.find(r=>r.name==='feat').noUpstream],[true,true,false]);
  assert.deepEqual(rows[rows.length-1],{kind:'repo',key:'/q',name:'gone',branch:'',dirty:false,ahead:0,behind:0,worktrees:0,open:false,error:'not a repo'},'error repo: header only');
  assert.equal(branchRows([{...bad,top:'/q'}],{'/q':true},'').length,1,'an open error repo still shows the header only');
  assert.deepEqual(branchRows([repo],{'/p':false},'/p').map(r=>r.kind),['repo'],'explicit close beats the selected path');
  assert.deepEqual(branchRows([repo],new Map([['/p',false]]),'/p').map(r=>r.kind),['repo'],'openSet may be a Map');
  assert.equal(branchRows([repo],{},'/px').length,1,'a sibling path with the same prefix does not open the repo');
  assert.equal(branchRows([repo],{'/p':true},'').length,rows.length-1,'explicit open without selection');
  const all=branchRows([repo],{},'/p',new Set(['/p']));
  assert(all.some(r=>r.name==='old'),'show all lists the hidden branch');
  assert.deepEqual(all.filter(r=>r.kind==='more').map(r=>[r.count,r.all]),[[2,true]],'show all still reports branches beyond the cap');
  const clean={...repo,more:0,branches:[repo.branches[0],repo.branches[2]],worktrees:[repo.worktrees[0]]};
  assert.deepEqual(branchRows([clean],{},'/p').map(r=>r.kind+(r.count||'')),['repo','branch','more1']);
  for(const g of [null,undefined,'x',42,{},[null,5,'s',{name:'no path'}]])assert.deepEqual(branchRows(g,{},'/p'),[],'garbage gives no rows');
  assert(/addPollFeed\('branches','Branches',30000,/.test(source),'branches feed polls every 30 s');
  const blk=source.match(/\/\/ <branches-feed>\n([\s\S]*?)\/\/ <\/branches-feed>/);
  assert(blk,'console.js has a branches-feed block');
  assert(!/innerHTML/.test(blk[1]),'branches feed never uses innerHTML');
  assert(/localStorage\.setItem\('mc\.branches\.open'/.test(blk[1])&&/try\{localStorage/.test(blk[1]),'open state persists in a try block');
  console.log('PASS s4: branch rows (open default, explicit close, filter, worktrees, error, more, garbage), branches feed');
}

// Slice s1: console.js writes no chrome; the mc_* modules read data through HX models.
{
  const legacy=['tabs','menubar','toolrow','feeds','tabrow','tab-more','more-panel','tmuxbar','logbar','log-toggle','logtabs','log-job','keys','status','side-toggle','menustatus','alert-badge'];
  for(const id of legacy){
    const byId=new RegExp(`getElementById\\(\\s*['"\`]${id}['"\`]\\s*\\)`);
    const bySel=new RegExp(`(querySelector(All)?|closest)\\(\\s*['"\`][^'"\`]*#${id}(?![\\w-])`);
    assert(!byId.test(source),`console.js still looks up #${id} by id`);
    assert(!bySel.test(source),`console.js still selects #${id}`);
  }
  assert(!/\.button\b/.test(source.replace(/e\.button/g,'')),'feeds carry no legacy button node');
  assert(!/function\s+(layoutTabs|renderTmuxbar|menuItem|openMenu|renderMenuStatus|setSide)\b/.test(source),'legacy chrome writers are deleted');
  const cutH=source.match(/\/\/ <console-hx>\n([\s\S]*?)\/\/ <\/console-hx>/);
  assert(cutH,'console.js has no console-hx block');
  const H=new Function(cutH[1]+'\nreturn {logSourcesModel,connModel,menuModel};')();
  const sys={ai:[{name:'Ollama',state:'up',detail:'',log:true},{name:'ComfyUI',state:'down',detail:'',log:false}],
    agents:[{role:'worker',name:'agent:worker',state:'busy'}]};
  const ls=H.logSourcesModel(sys);
  assert.deepEqual(ls,[{name:'Ollama',label:'Ollama',kind:'ai',state:'up',log:true},{name:'ComfyUI',label:'ComfyUI',kind:'ai',state:'down',log:false},
    {name:'agent:worker',label:'Worker',kind:'agent',state:'busy',log:true}]);
  assert.deepEqual(H.logSourcesModel(null),[]);assert.deepEqual(H.logSourcesModel({}),[]);
  assert.deepEqual(H.connModel({online:true,session:'$1',name:'main'}),{online:true,session:'$1',name:'main',text:'connected · main'});
  assert.deepEqual(H.connModel({online:false,session:'$2',name:''}),{online:false,session:'$2',name:'',text:'offline · $2'});
  assert.equal(H.connModel({online:true,session:null,name:'',text:'copied'}).text,'copied','a status message wins over the default');
  const ran=[];
  const menu=H.menuModel(['./hx status','./hx codex status','./hx codex list','./hg test'],{type:c=>ran.push('type '+c),terminal:()=>ran.push('terminal'),route:()=>ran.push('route'),logs:()=>ran.push('logs'),palette:()=>ran.push('palette'),settings:()=>ran.push('settings')});
  for(const e of menu){assert.deepEqual(Object.keys(e).sort(),['group','label','run']);assert.equal(typeof e.run,'function');}
  assert.deepEqual(menu.map(e=>[e.group,e.label]),[['Codex','./hx codex status'],['Codex','./hx codex list'],['Harness','./hx status'],['Harness','./hg test (project)'],
    ['View','Terminal'],['View','Route view'],['View','Toggle log pane'],['View','Command palette...'],['View','Settings...']]);
  for(const e of menu)e.run();
  assert.deepEqual(ran,['type ./hx codex status','type ./hx codex list','type ./hx status','type ./hg test','terminal','route','logs','palette','settings']);
  for(const m of ['logSources','system','git','conn','menu','logState'])assert(new RegExp(`\\b${m}:`).test(source.slice(source.indexOf('window.HX={'))),`HX.${m} is exported`);
  assert(/new CustomEvent\('hx:conn'/.test(source),'status text changes fire hx:conn');
  assert(/feedEvent\(id,'fresh'\)/.test(source)&&/feedEvent\([^)]*'busy'\)/.test(source),'feed fresh/busy fire hx:feed');
  console.log('PASS s1: no legacy chrome lookups, logSources/conn/menu models, HX members, hx:conn and feed events');
}

{
  const block=source.match(/\/\/ <scout-feed>\n([\s\S]*?)\/\/ <\/scout-feed>/)?.[1];
  assert.ok(block);assert.ok(!block.includes('innerHTML'));
  assert.match(block,/addPollFeed\('scout','Proposer',5000/);
  assert.match(block,/act\('scoutdecision',\{proposal:p.id,decision,revision:p.revision\}/);
  // send() spreads fields after its request id, so a scout field named id would hijack the reply id.
  assert.doesNotMatch(block,/(act|feedRequest)\('scout[a-z]+',\{([^}]*[,{])?id[:,}]/);
  assert.match(block,/button\('Start',\(\)=>act\('scoutrun'\)/);
  assert.match(block,/'Pause',\(\)=>act\('scoutpause'\)/);
  assert.match(block,/pause\.disabled=v\.inflight\|\|!worker\.running\|\|!!worker\.pausing/);
  assert.match(block,/button\('Approve',\(\)=>decide\('agreed'\)/);assert.match(block,/button\('Drop',\(\)=>decide\('dismissed'\)/);
  // The open proposal shows in a modal window with Close (button, Escape, backdrop click); a decision closes it.
  assert.match(block,/modal\.id='scout-modal';modal\.className='overlay scout-modal'/);
  assert.match(block,/button\('Close',close,bar\)/);
  assert.match(block,/e\.key==='Escape'/);assert.match(block,/if\(e\.target===modal\)close\(\)/);
  assert.match(block,/getElementById\('scout-modal'\)[\s\S]*?oldModal\?\.remove\(\);\n\s*s\.body\.replaceChildren\(\)/);
  assert.match(block,/if\(type==='scoutdecision'&&!reply\.error\)Object\.assign\(v,\{open:null,proposal:null,plan:null\}\)/);
  assert.match(block,/if\(v.inflight\)return/);assert.match(block,/b.disabled=true/);
  const helpers=block.slice(0,block.indexOf('const scoutState'));
  const usageFns=new Function(helpers+';return {scoutTokens,scoutUsage,scoutUsageTitle}')();
  const tokenRec={input:48000,output:200,cache_read:300000,cache_write:10000,partial:false};
  const tokenProposal={usage:{total:tokenRec,stages:{scout:tokenRec}}};
  assert.equal(usageFns.scoutUsage(tokenProposal),' · 48.2k tok · 310k cache');
  assert.equal(usageFns.scoutUsageTitle(tokenProposal),'Scout: in 48k / out 200 / cache 310k');
  tokenRec.partial=true;tokenRec.cache_read=0;tokenRec.cache_write=0;
  assert.equal(usageFns.scoutUsage(tokenProposal),' · 48.2k+ tok');
  assert.equal(usageFns.scoutTokens(1500000),'1.5M');
  assert.equal(usageFns.scoutUsage({}),'');
  assert.equal(usageFns.scoutUsageTitle({}),'');

  const {scoutRows,scoutLabel}=new Function(helpers+';return {scoutRows,scoutLabel}')();
  const pending={id:'p',status:'kept',owner:{decision:null},title:'<script>',kind:'fix',paths:['a.js']};
  assert.deepEqual(scoutRows([pending,{...pending,owner:{decision:'agreed'}},{...pending,status:'candidate'}]),[pending]);
  assert.equal(scoutLabel(pending),'<script> · fix · a.js');
  assert.match(block,/'Stop',\(\)=>act\('scoutstop'\)/);
  assert.match(block,/stop\.disabled=v\.inflight\|\|!!worker\.stopping\|\|\(!worker\.running&&worker\.last\?\.state!=='paused'\)/);
  assert.match(block,/pick\.onchange=\(\)=>\{[^\n]*\n\s*scoutStopOld\(v\);Object\.assign/);
  assert.match(block,/if\(v\.session!==target\|\|v\.mode!==mode\)\{scoutStopOld\(v\);/);
  const stopOld=block.match(/function scoutStopOld[\s\S]*?\n\}/)[0];
  const sent=[];
  const scoutStopOld=new Function('feedRequest',stopOld+';return scoutStopOld')((t,f)=>{sent.push([t,f]);return Promise.reject(new Error('x'));});
  scoutStopOld({session:'A',snapshot:{worker:{running:true}}});
  scoutStopOld({session:'B',snapshot:{worker:{running:false}}});
  scoutStopOld({session:null,snapshot:{worker:{running:true}}});
  assert.deepEqual(sent,[['scoutstop',{session:'A'}]]);
  console.log('PASS s9: Proposer Stop button, switch stops the old loop first');

  {
    const buttons=[],messages=[],actions=[];
    let confirmed=false;
    const code=block.slice(block.indexOf('  function pausedButtons('),block.indexOf("  if(m.scan_paused"));
    const render=new Function('make','button','act','confirm',code+';return pausedButtons;')(
      (tag,text)=>messages.push(text),
      (text,click)=>{const b={text,click};buttons.push(b);return b;},
      (...args)=>actions.push(args),()=>confirmed);
    const g={stage:'commit',reason:'hook failed',ticket:{status:'error',error:'offline'}};
    render(g,'p',{});
    assert(messages[0].includes('commit: hook failed'));
    assert(messages[0].includes('Reporting error: offline'));
    assert.deepEqual(buttons.map(b=>b.text),['Resume','Dismiss','Retry report']);
    buttons[0].click();assert.equal(actions.length,0,'unclosed incident requires confirmation');
    confirmed=true;buttons[0].click();assert.deepEqual(actions.pop(),['scoutresume',{proposal:'p'}]);
    buttons[1].click();assert.deepEqual(actions.pop(),['scoutdismiss',{proposal:'p'}]);
    buttons[2].click();assert.deepEqual(actions.pop(),['scoutretryreport',{proposal:'p'}]);
    g.ticket={status:'filed',id:'bug-1',state:'closed'};confirmed=false;
    buttons.length=0;render(g,'p',{});buttons[0].click();
    assert.deepEqual(actions.pop(),['scoutresume',{proposal:'p'}]);
    assert.equal(buttons.length,2,'filed incident has no report retry');
  }

  // Slice s8: Proposer mode dropdown, per-project mode storage, consolidate detail & multi-path labels.
  assert.match(block,/mc\.scout\.mode/);
  assert.match(block,/Bugfix\/Features/);
  assert.match(block,/Consolidate/);
  assert.match(block,/feedRequest\('scoutqueue',\{session:target,mode\}\)/);
  assert.match(block,/feedRequest\('scoutdetail',\{session:target,mode,proposal:id\}\)/);
  assert.match(block,/feedRequest\(type,\{session:target,mode,\.\.\.fields\}\)/);
  assert.match(block,/feedRequest\('scoutstop',[^)]*mode:v\.mode/);
  scoutStopOld({session:'A',mode:'consolidate',snapshot:{worker:{running:true}}});
  assert.deepEqual(sent[1],['scoutstop',{session:'A',mode:'consolidate'}]);
  assert.equal(scoutLabel({title:'T',kind:'duplicate',paths:['a.md','b.md']}),'T · duplicate · a.md + b.md');
  assert.equal(scoutLabel({title:'T',kind:'fix',paths:['a.js']}),'T · fix · a.js');
  assert.equal(scoutLabel({title:'T',kind:'fix',paths:[]}),'T · fix');

  // Slice s2: scoutRows sorts by score descending (stable, unscored last); scoutLabel score prefix.
  {
    const k=(id,score)=>({id,status:'kept',owner:{decision:null},title:id,kind:'fix',paths:[],...(score===undefined?{}:{score})});
    const input=[k('u1'),k('a',50),k('n1',null),k('b',80),k('c',50),k('d',90),k('u2'),k('e',80)];
    const before=input.map(p=>p.id);
    assert.deepEqual(scoutRows(input).map(p=>p.id),['d','b','e','a','c','u1','n1','u2']);
    assert.deepEqual(input.map(p=>p.id),before,'scoutRows must not mutate its input');
    assert.deepEqual(scoutRows([k('x',10),k('y',10),k('z',10)]).map(p=>p.id),['x','y','z'],'equal scores keep input order');
    assert.deepEqual(scoutRows([k('u'),k('s',1)]).map(p=>p.id),['s','u'],'unscored rows last');
    const scored={title:'T',kind:'fix',paths:['a.js'],score:80,category:'bug'};
    assert(scoutLabel(scored).startsWith('[80 bug] '));
    assert.equal(scoutLabel(scored),'[80 bug] T · fix · a.js');
    assert.equal(scoutLabel({title:'T',kind:'fix',paths:['a.js'],category:'bug'}),'T · fix · a.js');
    assert(!scoutLabel({title:'T',kind:'fix',paths:['a.js'],score:null,category:'bug'}).startsWith('['));
    assert.match(block,/act\('proposerdrive',\{value:/);
    assert.match(block,/last 7 days: /);
    console.log('PASS s2: scoutRows score sort, scoutLabel score prefix, drive toggle');
  }
  const modeChunk=block.slice(block.indexOf('let scoutPick='),block.indexOf('function scoutStopOld'));
  const store=new Map();
  const fakeLS={getItem:k=>store.has(k)?store.get(k):null,setItem:(k,v)=>store.set(k,String(v))};
  const env={hxSessions:[{session:'$1',name:'A',path:'/root/a'},{session:'$2',name:'B',path:'/root/b'}],paths:{$1:'/root/a',$2:'/root/b'},session:'$1'};
  const M=new Function('localStorage','env','let {hxSessions,paths,session}=env;\n'+modeChunk+'\nreturn {scoutModeKey,scoutMode,scoutSetMode,setPick:v=>{scoutPick=v;},setSession:v=>{session=v;}};')(fakeLS,env);
  assert.equal(M.scoutModeKey(),'/root/a');
  assert.equal(M.scoutMode(),'bugfix');
  M.scoutSetMode('consolidate');
  assert.equal(M.scoutMode(),'consolidate');
  M.setPick('/root/b');
  assert.equal(M.scoutModeKey(),'/root/b');
  assert.equal(M.scoutMode(),'bugfix');
  M.scoutSetMode('bugfix');
  assert.equal(M.scoutMode(),'bugfix');
  M.setPick('/root/a');
  assert.equal(M.scoutMode(),'consolidate');
  M.setPick('');M.setSession('$2');
  assert.equal(M.scoutModeKey(),'/root/b');
  assert.equal(M.scoutMode(),'bugfix');
  store.set('mc.scout.mode','{corrupt');
  assert.equal(M.scoutMode(),'bugfix');
  store.set('mc.scout.mode','{"/root/b":"unknown"}');
  assert.equal(M.scoutMode(),'bugfix');
  // Design mode (design D): dropdown entry, per-project storage, lines as list or "a-b" string.
  assert.match(block,/design:'Design'/);
  M.setPick('/root/a');M.scoutSetMode('design');
  assert.equal(M.scoutMode(),'design');
  M.setPick('/root/b');assert.equal(M.scoutMode(),'bugfix');
  const linesFn=new Function(block.match(/function scoutText\([^\n]*/)[0]+'\n'+block.match(/function scoutLines\([^\n]*/)[0]+'\nreturn scoutLines;')();
  assert.equal(linesFn([12]),'12');
  assert.equal(linesFn([3,9]),'3, 9');
  assert.equal(linesFn([]),'');
  assert.equal(linesFn('10-20'),'10-20');
  console.log('PASS s8: Proposer mode dropdown, per-project mode storage, consolidate detail & multi-path labels');

  // Slice s1: Proposer Waiting/Activity tabs, scoutlog poll guard, and CSS tokens.
  {
    const tabStore=new Map();
    const tabLS={getItem:k=>tabStore.has(k)?tabStore.get(k):null,setItem:(k,v)=>tabStore.set(k,String(v))};
    const {scoutTab,scoutSetTab}=new Function('localStorage',helpers+';return {scoutTab,scoutSetTab}')(tabLS);
    assert.equal(scoutTab(),'waiting','default tab is waiting');
    scoutSetTab('activity');
    assert.equal(scoutTab(),'activity','activity tab persists');
    tabStore.set('mc.scout.tab','zzz');
    assert.equal(scoutTab(),'waiting','bad stored value falls back to waiting');
    scoutSetTab('zzz');
    assert.equal(scoutTab(),'waiting','bad set value normalizes to waiting');
    const badLS={getItem(){throw new Error('denied');},setItem(){throw new Error('denied');}};
    const badTab=new Function('localStorage',helpers+';return {scoutTab,scoutSetTab}')(badLS);
    assert.equal(badTab.scoutTab(),'waiting','throwing getItem returns waiting');
    assert.doesNotThrow(()=>badTab.scoutSetTab('activity'),'throwing setItem does not throw');
    for(const t of ['progress','finished','paused']){scoutSetTab(t);assert.equal(scoutTab(),t,`${t} tab persists`);}
    // Approved proposals stay in progress until merged, discarded, or apply fails.
    const {scoutGroups,scoutOutcome,SCOUT_RETRY}=new Function('localStorage',helpers+';return {scoutGroups,scoutOutcome,SCOUT_RETRY}')(tabLS);
    const mk=(id,decision,status)=>({id,status:'kept',owner:decision?{decision}:undefined,planner:status?{status}:undefined});
    const g=scoutGroups([mk('w'),mk('q','agreed'),mk('f','agreed','failed'),mk('r','agreed','running'),mk('d','agreed','done'),mk('x','dismissed'),null]);
    assert.deepEqual(g.progress.map(p=>p.id),['q','f','r','d']);
    assert.deepEqual(g.finished.map(p=>p.id),['x']);
    for(const status of ['queued','running','ready','applied','failed','discarded']){
      const p={...mk('a','agreed','done'),apply:{status,reason:'reason'}};
      assert.equal(scoutGroups([p]).finished.length,['applied','failed','discarded'].includes(status)?1:0);
      assert.equal(scoutOutcome(p),({queued:'applying',running:'applying',ready:'review diff',applied:'applied',failed:'apply failed: reason',discarded:'discarded'})[status]);
    }
    assert.equal(scoutOutcome({apply:{status:'failed',reason:'merge failed: conflict'}}),'merge failed: conflict');
    assert.equal(scoutOutcome({apply:{status:'failed',reason:'stale: a.md changed since the scan'}}),'stale: a.md changed since the scan');
    for(const [label,kind] of [['Apply','scoutapply'],['Merge','scoutmerge'],['Discard','scoutdiscard']])assert.ok(block.includes(`button('${label}',()=>act('${kind}'`));
    assert.equal(scoutGroups([{id:'paused',state:'paused',owner:{decision:'agreed'},apply:{status:'ready'}}]).paused.length,1);
    assert(source.includes("act('scoutresume'"));
    assert(source.includes("act('scoutdismiss'"));
    assert(source.includes("act('scoutretryreport'"));
    assert(source.includes('p.apply?.commit_sha'));
    assert.deepEqual(scoutGroups(undefined),{progress:[],finished:[],reviewdrop:[],paused:[]});
    // Proposals that end at review (dropped, stale, error) go to the Review dropped tab with their outcome.
    for(const [status,label] of [['dropped','review dropped'],['stale','stale'],['error','review error']]){
      const p={id:status,status};
      assert.deepEqual(scoutGroups([p]).reviewdrop.map(q=>q.id),[status]);
      assert.equal(scoutGroups([p]).finished.length,0);
      assert.equal(scoutOutcome(p),label);
    }
    assert.equal(scoutGroups([{id:'c',status:'candidate'},{id:'k',status:'kept'}]).reviewdrop.length,0);
    scoutSetTab('reviewdrop');assert.equal(scoutTab(),'reviewdrop','reviewdrop tab persists');
    // A failed apply offers Retry apply (same scoutapply action) unless the proposal went stale.
    assert.ok(block.includes(`button('Retry apply',()=>act('scoutapply'`));
    // Review dropped bulk buttons in the header beside Start/Pause/Stop: Re-review all, and Clear all (forget) behind a second confirming click.
    assert.ok(block.includes("act('scoutrereview')"),'Re-review all sends scoutrereview');
    assert.ok(block.includes("v.confirmClear=false;act('scoutcleardropped')"),'Clear sends only after confirm');
    assert.ok(block.includes("if(!v.confirmClear){v.confirmClear=true;paintScout();return;}"),'first Clear click only arms');
    assert.ok(/again\.disabled=v\.inflight\|\|!dropped\.length/.test(block)&&/clear\.disabled=v\.inflight\|\|!dropped\.length/.test(block),'bulk buttons disabled when empty');
    const {scoutApplyRetry}=new Function('localStorage',helpers+';return {scoutApplyRetry}')(tabLS);
    assert.equal(scoutApplyRetry({apply:{status:'failed',reason:'no changes'}}),true);
    assert.equal(scoutApplyRetry({apply:{status:'failed',reason:'merge failed: conflict'}}),true);
    assert.equal(scoutApplyRetry({apply:{status:'failed',reason:'stale: a.md changed since the scan'}}),false);
    assert.equal(scoutApplyRetry({apply:{status:'applied'}}),false);
    assert.equal(scoutOutcome(mk('d','agreed','done')),'plan ready');
    assert.equal(scoutOutcome(mk('x','dismissed')),'dropped');
    assert.equal(scoutOutcome(mk('q','agreed')),'planner queued');
    assert.deepEqual(SCOUT_RETRY,['failed','refused','interrupted']);
  }
  assert.ok(!block.includes('scout-planners'),'Activity tab holds the log only (no planner list under it)');
  assert.match(block,/tab==='progress'&&SCOUT_RETRY\.includes\(p\.planner\?\.status\)\)button\('Retry',\(\)=>act\('scoutreplan'/,'In progress row has Retry');
  assert.match(block,/type!=='scoutreplan'[\s\S]*?v\.open===q\.id/,'list Retry does not open the proposal window');
  const logIdx=block.indexOf("feedRequest('scoutlog'");
  assert.ok(logIdx!==-1,"scout-feed calls feedRequest('scoutlog')");
  assert.match(block.slice(logIdx),/target\s*!==\s*scoutTarget\(\)[\s\S]*?generation\s*!==\s*v\.generation/,'scoutlog has stale-reply guard');
  assert.equal(block.split('mc.scout.tab').length,2,'mc.scout.tab appears exactly once');
  assert.ok(!block.includes('innerHTML'),'scout-feed never uses innerHTML');
  assert.match(block,/act\('scoutdetail',\s*\{\s*proposal:\s*row\.id\s*\},\s*true\)/,'activity row opens scoutdetail');
  for(const token of ['scout-tabs','scout-activity','No activity yet','No proposals waiting']){
    assert.ok(block.includes(token),`scout-feed includes ${token}`);
  }
  const css=await readFile(new URL('./console.css',import.meta.url),'utf8');
  for(const sel of ['.scout-tabs','.scout-tabs button.active','.scout-activity','.scout-activity .when']){
    const re=new RegExp(sel.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')+'\\s*\\{[^}]*\\}');
    assert.match(css,re,`console.css defines ${sel}`);
  }
  for(const m of css.matchAll(/([^{}]+)\{([^}]*)\}/g)){
    if(/\.scout-(?:tabs|activity)\b/.test(m[1])){
      assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(m[2]),`no hex colour in ${m[1].trim()}`);
      assert.ok(!/rgba?\(/i.test(m[2]),`no rgb colour in ${m[1].trim()}`);
    }
  }
  console.log('PASS s1: Proposer Waiting/Activity tabs, scoutlog poll guard and CSS tokens');
}

// Slice s2: unknown values render "--" and stale/failed rendered values expire to "--".
{
  const cutS2=source.match(/\/\/ <console-model>\n([\s\S]*?)\/\/ <\/console-model>/);
  assert(cutS2,'console.js has no console-model block');
  const S2=new Function(cutS2[1]+'\nreturn {MAX_AGE_MS,meterText,isFresh,allowanceModel,allowanceText,comfyDisplay,fleetRows,MeterStore};')();
  const runTest=(name,fn)=>{fn();console.log('PASS '+name);};

  const colab={available:true,balance:137.5,rate:1.25,pct:31.25,tone:'green',running:1,tripped:false};
  runTest('allowanceModel adds a Colab CU row when available',()=>{
    assert.deepEqual(S2.allowanceModel(null,null,1000,null,null,colab),[
      {group:'Colab',label:'CU 137.5',pct:31.25,tone:'green',reset:'1.25/h · 1 running'}
    ]);
  });

  runTest('allowanceModel has no Colab row when unavailable',()=>{
    assert.equal(S2.allowanceModel(null,null,1000,null,null,colab)[0]?.group,'Colab');
    assert.deepEqual(S2.allowanceModel(null,null,1000,null,null,{...colab,available:false}),[]);
  });

  runTest('Colab row is red when tripped or under the floor',()=>{
    const tripped={...colab,tripped:true,tone:'red'};
    const underFloor={...colab,balance:10,pct:95,tone:'red'};
    assert.equal(S2.allowanceModel(null,null,1000,null,null,tripped)[0]?.tone,'red');
    assert.equal(S2.allowanceModel(null,null,1000,null,null,underFloor)[0]?.tone,'red');
  });

  runTest('unknown: null used renders --',()=>{
    assert.deepEqual(S2.MAX_AGE_MS,{gemini:300000,gemini_plan:600000,claude:900000,codex:60000,colab:60000,status:60000,system:60000,comfy:60000});
    assert.ok(S2.MAX_AGE_MS.gemini_plan>=(300+90+60)*1000,'gemini_plan outlives one agy refresh cycle plus a poll');
    for(const bad of [null,undefined,NaN,Infinity,-Infinity,'','5',false,true,{}]){
      assert.equal(S2.meterText(bad),'--');
    }
    assert.equal(S2.allowanceText(null),'--');
    const rows=S2.allowanceModel(
      {windows:[{name:'Current session',used_percent:null,resets:'9pm (UTC)'}]},
      {primary:{window_minutes:300,used_percent:null,resets_at:4600}},
      1000,
      {reset:4600,models:[{model:'gemini-3.5-flash-lite',used:null,limit:500,limited:false}]},
      {rows:[{group:'Gemini Models',window:'5h',used:null,resets:new Date(4600e3).toISOString()}]}
    );
    assert.equal(rows.length,4);
    for(const r of rows){
      assert.equal(r.pct,null,`${r.group} ${r.label} pct should stay null`);
      assert.equal(S2.meterText(r.pct),'--');
      assert.equal(S2.allowanceText(r.pct),'--');
    }
    const gem=rows.find(r=>r.group==='Gemini');
    assert.ok(gem.reset.startsWith('--/500'));
  });

  runTest('unknown: explicit 0 renders 0',()=>{
    assert.equal(S2.meterText(0),'0');
    assert.equal(S2.allowanceText(0),'0%');
    const rows=S2.allowanceModel(
      {windows:[{name:'Current session',used_percent:0,resets:'9pm (UTC)'}]},
      {primary:{window_minutes:300,used_percent:0,resets_at:4600}},
      1000,
      {reset:4600,models:[{model:'gemini-3.5-flash-lite',used:0,limit:500,limited:false}]},
      {rows:[{group:'Gemini Models',window:'5h',used:0,resets:new Date(4600e3).toISOString()}]}
    );
    assert.equal(rows.length,4);
    for(const r of rows){
      assert.equal(r.pct,0,`${r.group} ${r.label} explicit 0 stays 0`);
      assert.equal(S2.meterText(r.pct),'0');
      assert.equal(S2.allowanceText(r.pct),'0%');
    }
    const gem=rows.find(r=>r.group==='Gemini');
    assert.ok(gem.reset.startsWith('0/500'));
    const comfy0=S2.comfyDisplay({running:true,busy:false,queue:0,value:0,max:0});
    assert.equal(comfy0.state,'idle · queue 0');
    assert.equal(comfy0.step,'0/0');
  });

  runTest('unknown: queue and progress unknown render --',()=>{
    const unknown=S2.comfyDisplay({running:true,busy:true,queue:null,value:null,max:null});
    assert.equal(unknown.state,'running · queue --');
    assert.equal(unknown.step,'--/--');
    const missing=S2.comfyDisplay({running:false,busy:false});
    assert.equal(missing.state,'stopped · queue --');
    assert.equal(missing.step,'--/--');
    const partial=S2.comfyDisplay({running:true,busy:true,queue:2,value:0,max:undefined});
    assert.equal(partial.state,'running · queue 2');
    assert.equal(partial.step,'0/--');
    assert.ok(!/queue \$\{m\.queue\|\|0\}/.test(source),'comfy queue does not fall back to 0');
    assert.ok(!/\$\{m\.value\|\|0\}\/\$\{m\.max\|\|0\}/.test(source),'comfy progress does not fall back to 0');
  });

  runTest('unknown: stale rendered values expire to --',()=>{
    assert.equal(S2.isFresh(1000,60000,61000),true);
    assert.equal(S2.isFresh(1000,60000,61001),false);
    assert.equal(S2.isFresh(null,60000,61000),false);
    assert.equal(S2.isFresh(NaN,60000,61000),false);
    const t0=1000000;
    const store=new S2.MeterStore();
    store.receive('claude',{as_of:t0/1000,windows:[{name:'Current session',used_percent:45,resets:'9pm (UTC)'}]},t0);
    store.receive('codex',{as_of:t0/1000,primary:{window_minutes:300,used_percent:55,resets_at:t0/1000+3600}},t0);
    store.receive('gemini_plan',{asof:t0/1000,rows:[{group:'Gemini Models',window:'5h',used:30,resets:new Date(t0+3600000).toISOString()}]},t0);
    store.receive('gemini',{reset:t0/1000+3600,models:[{model:'gemini-3.5-flash-lite',used:20,limit:100,limited:false}]},t0);
    store.receive('system',{gpu:{name:'GPU',used:4e9,total:16e9,percent:50,temperature:60},ram:{used:8e9,total:32e9},cpu:25},t0);
    store.receive('comfy',{running:true,busy:true,queue:2,value:4,max:10},t0);
    store.receive('status',[{session:'$1',name:'main',status:{tokens:40000,zone:'',model:'opus',busy:'idle',time:t0/1000}}],t0);

    assert.deepEqual(store.expire(t0+60000),[]);
    assert.equal(S2.allowanceText(S2.allowanceModel(store.get('claude'),store.get('codex'),(t0+60000)/1000,store.get('gemini'),store.get('gemini_plan')).find(r=>r.group==='Codex').pct),'55%');

    const exp60=store.expire(t0+60001).sort();
    assert.deepEqual(exp60,['codex','comfy','status','system']);
    const after60=S2.allowanceModel(store.get('claude'),store.get('codex'),(t0+60001)/1000,store.get('gemini'),store.get('gemini_plan'));
    assert.equal(S2.allowanceText(after60.find(r=>r.group==='Codex').pct),'--');
    assert.equal(S2.allowanceText(after60.find(r=>r.group==='Claude').pct),'45%');
    assert.equal(S2.allowanceText(after60.find(r=>r.group==='Gemini Pro').pct),'30%');
    assert.equal(S2.comfyDisplay(store.get('comfy')).state,'running · queue --');
    assert.equal(S2.comfyDisplay(store.get('comfy')).step,'--/--');
    assert.equal(S2.meterText(store.get('system').cpu),'--');
    assert.equal(S2.meterText(store.get('system').gpu.percent),'--');
    assert.equal(S2.meterText(S2.fleetRows(store.get('status'),(t0+60001)/1000)[0].tokens),'--');

    const exp300=store.expire(t0+300001).sort();
    assert.deepEqual(exp300,['gemini']);
    const after300=S2.allowanceModel(store.get('claude'),store.get('codex'),(t0+300001)/1000,store.get('gemini'),store.get('gemini_plan'));
    assert.equal(S2.allowanceText(after300.find(r=>r.group==='Gemini Pro').pct),'30%');  // held through one agy refresh cycle
    assert.equal(S2.allowanceText(after300.find(r=>r.group==='Gemini').pct),'--');
    assert.equal(S2.allowanceText(after300.find(r=>r.group==='Claude').pct),'45%');

    assert.deepEqual(store.expire(t0+600001).sort(),['gemini_plan']);
    const after600=S2.allowanceModel(store.get('claude'),store.get('codex'),(t0+600001)/1000,store.get('gemini'),store.get('gemini_plan'));
    assert.equal(S2.allowanceText(after600.find(r=>r.group==='Claude').pct),'45%');  // held through one /usage capture (600 s + 60 s)
    assert.equal(S2.allowanceText(after600.find(r=>r.group==='Gemini Pro').pct),'--');
    assert.deepEqual(store.expire(t0+900001).sort(),['claude']);
    const after900=S2.allowanceModel(store.get('claude'),store.get('codex'),(t0+900001)/1000,store.get('gemini'),store.get('gemini_plan'));
    assert.equal(S2.allowanceText(after900.find(r=>r.group==='Claude').pct),'--');
  });

  runTest('unknown: failed poll expires rendered values to --',()=>{
    const t0=2000000;
    const store=new S2.MeterStore();
    store.receive('claude',{as_of:t0/1000,windows:[{name:'Current session',used_percent:60,resets:'9pm (UTC)'}]},t0);
    store.receive('codex',{as_of:t0/1000,primary:{window_minutes:300,used_percent:70,resets_at:t0/1000+3600}},t0);
    store.receive('gemini_plan',{asof:t0/1000,rows:[{group:'Gemini Models',window:'5h',used:35,resets:new Date(t0+3600000).toISOString()}]},t0);
    store.receive('system',{gpu:{name:'GPU',used:4e9,total:16e9,percent:50,temperature:60},ram:{used:8e9,total:32e9},cpu:25},t0);
    store.receive('comfy',{running:true,busy:true,queue:1,value:3,max:8},t0);
    store.receive('status',[{session:'$1',name:'main',status:{tokens:50000,zone:'',model:'opus',busy:'idle',time:t0/1000}}],t0);

    for(const k of ['claude','codex','gemini_plan','system','comfy','status'])assert.equal(store.fail(k),true);
    const rows=S2.allowanceModel(store.get('claude'),store.get('codex'),(t0+1000)/1000,null,store.get('gemini_plan'));
    for(const r of rows)assert.equal(S2.allowanceText(r.pct),'--');
    assert.equal(S2.meterText(store.get('system').cpu),'--');
    assert.equal(S2.meterText(store.get('system').gpu.percent),'--');
    assert.equal(S2.comfyDisplay(store.get('comfy')).state,'running · queue --');
    assert.equal(S2.comfyDisplay(store.get('comfy')).step,'--/--');
    assert.equal(S2.meterText(S2.fleetRows(store.get('status'),(t0+1000)/1000)[0].tokens),'--');
  });

  runTest('unknown: expired Codex window stays 0',()=>{
    const t0=1000000;
    const codex={as_of:t0/1000,
      primary:{window_minutes:300,used_percent:80,resets_at:t0/1000+3600},
      secondary:{window_minutes:10080,used_percent:42,resets_at:t0/1000-10}};
    const fresh=S2.allowanceModel(null,codex,t0/1000);
    assert.equal(fresh.find(r=>r.label==='wk').pct,0);
    assert.equal(S2.allowanceText(fresh.find(r=>r.label==='wk').pct),'0%');
    const store=new S2.MeterStore();
    store.receive('codex',codex,t0);
    store.expire(t0+S2.MAX_AGE_MS.codex+1);
    const staleRows=S2.allowanceModel(null,store.get('codex'),(t0+S2.MAX_AGE_MS.codex+1)/1000);
    assert.equal(staleRows.find(r=>r.label==='5h').pct,null);
    assert.equal(S2.allowanceText(staleRows.find(r=>r.label==='5h').pct),'--');
    assert.equal(staleRows.find(r=>r.label==='wk').pct,0);
    assert.equal(S2.allowanceText(staleRows.find(r=>r.label==='wk').pct),'0%');
    assert.equal(S2.allowanceModel(null,{secondary:{window_minutes:10080,used_percent:null,resets_at:500}},1000)[0].pct,0);
  });
}

{
  const {gate,sent,drains,tick,drain}=rig();
  gate.paused('$1','%1',true,drain);tick(2000);tick(0);
  assert.deepEqual(sent,['$1%1'],'stuck drain resumes after timeout');
  assert.equal(gate.waiting.size,0);
  drains.shift()();tick(0);assert.equal(sent.length,1,'late drain does not duplicate resume');
  gate.paused('$1','%1',true,drain);drains.shift()();tick(1000);
  assert.equal(sent.length,2,'pane can resume again');
}
{
  const start=source.indexOf('      stopReattach();pane=m.pane;opening=false;');
  const end=source.indexOf("    }else if(m.type==='output')",start);
  const pending=[],rendered=[];let fits=0;
  const term={resize(){},write(data,cb){pending.push(()=>{rendered.push(data);cb?.();});}};
  const snapshot=new Function('m','term','bytes','fit',`
    let pane=null,opening=true,openTimer=null,generation=1,session='$1';
    const stopReattach=()=>{},show=()=>{};
    ${source.slice(start,end)}
  `);
  const data=new Uint8Array([83,78,65,80,0,255]);
  snapshot({generation:1,session:'$1',pane:'%1',cols:80,rows:24,x:0,y:0,data},term,x=>x,()=>fits++);
  term.write(new TextEncoder().encode('LIVE'));
  while(pending.length)pending.shift()();
  assert.equal(rendered.length,2);
  assert(rendered[0] instanceof Uint8Array);
  assert.deepEqual([...rendered[0].slice(10,16)],[...data],'snapshot preserves binary bytes');
  assert.equal(new TextDecoder().decode(rendered[1]),'LIVE','live output follows complete snapshot');
  assert.equal(fits,1);
  snapshot({generation:0,session:'$1',pane:'%1',cols:80,rows:24,x:0,y:0,data},term,x=>x,()=>fits++);
  while(pending.length)pending.shift()();
  assert.equal(fits,1,'stale snapshot callback is guarded');
}
{
  // Regression: emptyPanes() ran outside initB2Feeds and read its local scoutState, throwing
  // "ReferenceError: scoutState is not defined" into the Proposer pane. Top-level helpers read scoutView instead.
  const {Script}=await import('node:vm');
  const topLevel=name=>{try{new Script(source+'\nlet '+name+'=1;');return false;}catch(e){return /already been declared/.test(String(e));}};
  assert.ok(topLevel('scoutView'),'scoutView is declared at top level');
  assert.ok(!topLevel('scoutState'),'scoutState stays local to initB2Feeds');
  const body=source.match(/\nfunction emptyPanes\(\)\{([\s\S]*?)\n\}/)?.[1];
  assert.ok(body,'emptyPanes found');
  assert.ok(!/\bscoutState\b/.test(body),'emptyPanes never reads the initB2Feeds-local scoutState');
  assert.match(source,/\nconst scoutState=\{[^\n]*\};\nscoutView=scoutState;\n/,'initB2Feeds publishes scoutState as scoutView');
  console.log('PASS emptyPanes reads the top-level scoutView, not the initB2Feeds-local scoutState');
}
