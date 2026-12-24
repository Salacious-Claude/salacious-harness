// Run with: node mc_office_test.mjs
import assert from 'node:assert/strict';
import {hxSource,mount} from './mc_office.js';

class FakeTarget{
  constructor(){this.listeners=[];}
  addEventListener(type,fn){this.listeners.push({type,fn});}
  removeEventListener(type,fn){this.listeners=this.listeners.filter(l=>l.type!==type||l.fn!==fn);}
  count(type){return this.listeners.filter(l=>l.type===type).length;}
  fire(type,event={}){for(const l of [...this.listeners])if(l.type===type)l.fn(event);}
}

function makeRig(){
  const calls=[],mounts=[],observers=[],classes=new Set();
  const doc=new FakeTarget();
  const layouts=new FakeTarget();
  const nodes={layouts};
  for(const id of ['routeview','colabview','ticketsview'])nodes[id]={id,hidden:true};
  const main={append(node){nodes[node.id]=node;}};
  const localStorage={getItem:()=>null,setItem(){}};
  Object.assign(doc,{
    body:{classList:{add:c=>classes.add(c),remove:c=>classes.delete(c)}},
    getElementById:id=>nodes[id]||null,
    querySelector:sel=>sel==='main'?main:null,
    createElement:()=>({setAttribute(){}}),
    defaultView:{
      localStorage,
      Event:class{constructor(type){this.type=type;}},
      dispatchEvent(event){calls.push(['window',event.type]);},
      MutationObserver:class{
        constructor(fn){this.fn=fn;this.live=false;observers.push(this);}
        observe(target){this.target=target;this.live=true;}
        disconnect(){this.live=false;}
      },
    },
  });
  const rows=[{session:'$1',name:'one'}];
  const hx={
    sessions:()=>rows,
    open:(...args)=>calls.push(['open',...args]),
    panes:{setLayout:name=>calls.push(['layout',name])},
  };
  for(const name of ['routeView','colabView','ticketsView'])hx[name]={close:()=>calls.push(['close',name])};
  // Subscribes like the real office view, so a missed unmount() leaves a listener on the document.
  const mountOffice=(el,source,opts)=>{
    calls.push(['mount']);
    const off=source.subscribe(()=>{});
    const entry={el,source,opts,hiddenAtMount:el.hidden,unmounts:0};
    mounts.push(entry);
    return {unmount(){entry.unmounts+=1;calls.push(['unmount']);off();}};
  };
  const api=mount(hx,{doc,mountOffice});
  const show=id=>{
    nodes[id].hidden=false;
    for(const o of observers)if(o.live&&o.target===nodes[id])o.fn();
  };
  return {api,calls,classes,doc,hx,layouts,localStorage,mounts,nodes,observers,rows,show};
}

function test_adapter_subscribe_unsubscribe(){
  const doc=new FakeTarget();
  const rows=[{session:'$1'}],next=[{session:'$2'}],got=[];
  const had=Object.getOwnPropertyDescriptor(globalThis,'document');
  globalThis.document=doc;
  try{
    const source=hxSource({sessions:()=>rows});
    assert.equal(source.snapshot(),rows);
    const off=source.subscribe(sessions=>got.push(sessions));
    assert.equal(doc.count('hx:frame'),1);
    doc.fire('hx:frame',{detail:{type:'inventory',sessions:next}});
    assert.equal(got.length,1);
    assert.equal(got[0],next);
    doc.fire('hx:frame',{detail:{type:'status',sessions:rows}});
    doc.fire('hx:frame',{detail:{type:'output'}});
    assert.equal(got.length,1,'other frame types are ignored');
    off();
    assert.equal(doc.count('hx:frame'),0);
    doc.fire('hx:frame',{detail:{type:'inventory',sessions:rows}});
    assert.equal(got.length,1,'no call after the remover ran');
  }finally{
    if(had)Object.defineProperty(globalThis,'document',had);
    else delete globalThis.document;
  }
}

function test_mount_only_while_shown(){
  const {api,calls,classes,doc,hx,localStorage,mounts,nodes,observers,rows}=makeRig();
  assert.equal(hx.officeView,api);
  assert.equal(mounts.length,0,'mount(hx) does not mount the office');
  assert.equal(api.isOpen(),false);
  assert.equal(nodes.officeview.hidden,true);
  assert.equal(doc.listeners.length,0);
  assert.equal(observers.length,0);

  hx.officeView.open();
  assert.equal(mounts.length,1);
  assert.deepEqual(calls,[['close','routeView'],['close','colabView'],['close','ticketsView'],['mount']]);
  assert.equal(api.isOpen(),true);
  assert.equal(nodes.officeview.hidden,false);
  assert.ok(classes.has('office-on'));
  assert.equal(mounts[0].el,nodes.officeview);
  assert.equal(mounts[0].hiddenAtMount,false,'the view is shown before it is measured');
  assert.equal(mounts[0].source.snapshot(),rows);
  assert.equal(mounts[0].opts.storage,localStorage);

  hx.officeView.open();
  assert.equal(mounts.length,1,'a second open() does not mount again');
}

function test_unmount_on_close(){
  const {api,classes,doc,hx,layouts,mounts,nodes,observers,show}=makeRig();
  const assertClosed=n=>{
    assert.equal(mounts.length,n);
    assert.equal(mounts[n-1].unmounts,1);
    assert.equal(api.isOpen(),false);
    assert.equal(nodes.officeview.hidden,true);
    assert.equal(classes.has('office-on'),false);
    assert.equal(doc.count('hx:frame'),0);
    assert.equal(doc.listeners.length,0);
    assert.equal(layouts.listeners.length,0);
    assert.ok(observers.every(o=>!o.live));
  };
  hx.officeView.open();
  assert.equal(doc.count('hx:frame'),1);
  hx.officeView.close();
  assertClosed(1);
  hx.officeView.close();
  assertClosed(1);

  api.toggle();
  assert.equal(api.isOpen(),true);
  api.toggle();
  assertClosed(2);

  api.open();
  doc.fire('keydown',{key:'a'});
  assert.equal(api.isOpen(),true);
  doc.fire('keydown',{key:'Escape'});
  assertClosed(3);

  api.open();
  layouts.fire('click',{target:{closest:sel=>sel==='button[data-l]'?{}:null}});
  assertClosed(4);

  let n=4;
  for(const id of ['routeview','colabview','ticketsview']){
    api.open();
    show(id);
    assertClosed(++n);
    nodes[id].hidden=true;
  }
}

function test_on_open(){
  const {api,calls,mounts}=makeRig();
  api.open();
  calls.length=0;
  mounts[0].opts.onOpen({session:'$7',name:'seven'});
  assert.deepEqual(calls,[['open','$7'],['layout','focus'],['unmount'],['window','resize']]);
  assert.equal(mounts[0].unmounts,1);
  assert.equal(api.isOpen(),false);
}

const tests=[
  test_adapter_subscribe_unsubscribe,
  test_mount_only_while_shown,
  test_unmount_on_close,
  test_on_open,
];

let failed=0;
for(const test of tests){
  try{
    test();
    console.log(`ok ${test.name}`);
  }catch(error){
    failed+=1;
    console.error(`FAIL ${test.name}`);
    console.error(error);
  }
}
if(failed>0)process.exit(1);
