// mc_office: the Office full view. office_view.js is mounted only while the view is shown; every listener and
// observer below is added in open() and removed in close(), so a closed Office costs nothing.
import {mountOffice as defaultMountOffice} from './office_view.js';

// The source contract of mountOffice() on top of the console API: the last inventory plus its live frames.
export function hxSource(HX,doc=globalThis.document){
  return {
    snapshot:()=>HX.sessions(),
    subscribe(fn){
      const onFrame=e=>{if(e.detail?.type==='inventory')fn(e.detail.sessions);};
      doc.addEventListener('hx:frame',onFrame);
      return ()=>doc.removeEventListener('hx:frame',onFrame);
    },
  };
}

export function mount(hx,{doc=globalThis.document,mountOffice=defaultMountOffice}={}){
  const routeView=doc?.getElementById('routeview');
  if(!routeView)return null;
  const win=doc.defaultView;
  // Reading localStorage throws when the browser blocks it; the desks are then not saved.
  const storage=(()=>{try{return win.localStorage||null;}catch(e){return null;}})();

  const view=doc.createElement('section');
  view.id='officeview';
  view.className='officeview';
  view.hidden=true;
  view.setAttribute('aria-label','Office');
  const main=doc.querySelector?.('main');
  if(main)main.append(view);
  else routeView.after(view);

  let office=null;
  let cleanups=[];
  function listen(target,type,fn){
    if(!target)return;
    target.addEventListener(type,fn);
    cleanups.push(()=>target.removeEventListener(type,fn));
  }
  // Another full view that becomes visible closes this one.
  function closeWhenShown(other){
    if(!other||!win?.MutationObserver)return;
    const observer=new win.MutationObserver(()=>{if(!other.hidden)close();});
    observer.observe(other,{attributes:true,attributeFilter:['hidden']});
    cleanups.push(()=>observer.disconnect());
  }

  function onOpen(row){
    hx.open(row.session);
    hx.panes?.setLayout?.('focus');
    close();
  }

  function open(){
    if(!view.hidden)return;
    hx.routeView?.close();
    hx.colabView?.close();
    hx.ticketsView?.close();
    // Shown before the mount, because mountOffice() measures the element.
    view.hidden=false;
    doc.body.classList.add('office-on');
    try{
      office=mountOffice(view,hxSource(hx,doc),{onOpen,storage});
    }catch(error){
      close();
      throw error;
    }
    for(const id of ['routeview','colabview','ticketsview'])closeWhenShown(doc.getElementById(id));
    listen(doc.getElementById('layouts'),'click',event=>{
      if(event.target.closest('button[data-l]'))close();
    });
    listen(doc,'keydown',event=>{if(event.key==='Escape')close();});
  }

  function close(){
    if(view.hidden)return;
    view.hidden=true;
    doc.body.classList.remove('office-on');
    for(const cleanup of cleanups)cleanup();
    cleanups=[];
    const mounted=office;
    office=null;
    mounted?.unmount();
    // The workspace is visible again: let the terminal refit.
    if(win?.Event)win.dispatchEvent(new win.Event('resize'));
  }

  const isOpen=()=>!view.hidden;
  const toggle=()=>isOpen()?close():open();
  hx.officeView={open,close,toggle,isOpen};
  return hx.officeView;
}
