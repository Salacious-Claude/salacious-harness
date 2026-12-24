// mc_backdrop: ambient WebGL nebula driven by console.css :root tokens, with red spend-guard state.
// No static imports and no DOM/window access at top level. Pure logic is exported; all DOM work happens
// inside mount(HX). Every frame comes from HX.fx.ticker, so the nebula follows the shared budget:
// ticker 30 fps focused but the nebula redraws once per NEBULA_MS (1 s; GPU budget), 1 fps unfocused, stopped when the page is hidden. Under prefers-reduced-motion: reduce
// it draws one static frame and runs no frame loop. Low-opacity ambient mesh/stars, no glow passes.

export const NEBULA_MS=1000;
const num=(v,d=0)=>Number.isFinite(v)?v:d;
const clamp01=v=>Math.min(1,Math.max(0,num(v)));

// Mockup :root token defaults used when computed CSS custom properties are unavailable (e.g. headless Node).
export const DEFAULT_TOKENS=Object.freeze({
  bg:'#05070d',
  cyan:'#5ee7ff',
  violet:'#a07bff',
  red:'#ff4d6a',
  accent2:'#ff8a3d',
});

// Parse #rgb, #rrggbb or rgb()/rgba() into normalized [r, g, b] in [0, 1].
export function parseColor(value){
  const s=String(value??'').trim();
  let m=/^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(s);
  if(m){
    const hex=m[1].length===3?m[1].replace(/./g,c=>c+c):m[1];
    return [parseInt(hex.slice(0,2),16)/255,parseInt(hex.slice(2,4),16)/255,parseInt(hex.slice(4,6),16)/255];
  }
  m=/^rgba?\(\s*([0-9.]+)\s*[,\s]\s*([0-9.]+)\s*[,\s]\s*([0-9.]+)/i.exec(s);
  if(m)return [clamp01(Number(m[1])/255),clamp01(Number(m[2])/255),clamp01(Number(m[3])/255)];
  return null;
}

// Derive the calm blue/violet and red spend-guard shader palettes from CSS tokens.
export function tokenPalette(source){
  const read=typeof source==='function'
    ?k=>source(k)
    :source&&typeof source==='object'
      ?k=>source[k]??source[k.replace(/^--/,'')]
      :()=>'';
  const pick=(name,fallback)=>parseColor(read('--'+name))||parseColor(read(name))||parseColor(fallback);
  const bg=pick('bg',DEFAULT_TOKENS.bg);
  const cyan=pick('cyan',DEFAULT_TOKENS.cyan);
  const violet=pick('violet',DEFAULT_TOKENS.violet);
  const red=pick('red',DEFAULT_TOKENS.red);
  return {
    calm:{
      c1:[clamp01(cyan[0]*0.30),clamp01(cyan[1]*0.64),clamp01(cyan[2]*0.82)],
      c2:[clamp01(violet[0]*0.85),clamp01(violet[1]*0.65),clamp01(violet[2]*0.98)],
      bg:[bg[0],bg[1],bg[2]],
    },
    guard:{
      c1:[clamp01(red[0]*0.96),clamp01(red[1]*0.62),clamp01(red[2]*0.34)],
      c2:[clamp01(red[0]*0.66),clamp01(red[1]*0.20),clamp01(red[2]*0.26)],
      bg:[clamp01(bg[0]+red[0]*0.11),clamp01(bg[1]*0.38),clamp01(bg[2]*0.32)],
    },
  };
}

// Exponential decay of recent events. events: timestamps (ms) or {t,w}.
// Each event weighs 0.5^(age/halfLife); the sum saturates into [0,1].
export function activityLevel(events,now,halfLife=4000){
  const hl=num(halfLife)>0?halfLife:4000,t0=num(now);
  let sum=0;
  for(const e of events||[]){
    const t=typeof e==='number'?e:e&&num(e.t,NaN);
    if(!Number.isFinite(t))continue;
    const w=typeof e==='object'&&e&&Number.isFinite(e.w)?Math.max(0,e.w):1;
    const age=Math.max(0,t0-t);
    sum+=w*0.5**(age/hl);
  }
  return clamp01(1-Math.exp(-0.5*sum));
}

const DEFAULT_PALETTE=tokenPalette(DEFAULT_TOKENS);

// Shader uniforms for one frame. The spend guard turns the whole palette red.
export function nebulaUniforms({activity=0,guardTripped=false,t=0,tokens=null}={}){
  const a=clamp01(activity),time=num(t);
  const pal=tokens?tokenPalette(tokens):DEFAULT_PALETTE;
  const p=guardTripped?pal.guard:pal.calm;
  // Ambient only: low base intensity, gentle activity response, faint guard pulse.
  let intensity=0.2+0.35*a;
  if(guardTripped)intensity+=0.04*(0.5+0.5*Math.sin(time*2));
  return {
    time,
    activity:a,
    intensity:Math.min(1,intensity),
    guard:!!guardTripped,
    color1:p.c1.slice(),
    color2:p.c2.slice(),
    bg:p.bg.slice(),
  };
}

const ACTIVITY_TYPES=new Set(['output','core_activity','limits']);
const MAX_EVENTS=64;

const VERT='attribute vec2 p;void main(){gl_Position=vec4(p,0.,1.);}';
const FRAG=`precision mediump float;
uniform vec2 u_res;uniform float u_time,u_intensity,u_activity;uniform vec3 u_c1,u_c2,u_bg;
float h(vec2 p){return fract(sin(dot(p,vec2(127.1,311.7)))*43758.5453);}
float n(vec2 p){vec2 i=floor(p),f=fract(p);vec2 u=f*f*(3.-2.*f);
 return mix(mix(h(i),h(i+vec2(1.,0.)),u.x),mix(h(i+vec2(0.,1.)),h(i+vec2(1.,1.)),u.x),u.y);}
float fbm(vec2 p){float v=0.,a=.5;for(int i=0;i<5;i++){v+=a*n(p);p=p*2.03+vec2(1.7,9.2);a*=.5;}return v;}
void main(){
 vec2 uv=(gl_FragCoord.xy-.5*u_res)/min(u_res.x,u_res.y);float tt=u_time*.03;
 vec2 q=vec2(fbm(uv*1.6+tt),fbm(uv*1.6-tt+3.1));
 float f=fbm(uv*1.8+q*1.7+tt*.5);
 vec3 a=mix(u_bg+u_c1*.06,u_bg+u_c2*.12,q.x);
 vec3 b=mix(u_c1,u_c2,q.y)*.5;
 vec3 col=mix(a,b,f*f*(.2+.4*u_intensity));
 col*=smoothstep(1.4,.2,length(uv));
 float st=step(.9985,h(floor(gl_FragCoord.xy)));
 col+=st*.18*mix(u_c1,u_c2,q.x);
 col+=.006*h(gl_FragCoord.xy+u_time);
 gl_FragColor=vec4(u_bg*.88+col*.4,1.);
}`;

export function mount(HX){
  if(typeof document==='undefined'||typeof window==='undefined')return null;
  const hx=HX&&typeof HX==='object'?HX:null;
  if(!hx)return null;
  if(hx.backdrop)return hx.backdrop;
  const doc=document,win=window,body=doc.body||doc.documentElement;
  const call=(fn,...a)=>{try{return typeof fn==='function'?fn(...a):undefined;}catch(e){console.warn('[mc_backdrop]',e);}};
  const fx=hx.fx||null,ticker=fx&&fx.ticker&&typeof fx.ticker.subscribe==='function'?fx.ticker:null;
  const mq=typeof win.matchMedia==='function'?win.matchMedia('(prefers-reduced-motion: reduce)'):null;
  const reduced=()=>fx&&typeof fx.reduced==='function'?!!fx.reduced():!!(mq&&mq.matches);
  body.classList.add('mc-backdrop');

  // Read nebula colours from :root CSS custom properties (--bg, --cyan, --violet, --red).
  let cachedTokens=null;
  function readTokens(){
    const root=doc.documentElement||body;
    const cs=typeof win.getComputedStyle==='function'?win.getComputedStyle(root):null;
    if(!cs||typeof cs.getPropertyValue!=='function')return DEFAULT_TOKENS;
    const get=k=>String(cs.getPropertyValue(k)||'').trim();
    return {
      bg:get('--bg')||DEFAULT_TOKENS.bg,
      cyan:get('--cyan')||DEFAULT_TOKENS.cyan,
      violet:get('--violet')||DEFAULT_TOKENS.violet,
      red:get('--red')||DEFAULT_TOKENS.red,
    };
  }
  function syncGuard(){
    const on=!!call(hx.spendGuard);
    body.classList.toggle('mc-nebula-guard',on);
    body.classList.toggle('alert',on);
    return on;
  }

  // ---- activity ----
  let events=[];
  const level=now=>{
    if(events.length&&now-events[0]>60000)events=events.filter(t=>now-t<=60000);
    return activityLevel(events,now,4000);
  };

  // ---- nebula ----
  const canvas=doc.createElement('canvas');
  canvas.id='mc-nebula';canvas.className='bg';canvas.setAttribute('aria-hidden','true');
  body.insertBefore(canvas,body.firstChild);
  let gl=null,prog=null,loc=null,unsub=null,phase=0;
  const fallback=on=>{canvas.classList.toggle('mc-nebula-fallback',on);body.classList.toggle('mc-nebula-fallback',on);};

  function init(){
    try{gl=canvas.getContext('webgl',{alpha:false,antialias:false,depth:false,stencil:false,preserveDrawingBuffer:false,powerPreference:'low-power'});}catch(e){gl=null;}
    if(!gl){fallback(true);return false;}
    const sh=(type,src)=>{const s=gl.createShader(type);gl.shaderSource(s,src);gl.compileShader(s);
      if(!gl.getShaderParameter(s,gl.COMPILE_STATUS))throw new Error(gl.getShaderInfoLog(s)||'shader');return s;};
    try{
      prog=gl.createProgram();
      gl.attachShader(prog,sh(gl.VERTEX_SHADER,VERT));gl.attachShader(prog,sh(gl.FRAGMENT_SHADER,FRAG));
      gl.bindAttribLocation(prog,0,'p');gl.linkProgram(prog);
      if(!gl.getProgramParameter(prog,gl.LINK_STATUS))throw new Error(gl.getProgramInfoLog(prog)||'link');
      gl.useProgram(prog);
      const buf=gl.createBuffer();gl.bindBuffer(gl.ARRAY_BUFFER,buf);
      gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,3,-1,-1,3]),gl.STATIC_DRAW); // one fullscreen triangle
      gl.enableVertexAttribArray(0);gl.vertexAttribPointer(0,2,gl.FLOAT,false,0,0);
      loc={};for(const u of ['u_res','u_time','u_intensity','u_activity','u_c1','u_c2','u_bg'])loc[u]=gl.getUniformLocation(prog,u);
    }catch(e){console.warn('[mc_backdrop] nebula disabled',e);gl=null;fallback(true);return false;}
    fallback(true); // canvas stays transparent until its first frame is drawn
    return true;
  }

  // paint(dt,still): one GL frame. still=true renders a static frame (reduced motion) without advancing phase.
  function paint(dt,still){
    if(!gl||gl.isContextLost())return;
    const scale=0.5*Math.min(2,win.devicePixelRatio||1);
    const w=Math.max(1,Math.round((win.innerWidth||1)*scale)),h=Math.max(1,Math.round((win.innerHeight||1)*scale));
    if(canvas.width!==w||canvas.height!==h){canvas.width=w;canvas.height=h;}
    const a=level(Date.now());
    if(!still)phase+=Math.min(dt||0,1000)/1000*(0.5+1.5*a);
    if(!cachedTokens)cachedTokens=readTokens();
    const u=nebulaUniforms({activity:a,guardTripped:syncGuard(),t:phase,tokens:cachedTokens});
    gl.viewport(0,0,w,h);
    gl.uniform2f(loc.u_res,w,h);gl.uniform1f(loc.u_time,u.time);
    gl.uniform1f(loc.u_intensity,u.intensity);gl.uniform1f(loc.u_activity,u.activity);
    gl.uniform3fv(loc.u_c1,u.color1);gl.uniform3fv(loc.u_c2,u.color2);gl.uniform3fv(loc.u_bg,u.bg);
    gl.drawArrays(gl.TRIANGLES,0,3);
    if(canvas.classList.contains('mc-nebula-fallback'))fallback(false);
  }

  // Ticker callback: animated frames only while reduced motion is off.
  // Owner 2026-12-19: the whole console must cost about 1% GPU. The 18px glass blur re-composites over the
  // nebula on every drawn frame, so the nebula redraws at most once per NEBULA_MS (the ticker still runs at its own rate).
  let lastDraw=-Infinity,acc=0;
  function draw(now,dt){
    if(reduced()){stopDraw();paint(0,true);return;}
    acc+=dt||0;
    if(now-lastDraw<NEBULA_MS)return;
    lastDraw=now;const step=acc;acc=0;
    paint(step,false);
  }

  const stopDraw=()=>{if(unsub){unsub();unsub=null;}};
  // Under prefers-reduced-motion: reduce, draw one static frame and subscribe to no frame loop.
  const startDraw=()=>{
    if(!gl)return;
    if(reduced()){stopDraw();paint(0,true);return;}
    if(!unsub&&ticker)unsub=ticker.subscribe(draw);
  };
  // React to the media query's change event: stop or resume animation without a reload.
  const onMotionChange=()=>{if(reduced())stopDraw();startDraw();};
  if(mq){
    if(typeof mq.addEventListener==='function')mq.addEventListener('change',onMotionChange);
    else if(typeof mq.addListener==='function')mq.addListener(onMotionChange);
  }
  canvas.addEventListener('webglcontextlost',e=>{e.preventDefault();stopDraw();fallback(true);});
  canvas.addEventListener('webglcontextrestored',()=>{cachedTokens=null;if(init())startDraw();});
  if(!ticker)fallback(true);
  else if(init())startDraw();

  syncGuard();
  doc.addEventListener('hx:frame',e=>{
    const m=e&&e.detail;if(!m)return;
    syncGuard();
    if(ACTIVITY_TYPES.has(m.type)){
      events.push(Date.now());
      if(events.length>MAX_EVENTS)events.splice(0,events.length-MAX_EVENTS);
    }
  });

  hx.backdrop={
    canvas,
    activity:()=>level(Date.now()),
    palette:()=>tokenPalette(readTokens()),
    toast:(alert,target,opts)=>fx&&typeof fx.toast==='function'?fx.toast(alert,target,opts):null,
    get webgl(){return !!gl;},
  };
  return hx.backdrop;
}
