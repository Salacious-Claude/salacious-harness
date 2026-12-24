// mc_boot: loads the mc_* modules in a fixed order. No static imports.
// `document`/`window` are touched only behind a `typeof document !== 'undefined'` guard.

export const MANIFEST=Object.freeze(['fx','layout','header','rail','panes','review','route','colab','tickets','office','queue','compose','session_view','session_input','dock','palette','new_session','project_actions','backdrop']);

const defaultWarn=(...args)=>{try{console.warn('[mc_boot]',...args);}catch(e){}};

function defaultAddStyle(name){
  if(typeof document==='undefined')return;
  const href=new URL('./mc_'+name+'.css',import.meta.url).href;
  if([...document.querySelectorAll('link[rel="stylesheet"]')].some(l=>l.href===href))return;
  const link=document.createElement('link');
  link.rel='stylesheet';
  link.href=href;
  link.dataset.mc=name;
  document.head.appendChild(link);
}

const defaultImporter=name=>import('./mc_'+name+'.js');

// Sequential and tolerant: each name gets its stylesheet, then its module is
// imported and mount(hx) is awaited. A failure is warned and skipped.
export async function bootModules(manifest=MANIFEST,{importer=defaultImporter,addStyle=defaultAddStyle,warn=defaultWarn,hx={}}={}){
  const mounted=[];
  for(const name of manifest||[]){
    try{addStyle(name);}catch(e){warn('style mc_'+name+'.css failed',e);}
    try{
      const mod=await importer(name);
      if(!mod||typeof mod.mount!=='function')throw new Error('mc_'+name+'.js has no mount export');
      await mod.mount(hx);
      mounted.push(name);
    }catch(e){
      warn('skipped mc_'+name+'.js',e);
    }
  }
  return mounted;
}

// Resolves {hx, timedOut}. Polls get() until it returns an object or timeout ms pass.
export function waitForHX({get=()=>undefined,timeout=5000,interval=50,now=()=>Date.now(),schedule=(fn,ms)=>setTimeout(fn,ms)}={}){
  const start=now();
  return new Promise(resolve=>{
    const poll=()=>{
      const hx=get();
      if(hx&&typeof hx==='object')return resolve({hx,timedOut:false});
      if(now()-start>=timeout)return resolve({hx:{},timedOut:true});
      schedule(poll,interval);
    };
    poll();
  });
}

if(typeof document!=='undefined'&&typeof window!=='undefined'&&!window.__mcBoot){
  window.__mcBoot=waitForHX({get:()=>window.HX}).then(({hx,timedOut})=>{
    if(timedOut)defaultWarn('window.HX not ready after 5 s; booting with {}');
    return bootModules([...MANIFEST,'footer','permissions'],{hx});
  });
  import('./mc_snow.js').then(m=>m.startSnow()).catch(e=>defaultWarn('skipped mc_snow.js',e));
}
