import assert from 'node:assert/strict';
import {readFile,readdir} from 'node:fs/promises';

// Load module source through data: URLs in plain Node (no DOM). This fails if the
// module touches window or document at top level or has a static import.
const here=new URL('./',import.meta.url);
const src=async name=>readFile(new URL(name,here),'utf8');
const load=async name=>import('data:text/javascript;base64,'+Buffer.from(await src(name)).toString('base64'));

let failed=0,ran=0;
async function check(name,fn){
  ran++;
  try{await fn();console.log('PASS '+name);}
  catch(e){failed++;console.log('FAIL '+name);console.log(e&&e.stack||e);}
}
process.on('unhandledRejection',e=>{failed++;console.log('FAIL unhandled rejection');console.log(e&&e.stack||e);});
const finish=()=>{console.log(failed?`fails=${failed}`:'fails=0');process.exit(failed?1:0);};

let bd,fx;
await check('mc_backdrop.js imports through a data: URL without a DOM',async()=>{
  assert.equal(typeof globalThis.document,'undefined');
  assert.equal(typeof globalThis.window,'undefined');
  bd=await load('mc_backdrop.js');
  for(const k of ['activityLevel','nebulaUniforms','parseColor','tokenPalette','mount'])
    assert.equal(typeof bd[k],'function',k);
});
if(!bd){console.log('cannot continue without the module');failed++;finish();}

await check('mount without a DOM returns null and does not throw',()=>{
  assert.equal(bd.mount({}),null);
  assert.equal(bd.mount(undefined),null);
});

await check('parseColor and tokenPalette derive blue/violet calm and red spend-guard palettes from tokens',()=>{
  const {parseColor,tokenPalette}=bd;
  assert.deepEqual(parseColor('#000'),[0,0,0]);
  assert.deepEqual(parseColor('#fff'),[1,1,1]);
  assert.deepEqual(parseColor('#ff0000'),[1,0,0]);
  assert.deepEqual(parseColor('rgb(0, 255, 0)'),[0,1,0]);
  assert.deepEqual(parseColor('rgba(0, 0, 255, 0.5)'),[0,0,1]);
  assert.equal(parseColor('not-a-color'),null);

  const def=tokenPalette();
  assert.ok(def.calm.c1[2]>def.calm.c1[0],'calm color1 is blue/cyan dominant');
  assert.ok(def.calm.c2[2]>def.calm.c2[1],'calm color2 is violet');
  for(const k of ['c1','c2','bg']){
    const [r,g,b]=def.guard[k];
    assert.ok(r>g&&r>b,`guard.${k} is red-dominant`);
  }
  const custom=tokenPalette({cyan:'#00ff88',violet:'#4422cc',bg:'#020408',red:'#ee1122'});
  assert.ok(custom.calm.c1[1]>custom.calm.c1[0],'custom cyan token flows into calm.c1');
  assert.notDeepEqual(custom.calm.c1,def.calm.c1,'palette reflects supplied tokens');
});

await check('activityLevel is in [0,1], rises with events and decays to under 0.01',()=>{
  const {activityLevel}=bd;
  assert.equal(activityLevel([],1000,4000),0);
  assert.equal(activityLevel(null,1000,4000),0);
  const one=activityLevel([1000],1000,4000);
  const many=activityLevel(Array(20).fill(1000),1000,4000);
  assert.ok(one>0&&one<=1,String(one));
  assert.ok(many>one&&many<=1,String(many));
  let prev=many;
  for(const dt of [1000,4000,10000,30000]){
    const v=activityLevel(Array(20).fill(1000),1000+dt,4000);
    assert.ok(v<prev,`decreasing at ${dt}`);prev=v;
  }
  assert.ok(activityLevel(Array(20).fill(1000),1000+60000,4000)<0.01);
  assert.ok(activityLevel([{t:0,w:3}],120000,4000)<0.01);
  assert.ok(activityLevel([5000],1000,4000)<=1,'future events clamp to age 0');
});

await check('nebulaUniforms: guardTripped gives red-dominant uniforms, calm gives blue/violet',()=>{
  const {nebulaUniforms}=bd;
  const red=nebulaUniforms({activity:0.5,guardTripped:true,t:3});
  for(const k of ['color1','color2','bg']){
    const [r,g,b]=red[k];
    assert.ok(r>g&&r>b,`${k} red-dominant: ${red[k]}`);
  }
  const calm=nebulaUniforms({activity:0.5,guardTripped:false,t:3});
  const [r,g,b]=calm.color1;
  assert.ok(!(r>g&&r>b)&&b>r,'calm palette is blue/violet, not red');
  assert.equal(calm.time,3);
  assert.ok(nebulaUniforms({activity:1}).intensity>nebulaUniforms({activity:0}).intensity,'activity brightens');
  for(const u of [red,calm,nebulaUniforms({activity:9}),nebulaUniforms()]){
    assert.ok(u.activity>=0&&u.activity<=1);
    assert.ok(u.intensity>=0&&u.intensity<=1);
  }
});

await check('mc_backdrop.js uses no Three.js, no static import, no requestAnimationFrame and reads tokens',async()=>{
  const s=await src('mc_backdrop.js');
  assert.ok(!/^\s*import\s/m.test(s),'no static import');
  assert.ok(!/three/i.test(s.replace(/fullscreen triangle/gi,'')),'no Three.js');
  assert.ok(!s.includes('requestAnimationFrame'),'frames come from HX.fx.ticker only');
  assert.ok(s.includes('webglcontextlost'),'context loss handled');
  for(const tok of ['--bg','--cyan','--violet','--red'])assert.ok(s.includes(tok),'reads '+tok);
  assert.ok(s.includes("'alert'"),'toggles body.alert on spend guard');
});

await check('audit: requestAnimationFrame in mc_*.js (report; only mc_backdrop.js is asserted here)',async()=>{
  const files=(await readdir(here)).filter(f=>/^mc_.*\.js$/.test(f)).sort();
  const hits=[];
  for(const f of files)if((await src(f)).includes('requestAnimationFrame'))hits.push(f);
  const extra=hits.filter(f=>f!=='mc_fx.js'&&f!=='mc_backdrop.js');
  console.log('  requestAnimationFrame in: '+(hits.join(', ')||'none'));
  if(extra.length)console.log('  WARN outside mc_fx.js: '+extra.join(', ')+' (owned by another slice)');
  assert.ok(!hits.includes('mc_backdrop.js'));
});

await check('mc_backdrop.css: canvas behind and inert, reduced motion, mockup tokens only, no hex or legacy vars',async()=>{
  const css=await src('mc_backdrop.css');
  const plain=css.replace(/\/\*[\s\S]*?\*\//g,'');
  assert.doesNotMatch(plain,/#[0-9a-fA-F]{3,8}\b/,'no hex colour in mc_backdrop.css');
  assert.doesNotMatch(plain,/rgba?\s*\(/i,'no raw rgb/rgba in mc_backdrop.css');
  assert.doesNotMatch(plain,/--(c-[0-9a-f]|bg-|mc-glass-|font-mono)/,'no legacy CSS variables');
  for(const legacy of ['#mc-workspace','.mc-pane','.mc-toast','#boot'])assert.ok(!plain.includes(legacy),'no legacy '+legacy);
  const block=sel=>{const i=plain.indexOf(sel+' {');assert.ok(i>=0,sel);return plain.slice(i,plain.indexOf('}',i));};
  const neb=block('#mc-nebula');
  assert.ok(/pointer-events:\s*none/.test(neb));
  assert.ok(/z-index:\s*-1/.test(neb));
  assert.ok(/position:\s*fixed/.test(neb));
  assert.ok(plain.includes('prefers-reduced-motion: reduce'));
  assert.ok(plain.includes('var(--cyan)')&&plain.includes('var(--violet)')&&plain.includes('var(--red)')&&plain.includes('var(--bg)'));
});

await check('mount with a stub DOM: canvas falls back without WebGL, tracks activity and red spend-guard state',async()=>{
  fx=await load('mc_fx.js');
  const el=tag=>{
    const cls=new Set();
    return {tagName:tag,id:'',className:'',style:{},children:[],textContent:'',isConnected:true,
      classList:{add:c=>cls.add(c),remove:c=>cls.delete(c),contains:c=>cls.has(c),
        toggle:(c,on)=>{on=on===undefined?!cls.has(c):!!on;if(on)cls.add(c);else cls.delete(c);return on;}},
      setAttribute(){},addEventListener(){},getContext:()=>null,
      remove(){this.removed=true;},appendChild(c){this.children.push(c);return c;},insertBefore(c){this.children.unshift(c);return c;},firstChild:null};
  };
  const listeners={};
  const body=el('body');
  globalThis.document={body,documentElement:body,createElement:el,querySelector:()=>null,
    addEventListener:(t,f)=>{(listeners[t]||=[]).push(f);}};
  globalThis.window={
    innerWidth:1200,innerHeight:800,devicePixelRatio:1,
    matchMedia:()=>({matches:false}),
    getComputedStyle:()=>({getPropertyValue:k=>({'--bg':'#05070d','--cyan':'#5ee7ff','--violet':'#a07bff','--red':'#ff4d6a'})[k]||''}),
  };
  try{
    let clock=0,guard=null;
    const ticker=fx.createTicker({now:()=>clock,schedule:()=>0,cancel:()=>{},state:()=>({focused:true,visible:true,reduced:false})});
    const HX={fx:{ticker,reduced:()=>false},spendGuard:()=>guard};
    const api=bd.mount(HX);
    assert.ok(api&&api.canvas,'mounted');
    assert.equal(api.canvas.id,'mc-nebula');
    assert.ok(api.canvas.classList.contains('mc-nebula-fallback'),'no WebGL: CSS gradient fallback');
    assert.ok(body.classList.contains('mc-backdrop'));
    assert.equal(body.classList.contains('alert'),false);
    const fire=d=>(listeners['hx:frame']||[]).forEach(f=>f({detail:d}));
    fire({type:'output'});
    assert.ok(api.activity()>0,'output frame raises activity');
    guard='Daily spend cap';
    fire({type:'system'});
    assert.equal(body.classList.contains('alert'),true,'spend guard sets body.alert');
    assert.equal(body.classList.contains('mc-nebula-guard'),true,'spend guard sets body.mc-nebula-guard');
    guard=null;
    fire({type:'system'});
    assert.equal(body.classList.contains('alert'),false,'clearing spend guard clears body.alert');
    assert.equal(body.classList.contains('mc-nebula-guard'),false);
    const pal=api.palette();
    assert.ok(pal.calm.c1[2]>pal.calm.c1[0]);
    assert.ok(pal.guard.c1[0]>pal.guard.c1[2]);
    ticker.stop();
  }finally{
    delete globalThis.document;delete globalThis.window;
  }
});

finish();
