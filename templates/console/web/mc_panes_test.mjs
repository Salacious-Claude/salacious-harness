import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';

// Load the module through a data: URL in plain Node (no DOM): fails on a static import or top-level DOM access.
const src=await readFile(new URL('./mc_panes.js',import.meta.url),'utf8');
const css=await readFile(new URL('./mc_panes.css',import.meta.url),'utf8');
const html=await readFile(new URL('./index.html',import.meta.url),'utf8');
const layoutSrc=await readFile(new URL('./mc_layout.js',import.meta.url),'utf8');
const load=async(s=src)=>import('data:text/javascript;base64,'+Buffer.from(s).toString('base64'));

let failed=0;
async function check(name,fn){
  try{await fn();console.log('PASS '+name);}
  catch(e){failed++;console.log('FAIL '+name);console.log(e&&e.stack||e);}
}

let P;
await check('loads without DOM, no static import, mount guarded',async()=>{
  assert.ok(!/^\s*import\s/m.test(src),'no static import');
  P=await load();
  for(const n of ['orbitPositions','cardKeys','tailOwner','createTailRing','paneTitle','frameTarget','orbitLinks','treeAgents','mount'])
    assert.equal(typeof P[n],'function',n);
  assert.equal(P.mount({}),null);
  assert.equal(P.mount(null),null);
});

await check('orbitPositions: finite, conductor centred, others on one ring',()=>{
  const agents=[{id:'a1',depth:1},{id:'main',depth:0,active:true},{id:'a2',depth:1,active:true},{id:'a3',depth:2}];
  const pos=P.orbitPositions(agents,400,300,1234);
  assert.equal(pos.length,4);
  for(const p of pos)for(const k of ['x','y','r'])assert.ok(Number.isFinite(p[k]),k);
  const c=pos.find(p=>p.conductor);
  assert.equal(c.id,'main');assert.equal(c.x,200);assert.equal(c.y,150);
  assert.equal(pos.filter(p=>p.conductor).length,1);
  const radii=pos.filter(p=>!p.conductor).map(p=>Math.hypot(p.x-200,p.y-150));
  for(const r of radii){assert.ok(r>0);assert.ok(Math.abs(r-radii[0])<1e-9);}
  for(const p of pos){assert.ok(p.x>=0&&p.x<=400&&p.y>=0&&p.y<=300);}
});

await check('orbitPositions: stable for equal input, deterministic, bad input stays finite',()=>{
  const mk=()=>[{id:'main'},{id:'x',active:true},{id:'y'}];
  assert.deepEqual(P.orbitPositions(mk(),320,200,500),P.orbitPositions(mk(),320,200,500));
  assert.deepEqual(P.orbitPositions(mk(),320,200),P.orbitPositions(mk(),320,200,0));
  for(const [w,h,t] of [[0,0,0],[NaN,Infinity,NaN],[-5,10,-1e12],[undefined,null,undefined]]){
    const pos=P.orbitPositions(mk(),w,h,t);
    assert.equal(pos.length,3);
    for(const p of pos)assert.ok(Number.isFinite(p.x)&&Number.isFinite(p.y)&&Number.isFinite(p.r));
  }
  assert.deepEqual(P.orbitPositions([],100,100,0),[]);
  assert.deepEqual(P.orbitPositions(null,100,100,0),[]);
  const one=P.orbitPositions([{id:'solo'}],100,80,9);
  assert.equal(one.length,1);assert.equal(one[0].conductor,true);assert.equal(one[0].x,50);assert.equal(one[0].y,40);
  // Without `main`, the shallowest agent is the conductor; duplicate ids stay distinct.
  const pos=P.orbitPositions([{id:'b',depth:2},{id:'a',depth:1},{id:'b',depth:2}],100,100,0);
  assert.equal(pos[1].conductor,true);
  assert.equal(new Set(pos.map(p=>p.id)).size,3);
});

await check('orbitLinks and treeAgents follow the rendered tree',()=>{
  const agents=P.treeAgents([{label:'main',depth:0,active:true},{label:'w1',depth:1},{label:'w1a',depth:2,active:true},{label:'w2',depth:1}]);
  assert.deepEqual(agents.map(a=>a.parent),[null,'main','w1','main']);
  const links=P.orbitLinks(agents);
  assert.deepEqual(links.map(l=>[l.from,l.to,l.active]),[[0,1,false],[1,2,true],[0,3,false]]);
  assert.deepEqual(P.orbitLinks([]),[]);
});

await check('cardKeys: unique, stable, keyed by card id across columns',()=>{
  const cols={queued:[{id:'cx-1'},{id:'cx-2'}],running:[{id:'cx-3'},{}],done:['cx-4',{id:'cx-1'}]};
  const keys=P.cardKeys(cols);
  assert.equal(keys.length,6);
  assert.equal(new Set(keys).size,6);
  assert.deepEqual(keys,P.cardKeys(JSON.parse(JSON.stringify(cols))));
  // A card that moves column keeps its key.
  const a=P.cardKeys([['queued',[{id:'j1'}]],['running',[]]]),b=P.cardKeys([['queued',[]],['running',[{id:'j1'}]]]);
  assert.deepEqual(a,b);
  // List-of-lists input (as read from the DOM).
  const l=P.cardKeys([['a','b'],['c','','']]);
  assert.equal(new Set(l).size,5);
  assert.deepEqual(P.cardKeys(null),[]);assert.deepEqual(P.cardKeys({}),[]);
});

await check('tailOwner: last focused while shown, else last shown tail pane',()=>{
  assert.equal(P.tailOwner(['runs','logs'],'runs'),'runs');
  assert.equal(P.tailOwner(['runs','logs'],'hunyuan'),'logs');
  assert.equal(P.tailOwner(['logs','runs'],null),'runs');
  assert.equal(P.tailOwner(['runs','terminal','core'],'terminal'),'runs');
  assert.equal(P.tailOwner([],'logs'),null);
  assert.equal(P.tailOwner(undefined,undefined),null);
});

await check('paneTitle and frameTarget',()=>{
  assert.equal(P.paneTitle('core'),'Jarvis');
  assert.equal(P.paneTitle('cptimeline'),'Checkpoints');
  assert.equal(P.paneTitle('codexqueue'),'Codex queue');
  assert.equal(P.paneTitle('widget'),'Widget');
  assert.equal(P.paneTitle(''),'');assert.equal(P.paneTitle(null),'');
  assert.equal(P.frameTarget({type:'comfy'}),'comfy');
  assert.equal(P.frameTarget({type:'core_activity'}),'core');
  assert.equal(P.frameTarget({type:'tail',ai:'Hunyuan3D'}),'hunyuan');
  assert.equal(P.frameTarget({type:'tail',ai:'Codex'},'runs'),'runs');
  assert.equal(P.frameTarget({type:'tail',ai:'Codex'},null),'logs');
  assert.equal(P.frameTarget({type:'limits'}),null);
  assert.equal(P.frameTarget(null),null);
});

await check('css: reduced motion disables pulse and card animation',()=>{
  assert.match(css,/prefers-reduced-motion:\s*reduce/);
  assert.match(css,/\.mc-tail-claim/);
  assert.match(css,/\.mc-orbit/);
});

// Slice s4: pane ownership specs, live #hx-hosts wiring, no stale ids, no feed moving, CSS on tokens only.
function htmlSpan(id){
  const open=new RegExp(`<([a-z0-9]+)[^>]*\\sid="${id}"[^>]*>`).exec(html);
  if(!open)return null;
  const tag=open[1],re=new RegExp(`<${tag}[\\s>]|</${tag}>`,'g');re.lastIndex=open.index+open[0].length;
  let depth=1,m;
  while((m=re.exec(html))){depth+=m[0].startsWith('</')?-1:1;if(!depth)return html.slice(open.index,m.index+m[0].length);}
  return null;
}

await check('pane specs cover every KNOWN_PANES id: feed (mc_layout) or #hx-hosts host id',async()=>{
  const L=await load(layoutSrc);
  assert.equal(typeof P.paneSpec,'function');
  assert.equal(typeof P.PANE_SPECS,'object');
  assert.deepEqual(Object.keys(P.PANE_SPECS).sort(),[...L.KNOWN_PANES].sort());
  const hostsHtml=htmlSpan('hx-hosts');
  assert.ok(hostsHtml,'#hx-hosts exists in index.html');
  const wsHtml=htmlSpan('ws');
  assert.ok(wsHtml,'#ws exists in index.html');
  assert.ok(L.KNOWN_PANES.includes('jobqueue'),'jobqueue is a known pane');
  assert.deepEqual({...P.paneSpec('jobqueue')},{owner:'mc_layout',source:'feed'});
  const FEEDS=['core','comfy','llm','hunyuan','codexdiff','codexqueue','jobqueue','agenttree','runs','branches','scout'];
  for(const id of L.KNOWN_PANES){
    const spec=P.paneSpec(id);
    assert.ok(spec,id);
    if(FEEDS.includes(id)){
      assert.equal(spec.owner,'mc_layout',id+' owned by mc_layout');
      assert.equal(spec.source,'feed',id+' source is feed');
    }else if(id==='review'||id==='compose'){
      assert.equal(spec.owner,id==='review'?'mc_review':'mc_'+id);
      assert.equal(spec.source,'module');
    }else if(id==='terminal'){
      assert.equal(spec.owner,'mc_layout');
      assert.equal(spec.host,'terminal');
      assert.ok(wsHtml.includes('id="terminal"'),'#terminal inside #ws');
    }else{
      assert.equal(spec.owner,'mc_panes',id+' hosted by mc_panes');
      assert.ok(typeof spec.host==='string'&&spec.host.length>0,id+' has host id');
      assert.ok(hostsHtml.includes(`id="${spec.host}"`),`#${spec.host} inside #hx-hosts`);
    }
  }
  assert.equal(P.paneSpec('alerts').host,'alert-list');
  assert.deepEqual([...P.paneSpec('alerts').header],['alerts-count','alerts-clear']);
  assert.ok(hostsHtml.includes('id="alerts-count"'),'#alerts-count inside #hx-hosts');
  assert.ok(hostsHtml.includes('id="alerts-clear"'),'#alerts-clear inside #hx-hosts');
  assert.equal(P.paneSpec('logs').host,'logterm');
  assert.equal(P.paneSpec('cptimeline').host,'ld-body');
  assert.equal(P.paneSpec('unknown'),null);
  assert.equal(P.paneSpec(null),null);
});

await check('logPaneTitle formats HX.logState() source and job',()=>{
  assert.equal(typeof P.logPaneTitle,'function');
  assert.equal(P.logPaneTitle(null),'Logs');
  assert.equal(P.logPaneTitle({}),'Logs');
  assert.equal(P.logPaneTitle({name:'',job:'cx-1',open:true}),'Logs');
  assert.equal(P.logPaneTitle({name:'Ollama',job:null,open:true}),'Logs · Ollama');
  assert.equal(P.logPaneTitle({name:'Codex',job:'cx-031',open:true}),'Logs · Codex · cx-031');
});

await check('no reference to #logs, #logbar, #alerts-section and no code moves a feed.section',()=>{
  for(const [label,text] of [['mc_panes.js',src],['mc_panes.css',css]]){
    assert.doesNotMatch(text,/#logs\b/,'no #logs in '+label);
    assert.doesNotMatch(text,/#logbar\b|\blogbar\b/,'no #logbar in '+label);
    assert.doesNotMatch(text,/#alerts-section\b|\balerts-section\b/,'no #alerts-section in '+label);
  }
  assert.doesNotMatch(src,/getElementById\(\s*['"](logs|logbar|alerts-section)['"]\s*\)/);
  assert.doesNotMatch(src,/\.section\b/,'mc_panes never accesses or moves feed.section');
  assert.doesNotMatch(src,/registerHosted\(\s*['"](core|comfy|review|llm|hunyuan|codexdiff|codexqueue|agenttree|runs|terminal)['"]/);
  for(const need of ["'alert-list'","'alerts-count'","'alerts-clear'","'logterm'","'ld-body'",'hx.logState','hx.setLogs','hx.openLog'])
    assert.ok(src.includes(need),'mc_panes.js includes '+need);
  for(const stale of ['.mc-pane-title','.mc-max','.mc-dot','--c-','--ok'])
    assert.ok(!src.includes(stale),'stale token/selector removed: '+stale);
});

await check('mc_panes.css uses mockup tokens only and styles feed bodies via #<id> .feed-body',()=>{
  const plain=css.replace(/\/\*[\s\S]*?\*\//g,'');
  assert.doesNotMatch(plain,/#[0-9a-fA-F]{3,8}\b/,'no hex colour in mc_panes.css');
  assert.doesNotMatch(plain,/rgba?\s*\(/i,'no raw rgb/rgba in mc_panes.css');
  assert.doesNotMatch(plain,/--(c-[0-9a-f]|bg-|mc-glass-|mc-radius|mc-dur|mc-ease|mc-glow|border-|font-ui|ok\b|warn\b|fg\b)/,'no legacy CSS tokens');
  assert.doesNotMatch(plain,/\.mc-pane(?![\w-])|\.mc-dot(?![\w-])/,'no stale .mc-pane or .mc-dot selectors');
  for(const id of ['runs','codexqueue','codexdiff','review','llm','hunyuan','agenttree'])
    assert.match(plain,new RegExp(`#${id}\\s+\\.feed-body\\b`),`#${id} .feed-body styled`);
  assert.match(plain,/#comfy\b/);
  for(const sel of ['.mc-host-alerts','#alert-list','#alerts-count','#alerts-clear','.mc-host-logs','#logterm','.mc-host-cptimeline','.pane > h3 .live.mc-pulse'])
    assert.ok(plain.includes(sel),'mc_panes.css styles '+sel);
});

await check('tail ring buffer keeps recent lines per source; veil offers Pin live tail',async()=>{
  const m=await load();const r=m.createTailRing(3);
  r.push('runs','a\nb\nc\nd\n');r.push('logs','x\n');
  assert.deepEqual(r.lines('runs'),['b','c','d']);assert.deepEqual(r.lines('logs'),['x']);
  r.push('runs','e\u001b[0mf\ng');assert.deepEqual(r.lines('runs'),['d','ef','g']);
  r.push('runs','new\n',true);assert.deepEqual(r.lines('runs'),['new']);
  assert.deepEqual(r.lines('none'),[]);
  assert.match(src,/Pin live tail/);assert.doesNotMatch(src,/The tail is on /);
  assert.match(src,/mc-tail-pin/,"header Pin live tail button");
});
await check('core.js drops AGENTS/LIMITS/SYSTEM overlays, keeps event log',async()=>{
  const core=await readFile(new URL('./core.js',import.meta.url),'utf8');
  for(const t of ["'AGENTS'","'LIMITS'","'SYSTEM'"])assert.ok(!core.includes(t),t+' removed');
  assert.ok(core.includes("'EVENT LOG'"));
});

if(failed){console.log(`fails=${failed}`);process.exit(1);}
console.log('mc_panes: all passed (fails=0)');

// Night Watch fix: the checkpoint timeline pane switches the strip to Timeline once per show.
{
  const psrc=await readFile(new URL('./mc_panes.js',import.meta.url),'utf8');
  assert.ok(psrc.includes('autoTried')&&psrc.includes('btn.click()'),'cptimeline auto-activates the Timeline view');
  const csrc=await readFile(new URL('./mc_compose.js',import.meta.url),'utf8');
  assert.ok(csrc.includes('Math.min(input.scrollHeight||0,160)'),'composer textarea grows to 160px');
  const jsrc=await readFile(new URL('./console.js',import.meta.url),'utf8');
  assert.ok(jsrc.includes("className='scout-badge'")&&jsrc.includes("className='scout-path'")&&jsrc.includes("button('Dismiss',()=>act('scoutdismiss',{proposal:p.id}),row)"),'Proposer waiting rows are cards with badge, path and quick Dismiss');
}
