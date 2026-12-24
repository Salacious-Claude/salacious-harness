import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';

// Load the module through a data: URL in plain Node (no DOM): fails on a static import or top-level DOM access.
const src=await readFile(new URL('./mc_layout.js',import.meta.url),'utf8');
const css=await readFile(new URL('./mc_layout.css',import.meta.url),'utf8');
const load=async()=>import('data:text/javascript;base64,'+Buffer.from(src).toString('base64'));

let failed=0;
async function check(name,fn){
  try{await fn();console.log('PASS '+name);}
  catch(e){failed++;console.log('FAIL '+name);console.log(e&&e.stack||e);}
}

let L;
await check('mc_layout.js imports through a data: URL without a DOM',async()=>{
  assert.equal(typeof globalThis.document,'undefined');
  assert.equal(typeof globalThis.window,'undefined');
  L=await load();
  for(const k of ['validate','swap','toTray','summon','maximise','restore','serialize','parse','trayOf','gridArea','mount'])
    assert.equal(typeof L[k],'function',k);
  assert.equal(typeof L.PRESETS,'object');
});
if(!L){console.log('cannot continue without the module');process.exit(1);}
const {PRESETS,COLS,ROWS,KNOWN_PANES,validate,problems,swap,toTray,summon,maximise,restore,isMaximised,serialize,parse,trayOf,gridArea,freeSlot}=L;
const panes=l=>l.map(e=>e.pane);
const area=l=>l.reduce((s,e)=>s+e.w*e.h,0);

await check('all four presets validate and hold the planned panes',()=>{
  assert.deepEqual(Object.keys(PRESETS).sort(),['focus','night','ops','voice']);
  assert.equal(COLS,12);
  for(const [name,p] of Object.entries(PRESETS))assert.ok(validate(p),name+': '+problems(p).join(', '));
  assert.deepEqual(panes(PRESETS.focus),['terminal','alerts','branches']);
  assert.deepEqual(new Set(panes(PRESETS.ops)),new Set(['compose','codexqueue','agenttree','runs','scout','alerts']));
  assert.deepEqual(panes(PRESETS.voice),['core','compose','alerts']);
  assert.deepEqual(new Set(panes(PRESETS.night)),new Set(['runs','alerts','logs','cptimeline','agenttree']));
  const big=(p,id)=>p.find(e=>e.pane===id).w*p.find(e=>e.pane===id).h;
  for(const e of PRESETS.focus)if(e.pane!=='terminal')assert.ok(big(PRESETS.focus,'terminal')>e.w*e.h,'focus: terminal is large');
  for(const e of PRESETS.voice)if(e.pane!=='core')assert.ok(big(PRESETS.voice,'core')>e.w*e.h,'voice: core is large');
  for(const p of Object.values(PRESETS))assert.equal(area(p),COLS*ROWS,'presets fill the grid');
});

await check('validate rejects overlap, out of grid, unknown and duplicate panes',()=>{
  assert.equal(validate([{pane:'terminal',col:0,row:0,w:6,h:3},{pane:'core',col:5,row:0,w:3,h:3}]),false);
  assert.equal(validate([{pane:'terminal',col:8,row:0,w:5,h:3}]),false);
  assert.equal(validate([{pane:'terminal',col:0,row:4,w:2,h:3}]),false);
  assert.equal(validate([{pane:'terminal',col:-1,row:0,w:2,h:2}]),false);
  assert.equal(validate([{pane:'terminal',col:0,row:0,w:0,h:2}]),false);
  assert.equal(validate([{pane:'terminal',col:0.5,row:0,w:2,h:2}]),false);
  assert.equal(validate([{pane:'nope',col:0,row:0,w:2,h:2}]),false);
  assert.equal(validate([{pane:'core',col:0,row:0,w:2,h:2},{pane:'core',col:4,row:0,w:2,h:2}]),false);
  assert.equal(validate('x'),false);
  assert.equal(validate([null]),false);
  assert.equal(validate([]),true);
  assert.equal(validate([{pane:'terminal',col:0,row:0,w:12,h:6}]),true);
  assert.equal(validate([{pane:'extra',col:0,row:0,w:2,h:2}],new Set([...KNOWN_PANES,'extra'])),true);
});

// A three-pane fixture with core (the old Focus preset); presets keep core in Voice only.
const FIX=Object.freeze([{pane:'terminal',col:0,row:0,w:8,h:6},{pane:'core',col:8,row:0,w:4,h:3},{pane:'alerts',col:8,row:3,w:4,h:3}]);

await check('Jarvis (core) shows only in the Voice layout (owner 2026-11-20)',()=>{
  for(const [name,p] of Object.entries(PRESETS))assert.equal(panes(p).includes('core'),name==='voice',name);
  assert.equal(L.paneAllowed('core','voice'),true);
  for(const n of ['focus','ops','night'])assert.equal(L.paneAllowed('core',n),false,n);
  assert.equal(L.paneAllowed('terminal','focus'),true);
  const kept=L.forLayout(FIX,'focus');
  assert.deepEqual(panes(kept),['terminal','alerts'],'a saved layout loses core outside Voice');
  assert.ok(validate(kept));
  assert.deepEqual(panes(L.forLayout(FIX,'voice')),['core','alerts'],'Voice keeps core, loses terminal');
  assert.deepEqual(L.parse(JSON.stringify(FIX),'ops').map(e=>e.pane),['compose','alerts']);
  // Owner 2026-11-24: the tmux Terminal opens only in the Terminal tab; no chip elsewhere.
  for(const n of ['ops','voice','night'])assert.equal(L.paneAllowed('terminal',n),false,n);
  assert.deepEqual(L.trayOf(PRESETS.ops,['terminal','runs','core'],'ops'),[],'no terminal chip in Ops');
  assert.equal(L.PANE_HOME.terminal,'focus');
  assert.deepEqual(L.trayOf(PRESETS.focus,['terminal','core','alerts','runs'],'focus'),['runs'],'no core chip outside Voice');
  assert.deepEqual(L.trayOf(PRESETS.night,['core','runs'],'voice'),['core']);
  // Owner 2026-11-24: no Composer chip in any tray.
  for(const n of ['focus','ops','voice','night'])assert.equal(L.trayOf(PRESETS.focus,['compose','runs'],n).includes('compose'),false,n);
});

// Owner 2026-11-20: "Just having a missing pane like that a hole." Removing Jarvis must not leave a hole.
await check('a pane removed outside Voice leaves no hole: neighbours grow into it',()=>{
  const kept=L.forLayout(FIX,'focus');
  assert.deepEqual(kept.find(e=>e.pane==='alerts'),{pane:'alerts',col:8,row:0,w:4,h:6},'alerts grows up into the old core cell');
  assert.deepEqual(kept.find(e=>e.pane==='terminal'),FIX[0]);
  assert.equal(L.freeSlot(kept),null,'no empty cell left');
  assert.deepEqual(L.parse(JSON.stringify(FIX),'focus'),kept);
  const gap=[{pane:'terminal',col:0,row:0,w:6,h:6},{pane:'alerts',col:9,row:0,w:3,h:6}];
  const f=L.fill(gap);
  assert.ok(validate(f));
  assert.equal(L.freeSlot(f),null,'a column gap is filled too');
  assert.deepEqual(L.fill([]),[]);
});

await check('swap exchanges cells and keeps validity',()=>{
  const p=FIX,s=swap(p,'terminal','alerts');
  assert.ok(validate(s));
  assert.deepEqual(s.find(e=>e.pane==='alerts'),{...p.find(e=>e.pane==='terminal'),pane:'alerts'});
  assert.deepEqual(s.find(e=>e.pane==='terminal'),{...p.find(e=>e.pane==='alerts'),pane:'terminal'});
  assert.deepEqual(swap(s,'terminal','alerts'),swap(s,'alerts','terminal'),'swap is symmetric');
  assert.deepEqual(swap(swap(p,'terminal','alerts'),'terminal','alerts'),L.copy(p));
  const t=swap(p,'runs','core');
  assert.ok(validate(t));
  assert.deepEqual(panes(t),['terminal','runs','alerts'],'a tray pane takes the placed cell');
  assert.deepEqual(swap(p,'core','core'),L.copy(p));
  assert.deepEqual(swap(p,'runs','llm'),L.copy(p));
  assert.ok(Object.isFrozen(PRESETS.focus[0]),'presets are not mutated');
});

await check('toTray removes the pane and keeps validity',()=>{
  for(const p of Object.values(PRESETS))for(const id of panes(p)){
    const t=toTray(p,id);
    assert.ok(validate(t));assert.ok(!panes(t).includes(id));assert.equal(t.length,p.length-1);
  }
  assert.deepEqual(toTray(FIX,'runs'),L.copy(FIX));
});

await check('addPane (ctrl-click) splits the largest pane instead of replacing one',()=>{
  const {addPane}=L;
  const gap=toTray(FIX,'core');
  assert.deepEqual(addPane(gap,'runs').find(e=>e.pane==='runs'),{pane:'runs',col:8,row:0,w:4,h:3},'free slot first');
  const before=panes(PRESETS.focus);
  const a=addPane(PRESETS.focus,'runs');
  assert.ok(validate(a));
  for(const p of before)assert.ok(panes(a).includes(p),'kept '+p);
  assert.deepEqual(a.find(e=>e.pane==='terminal'),{pane:'terminal',col:0,row:0,w:8,h:6});
  assert.deepEqual(a.find(e=>e.pane==='runs'),{pane:'runs',col:8,row:2,w:4,h:2});
  const b=addPane([{pane:'terminal',col:0,row:0,w:12,h:2},{pane:'alerts',col:0,row:2,w:12,h:4}],'logs');
  assert.ok(validate(b));
  assert.deepEqual(b.find(e=>e.pane==='alerts'),{pane:'alerts',col:0,row:2,w:6,h:4});
  const c=addPane([{pane:'terminal',col:0,row:0,w:1,h:6}],'logs');
  assert.ok(panes(c).includes('logs')&&panes(c).includes('terminal'));
  assert.deepEqual(addPane(PRESETS.focus,'terminal'),L.copy(PRESETS.focus),'placed pane stays');
  assert.match(src,/chip\.addEventListener\('click',\(\)=>api\.show\(id,\{add:true\}\)\)/,'a click on a tray chip adds');
  assert.match(src,/apply\(\(add\?addPane:summon\)\(base,id\)\)/);
});

await check('nothing replaces the terminal',()=>{
  const only=[{pane:'terminal',col:0,row:0,w:12,h:6}];
  for(const l of [L.addPane(only,'runs'),summon(only,'runs'),swap(only,'runs','terminal'),swap(only,'terminal','runs')]){
    assert.ok(validate(l));
    assert.deepEqual(panes(l).sort(),['runs','terminal']);
  }
  const two=[{pane:'terminal',col:0,row:0,w:8,h:6},{pane:'alerts',col:8,row:0,w:4,h:6}];
  assert.deepEqual(L.addPane(two,'runs').find(e=>e.pane==='terminal'),two[0],'the other pane is split');
});

await check('summon fills the first free slot, else replaces the smallest pane',()=>{
  const gap=toTray(FIX,'core');
  assert.deepEqual(freeSlot(gap),{col:8,row:0,w:4,h:3});
  const s=summon(gap,'runs');
  assert.ok(validate(s));
  assert.deepEqual(s.find(e=>e.pane==='runs'),{pane:'runs',col:8,row:0,w:4,h:3});
  const full=summon(PRESETS.ops,'llm');
  assert.ok(validate(full));
  const smallest=PRESETS.ops.reduce((a,e)=>e.w*e.h<a.w*a.h?e:a);
  assert.deepEqual(full.find(e=>e.pane==='llm'),{...smallest,pane:'llm'});
  assert.ok(!panes(full).includes(smallest.pane));
  assert.deepEqual(summon(FIX,'core'),L.copy(FIX),'placed pane stays');
  assert.deepEqual(summon([],'core'),[{pane:'core',col:0,row:0,w:12,h:6}]);
  assert.deepEqual(freeSlot(PRESETS.night),null);
});

await check('maximise and restore keep validity and round-trip',()=>{
  for(const p of Object.values(PRESETS))for(const id of panes(p)){
    const m=maximise(p,id);
    assert.ok(validate(m));
    assert.deepEqual(m,[{pane:id,col:0,row:0,w:12,h:6}]);
    assert.ok(isMaximised(m));
    assert.deepEqual(restore(m),L.copy(p));
    assert.deepEqual(restore(maximise(m,'runs')),L.copy(p),'maximising again keeps the original');
    assert.deepEqual(restore(m,PRESETS.voice),L.copy(PRESETS.voice));
    assert.equal(serialize(m),serialize([{pane:id,col:0,row:0,w:12,h:6}]),'prev is not serialised');
  }
  assert.deepEqual(restore(PRESETS.focus),L.copy(PRESETS.focus));
});

await check('parse(serialize(x)) equals x',()=>{
  for(const [name,p] of Object.entries(PRESETS)){
    assert.deepEqual(parse(serialize(p),name),L.copy(p));
    const t=summon(toTray(p,panes(p)[0]),'llm');
    assert.deepEqual(parse(serialize(t),name),t);
  }
  assert.deepEqual(parse(serialize([]),'ops'),[]);
});

await check('corrupt storage returns the preset',()=>{
  for(const [name,p] of Object.entries(PRESETS)){
    for(const bad of [null,undefined,'','{','not json','{}','[1,2]','[null]','"x"',
      JSON.stringify([{pane:'ghost',col:0,row:0,w:2,h:2}]),
      JSON.stringify([{pane:'core',col:0,row:0,w:13,h:2}]),
      JSON.stringify([{pane:'core',col:0,row:0,w:4,h:2},{pane:'runs',col:2,row:0,w:4,h:2}])])
      assert.deepEqual(parse(bad,name),L.copy(p),name+' '+bad);
  }
  assert.deepEqual(parse('garbage','nope'),L.copy(PRESETS.focus));
});

await check('trayOf lists every pane not placed',()=>{
  const all=KNOWN_PANES.slice();
  for(const p of Object.values(PRESETS)){
    const t=trayOf(p,all),want=all.filter(id=>!L.NO_TRAY.includes(id)||panes(p).includes(id));
    assert.deepEqual(new Set([...t,...panes(p)]),new Set(want));
    for(const id of t)assert.ok(!panes(p).includes(id));
    assert.equal(t.length,want.length-p.length);
  }
  assert.deepEqual(trayOf(PRESETS.voice,['core','runs','runs','llm']),['runs','llm']);
  assert.deepEqual(trayOf([],['a','b']),['a','b']);
});

await check('a random walk of layout operations keeps every layout valid',()=>{
  let seed=7;const rnd=n=>{seed=(seed*1103515245+12345)%2147483648;return seed%n;};
  let x=L.copy(PRESETS.ops);
  for(let i=0;i<2000;i++){
    const a=KNOWN_PANES[rnd(KNOWN_PANES.length)],b=KNOWN_PANES[rnd(KNOWN_PANES.length)];
    switch(rnd(5)){
      case 0:x=swap(x,a,b);break;
      case 1:x=toTray(x,a);break;
      case 2:x=summon(x,a);break;
      case 3:x=restore(maximise(x,a));break;
      default:x=parse(serialize(x),'ops');
    }
    assert.ok(validate(x),'step '+i+': '+problems(x).join(', '));
    assert.equal(new Set(panes(x)).size,x.length);
  }
});

await check('gridArea maps 0-based cells to CSS grid lines',()=>{
  assert.equal(gridArea({col:0,row:0,w:8,h:6}),'1 / 1 / 7 / 9');
  assert.equal(gridArea({col:8,row:3,w:4,h:3}),'4 / 9 / 7 / 13');
});

await check('mount without a DOM returns null and does not throw',()=>{
  assert.equal(L.mount(undefined),null);
  assert.equal(L.mount({paneMode(){throw new Error('must not enter pane mode without a DOM');}}),null);
});

await check('panes are hidden by the .hidden class, never by their own hidden attribute',()=>{
  assert.match(css,/\.pane\.hidden[^{]*\{[^}]*display:\s*none\s*!important/);
  assert.match(css,/\.pane\[hidden\][^{]*\{[^}]*display:\s*none\s*!important/);
  assert.doesNotMatch(src,/\.pane\.hidden\s*=/);
  assert.doesNotMatch(src,/pane\.hidden\s*=/);
});

await check('losing divider capture restores terminal pointer input and cancels pending resize',()=>{
  // Execute the actual drag cleanup and event wiring with minimal browser stand-ins.
  const block=src.slice(src.indexOf('  const endDrag=ev=>{'),src.indexOf("  splits.addEventListener('dblclick'"));
  const handlers=new Map(),windowHandlers=new Map(),classes=new Set(['mc-resizing','mc-resizing-col']);
  let saves=0,fits=0,events=0,cancelled=[];
  const run=new Function('splits','win','doc','saveTracks','scheduleFit','dispatch',
    'let dragging={id:7,raf:42};\n'+block+'\nreturn {endDrag,active:()=>dragging};');
  const state=run({addEventListener:(name,fn)=>handlers.set(name,fn)},
    {addEventListener:(name,fn)=>windowHandlers.set(name,fn),cancelAnimationFrame:id=>cancelled.push(id)},
    {body:{classList:{remove:(...names)=>names.forEach(name=>classes.delete(name))}}},
    ()=>saves++,()=>fits++,()=>events++);
  handlers.get('lostpointercapture')({pointerId:8});
  assert.ok(state.active(),'unrelated pointer leaves drag active');
  handlers.get('lostpointercapture')({pointerId:7});
  assert.equal(state.active(),null);
  assert.equal(classes.size,0,'no mc-resizing class left to disable pane pointer events');
  assert.deepEqual(cancelled,[42]);
  windowHandlers.get('blur')({type:'blur'});
  handlers.get('pointerup')({pointerId:7});
  assert.deepEqual([saves,fits,events],[1,1,1],'duplicate end events are harmless');
  assert.match(src,/function apply\(next[^\n]*\{\s*endDrag\(\)/,'layout mutations end capture before removing handles');
  assert.match(src,/setLayout\(n\)\{[^]*?endDrag\(\);[^]*?name=n/,'save old tab before switching');
});

await check('mount targets #ws, #tray and #layouts with no legacy wrappers or row/side lookups',()=>{
  assert.match(src,/getElementById\(\s*['"]ws['"]\s*\)/);
  assert.match(src,/getElementById\(\s*['"]tray['"]\s*\)/);
  assert.match(src,/getElementById\(\s*['"]layouts['"]\s*\)/);
  assert.match(src,/button\[data-l\]/);
  assert.match(src,/classList\.toggle\(\s*['"]on['"]/);
  assert.match(src,/\.pill/);
  assert.doesNotMatch(src,/getElementById\(\s*['"](row|side)['"]\s*\)/);
  assert.doesNotMatch(src,/(querySelector(All)?|closest)\(\s*['"`][^'"`]*#(row|side)(?![\w-])/);
  for(const id of ['mc-workspace','mc-tray','mc-presets','mc-stash']){
    assert.doesNotMatch(src,new RegExp(id),id+' removed from mc_layout.js');
    assert.doesNotMatch(css,new RegExp(id),id+' removed from mc_layout.css');
  }
  // Fresh state and titles stay on feed.button.classList 'fresh' and r.title (no new host fields or fresh event).
  assert.match(src,/feed\.button\.classList\.contains\(\s*['"]fresh['"]\s*\)/);
  assert.doesNotMatch(src,/feed\.fresh\b/);
  assert.doesNotMatch(src,/feed\.label\b/);
  assert.doesNotMatch(src,/action\s*===\s*['"]fresh['"]/);
});

await check('CSS has .pane rules on mockup tokens only, no hex colour and no legacy variables',()=>{
  assert.match(css,/\.pane\b/);
  assert.match(css,/#ws\b/);
  assert.match(css,/#tray\s+\.chip\b/);
  assert.doesNotMatch(css,/#[0-9a-fA-F]{3,8}\b/,'no hex colour');
  assert.doesNotMatch(css,/--(c-[0-9a-f]|bg-|mc-glass-|mc-radius|mc-dur|mc-ease|mc-glow|border-|font-ui|ok\b|warn\b|fg\b)/,'no legacy CSS tokens');
  assert.match(css,/prefers-reduced-motion:\s*reduce/);
});

// Owner 2026-11-20: "We need to be able to make the console and alerts windows wider so panes need to be resizable and smart."
await check('lines lists the inner grid lines where a pane edge sits',()=>{
  const V=L.PRESETS.voice;
  assert.deepEqual(L.lines(V,'col'),[8]);
  assert.deepEqual(L.lines(V,'row'),[4]);
  assert.deepEqual(L.lines(L.PRESETS.ops,'col'),[6,9]);
  assert.deepEqual(L.lines([],'col'),[]);
});

await check('moveLine moves one divider and keeps the other dividers where they were',()=>{
  const t=L.defaultTracks(12);
  // Voice: drag the Jarvis | Terminal divider from 8/12 to 6/12 of the width.
  const a=L.moveLine(t,8,0.5,[8],0);
  const sum=x=>x.reduce((p,q)=>p+q,0);
  assert.ok(Math.abs(sum(a.slice(0,8))/sum(a)-0.5)<1e-9);
  assert.ok(Math.abs(sum(a)-12)<1e-9,'total weight stays the same');
  // Ops: moving line 6 leaves line 9 at 9/12.
  const b=L.moveLine(t,6,0.25,[6,9],0);
  assert.ok(Math.abs(sum(b.slice(0,9))/sum(b)-0.75)<1e-9);
  assert.ok(Math.abs(sum(b.slice(0,6))/sum(b)-0.25)<1e-9);
  assert.deepEqual(t,L.defaultTracks(12),'input untouched');
});

await check('moveLine keeps every pane at least the minimum share wide',()=>{
  const t=L.defaultTracks(12),sum=x=>x.reduce((p,q)=>p+q,0);
  const a=L.moveLine(t,8,0.99,[8],0.1);
  assert.ok(Math.abs(sum(a.slice(0,8))/sum(a)-0.9)<1e-9);
  const b=L.moveLine(t,6,0.7,[6,9],0.1);  // squeezed against line 9 (0.75)
  assert.ok(Math.abs(sum(b.slice(0,6))/sum(b)-0.65)<1e-9);
  assert.ok(a.every(x=>x>0)&&b.every(x=>x>0));
});

await check('track sizes round-trip through storage and reject junk',()=>{
  const s={cols:L.moveLine(L.defaultTracks(12),8,0.4,[8],0),rows:L.defaultTracks(6)};
  assert.deepEqual(L.parseTracks(L.serializeTracks(s)),s);
  for(const bad of [null,'','{',JSON.stringify({cols:[1],rows:L.defaultTracks(6)}),
    JSON.stringify({cols:L.defaultTracks(12).map(()=>-1),rows:L.defaultTracks(6)})])
    assert.deepEqual(L.parseTracks(bad),{cols:L.defaultTracks(12),rows:L.defaultTracks(6)});
});

await check('template turns track weights into CSS grid tracks',()=>{
  assert.equal(L.template([1,2]),'minmax(0, 1fr) minmax(0, 2fr)');
  assert.equal(L.template([1,2,3],2),'minmax(0, 1fr) minmax(0, 2fr) minmax(0, 0fr)');
  assert.equal(L.usedRows([{pane:'a',col:0,row:0,w:6,h:4},{pane:'b',col:6,row:2,w:6,h:2}]),4);
  assert.equal(L.usedRows([]),6);
  assert.equal(L.usedRows(L.PRESETS.ops),6);
});

await check('jobqueue is a known pane, titled Queue',()=>{
  assert.equal(KNOWN_PANES.includes('jobqueue'),true);
  assert.equal(L.TITLES['jobqueue'],'Queue');
  assert.equal(L.migrateQueue,undefined,'no migration drops its cells');
});

await check('saved layout keeps its jobqueue cell after load and save',()=>{
  const saved=[{pane:'compose',col:0,row:0,w:6,h:4},{pane:'runs',col:6,row:0,w:6,h:2},{pane:'jobqueue',col:6,row:2,w:6,h:2},{pane:'alerts',col:0,row:4,w:12,h:2}];
  for(const name of ['ops','focus','night']){
    const got=parse(JSON.stringify(saved),name);
    assert.deepEqual(got.find(e=>e.pane==='jobqueue'),{pane:'jobqueue',col:6,row:2,w:6,h:2},name+' keeps the jobqueue cell');
  }
  const got=parse(JSON.stringify(saved),'ops');
  assert.deepEqual(got,saved);
  assert.deepEqual(parse(L.serialize(got),'ops'),saved,'unchanged after save and reload');
  // A layout that is only the queue pane loads as saved, not as the fallback preset.
  const cell={pane:'jobqueue',col:0,row:0,w:12,h:6};
  assert.deepEqual(parse(JSON.stringify([cell]),'ops'),[cell]);
  assert.deepEqual(parse(JSON.stringify([cell]),'focus'),[cell]);
  assert.ok(validate([cell]));
  // Adding the queue pane keeps the terminal pane.
  const added=L.addPane(L.copy(PRESETS.focus),'jobqueue');
  assert.ok(added.some(e=>e.pane==='jobqueue'),'jobqueue added');
  assert.ok(added.some(e=>e.pane==='terminal'),'terminal kept');
  assert.ok(validate(added),problems(added).join(', '));
});

await check('branches pane: known, titled, in Focus with no hole; other presets unchanged',()=>{
  assert.ok(KNOWN_PANES.includes('branches'));
  assert.equal(L.TITLES.branches,'Branches');
  assert.ok(validate(PRESETS.focus),problems(PRESETS.focus).join(', '));
  assert.equal(area(PRESETS.focus),COLS*ROWS,'focus has no hole');
  assert.deepEqual(L.copy(PRESETS.focus),[{pane:'terminal',col:0,row:0,w:8,h:6},{pane:'alerts',col:8,row:0,w:4,h:4},{pane:'branches',col:8,row:4,w:4,h:2}]);
  assert.deepEqual(L.copy(PRESETS.ops),[{pane:'compose',col:0,row:0,w:6,h:4},{pane:'codexqueue',col:6,row:0,w:3,h:2},{pane:'agenttree',col:9,row:0,w:3,h:2},{pane:'runs',col:6,row:2,w:3,h:2},{pane:'scout',col:9,row:2,w:3,h:2},{pane:'alerts',col:0,row:4,w:12,h:2}]);
  assert.deepEqual(L.copy(PRESETS.voice),[{pane:'core',col:0,row:0,w:8,h:6},{pane:'compose',col:8,row:0,w:4,h:4},{pane:'alerts',col:8,row:4,w:4,h:2}]);
  assert.deepEqual(L.copy(PRESETS.night),[{pane:'runs',col:0,row:0,w:6,h:3},{pane:'logs',col:6,row:0,w:6,h:3},{pane:'alerts',col:0,row:3,w:4,h:3},{pane:'cptimeline',col:4,row:3,w:4,h:3},{pane:'agenttree',col:8,row:3,w:4,h:3}]);
});

await check('migrateBranches inserts branches below a tall alerts pane once, else leaves the layout',()=>{
  const {migrateBranches}=L;
  const old=[{pane:'terminal',col:0,row:0,w:8,h:6},{pane:'alerts',col:8,row:0,w:4,h:6}];
  const m=migrateBranches(old);
  assert.deepEqual(m,[{pane:'terminal',col:0,row:0,w:8,h:6},{pane:'alerts',col:8,row:0,w:4,h:4},{pane:'branches',col:8,row:4,w:4,h:2}]);
  assert.ok(validate(m));
  assert.equal(old[1].h,6,'input not mutated');
  assert.deepEqual(migrateBranches(PRESETS.focus),L.copy(PRESETS.focus),'already has branches');
  const noAlerts=[{pane:'terminal',col:0,row:0,w:8,h:6},{pane:'runs',col:8,row:0,w:4,h:6}];
  assert.deepEqual(migrateBranches(noAlerts),noAlerts,'no alerts');
  const short=[{pane:'terminal',col:0,row:0,w:12,h:4},{pane:'alerts',col:0,row:4,w:12,h:2}];
  assert.deepEqual(migrateBranches(short),short,'alerts too short');
  assert.equal(L.MIGRATED_BRANCHES,'mc.layout.migrated.branches');
});

await check('modelChips: live roles only, short ids, fallback flagged, age in the title',async()=>{
  const L=await load();
  assert.equal(L.shortModel('claude-haiku-5-5-20261001'),'haiku-5-5');
  assert.equal(L.shortModel('claude-opus-5-5'),'opus-5-5');
  const c=L.modelChips([
    {role:'main',live:'claude-fable-5-2',configured:'opus',at:null,fallback:true},
    {role:'planner',live:null,configured:'fable',at:null,fallback:false},
    {role:'worker',live:'claude-opus-5-5',configured:'opus',at:1000,fallback:false}],1000+600);
  assert.deepEqual(c.map(x=>x.text),['main fable-5-2','worker opus-5-5']);
  assert.deepEqual(c.map(x=>x.fallback),[true,false]);
  assert.match(c[0].title,/FALLBACK/);assert.match(c[0].title,/configured opus/);
  assert.match(c[1].title,/last reply 10 min ago/);
  assert.deepEqual(L.modelChips(undefined),[]);
  const w=L.modelChips([
    {role:'worker',live:'sonnet',configured:'route',at:null,fallback:false,via:'route'},
    {role:'worker',live:'claude-opus-5-5',configured:'opus',at:null,fallback:true,via:'claude'}]);
  assert.deepEqual(w.map(x=>x.text),['worker sonnet','worker fallback (opus-5-5)']);
  const now=1e6, old=L.modelChips([{role:'worker',live:'claude-opus-5-5',configured:'opus',at:now-3*3600,fallback:true,via:'claude'}],now);
  assert.deepEqual([old[0].text,old[0].fallback],['worker idle',false]);
  assert.ok(old[0].title.includes('3 h ago'));
  const fresh=L.modelChips([{role:'worker',live:'claude-opus-5-5',configured:'opus',at:now-1*3600,fallback:true,via:'claude'}],now);
  assert.deepEqual([fresh[0].text,fresh[0].fallback],['worker fallback (opus-5-5)',true]);
  assert.match(w[0].title,/via \.\/hx route run$/);assert.doesNotMatch(w[1].title,/route run/);
  assert.match(w[1].title,/FALLBACK/);
  const e=L.modelChips([
    {role:'main',live:'claude-opus-5-5',configured:'opus',at:null,fallback:false,effort:'medium'},
    {role:'tester',live:'claude-haiku-5-5',configured:'haiku',at:null,fallback:false,effort:null},
    {role:'worker',live:'neon',configured:'route',at:null,fallback:false,via:'route',effort:'high'},
    {role:'worker',live:'claude-opus-5-5',configured:'opus',at:null,fallback:true,via:'claude',effort:'medium'}]);
  assert.deepEqual(e.map(x=>x.text),['main opus-5-5 medium','tester haiku-5-5','worker neon high','worker fallback (opus-5-5 medium)']);
  assert.match(e[0].title,/^main: claude-opus-5-5 medium,/);
});



await check('custom Ops/Voice layout gets Composer in the Terminal cell once',()=>{
  const custom=L.copy(PRESETS.ops).map(p=>p.pane==='compose'?{...p,pane:'terminal',w:p.w}:p).filter(p=>p.pane!=='scout');
  const m=L.migrateCompose(custom);
  assert.ok(validate(m));
  assert.ok(m.some(p=>p.pane==='compose')&&!m.some(p=>p.pane==='terminal'));
  assert.deepEqual(m.find(p=>p.pane==='compose'),{...custom.find(p=>p.pane==='terminal'),pane:'compose'});
  assert.equal(L.migrateCompose(m),m);
  const both=[...L.copy(PRESETS.voice)];assert.equal(L.migrateCompose(both),both);
  assert.match(src,/save\(MIGRATED_COMPOSE\+n,'1'\)/);
});
await check('scout Ops migration is valid and idempotent',()=>{
  assert.ok(KNOWN_PANES.includes('scout'));
  assert.equal(L.TITLES.scout,'Proposer');
  const old=L.copy(PRESETS.ops).filter(p=>p.pane!=='scout');old.find(p=>p.pane==='runs').w=6;
  const migrated=L.migrateScout(old);
  assert.ok(validate(migrated));assert.deepEqual([...migrated].sort((a,b)=>a.pane.localeCompare(b.pane)),L.copy(PRESETS.ops).sort((a,b)=>a.pane.localeCompare(b.pane)));
  assert.deepEqual(L.migrateScout(migrated),migrated);
  assert.equal(L.MIGRATED_SCOUT,'mc.layout.migrated.scout');
  assert.match(src,/n==='ops'&&!load\(MIGRATED_SCOUT\)/);
  assert.match(src,/save\(MIGRATED_SCOUT,'1'\)/);
});

await check('composer presets and saved layout migration',()=>{
  assert.ok(L.PRESETS.focus.some(e=>e.pane==='terminal'));
  for(const name of ['ops','voice']){
    assert.ok(L.PRESETS[name].some(e=>e.pane==='compose'));
    const old=L.copy(L.PRESETS[name]).map(e=>({...e,pane:e.pane==='compose'?'terminal':e.pane}));
    assert.deepEqual(L.parse(JSON.stringify(old),name),L.copy(L.PRESETS[name]));
  }
  const custom=[{pane:'terminal',col:1,row:1,w:2,h:2}];
  assert.deepEqual(L.parse(JSON.stringify(custom),'ops'),[{...custom[0],pane:'compose'}],'custom layout: Composer takes the Terminal cell (owner 2026-11-24)');
});

await check('Images canonicalizes to Review, preferring Review geometry and preserving absence',()=>{
  const image={pane:'images',col:0,row:0,w:6,h:6};
  const review={pane:'review',col:6,row:0,w:6,h:6};
  for(const [input,expected] of [
    [[image],[{...image,pane:'review'}]], [[review],[review]],
    [[image,review,{...review,col:0}],[review]],
    [[image,{...image,col:6}],[{...image,pane:'review'}]], [[],[]],
    [[{...image,pane:'terminal'}],[{...image,pane:'terminal'}]],
  ]){
    const migrated=L.migrateReview(input);
    assert.deepEqual(migrated,expected);
    assert.deepEqual(L.migrateReview(migrated),expected);
    assert.deepEqual(L.parse(JSON.stringify(input)),L.parse(JSON.stringify(expected)));
  }
  assert.ok(!L.trayOf(L.parse(JSON.stringify([image])),L.KNOWN_PANES).includes('review'));
  assert.ok(L.trayOf(L.parse('[]'),L.KNOWN_PANES).includes('review'),'hidden remains hidden');
  assert.equal(L.KNOWN_PANES.filter(p=>p==='review').length,1);
  assert.ok(!L.KNOWN_PANES.includes('images'));
});

await check('stored Review migration writes once and canonical or absent layouts never rewrite',()=>{
  // Exercise the actual load-time migration block with an instrumented storage writer.
  const block=src.slice(src.indexOf('    try{\n      const saved=JSON.parse(text);'),src.indexOf("    if(text&&['ops','voice'].includes(n))"));
  const run=new Function('text','n','lay','known','save','STORAGE_PREFIX','serialize','migrateReview','validate',block);
  for(const input of [
    [{pane:'images',col:0,row:0,w:12,h:6}],
    [{pane:'review',col:0,row:0,w:12,h:6}],
    [{pane:'images',col:0,row:0,w:6,h:6},{pane:'review',col:6,row:0,w:6,h:6}], [],
  ]){
    let text=JSON.stringify(input),writes=0;
    const load=()=>run(text,'focus',L.parse(text),()=>L.KNOWN_PANES,(_k,v)=>{writes++;text=v;},L.STORAGE_PREFIX,L.serialize,L.migrateReview,L.validate);
    load();assert.equal(writes,input.some(e=>e.pane==='images')?1:0);
    const first=text,count=writes;load();assert.equal(text,first);assert.equal(writes,count);
  }
});

const cc=(pane,col,row,w,h)=>({pane,col,row,w,h});
const rect=e=>[e.col,e.row,e.w,e.h];

await check('collapseEmpty merges an empty alerts cell into the terminal',()=>{
  const r=L.collapseEmpty([cc('terminal',0,0,8,4),cc('alerts',8,0,4,4)],new Set(['alerts']));
  assert.deepEqual(r.cells,[cc('terminal',0,0,12,4)]);
  assert.deepEqual(r.strip,['alerts']);
});

await check('collapseEmpty on the ops preset with scout empty grows runs',()=>{
  const r=L.collapseEmpty(PRESETS.ops,new Set(['scout']));
  assert.deepEqual(r.strip,['scout']);
  assert.deepEqual(r.cells.map(e=>e.pane),PRESETS.ops.filter(e=>e.pane!=='scout').map(e=>e.pane));
  for(const e of r.cells){
    const o=PRESETS.ops.find(x=>x.pane===e.pane);
    assert.deepEqual(rect(e),e.pane==='runs'?[6,2,6,2]:rect(o),e.pane);
  }
  assert.deepEqual(rect(PRESETS.ops.find(e=>e.pane==='runs')),[6,2,3,2]);
});

await check('collapseEmpty keeps a non-empty alerts cell',()=>{
  const input=[cc('terminal',0,0,8,4),cc('alerts',8,0,4,4)];
  const r=L.collapseEmpty(input,new Set());
  assert.deepEqual(r.cells,input);
  assert.deepEqual(r.strip,[]);
  assert.deepEqual(L.collapseEmpty(input,new Set(['logs'])).strip,[]);
});

await check('collapseEmpty drops a removed cell with no full-edge neighbour',()=>{
  const input=[cc('terminal',0,0,6,4),cc('alerts',6,0,3,2),cc('logs',9,2,3,4)];
  const r=L.collapseEmpty(input,['alerts']);
  assert.deepEqual(r.cells,[cc('terminal',0,0,6,4),cc('logs',9,2,3,4)]);
  assert.deepEqual(r.strip,['alerts']);
});

await check('collapseEmpty never mutates its input and returns new objects',()=>{
  const input=[cc('terminal',0,0,8,4),cc('alerts',8,0,4,4),cc('runs',0,4,12,2)];
  const snap=JSON.parse(JSON.stringify(input));
  const r=L.collapseEmpty(input,new Set(['alerts']));
  assert.deepEqual(input,snap);
  for(const e of r.cells)assert.ok(!input.includes(e),'new object for '+e.pane);
  const r2=L.collapseEmpty(input,new Set());
  for(const e of r2.cells)assert.ok(!input.includes(e),'new object for '+e.pane);
  assert.deepEqual(input,snap);
});

await check('collapseEmpty ignores panes other than alerts and scout',()=>{
  const input=[cc('terminal',0,0,8,4),cc('runs',8,0,4,4)];
  const r=L.collapseEmpty(input,new Set(['runs']));
  assert.deepEqual(r.cells,input);
  assert.deepEqual(r.strip,[]);
});

await check('collapseEmpty prefers the terminal neighbour over a larger one',()=>{
  const input=[cc('runs',0,0,6,4),cc('alerts',6,0,3,4),cc('terminal',9,0,3,4)];
  const r=L.collapseEmpty(input,new Set(['alerts']));
  assert.deepEqual(r.strip,['alerts']);
  assert.deepEqual(r.cells,[cc('runs',0,0,6,4),cc('terminal',6,0,6,4)]);
});

await check('Panes popover: #panes-btn toggles #tray.open, Reset preset restores the tab preset, chips keep ctrl-click add',()=>{
  assert.match(src,/panes-btn/);
  assert.match(src,/aria-expanded/);
  assert.match(src,/classList\.toggle\('open'/);
  assert.match(src,/resetLayout\(\)\{maxId=null;apply\(preset\(name\)\)/);
  assert.match(src,/tray-reset/);
  assert.match(css,/#tray\.open/);
});

// L is ./mc_layout.js, imported by load() above.
const {tokenStats}=L;
await check('tokenStats normal values',()=>{
  const r=tokenStats({lifetime:1234567890,week:49000000,week_new:9000000,week_cached:40000000,share_pct:23.4,complete:true});
  assert.equal(r.text,'lifetime 1.2B · week 49M · 23% of all');
  for(const s of ['1,234,567,890','49,000,000','9,000,000','40,000,000','Claude tokens only'])assert.ok(r.title.includes(s),s+' in '+r.title);
  // '9,000,000' is also a substring of '49,000,000': pin the new count on its own.
  assert.match(r.title,/(^|[^\d,])9,000,000/);
  assert.equal(tokenStats({lifetime:999950}).text,'lifetime 1M');
});

await check('tokenStats small share',()=>{
  assert.ok(tokenStats({lifetime:1500,week:1000,share_pct:0.4}).text.endsWith(' · <1% of all'));
  assert.ok(tokenStats({lifetime:1500,week:1000,share_pct:0}).text.endsWith(' · 0% of all'));
});

await check('tokenStats missing parts',()=>{
  assert.equal(tokenStats({lifetime:1500,week:null}).text,'lifetime 1.5K');
  assert.equal(tokenStats({lifetime:999,week:2000000}).text,'lifetime 999 · week 2M');
  assert.equal(tokenStats({share_pct:50}),null);
});

await check('tokenStats incomplete',()=>{
  const base={lifetime:1500,week:1000,share_pct:5};
  assert.ok(tokenStats({...base,complete:false}).text.endsWith(' · counting…'));
  assert.ok(!tokenStats({...base,complete:true}).text.includes('counting'));
  assert.ok(!tokenStats(base).text.includes('counting'));
});

await check('tokenStats null input',()=>{
  for(const v of [null,undefined,'x',5,{}])assert.equal(tokenStats(v),null);
});

if(failed){console.log(failed+' mc_layout test(s) failed');process.exit(1);}
console.log('all mc_layout tests passed');
