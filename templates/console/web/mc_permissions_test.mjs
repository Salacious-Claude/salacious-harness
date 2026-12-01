import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
const src=await readFile(new URL('./mc_permissions.js',import.meta.url),'utf8');
const {mount}=await import('data:text/javascript;base64,'+Buffer.from(src).toString('base64'));
assert.equal(mount({}),null);
class Node {
  constructor(tag){this.tag=tag;this.children=[];this.listeners={};this.disabled=false;this.textContent='';this.isConnected=true;}
  append(...nodes){for(const n of nodes){this.children.push(n);n.parent=this;}}
  setAttribute(k,v){this[k]=v;}
  addEventListener(k,f){(this.listeners[k]??=[]).push(f);}
  removeEventListener(k,f){this.listeners[k]=(this.listeners[k]||[]).filter(x=>x!==f);}
  emit(k,e={}){for(const f of this.listeners[k]||[])f(e);}
  focus(){document.activeElement=this;}
  remove(){this.parent.children=this.parent.children.filter(n=>n!==this);this.isConnected=false;}
  set innerHTML(_){throw Error('HTML injection');}
}
globalThis.document=new Node('document');document.body=new Node('body');const original=new Node('input');document.activeElement=original;document.createElement=tag=>new Node(tag);
const timers=new Map();let timerId=0;globalThis.setInterval=(fn,ms)=>{timers.set(++timerId,{fn,ms});return timerId;};globalThis.clearInterval=id=>timers.delete(id);
const calls=[];let snapshot=[],failure=null,hold=null;
const api=mount({conn:()=>({online:true}),permissionRequest:async(type,data)=>{calls.push({type,data});if(type==='permissiondecide'){if(failure)throw Error(failure);if(hold)await hold;}return {permissions:snapshot};}});
const flush=async()=>{for(let i=0;i<12;i++)await Promise.resolve();};
const frame=p=>document.emit('hx:frame',{detail:p});
const prompt=(id,extra={})=>({type:'permission',permission:id,capability:'cap-'+id,tool:'Bash',project_name:'Project',session_id:'123456789',label:'Run command',detail:'<img src=x onerror=evil()>',deadline:Date.now()/1000+60,forever_ok:false,...extra});
const nodes=()=>{const walk=n=>[n,...n.children.flatMap(walk)];return walk(document.body);};
const button=text=>nodes().find(n=>n.tag==='button'&&n.textContent===text);
const box=()=>nodes().find(n=>n.role==='dialog');
await flush();assert.deepEqual(calls.map(c=>c.type),['permissionready','permissionsnapshot']);
for(const t of timers.values())if(t.ms===4000)t.fn();await flush();assert.equal(calls.at(-1).type,'permissionready');
frame(prompt('first'));assert(box());assert(button('Allow always').disabled);assert.equal(document.activeElement,box());assert.equal(nodes().find(n=>n.tag==='pre').textContent,'<img src=x onerror=evil()>');
frame(prompt('second',{forever_ok:true,deadline:Date.now()/1000+30}));assert(nodes().some(n=>n.textContent==='1 of 2'));
const decides=()=>calls.filter(c=>c.type==='permissiondecide').length,before=decides();
for(const kind of ['keydown','keypress','keyup'])for(const key of ['Enter',' ','Escape','Tab','y','1']){let prevented=false,stopped=false;document.emit(kind,{key,preventDefault(){prevented=true;},stopImmediatePropagation(){stopped=true;},stopPropagation(){}});assert(prevented&&stopped,kind+' '+key+' not swallowed');}
await flush();assert.equal(decides(),before);assert(box());assert.equal(document.activeElement,box());
assert(nodes().find(n=>n.className==='mp-overlay console-overlay'));
failure='invalid or expired permission decision';button('Allow once').emit('click');await flush();assert(box());assert(nodes().some(n=>n.textContent===failure));failure=null;
let release;hold=new Promise(r=>release=r);button('Deny').emit('click');await flush();assert(button('Allow once').disabled);assert.deepEqual(calls.at(-1),{type:'permissiondecide',data:{permission:'first',capability:'cap-first',decision:'deny'}});release();hold=null;await flush();assert(box());assert.equal(button('Allow always').disabled,false);
button('Allow always').emit('click');await flush();assert.deepEqual(calls.at(-1).data,{permission:'second',capability:'cap-second',decision:'forever'});assert(!box());assert.equal(document.activeElement,original);
for(const k of ['keydown','keypress','keyup'])assert.equal((document.listeners[k]||[]).length,0,k+' still blocked after close');
frame(prompt('once'));button('Allow once').emit('click');await flush();assert.deepEqual(calls.at(-1).data,{permission:'once',capability:'cap-once',decision:'once'});assert(!box());
frame(prompt('resolved'));frame({type:'permissionresolved',permission:'resolved'});assert(!box());
snapshot=[prompt('snapshot')];document.emit('hx:conn',{detail:{online:false}});document.emit('hx:conn',{detail:{online:true}});await flush();assert.equal(calls.at(-1).type,'permissionsnapshot');assert(box());
frame({type:'permissionresolved',permission:'snapshot'});frame(prompt('expired',{deadline:Date.now()/1000+.001}));const oldNow=Date.now;Date.now=()=>oldNow()+1000;for(const t of timers.values())if(t.ms===1000)t.fn();Date.now=oldNow;assert(!box());
api.dispose();assert.equal(timers.size,0);
console.log('PASS permissions: keyboard blocked while open, dialog, queue, decisions, errors, focus, heartbeat, reconnect, expiry, text safety');
