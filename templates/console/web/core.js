// Pure helpers deliberately have no DOM or GPU dependencies.
export const MAX_POINTS=8192, FRAME_MS=1000/30;
const finite=n=>Number.isFinite(Number(n))?Math.max(0,Number(n)):0;
export function speedCurve(tools,tokens){return .08+1.42*(1-Math.exp(-(finite(tools)/60+finite(tokens)/12000)));}
function seeded(seed){let h=2166136261;for(const c of String(seed))h=Math.imul(h^c.charCodeAt(0),16777619);return()=>{h^=h<<13;h^=h>>>17;h^=h<<5;return(h>>>0)/4294967296;};}
export function allocatePoints(clusters,limit=MAX_POINTS){
  limit=Math.min(MAX_POINTS,Math.max(0,Math.floor(limit)));
  const weights=clusters.map(c=>finite(c.size)),total=weights.reduce((a,b)=>a+b,0);
  if(!total)return weights.map(()=>0);
  const raw=weights.map(w=>w/total*limit),counts=raw.map(Math.floor);
  const order=raw.map((v,i)=>[v-counts[i],i]).sort((a,b)=>b[0]-a[0]||a[1]-b[1]);
  for(let n=limit-counts.reduce((a,b)=>a+b,0),i=0;i<n;i++)counts[order[i][1]]++;
  return counts;
}
export async function layoutClusters(clusters,links,yieldChunk=()=>new Promise(r=>setTimeout(r,0))){
  const random=seeded(clusters.map(c=>c.id).join('|'));
  const points=clusters.map(c=>({id:c.id,x:(random()-.5)*10,y:(random()-.5)*7,z:(random()-.5)*10}));
  const index=new Map(points.map((p,i)=>[p.id,i]));
  // Bounded O(n + links) relaxation: link attraction, radial shell and seeded jitter.
  for(let step=0;step<48;step++){
    for(const [a,b,count] of links){const p=points[index.get(a)],q=points[index.get(b)];if(!p||!q)continue;
      const dx=q.x-p.x,dy=q.y-p.y,dz=q.z-p.z,d=Math.hypot(dx,dy,dz)||1;
      const f=Math.min(.018,.002*Math.log1p(finite(count)))*(d-2)/d;
      p.x+=dx*f;p.y+=dy*f;p.z+=dz*f;q.x-=dx*f;q.y-=dy*f;q.z-=dz*f;
    }
    for(let i=0;i<points.length;i++){const p=points[i],d=Math.hypot(p.x,p.y,p.z)||1;
      const f=(4.5+(i%7)*.3-d)*.06/d;p.x+=p.x*f;p.y+=p.y*f;p.z+=p.z*f;
      p.x+=(random()-.5)*.025;p.y+=(random()-.5)*.025;p.z+=(random()-.5)*.025;}
    if(step%4===3)await yieldChunk();
  }
  return points;
}
export const MAX_LINK_LINES=256;
// Adjacency of graph.json cluster links: id -> Map(neighbour id -> link count).
export function linkIndex(links){
  const index=new Map();
  for(const [a,b,count] of links||[]){if(a===b||a==null||b==null)continue;const n=finite(count)||1;
    for(const [p,q] of [[a,b],[b,a]]){if(!index.has(p))index.set(p,new Map());const m=index.get(p);m.set(q,(m.get(q)||0)+n);}}
  return index;
}
// Lit cluster pairs that graph.json links, strongest first, each pair once.
export function activeLinks(litIds,index,cap=MAX_LINK_LINES){
  const lit=[...new Set(litIds)],order=new Map(lit.map((id,i)=>[id,i])),pairs=[];
  for(const a of lit){const near=index.get(a);if(!near)continue;
    for(const [b,count] of near)if(order.has(b)&&order.get(a)<order.get(b))pairs.push([a,b,count]);}
  pairs.sort((x,y)=>y[2]-x[2]||order.get(x[0])-order.get(y[0])||order.get(x[1])-order.get(y[1]));
  return pairs.slice(0,Math.max(0,Math.min(MAX_LINK_LINES,Math.floor(cap))));
}
// Graph links of one cluster, strongest first: [id, neighbour, count].
export function clusterLinks(id,index,cap=MAX_LINK_LINES){
  const near=index.get(id);if(!near)return[];
  return [...near].map(([b,count])=>[id,b,count]).sort((x,y)=>y[2]-x[2]||(x[1]<y[1]?-1:x[1]>y[1]?1:0))
    .slice(0,Math.max(0,Math.min(MAX_LINK_LINES,Math.floor(cap))));
}
// Nearest projected cluster centre whose pick radius holds (x, y); points are {id,x,y,r} in pixels.
export function pickCluster(points,x,y){
  let best=null,bestDistance=Infinity;
  for(const p of points){const d=Math.hypot(p.x-x,p.y-y);if(d<=p.r&&d<bestDistance){best=p.id;bestDistance=d;}}
  return best;
}
export class RevisionState{
  constructor(){this.reset(null);}
  reset(session){this.session=session;this.revision=null;this.seq=-1;}
  accept(m){
    if(m.session!==this.session)return false;
    if(m.type==='core_graph'){
      // Backend revisions are opaque content hashes, not sortable version numbers.
      if(m.revision===this.revision)return false;
      if(typeof m.revision==='number'&&typeof this.revision==='number'&&m.revision<this.revision)return false;
      this.revision=m.revision;this.seq=-1;return true;
    }
    if(m.type!=='core_activity'||m.revision!==this.revision||m.seq<=this.seq)return false;
    this.seq=m.seq;return true;
  }
}
export class RenderGate{
  constructor(){this.selected=false;this.visible=true;this.minimized=true;this.windowVisible=false;this.lost=false;this.last=-Infinity;}
  active(){return this.selected&&this.visible&&!this.minimized&&this.windowVisible&&!this.lost;}
  draw(now){if(!this.active()||now-this.last<FRAME_MS)return false;this.last=now;return true;}
}
// Holographic HUD: a 2D canvas over the WebGL core. It always moves (rings, sweep, scan locks) and its
// project banner, limit bars, agent roster, event log and system bars show live data from the activity feed and setTelemetry().
export const HUD_ROLES=['main','worker','explorer','tester','codex','planner'];
const HUD_HEX={main:'#52dfff',worker:'#ffb45e',explorer:'#88ffb2',tester:'#c292ff',codex:'#ff75bc',planner:'#ffe28a'};
export function hudTone(pct,zone){if(zone)return /over|hard/i.test(zone)?'red':/near/i.test(zone)?'warn':'ok';return pct>=90?'red':pct>=75?'warn':'ok';}
// Voice state -> HUD badge; any state outside the five worker states reads as idle.
const VOICE_HUD={idle:{label:'IDLE',tone:'ok',pulse:false},listening:{label:'LISTENING',tone:'ok',pulse:true},thinking:{label:'THINKING',tone:'warn',pulse:true},
  speaking:{label:'SPEAKING',tone:'ok',pulse:true},claude:{label:'ASKING CLAUDE',tone:'warn',pulse:true}};
export function voiceHud(state){return {...(Object.hasOwn(VOICE_HUD,state)?VOICE_HUD[state]:VOICE_HUD.idle)};}
// Context meter against the session ceiling (c.cap when a positive number, else 120000).
export function ctxMeter(c){
  const cap=c&&typeof c.cap==='number'&&c.cap>0&&Number.isFinite(c.cap)?c.cap:120000;
  const tk=c?c.tokens:null;
  if(tk==null||!Number.isFinite(Number(tk)))return {label:'?',pct:0};
  return {label:Math.round(tk/1000)+'k/'+Math.round(cap/1000)+'k',pct:Math.min(100,Math.round(tk/cap*100))};
}
// Gauge list from telemetry: [label, percent|null, value text, tone]; at most 8.
export function hudGauges(t){
  const out=[],c=t&&t.ctx;
  if(c){const m=ctxMeter(c);out.push(['CTX',m.pct,m.label,hudTone(0,c.zone||'ok')]);}
  for(const [label,p] of (t&&t.usage)||[])if(Number.isFinite(p))out.push([label,p,Math.round(p)+'%',hudTone(p)]);
  if(t&&t.gpu&&Number.isFinite(t.gpu.percent))out.push(['GPU',t.gpu.percent,Math.round(t.gpu.percent)+'%',hudTone(t.gpu.percent)]);
  return out.slice(0,8);
}
export function createHud(host){
  const canvas=document.createElement('canvas');canvas.className='core-hud';host.appendChild(canvas);
  const g=canvas.getContext('2d'),C='#5fe3ff',DIM='#1d6f8a',TONE={ok:C,warn:'#ffb45e',red:'#ff5d5d'};
  const log=[],seen=new Map(),rate=[],shown=new Map();
  let tele={},w=1,h=1,dpr=1,scan=null,nextScan=0,thinkingAt=-1e9,tools=0,sampled=0;
  const random=seeded('hud'),hash=n=>{const x=Math.sin(n*12.9898)*43758.5453;return x-Math.floor(x);};
  function resize(){dpr=Math.min(1.5,window.devicePixelRatio||1);w=Math.max(1,host.clientWidth);h=Math.max(1,host.clientHeight);canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);}
  function arc(x,y,r,a0,a1,width,color,alpha){g.globalAlpha=Math.max(0,Math.min(1,alpha));g.strokeStyle=color;g.lineWidth=width;g.beginPath();g.arc(x,y,Math.max(1,r),a0,a1);g.stroke();}
  function text(s,x,y,color,size,align='left',alpha=1){g.globalAlpha=Math.max(0,Math.min(1,alpha));g.fillStyle=color;g.font=`${size}px 'Cascadia Mono',Consolas,monospace`;g.textAlign=align;g.fillText(s,x,y);}
  function line(x0,y0,x1,y1,color,alpha,width=1){g.globalAlpha=alpha;g.strokeStyle=color;g.lineWidth=width;g.beginPath();g.moveTo(x0,y0);g.lineTo(x1,y1);g.stroke();}
  function brackets(x,y,s,color,alpha){const k=s*.35;for(const [sx,sy] of [[-1,-1],[1,-1],[1,1],[-1,1]]){line(x+sx*s,y+sy*s,x+sx*(s-k),y+sy*s,color,alpha,1.5);line(x+sx*s,y+sy*s,x+sx*s,y+sy*(s-k),color,alpha,1.5);}}
  function frame(x,y,pw,ph,title){const k=10;
    for(const [ax,ay,dx,dy] of [[x,y,1,1],[x+pw,y,-1,1],[x+pw,y+ph,-1,-1],[x,y+ph,1,-1]]){line(ax,ay,ax+dx*k,ay,C,.6);line(ax,ay,ax,ay+dy*k,C,.6);}
    g.globalAlpha=.05;g.fillStyle=C;g.fillRect(x,y,pw,ph);if(title)text(title,x+8,y+14,C,10,'left',.6);}
  function bar(x,y,bw,p,color,label,value){text(label,x,y,color,10,'left',.75);text(value,x+bw,y,color,10,'right',.9);
    g.globalAlpha=.25;g.fillStyle=DIM;g.fillRect(x,y+4,bw,3);if(p!=null){g.globalAlpha=.9;g.fillStyle=color;g.fillRect(x,y+4,bw*Math.min(1,Math.max(0,p/100)),3);}}
  function events(list,names,now){
    for(const e of list||[]){const role=HUD_ROLES.includes(e.role)?e.role:'main';seen.set(role,now);
      const name=(e.clusters||[]).map(id=>names.get(id)).find(Boolean)||'';
      if(e.kind==='thinking'){thinkingAt=now;if(log[0]&&log[0].kind==='thinking'&&log[0].role===role){log[0].n++;continue;}}
      log.unshift({at:now,clock:new Date().toTimeString().slice(0,8),role,kind:e.kind,name,n:1});
      const id=(e.clusters||[])[0];if(id!=null&&e.kind!=='thinking')scan={id,at:now,color:HUD_HEX[role],label:`${role.toUpperCase()} ${String(e.kind).toUpperCase()} ${name}`.trim()};}
    if(log.length>9)log.length=9;
  }
  function draw(now,{speed,project,clusterIds,names,session}){
    const t=now/1000,cx=w/2,cy=h/2,S=Math.min(h,w*.9),r0=S*.2,busy=Math.min(1,Math.max(0,(speed-.08)/1.2)),thinking=now-thinkingAt<6000;
    const spin=.25+busy*1.8+(thinking?.6:0),pulse=.5+.5*Math.sin(t*2.4);
    if(now-sampled>=1000){sampled=now;rate.push(tools);if(rate.length>90)rate.shift();}
    g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,w,h);g.globalCompositeOperation='lighter';g.lineCap='butt';
    // Sweep: a bright leading edge with a fading tail over the ring band.
    const sweep=(t*(.7+busy*2.4))%(Math.PI*2),grad=g.createConicGradient(sweep,cx,cy);
    grad.addColorStop(0,'rgba(95,227,255,0)');grad.addColorStop(.86,'rgba(95,227,255,0)');grad.addColorStop(1,'rgba(95,227,255,.22)');
    g.globalAlpha=1;g.fillStyle=grad;g.beginPath();g.arc(cx,cy,r0*2.05,0,Math.PI*2);g.arc(cx,cy,r0*.9,0,Math.PI*2,true);g.fill();
    line(cx+Math.cos(sweep)*r0*.9,cy+Math.sin(sweep)*r0*.9,cx+Math.cos(sweep)*r0*2.05,cy+Math.sin(sweep)*r0*2.05,C,.55,1);
    // Inner segmented ring and counter-rotating arcs.
    const a1=t*spin*.35;for(let i=0;i<48;i++){const a=a1+i*Math.PI/24;arc(cx,cy,r0,a,a+Math.PI/24*.6,3,C,.25+.35*busy*(.5+.5*Math.sin(t*4+i*.7)));}
    const a2=-t*spin*.22;for(let i=0;i<3;i++){const a=a2+i*Math.PI*2/3;arc(cx,cy,r0*1.13,a,a+1.5,1.5,i?C:TONE.warn,.55);arc(cx,cy,r0*1.13,a+1.62,a+1.78,4,C,.75);}
    const a3=t*spin*.12;for(let i=0;i<4;i++){const a=a3+i*Math.PI/2;arc(cx,cy,r0*1.24,a,a+.5,1,C,.35);}
    // Outer tick ring with random data blips.
    const ro=r0*2.1,a5=t*.04,tick=Math.floor(t*5);for(let i=0;i<120;i++){const a=a5+i*Math.PI/60,long=i%10===0,blip=hash(i*31+tick)<.025+busy*.1,l=long?10:4;
      line(cx+Math.cos(a)*ro,cy+Math.sin(a)*ro,cx+Math.cos(a)*(ro+l),cy+Math.sin(a)*(ro+l),blip?TONE.warn:C,blip?.95:long?.55:.22,blip?2:1);}
    // Scan lock: the newest touched cluster, or a random one every few seconds when idle.
    if((!scan||now-scan.at>2600)&&now>=nextScan&&clusterIds.length){const id=clusterIds[Math.floor(random()*clusterIds.length)];scan={id,at:now,color:C,label:`SCAN ${names.get(id)||'cluster '+id}`};nextScan=now+1800+random()*1400;}
    const sp=scan&&project(scan.id);
    if(sp){const age=(now-scan.at)/1000,lock=Math.min(1,age/.35),s=Math.max(10,sp.r)*(2-lock),fade=age>2.4?Math.max(0,1-(age-2.4)/.5):1;
      brackets(sp.x,sp.y,s,scan.color,.9*fade);line(sp.x+s,sp.y-s,sp.x+s+18,sp.y-s-14,scan.color,.6*fade);
      const typed=scan.label.slice(0,Math.floor(age*60));text(typed,sp.x+s+20,sp.y-s-16,scan.color,11,'left',fade);}
    // Top centre: the selected project, so the owner always knows whose activity this is.
    const pj=tele.project||{},pname=String(pj.name||session||'no project').toUpperCase(),pdir=String(pj.path||''),room=w<560?w-28:Math.max(160,w-520);
    g.font=`${w<560?15:22}px 'Cascadia Mono',Consolas,monospace`;let shownName=pname;while(shownName.length>4&&g.measureText(shownName).width>room-40)shownName=shownName.slice(0,-2);
    if(shownName!==pname)shownName=shownName.slice(0,-1)+'…';
    const pw=Math.min(room,Math.max(180,g.measureText(shownName).width+56)),px=cx-pw/2,ph=pdir?58:44;frame(px,10,pw,ph);
    text('PROJECT',cx,24,C,9,'center',.55);text(shownName,cx,w<560?42:46,C,w<560?15:22,'center',.85+.15*pulse);
    if(pdir)text(pdir.length>60?'…'+pdir.slice(-59):pdir,cx,62,C,9,'center',.45);
    if(w<560||h<360)return;
    // Top left: identity and state.
    const state=thinking?'THINKING':busy>.05?'ACTIVE':'STANDBY',stateColor=thinking?TONE.warn:busy>.05?'#65f0a0':C;
    frame(14,12,230,92);text('JARVIS',24,36,C,18,'left',.95);text(new Date().toTimeString().slice(0,8),234,36,C,12,'right',.8);
    text(`${session||'no session'} · ${(tele.ctx&&tele.ctx.model)||'model ?'}`.slice(0,34),24,54,C,10,'left',.65);
    g.globalAlpha=.6+.4*pulse;g.fillStyle=stateColor;g.beginPath();g.arc(28,71,4,0,Math.PI*2);g.fill();text(state,38,75,stateColor,12,'left',.95);
    text(`TOOLS/MIN ${Math.round(tools)}`,234,75,C,10,'right',.75);
    const bw=210;for(let i=0;i<bw;i+=3){const v=hash(i+Math.floor(t*(2+busy*10)))*(.25+busy);g.globalAlpha=.5;g.fillStyle=C;g.fillRect(24+i,94-v*10,2,v*10);}
    // Top right: agent roster.
    const rx=w-244;frame(rx,12,230,26+HUD_ROLES.length*16,'AGENTS');
    HUD_ROLES.forEach((role,i)=>{const at=seen.get(role),age=at==null?Infinity:(now-at)/1000,col=HUD_HEX[role],y=42+i*16;
      const st=age<10?'ACTIVE':age<120?'RECENT':'STANDBY';text(role.toUpperCase(),rx+10,y,col,10,'left',st==='STANDBY'?.4:.95);
      text(st,rx+220,y,col,10,'right',st==='ACTIVE'?.6+.4*pulse:st==='RECENT'?.7:.35);g.globalAlpha=st==='ACTIVE'?.8:.25;g.fillStyle=col;g.fillRect(rx+90,y-6,st==='ACTIVE'?60+40*hash(i+Math.floor(t*6)):st==='RECENT'?40:12,3);});
    // Right, under the roster: context, usage limits and GPU as bars (the old centre gauge ring).
    const gs=hudGauges(tele),gy=146,fit=Math.max(0,Math.floor((h-148-12-gy-26)/20)),list=gs.slice(0,fit);
    if(list.length){frame(rx,gy,230,22+list.length*20,'LIMITS');list.forEach(([label,p,value,tone],i)=>{const old=shown.get(label)??0,cur=p==null?null:old+(p-old)*.08;if(cur!=null)shown.set(label,cur);
      const col=TONE[tone]||C;g.globalAlpha=1;bar(rx+10,gy+32+i*20,210,cur,col,label,value);});}
    // Bottom left: event log, typed in.
    const ly=h-28-9*15;frame(14,ly-18,Math.min(420,w*.42),9*15+30,'EVENT LOG');
    if(!log.length)text('awaiting activity'+'.'.repeat(1+Math.floor(t*2)%3),24,ly+10,C,10,'left',.5);
    log.forEach((e,i)=>{const s=`${e.clock} ${e.role.toUpperCase().padEnd(9)} ${String(e.kind).toUpperCase().padEnd(8)} ${e.n>1?'x'+e.n+' ':''}${e.name}`;
      text(s.slice(0,Math.floor((now-e.at)/8)).slice(0,58),24,ly+10+i*15,HUD_HEX[e.role],10,'left',Math.max(.25,1-i*.09));});
    // Bottom right: system bars and a tools-per-minute trace.
    const sx=w-244,sy=h-148;frame(sx,sy,230,136,'SYSTEM');const gpu=tele.gpu||{};
    bar(sx+10,sy+32,210,gpu.percent,C,'GPU',gpu.percent==null?'-':Math.round(gpu.percent)+'%');
    bar(sx+10,sy+52,210,tele.vram,C,'VRAM',tele.vram==null?'-':Math.round(tele.vram)+'%');
    bar(sx+10,sy+72,210,tele.cpu,C,'CPU',tele.cpu==null?'-':Math.round(tele.cpu)+'%');
    bar(sx+10,sy+92,210,tele.ram,C,'RAM',tele.ram==null?'-':Math.round(tele.ram)+'%');
    const top=Math.max(10,...rate);g.globalAlpha=.85;g.strokeStyle='#65f0a0';g.lineWidth=1.2;g.beginPath();
    rate.forEach((v,i)=>{const x=sx+10+i*210/90,y=sy+128-v/top*22;i?g.lineTo(x,y):g.moveTo(x,y);});g.stroke();
  }
  return{canvas,resize,draw,events,setRate(v){tools=Number.isFinite(v)?v:0;},setTelemetry(v){tele=v||{};},remove(){canvas.remove();}};
}
const layoutCache=new Map();
export async function createCore({host,subscribe,nativeWindow}){
  const [THREE,{EffectComposer},{RenderPass},{UnrealBloomPass},{ShaderPass},{OutputPass}]=await Promise.all([
    import('./vendor/three/build/three.module.min.js'),
    import('./vendor/three/examples/jsm/postprocessing/EffectComposer.js'),
    import('./vendor/three/examples/jsm/postprocessing/RenderPass.js'),
    import('./vendor/three/examples/jsm/postprocessing/UnrealBloomPass.js'),
    import('./vendor/three/examples/jsm/postprocessing/ShaderPass.js'),
    import('./vendor/three/examples/jsm/postprocessing/OutputPass.js')]);
  const gate=new RenderGate(),state=new RevisionState();
  let renderer,composer,bloom,chromatic,scene,camera,group,sphere,cloud,cloudMaterial,trailMaterial;
  let selected=false,disposed=false,raf=0,poll=0,epoch=0,visibilityEpoch=0,summary=null;
  let speed=.08,target=.08,lastTime=null,lastActivity=0,coreHeat=0,chromaticOn=false;
  let hud=null,clusterIds=[],ambientAt=0,positions=new Map(),ranges=new Map(),spreads=new Map(),names=new Map(),focus=null,press=null,baseColors=null,pulses=[],trails=[],links=new Map(),linkLines=null,active=new Map();
  const ACTIVE_MS=20000,IDLE_SPIN=.2,AMBIENT=new THREE.Color(0x2a9fd0);
  // Focus and pin: one clicked cluster turned to the front, brightly lit with all its graph links.
  const FOCUS=new THREE.Color(0xd8f6ff),FOCUS_OFFSET=new THREE.Vector3(0,0,7);
  const look=new THREE.Vector3(),lookGoal=new THREE.Vector3(),base=new THREE.Vector3(0,0,18),baseGoal=new THREE.Vector3(),focusWorld=new THREE.Vector3();
  const mouse={x:0,y:0},parallax={x:0,y:0};
  const status=host.querySelector('.core-state');
  const label=document.createElement('p');label.className='core-focus';label.hidden=true;label.setAttribute('role','status');host.appendChild(label);
  const colours={main:0x52dfff,worker:0xffb45e,explorer:0x88ffb2,tester:0xc292ff,codex:0xff75bc,planner:0xffe28a};
  function agentColour(event){const random=seeded(event.agent||event.role);return new THREE.Color(colours[event.role]||0x78dfff).offsetHSL((random()-.5)*.09,0,0);}
  function clearEffects(){pulses=[];coreHeat=0;target=.08;for(const t of trails){group?.remove(t.line);t.line.geometry.dispose();}trails=[];active.clear();linkLines?.geometry.setDrawRange(0,0);}
  function releaseScene(){
    clearEffects();scene?.traverse(o=>{o.geometry?.dispose();if(o.material){for(const m of Array.isArray(o.material)?o.material:[o.material])m.dispose();}});
    if(composer){for(const pass of composer.passes)pass.dispose?.();composer.dispose();}
    cloudMaterial?.dispose();trailMaterial?.dispose();cloud=null;baseColors=null;linkLines=null;
    composer=null;scene=null;
  }
  function build(){
    scene=new THREE.Scene();camera=new THREE.PerspectiveCamera(48,1,.1,100);camera.position.z=18;
    group=new THREE.Group();scene.add(group);
    const material=new THREE.ShaderMaterial({transparent:true,blending:THREE.AdditiveBlending,depthWrite:false,
      uniforms:{time:{value:0},heat:{value:0}},
      vertexShader:`varying vec3 n;varying vec3 v;varying vec3 p;void main(){p=position;vec4 mv=modelViewMatrix*vec4(position,1.);n=normalize(normalMatrix*normal);v=normalize(-mv.xyz);gl_Position=projectionMatrix*mv;}`,
      fragmentShader:`varying vec3 n;varying vec3 v;varying vec3 p;uniform float time;uniform float heat;void main(){float edge=pow(1.-abs(dot(normalize(n),normalize(v))),2.2);float scan=.65+.35*sin(p.y*65.+time*2.);float a=(.12+edge*.9)*scan;gl_FragColor=vec4(vec3(.07,.65,1.)*(1.+heat*2.)*(.4+edge*1.7),a);}`});
    sphere=new THREE.Mesh(new THREE.SphereGeometry(1.65,48,32),material);group.add(sphere);
    for(const [radius,tilt] of [[2.1,.45],[2.4,-.65]]){
      const ring=new THREE.Mesh(new THREE.TorusGeometry(radius,.012,6,128),new THREE.MeshBasicMaterial({color:0x42cfff,transparent:true,opacity:.6}));ring.rotation.x=1.2;ring.rotation.y=tilt;group.add(ring);
    }
    cloudMaterial=new THREE.PointsMaterial({size:.045,vertexColors:true,transparent:true,opacity:.85,blending:THREE.AdditiveBlending,depthWrite:false});
    trailMaterial=new THREE.LineBasicMaterial({vertexColors:true,transparent:true,opacity:.85,blending:THREE.AdditiveBlending,depthWrite:false});
    // One preallocated segment buffer for links between lit clusters; disposed by the scene traversal.
    const linkGeometry=new THREE.BufferGeometry();
    linkGeometry.setAttribute('position',new THREE.BufferAttribute(new Float32Array(MAX_LINK_LINES*6),3).setUsage(THREE.DynamicDrawUsage));
    linkGeometry.setAttribute('color',new THREE.BufferAttribute(new Float32Array(MAX_LINK_LINES*6),3).setUsage(THREE.DynamicDrawUsage));
    linkGeometry.setDrawRange(0,0);
    linkLines=new THREE.LineSegments(linkGeometry,new THREE.LineBasicMaterial({vertexColors:true,transparent:true,opacity:.9,blending:THREE.AdditiveBlending,depthWrite:false}));
    linkLines.frustumCulled=false;group.add(linkLines);
    // Materials may temporarily have no objects while a layout is pending.
    composer=new EffectComposer(renderer);composer.addPass(new RenderPass(scene,camera));
    bloom=new UnrealBloomPass(new THREE.Vector2(512,512),1.15,.65,.2);composer.addPass(bloom);
    chromatic=new ShaderPass({uniforms:{tDiffuse:{value:null},amount:{value:.0017}},
      vertexShader:`varying vec2 vUv;void main(){vUv=uv;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
      fragmentShader:`uniform sampler2D tDiffuse;uniform float amount;varying vec2 vUv;void main(){vec2 d=(vUv-.5)*amount;gl_FragColor=vec4(texture2D(tDiffuse,vUv+d).r,texture2D(tDiffuse,vUv).g,texture2D(tDiffuse,vUv-d).b,1.);}`});
    chromatic.enabled=chromaticOn;composer.addPass(chromatic);composer.addPass(new OutputPass());resize();
  }
  function resize(){if(!renderer||!composer)return;const w=Math.max(1,host.clientWidth),h=Math.max(1,host.clientHeight);
    renderer.setPixelRatio(Math.min(1.5,window.devicePixelRatio||1));renderer.setSize(w,h);composer.setPixelRatio(renderer.getPixelRatio());composer.setSize(w,h);
    hud?.resize();const scale=Math.min(1,768/Math.max(w,h));bloom.setSize(Math.round(w*scale),Math.round(h*scale));camera.aspect=w/h;camera.updateProjectionMatrix();}
  async function graph(m){
    summary=m;const ticket=++epoch,key=JSON.stringify([state.session,m.revision]);
    let centers=layoutCache.get(key);
    if(!centers){centers=await layoutClusters(m.clusters||[],m.links||[]);if(ticket!==epoch||disposed)return;
      layoutCache.set(key,centers);while(layoutCache.size>4)layoutCache.delete(layoutCache.keys().next().value);}
    if(ticket!==epoch||disposed||gate.lost||!scene)return;
    clearEffects();if(cloud){group.remove(cloud);cloud.geometry.dispose();}
    positions=new Map(centers.map(p=>[p.id,new THREE.Vector3(p.x,p.y,p.z)]));ranges=new Map();spreads=new Map();names=new Map((m.clusters||[]).map(c=>[c.id,String(c.name||'')]));links=linkIndex(m.links);
    const counts=allocatePoints(m.clusters||[]),xyz=[],colors=[];
    for(let i=0;i<centers.length;i++){const p=centers[i],random=seeded(p.id),start=xyz.length/3;
      const spread=.15+Math.cbrt(finite(m.clusters[i].size))*.025;spreads.set(p.id,spread);
      for(let j=0;j<counts[i];j++){const z=random()*2-1,a=random()*Math.PI*2,r=Math.cbrt(random())*spread,s=Math.sqrt(1-z*z);
        xyz.push(p.x+r*s*Math.cos(a),p.y+r*z,p.z+r*s*Math.sin(a));colors.push(.08,.43,.65);}
      ranges.set(p.id,[start,xyz.length/3]);}
    clusterIds=[...positions.keys()];
    const geometry=new THREE.BufferGeometry();geometry.setAttribute('position',new THREE.Float32BufferAttribute(xyz,3));geometry.setAttribute('color',new THREE.Float32BufferAttribute(colors,3));baseColors=new Float32Array(colors);
    cloud=new THREE.Points(geometry,cloudMaterial);group.add(cloud);status.hidden=true;setFocus(focus);
  }
  function activity(m){
    lastActivity=performance.now();
    const seconds=finite(m.window?.seconds)||60;target=speedCurve(finite(m.window?.tools)*60/seconds,finite(m.window?.tokens)*60/seconds);
    hud?.events(m.events,names,lastActivity);hud?.setRate(finite(m.window?.tools)*60/seconds);
    for(const e of (m.events||[]).slice(0,64)){
      coreHeat=Math.min(2,coreHeat+(e.kind==='thinking'?.6:.2));
      const color=agentColour(e),edit=e.kind==='edit'||e.kind==='write';
      for(const id of (e.clusters||[]).slice(0,16)){
        if(pulses.length+trails.length>=128)break;
        pulses.push({id,color,life:1,strength:edit?3:1.4});
        // A touched cluster stays active for ACTIVE_MS: dim glow plus its link lines.
        if(positions.has(id)){active.delete(id);active.set(id,{color,at:lastActivity});if(active.size>128)active.delete(active.keys().next().value);}
        if(edit&&positions.has(id)&&pulses.length+trails.length<128){
          const origin=positions.get(id).clone(),geometry=new THREE.BufferGeometry();geometry.setAttribute('position',new THREE.Float32BufferAttribute(new Float32Array(18),3));
          const c=[];for(let j=0;j<6;j++)c.push(color.r*j/5,color.g*j/5,color.b*j/5);geometry.setAttribute('color',new THREE.Float32BufferAttribute(c,3));
          const line=new THREE.Line(geometry,trailMaterial);group.add(line);trails.push({line,origin,life:1});
        }
      }
    }
  }
  function draw(now){
    if(!gate.draw(now))return;
    const dt=lastTime===null?0:Math.min(.1,(now-lastTime)/1000);lastTime=now;
    if(now-lastActivity>60000)target=.08;
    speed+=(Math.max(IDLE_SPIN,target)-speed)*(1-Math.exp(-dt/2));
    const fp=focus!==null?positions.get(focus):null;
    // While focused the core turns the cluster to the front; the sphere keeps the activity spin.
    if(fp){let d=Math.atan2(-fp.x,fp.z)-group.rotation.y;d=Math.atan2(Math.sin(d),Math.cos(d));group.rotation.y+=d*(1-Math.exp(-dt*3));sphere.rotation.y+=speed*dt;}
    else group.rotation.y+=speed*dt;sphere.material.uniforms.time.value=now/1000;
    coreHeat*=Math.exp(-dt*2);sphere.material.uniforms.heat.value=coreHeat+.12+.08*Math.sin(now/1000*1.7);
    // Idle ambience: a dim scan pulse on a random cluster every ~1.4 s while no tool event is arriving.
    if(clusterIds.length&&now-lastActivity>3000&&now>=ambientAt&&pulses.length<96){ambientAt=now+900+Math.random()*1000;
      pulses.push({id:clusterIds[Math.floor(Math.random()*clusterIds.length)],color:AMBIENT,life:1,strength:.7});}
    parallax.x+=(mouse.x-parallax.x)*(1-Math.exp(-dt*2));parallax.y+=(mouse.y-parallax.y)*(1-Math.exp(-dt*2));const ease=1-Math.exp(-dt*2.5);
    if(fp){group.updateMatrixWorld();group.localToWorld(focusWorld.copy(fp));lookGoal.copy(focusWorld);baseGoal.copy(focusWorld).add(FOCUS_OFFSET);}
    else{lookGoal.set(0,0,0);baseGoal.set(0,0,18);}
    look.lerp(lookGoal,ease);base.lerp(baseGoal,ease);
    camera.position.set(base.x+parallax.x*.7,base.y+parallax.y*.5,base.z);camera.lookAt(look);
    if(cloud&&baseColors){const attr=cloud.geometry.attributes.color;attr.array.set(baseColors);
      pulses=pulses.filter(p=>{p.life-=dt*.85;if(p.life<=0)return false;const range=ranges.get(p.id);if(range)for(let i=range[0];i<range[1];i++){attr.array[i*3]+=p.color.r*p.life*p.strength;attr.array[i*3+1]+=p.color.g*p.life*p.strength;attr.array[i*3+2]+=p.color.b*p.life*p.strength;}return true;});attr.needsUpdate=true;}
    if(linkLines){
      const lit=new Map(),glow=cloud&&baseColors?cloud.geometry.attributes.color:null;
      for(const [id,a] of active){const w=1-(now-a.at)/ACTIVE_MS;if(w<=0){active.delete(id);continue;}lit.set(id,{color:a.color,life:w});
        const range=glow&&ranges.get(id);if(range)for(let k=range[0];k<range[1];k++){glow.array[k*3]+=a.color.r*w*.35;glow.array[k*3+1]+=a.color.g*w*.35;glow.array[k*3+2]+=a.color.b*w*.35;}}
      const own=fp?clusterLinks(focus,links):[],strongest=own.length?own[0][2]:1;
      if(glow&&fp){const add=(id,w)=>{const range=ranges.get(id);if(range)for(let k=range[0];k<range[1];k++){glow.array[k*3]+=FOCUS.r*w;glow.array[k*3+1]+=FOCUS.g*w;glow.array[k*3+2]+=FOCUS.b*w;}};
        add(focus,.9);for(const [,b] of own)add(b,.22);}
      if(glow)glow.needsUpdate=true;
      const pos=linkLines.geometry.attributes.position,col=linkLines.geometry.attributes.color,drawn=new Set();let n=0;
      const segment=(a,b,ca,fa,cb,fb)=>{const pa=positions.get(a),pb=positions.get(b);if(!pa||!pb)return;
        pos.setXYZ(n*2,pa.x,pa.y,pa.z);pos.setXYZ(n*2+1,pb.x,pb.y,pb.z);
        col.setXYZ(n*2,ca.r*fa,ca.g*fa,ca.b*fa);col.setXYZ(n*2+1,cb.r*fb,cb.g*fb,cb.b*fb);n++;};
      for(const [a,b,count] of own){const w=.25+.75*count/strongest;drawn.add(a<b?a+','+b:b+','+a);segment(a,b,FOCUS,w,FOCUS,w*.45);}
      for(const [a,b] of activeLinks(lit.keys(),links)){if(n>=MAX_LINK_LINES)break;if(drawn.has(a<b?a+','+b:b+','+a))continue;
        const p=lit.get(a),q=lit.get(b),alpha=Math.min(p.life,q.life);segment(a,b,p.color,alpha,q.color,alpha);}
      linkLines.geometry.setDrawRange(0,n*2);pos.needsUpdate=true;col.needsUpdate=true;
    }
    trails=trails.filter(t=>{t.life-=dt*1.4;if(t.life<=0){group.remove(t.line);t.line.geometry.dispose();return false;}
      const a=t.line.geometry.attributes.position;for(let j=0;j<6;j++){const f=Math.min(1,t.life+j*.035);a.setXYZ(j,t.origin.x*f,t.origin.y*f,t.origin.z*f);}a.needsUpdate=true;return true;});
    composer.render(dt);
    hud?.draw(now,{speed:target,project:projectCluster,clusterIds,names,session:state.session});
  }
  // prefers-reduced-motion: draw one static frame per sync (select, show, resize) and keep no rAF loop running.
  const motionQuery=typeof matchMedia==='function'?matchMedia('(prefers-reduced-motion: reduce)'):null;
  motionQuery?.addEventListener?.('change',()=>sync());
  function frame(now){raf=0;if(!gate.active()||disposed)return;draw(now);if(!motionQuery?.matches)raf=requestAnimationFrame(frame);}
  function sync(){
    gate.visible=document.visibilityState==='visible';gate.selected=selected;
    if(!gate.active()){cancelAnimationFrame(raf);raf=0;lastTime=null;return;}
    if(!raf)raf=requestAnimationFrame(frame);
  }
  async function checkWindow(){
    const ticket=++visibilityEpoch;
    try{const [visible,minimized]=nativeWindow?await Promise.all([nativeWindow.isVisible(),nativeWindow.isMinimized()]):[true,false];
      if(ticket!==visibilityEpoch||disposed||!selected)return;gate.windowVisible=visible;gate.minimized=minimized;
    }catch(e){gate.windowVisible=false;gate.minimized=true;}
    sync();
  }
  function visibility(){sync();if(selected)checkWindow();}
  function move(e){const r=host.getBoundingClientRect();mouse.x=(e.clientX-r.left)/Math.max(1,r.width)*2-1;mouse.y=1-(e.clientY-r.top)/Math.max(1,r.height)*2;}
  function setFocus(id){
    focus=id!=null&&positions.has(id)?id:null;label.hidden=focus===null;
    label.textContent=focus===null?'':`${names.get(focus)||'Cluster '+focus} · ${links.get(focus)?.size||0} links · click again or Esc to release`;
  }
  // Cluster centres in host pixels, each with a pick radius from its projected spread.
  function screenClusters(){
    if(!camera||!group||!positions.size)return[];
    const box=host.getBoundingClientRect(),v=new THREE.Vector3(),focal=box.height/2/Math.tan(camera.fov*Math.PI/360),out=[];
    group.updateMatrixWorld();camera.updateMatrixWorld();
    for(const [id,p] of positions){group.localToWorld(v.copy(p));const distance=v.distanceTo(camera.position);v.project(camera);
      if(v.z<-1||v.z>1)continue;out.push({id,x:(v.x+1)/2*box.width,y:(1-v.y)/2*box.height,r:Math.max(12,(spreads.get(id)||.2)*focal/Math.max(.1,distance)*1.3)});}
    return out;
  }
  // One cluster centre in host pixels, or null when it is behind the camera.
  function projectCluster(id){
    const p=positions.get(id);if(!p||!camera||!group)return null;const v=new THREE.Vector3(),box=host.getBoundingClientRect();
    group.localToWorld(v.copy(p));const distance=v.distanceTo(camera.position);v.project(camera);if(v.z<-1||v.z>1)return null;
    const focal=box.height/2/Math.tan(camera.fov*Math.PI/360);return{x:(v.x+1)/2*box.width,y:(1-v.y)/2*box.height,r:(spreads.get(id)||.2)*focal/Math.max(.1,distance)*1.3};
  }
  function pointAt(e){const box=host.getBoundingClientRect();return pickCluster(screenClusters(),e.clientX-box.left,e.clientY-box.top);}
  function down(e){press=e.button===0?{x:e.clientX,y:e.clientY}:null;}
  function up(e){if(e.button!==0||!press)return;const moved=Math.hypot(e.clientX-press.x,e.clientY-press.y);press=null;if(moved>6||!selected)return;
    const id=pointAt(e);setFocus(id===focus?null:id);}
  function key(e){if(e.key==='Escape'&&selected&&focus!==null&&!document.querySelector('.overlay:not([hidden])'))setFocus(null);}
  function hover(e){move(e);if(selected&&!press)host.style.cursor=pointAt(e)!==null?'pointer':'';}
  function lost(e){e.preventDefault();gate.lost=true;++epoch;sync();status.hidden=false;status.textContent='Restoring Core…';}
  function restored(){if(disposed)return;releaseScene();gate.lost=false;build();if(summary)graph(summary);else status.hidden=true;sync();}
  try{
    const canvas=document.createElement('canvas'),context=canvas.getContext('webgl2',{alpha:true,antialias:false});
    if(!context)throw new Error('WebGL2 unavailable');
    renderer=new THREE.WebGLRenderer({canvas,context,alpha:true,antialias:false,preserveDrawingBuffer:true});renderer.setClearColor(0x020609,0);host.appendChild(canvas);hud=createHud(host);build();status.hidden=true;
    canvas.addEventListener('webglcontextlost',lost);canvas.addEventListener('webglcontextrestored',restored);
  }catch(e){releaseScene();renderer?.dispose();status.hidden=false;status.textContent='Jarvis unavailable (WebGL2 required)';return{setSelected(){},setSession(){},setChromatic(){},setTelemetry(){},setVoice(){},receive(){},dispose(){}};}
  const observer=new ResizeObserver(resize);observer.observe(host);
  document.addEventListener('visibilitychange',visibility);host.addEventListener('pointermove',hover);
  host.addEventListener('pointerdown',down);host.addEventListener('pointerup',up);document.addEventListener('keydown',key);
  // Blur is intentionally not a rendering signal: the owner watches other monitors.
  return{
    setSelected(value){selected=value;clearInterval(poll);poll=0;++visibilityEpoch;
      if(value){subscribe(true);checkWindow();poll=setInterval(checkWindow,250);}else{gate.windowVisible=false;gate.minimized=true;subscribe(false);state.seq=-1;clearEffects();}sync();},
    setSession(value){if(state.session===value)return;++epoch;state.reset(value);summary=null;clearEffects();positions.clear();ranges.clear();spreads.clear();names.clear();links=new Map();clusterIds=[];setFocus(null);if(cloud){group.remove(cloud);cloud.geometry.dispose();cloud=null;}},
    setChromatic(value){chromaticOn=!!value;if(chromatic)chromatic.enabled=chromaticOn;},
    setTelemetry(value){hud?.setTelemetry(value);},
    setVoice(value){const h=voiceHud(value),el=host.querySelector('.voice-state');if(!el)return;el.textContent=h.label;el.dataset.tone=h.tone;el.dataset.pulse=String(h.pulse);},
    receive(m){if(!selected||!state.accept(m))return;if(m.type==='core_graph')graph(m).catch(()=>{status.hidden=false;status.textContent='Jarvis graph unavailable';});else if(!gate.lost)activity(m);},
    dispose(){disposed=true;++epoch;++visibilityEpoch;selected=false;subscribe(false);cancelAnimationFrame(raf);clearInterval(poll);observer.disconnect();document.removeEventListener('visibilitychange',visibility);host.removeEventListener('pointermove',hover);host.removeEventListener('pointerdown',down);host.removeEventListener('pointerup',up);document.removeEventListener('keydown',key);label.remove();hud?.remove();
      renderer.domElement.removeEventListener('webglcontextlost',lost);renderer.domElement.removeEventListener('webglcontextrestored',restored);releaseScene();cloudMaterial?.dispose();trailMaterial?.dispose();renderer.dispose();renderer.domElement.remove();}
  };
}
