import assert from 'node:assert/strict';
import {readFile,access} from 'node:fs/promises';
import {fileURLToPath} from 'node:url';
import path from 'node:path';
// Import pure exports without needing package.json or resolving browser import maps.
const source=await readFile(new URL('./core.js',import.meta.url),'utf8');
const {allocatePoints,layoutClusters,speedCurve,RevisionState,RenderGate,FRAME_MS,linkIndex,activeLinks,clusterLinks,pickCluster,MAX_LINK_LINES}=await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
const clusters=Array.from({length:324},(_,id)=>({id,size:id+1}));
const links=clusters.slice(1).map(c=>[c.id-1,c.id,1+c.id]);
const layout=await layoutClusters(clusters,links,()=>Promise.resolve());
assert.deepEqual(layout,await layoutClusters(clusters,links,()=>Promise.resolve()));
assert.equal(layout.length,324);assert(layout.every(p=>[p.x,p.y,p.z].every(Number.isFinite)));
assert.notDeepEqual(layout,await layoutClusters(clusters,[],()=>Promise.resolve()));
assert.deepEqual(await layoutClusters([],[]),[]);
console.log('PASS deterministic finite layout, weighted links, empty graph');
{
  const index=linkIndex([[1,2,5],[3,1,9],[2,1,2],[1,4,7],[5,6,3]]);
  assert.deepEqual(clusterLinks(1,index),[[1,3,9],[1,2,7],[1,4,7]]);
  assert.deepEqual(clusterLinks(1,index,1),[[1,3,9]]);assert.deepEqual(clusterLinks(9,index),[]);
  const many=linkIndex(Array.from({length:400},(_,i)=>[0,i+1,1]));assert.equal(clusterLinks(0,many).length,MAX_LINK_LINES);
  const points=[{id:1,x:100,y:100,r:20},{id:2,x:115,y:100,r:20},{id:3,x:300,y:300,r:12}];
  assert.equal(pickCluster(points,104,100),1);assert.equal(pickCluster(points,112,100),2);
  assert.equal(pickCluster(points,300,311),3);assert.equal(pickCluster(points,300,313),null);assert.equal(pickCluster([],0,0),null);
  console.log('PASS focus links strongest first and capped; click picks the nearest cluster in range');
}
{
  const index=linkIndex([[1,2,5],[2,3,1],[3,1,9],[4,4,7],[2,1,2],[5,6,3]]);
  assert.equal(index.get(4),undefined);assert.equal(index.get(1).get(2),7);assert.equal(index.get(2).get(1),7);
  assert.deepEqual(activeLinks([1,2,3],index),[[1,3,9],[1,2,7],[2,3,1]]);
  assert.deepEqual(activeLinks([1,4,5],index),[]);
  assert.deepEqual(activeLinks([2,2,1],index),[[2,1,7]]);
  assert.deepEqual(activeLinks([1,2,3],index,1),[[1,3,9]]);
  const many=Array.from({length:40},(_,i)=>i),full=linkIndex(many.flatMap(a=>many.filter(b=>b>a).map(b=>[a,b,a+b])));
  assert.equal(activeLinks(many,full).length,MAX_LINK_LINES);assert.equal(activeLinks(many,full,9999).length,MAX_LINK_LINES);
  assert.deepEqual(activeLinks(many,full)[0],[38,39,77]);
}
console.log('PASS link index and lit-cluster links: only real links, each pair once, strongest first, capped');
for(const input of [[],clusters,clusters.slice(0,1),[{size:0}],[{size:NaN},{size:4}]]){
  const allocation=allocatePoints(input);assert.equal(allocation.length,input.length);
  assert(allocation.every(n=>Number.isInteger(n)&&n>=0));assert(allocation.reduce((a,b)=>a+b,0)<=8192);
}
assert.equal(allocatePoints(clusters).reduce((a,b)=>a+b,0),8192);
assert(allocatePoints(clusters).at(-1)>allocatePoints(clusters)[0]);
console.log('PASS proportional point allocation <= 8192');
assert.equal(speedCurve(0,null),.08);assert(speedCurve(60,12000)>1.2);assert(speedCurve(60,12000)<1.5);
assert(Math.abs(speedCurve(1e9,1e9)-1.5)<1e-8);assert.equal(speedCurve(NaN,undefined),.08);
console.log('PASS speed curve idle / burst / saturation / missing tokens');
const state=new RevisionState();state.reset('s');
assert(!state.accept({type:'core_graph',session:'other',revision:2}));
assert(state.accept({type:'core_graph',session:'s',revision:2}));
assert(!state.accept({type:'core_graph',session:'s',revision:1}));
assert(!state.accept({type:'core_graph',session:'s',revision:2}));
assert(!state.accept({type:'core_activity',session:'s',revision:1,seq:4}));
assert(state.accept({type:'core_activity',session:'s',revision:2,seq:4}));
assert(!state.accept({type:'core_activity',session:'s',revision:2,seq:4}));
assert(state.accept({type:'core_graph',session:'s',revision:3}));
assert(state.accept({type:'core_activity',session:'s',revision:3,seq:1}));
state.reset('new');assert(!state.accept({type:'core_graph',session:'s',revision:4}));
state.reset('s');
assert(state.accept({type:'core_graph',session:'s',revision:'ff001'}));
assert(state.accept({type:'core_graph',session:'s',revision:'001aa'}));
assert(!state.accept({type:'core_activity',session:'s',revision:'ff001',seq:100}));
// Ordered graph pushes may return to earlier content after a graph revert.
assert(state.accept({type:'core_graph',session:'s',revision:'ff001'}));
console.log('PASS stale revision / session / duplicate sequence ignored, opaque hash revisions');
// Fake clock and renderer exercise the same gate called immediately before composer.render.
const gate=new RenderGate(),draws=[];let now=0;
function tick(ms=1000){const end=now+ms;for(;now<end;now+=5)if(gate.draw(now))draws.push(now);}
function blocked(){const before=draws.length;tick();assert.equal(draws.length,before);}
blocked();Object.assign(gate,{selected:true,visible:true,minimized:false,windowVisible:true});tick();assert(draws.length>20);
for(const [key,value] of [['visible',false],['minimized',true],['selected',false],['windowVisible',false],['lost',true]]){
  const saved=gate[key];gate[key]=value;blocked();gate[key]=saved;
}
const before=draws.length;gate.focused=false;tick();assert(draws.length>before);
for(let i=1;i<draws.length;i++)assert(draws[i]-draws[i-1]>=33.3&&draws[i]-draws[i-1]>=FRAME_MS);
console.log('PASS fake-clock render gating, >= 33.3 ms spacing, draws continue on blur');
const vendor=fileURLToPath(new URL('./vendor/three/',import.meta.url));
for(const [,specifier] of source.matchAll(/import\(['"]([^'"]+)['"]\)/g)){
  const target=fileURLToPath(new URL(specifier,import.meta.url));assert(target.startsWith(vendor));await access(target);
}
// Also validate every transitive vendor import against the import-map roots.
const seen=new Set();
async function checkImports(file){if(seen.has(file))return;seen.add(file);const text=await readFile(file,'utf8');
  for(const [,spec] of text.matchAll(/(?:from\s*|import\s*)['"]([^'"]+)['"]/g)){
    const target=spec==='three'?path.join(vendor,'build/three.module.min.js'):spec.startsWith('three/addons/')?path.join(vendor,'examples/jsm',spec.slice(13)):path.resolve(path.dirname(file),spec);
    assert(target.startsWith(vendor));await access(target);await checkImports(target);
  }
}
for(const [,spec] of source.matchAll(/import\(['"]([^'"]+)['"]\)/g))await checkImports(fileURLToPath(new URL(spec,import.meta.url)));
console.log('PASS all Core and transitive Three.js imports resolve within vendored tree');
{
  const {voiceHud}=await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
  const idle=voiceHud('idle');
  for(const s of ['idle','listening','thinking','speaking','claude']){
    const h=voiceHud(s);assert.equal(typeof h.label,'string');assert(h.label);assert.equal(typeof h.tone,'string');assert.equal(typeof h.pulse,'boolean');
  }
  assert.equal(voiceHud('idle').pulse,false);assert(voiceHud('listening').pulse);assert(voiceHud('speaking').pulse);
  assert.deepEqual(voiceHud('bogus'),idle);assert.deepEqual(voiceHud(undefined),idle);
  assert(source.includes('setVoice('),'scene exposes setVoice');
  assert(/setVoice\(\)\{\}/.test(source),'WebGL-less stub has setVoice');
  console.log('PASS voice HUD: 5 states, unknown maps to idle, setVoice on scene');
}
{
  const {ctxMeter,hudGauges}=await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
  assert.deepEqual(ctxMeter({tokens:96000,cap:120000}),{label:'96k/120k',pct:80});
  for(const cap of [undefined,0,-5,'abc','150000',NaN,null])assert.deepEqual(ctxMeter({tokens:60000,cap}),{label:'60k/120k',pct:50});
  assert.deepEqual(ctxMeter({tokens:60000}),{label:'60k/120k',pct:50});
  assert.equal(ctxMeter({tokens:null,cap:120000}).label,'?');
  assert.equal(ctxMeter({tokens:null,cap:120000}).pct,0);
  assert.equal(ctxMeter({tokens:60000,cap:200000}).label,'60k/200k');
  const g=hudGauges({ctx:{tokens:96000,cap:120000,zone:'ok'}})[0];
  assert.equal(g[0],'CTX');assert.equal(g[1],80);assert.equal(g[2],'96k/120k');
  const n=hudGauges({ctx:{tokens:null}})[0];assert.equal(n[1],0);assert.equal(n[2],'?');
  console.log('PASS ctxMeter: ceiling fallback, label, pct, null tokens, HUD row');
}
