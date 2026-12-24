// Page shell and stylesheet (slice s2): index.html is the Mission Control mockup DOM plus the renderer hosts,
// console.css is the mockup stylesheet. Text checks only, no DOM: node web/shell_test.mjs
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
const html=await readFile(new URL('./index.html',import.meta.url),'utf8');
const css=await readFile(new URL('./console.css',import.meta.url),'utf8');
let fails=0;
function check(name,fn){try{fn();console.log('PASS '+name);}catch(e){fails++;console.log('FAIL '+name+': '+e.message);}}

const at=re=>{const m=re.exec(html);return m?m.index:-1;};
const ids=new Set([...html.matchAll(/\sid="([^"]+)"/g)].map(m=>m[1]));
// The element span from its opening tag to its matching close (same tag name, nesting counted).
function span(id){
  const open=new RegExp(`<([a-z0-9]+)[^>]*\\sid="${id}"[^>]*>`).exec(html);
  if(!open)return null;
  const tag=open[1],re=new RegExp(`<${tag}[\\s>]|</${tag}>`,'g');re.lastIndex=open.index+open[0].length;
  let depth=1,m;
  while((m=re.exec(html))){depth+=m[0].startsWith('</')?-1:1;if(!depth)return [open.index,m.index+m[0].length];}
  return null;
}
const inside=(id,outer)=>{const a=span(outer),i=at(new RegExp(`\\sid="${id}"`));return !!a&&i>a[0]&&i<a[1];};

check('frame order: header.glass, aside.sessions#sessions, section.ws#ws, footer.glass > #dock #tray #conn',()=>{
  const app=span('app');assert(app,'div#app missing');
  const order=[/<header class="glass"/,/<main>/,/<aside class="sessions" id="sessions"/,/<section class="ws" id="ws"/,/<\/main>/,
    /<footer class="glass"/,/\sid="dock"/,/\sid="tray"/,/\sid="conn"/,/<\/footer>/].map(at);
  for(const [i,p] of order.entries())assert(p>app[0]&&p<app[1],`part ${i} of the frame is missing or outside #app`);
  for(let i=1;i<order.length;i++)assert(order[i]>order[i-1],`frame part ${i} out of order`);
});
check('views: section.routeview#routeview inside <main> right after #ws; no #keyhints in the footer',()=>{
  assert(inside('routeview','app'),'#routeview missing or outside #app');
  const main=[at(/<main>/),at(/<\/main>/)],ws=span('ws'),rv=at(/<section class="routeview" id="routeview" hidden><\/section>/);
  assert(ws&&rv>ws[0]&&rv<main[1]&&rv>main[0],'#routeview is not inside <main> after #ws');
  assert(/<\/section>\s*<section class="routeview" id="routeview" hidden><\/section>\s*<\/main>/.test(html.slice(ws[0])),'#routeview does not follow #ws');
  assert(at(/<aside class="sessions" id="sessions"/)>main[0]&&at(/<aside class="sessions" id="sessions"/)<main[1],'#sessions left <main>');
  assert(!ids.has('keyhints')&&!/keyhints/.test(html),'#keyhints still in index.html');
});
check('header: orb, brand + ticker, layouts pill with 4 buttons, gauges, Alerts badge, Ctrl K',()=>{
  for(const id of ['orb','ticker','layouts','gauges','bell','bellN','kbtn'])assert(inside(id,'app')&&at(new RegExp(`\\sid="${id}"`))<at(/<main>/),`#${id} not in the header`);
  assert(/<div class="brand"><b>MC<\/b>/.test(html),'brand text');
  assert(/<div class="layouts" id="layouts"><div class="pill"><\/div>/.test(html),'layout pill');
  const ls=[...html.matchAll(/<button[^>]*data-l="([a-z]+)"[^>]*>([^<]*)</g)].map(m=>[m[1],m[2]]);
  assert.deepEqual(ls,[['focus','Terminal'],['ops','Ops'],['voice','Voice'],['night','Night watch']]);
  assert(/<span class="kbd bell" id="bell">Alerts<i id="bellN"[^>]*><\/i><\/span>/.test(html),'Alerts text with an empty count badge');
  assert(/<span class="kbd" id="kbtn">Ctrl K<\/span>/.test(html));
});
const HOSTS=['core','comfy','comfy-state','comfy-node','comfy-progress','comfy-step','comfy-prompt','comfy-image','logterm','alert-list','fleet','git','system','ai',
  'allow-bars','allow-guard','allow-asof','ld-body','banners'];
check('renderer hosts: #terminal in section.ws, the rest in hidden #hx-hosts',()=>{
  assert(inside('terminal','ws'),'#terminal is not inside section.ws');
  assert(/<div id="hx-hosts" hidden>/.test(html),'#hx-hosts is not a hidden div');
  for(const id of HOSTS){assert(ids.has(id),`host #${id} missing`);assert(inside(id,'hx-hosts'),`host #${id} not inside #hx-hosts`);}
  for(const id of ['boot','boot-msg','palette','palette-filter','palette-list','palette-target','help','settings','settings-font','settings-core-chromatic','settings-sections','settings-notify','settings-close'])
    assert(ids.has(id),`#${id} missing`);
});
const LEGACY=['tabs','menubar','toolrow','feeds','tabrow','tab-more','more-panel','tmuxbar','logs','logbar','log-toggle','logtabs','log-job','keys','status',
  'side','side-toggle','side-body','lastdecision','ld-bar','alert-badge','menustatus','row','runs','alerts'];
check('no legacy ids, no demo block, no fake data',()=>{
  for(const id of LEGACY)assert(!ids.has(id),`legacy #${id} still in index.html`);
  assert(!/Simulate/.test(html),'Simulate buttons');assert(!/class="demo"/.test(html),'demo block');
  assert(!/id="bellN"[^>]*>\s*\d/.test(html),'hard-coded alert count');
  for(const id of ['gauges','ticker','dock','tray','sessions','ws'])assert(new RegExp(`id="${id}"[^>]*>(<|$)`).test(html),`#${id} ships content`);
});
check('help lists the former key strip; settings says left column; same scripts',()=>{
  const help=html.slice(...span('help'));
  for(const k of ['Ctrl+C','Ctrl+V','Ctrl+Shift+F','Ctrl+K','Ctrl+,','Ctrl+=','Click','Ctrl+Shift+R','Ctrl+B'])assert(help.includes(k),`help has no ${k} row`);
  assert(/<legend>Left column sections<\/legend>/.test(html));
  for(const s of ['<link rel="stylesheet" href="vendor/xterm/xterm.css">','<link rel="stylesheet" href="console.css">','<script type="importmap">',
    '<script src="vendor/xterm/xterm.js"></script>','<script src="vendor/addon-webgl/addon-webgl.js"></script>','<script src="console.js"></script>','<script type="module" src="mc_boot.js"></script>'])
    assert(html.includes(s),'missing '+s);
});

const plain=css.replace(/\/\*[\s\S]*?\*\//g,'');
const TOKENS={'--bg':'var(--bg-0)','--ink':'var(--ink-primary)','--dim':'var(--ink-secondary)','--faint':'var(--ink-muted)','--glass':'var(--bg-2)','--glass-hi':'var(--bg-3)',
  '--edge':'var(--border-default)','--edge-hi':'var(--border-strong)','--cyan':'var(--accent)','--violet':'var(--accent-2)','--pink':'#ec4899','--lime':'var(--ok)',
  '--amber':'var(--warn)','--red':'var(--crit)','--accent':'#38bdf8','--accent2':'var(--accent-2)','--r':'var(--r-md)','--spring':'var(--ease-snappy)',
  '--ease':'cubic-bezier(0.22, 1, 0.36, 1)','--mono':'"JetBrains Mono", "Cascadia Code", "Cascadia Mono", Consolas, ui-monospace, monospace','--sans':'"Segoe UI Variable Text", "Segoe UI Variable", "Inter", "Segoe UI", system-ui, -apple-system, sans-serif'};
check('console.css :root has every Phase 1 token (legacy aliases onto the spec set)',()=>{
  const root=/(^|})\s*:root\s*\{([^}]*)\}/.exec(plain);assert(root,'no :root rule');
  const decl=Object.fromEntries([...root[2].matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);?/g)].map(m=>[m[1],m[2].trim()]));
  for(const [k,v] of Object.entries(TOKENS))assert.equal(decl[k],v,`${k}`);
});
check('console.css: no legacy variables, no rule for a deleted id, body font is var(--sans)',()=>{
  assert(!/--c-[0-9a-f]{3,8}\b/i.test(plain),'a --c-<hex> variable remains');
  assert(!/--mc-glass-[a-z]+\b/.test(plain),'a --mc-glass-* variable remains');
  const selectors=[...plain.matchAll(/([^{}]+)\{/g)].map(m=>m[1]);
  for(const id of LEGACY.filter(x=>!['runs','alerts'].includes(x)))
    for(const s of selectors)assert(!new RegExp(`#${id}(?![\\w-])`).test(s),`selector ${s.trim()} targets deleted #${id}`);
  const body=[...plain.matchAll(/([^{}]+)\{([^}]*)\}/g)].filter(m=>m[1].split(',').some(x=>x.trim()==='body'));
  assert(body.some(m=>/font\s*:[^;]*var\(--sans\)/.test(m[2])),'body font is not var(--sans)');
  for(const cls of ['.glass','.brand','.ticker','.layouts','.pill','.gauges','.kbd','.bell','.btn','.sessions','.side-h','.mini','.row','.ws','.pane','.dk','.ic','.st','.tray','.chip'])
    assert(selectors.some(s=>s.includes(cls)),`mockup class ${cls} has no rule`);
  assert(/\.glass\s*\{[^}]*background:var\(--glass\)[^}]*border:1px solid var\(--edge\)[^}]*border-radius:var\(--r\)/.test(plain),'glass band');
  assert(!/\.dk[^{]*\{[^}]*transform\s*:/.test(plain.replace(/transition:[^;}]*/g,'')),'dock tiles never transform');
});
check('frame never grows past the window: #app column minmax(0,1fr), header/main/footer min-width:0',()=>{
  // Owner 2026-11-29: right side of the panes cut off. An auto #app column grew to the nowrap ticker's min-content width.
  const rule=sel=>{const m=new RegExp('(?:^|[}/])\\s*'+sel+'\\{([^}]*)}').exec(css);assert(m,sel+' rule missing');return m[1];};
  assert(/grid-template-columns:minmax\(0,1fr\)/.test(rule('#app')),'#app column must be minmax(0,1fr)');
  assert(/grid-template-columns:230px minmax\(0,1fr\)/.test(rule('main')),'main workspace column must be minmax(0,1fr)');
  for(const sel of ['header','main','footer'])assert(/min-width:0/.test(rule(sel)),sel+' needs min-width:0');
  assert(/min-width:0/.test(rule('\\.mc-empty-strip')),'.mc-empty-strip needs min-width:0');
});
console.log(fails?`fails=${fails}`:'fails=0');
process.exit(fails?1:0);
