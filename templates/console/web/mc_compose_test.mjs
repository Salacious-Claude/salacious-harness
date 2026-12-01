import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
const source=await readFile(new URL('./mc_compose.js',import.meta.url),'utf8');
const load=src=>import('data:text/javascript;base64,'+Buffer.from(src).toString('base64'));
const modelSource=await readFile(new URL('./mc_compose_model.js',import.meta.url),'utf8');
const permissionSource=await readFile(new URL('./mc_permissions.js',import.meta.url),'utf8');
const uri=src=>'data:text/javascript;base64,'+Buffer.from(src).toString('base64');
const C=await load(source.replace('./mc_compose_model.js',uri(modelSource)).replace('./mc_permissions.js',uri(permissionSource))),M=await load(modelSource);
for(const [input,expected] of [[41.95019769668579,'42s'],[65,'1m 05s'],[59.9,'1m 00s'],[0,'0s'],[undefined,''],[null,''],['',''],['unknown',''],[Infinity,''],[-1,'']])assert.equal(C.formatElapsed(input),expected);
assert.equal(C.toolLabel({tool:'Bash',target:'echo hello'}),'Bash · echo hello');
assert.equal(C.toolLabel({tool:'Read',input:{file_path:'/tmp/test'}}),'Read · /tmp/test');
assert.equal(C.toolLabel({tool:'toolu_X',target:'toolu_X',outcome:'success'}),'Tool result · success');
assert.equal(C.toolLabel({tool:'Bash',target:'Bash'}),'Bash');
const markdown=C.renderMarkdown('# Heading\n**bold** and *italic* and _also_ and `**literal**`\n- one\n- two\n1. ordered\n```js\n<script>alert("x")</script>\n```\n[good](https://example.com) [bad](javascript:alert(1))');
for(const part of ['<h1>Heading</h1>','<strong>bold</strong>','<em>italic</em>','<em>also</em>','<code>**literal**</code>','<ul><li>one</li><li>two</li></ul>','<ol><li>ordered</li></ol>','<pre><code>&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;</code></pre>','href="https://example.com"'])assert.ok(markdown.includes(part),part);
assert.ok(!markdown.includes('<script>'));assert.ok(!markdown.includes('href="javascript:'));
assert.equal(C.renderMarkdown('<script>alert(1)</script>'),'<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>');
assert.equal(C.renderMarkdown('<img src=x onerror=alert(1)>'),'<p>&lt;img src=x onerror=alert(1)&gt;</p>');
assert.ok(C.renderMarkdown('[quote](https://example.com/"onclick="bad)').includes('&quot;onclick=&quot;bad'));
assert.equal(C.renderMarkdown('```\n**raw** <b>\n```'),'<pre><code>**raw** &lt;b&gt;</code></pre>');
console.log('PASS composer elapsed formatting, tool labels and safe markdown');
assert.equal(C.mount({}),null);
const data=new Map();globalThis.localStorage={getItem:k=>data.get(k)||null,setItem:(k,v)=>data.set(k,v)};
let session='one',generation=1,status='idle',owner='terminal',sent=[];
const HX={session:()=>session,generation:()=>generation,feedRequest:async(type,fields)=>{
  if(type==='aug_send'){sent.push(fields);return {ok:true,state:{state:status},lease:{owner}};}
  return {state:{state:status},lease:{owner},events:[]};}};
let c=C.createComposer(HX,M);c.draft('hello\n/never execute\n!one string');await c.send();
assert.equal(sent.length,0,'send while terminal owns queues the message');assert.equal(c.state.queue.items.length,1);assert.equal(c.state.error,'Take control');
generation++;owner='composer';status='permission';c.draft('held');await c.send();await c.sendNext();assert.equal(sent.length,0,'permission pending holds Send and queue');assert.equal(c.state.text,'held');assert.equal(c.state.queue.items.length,1);
status='idle';await c.refresh();await c.sendNext();assert.equal(sent.length,1);assert.match(sent[0].text,/hello\n\/never execute\n!one string/);
c.draft('keep this');session='changed';await c.send();assert.equal(c.state.error,'session changed','session change keeps draft and refuses send');assert.equal(c.state.text,'keep this');assert.equal(sent.length,1);
session='one';owner='terminal';c.draft('');c.draft('saved queue');await c.send();c.state.auto=true;
c=C.createComposer(HX,M);owner='composer';await c.refresh();assert.equal(c.state.auto,false);assert.equal(sent.length,1,'reload with queue sends nothing');
assert.equal(c.state.queue.items.length,1);c.draft('session draft');session='two';await c.send();assert.equal(c.state.error,'session changed');
// An accepted paste remains visible until the transcript confirms it.
const pendingHX={session:()=> 'pending',generation:()=>1,feedRequest:async type=>type==='aug_send'?{ok:true,deliveries:{[pending.state.queue.items[0].client_id]:'pending'},state:{state:'idle'},lease:{owner:'composer'}}:{state:{state:'idle'},lease:{owner:'composer'}}};
const pending=C.createComposer(pendingHX,M);pending.draft('track me');await pending.send();
assert.equal(pending.state.queue.items[0].pending,true);
let retries=0;pendingHX.feedRequest=async type=>{if(type==='aug_send')retries++;return {state:{state:'idle'},lease:{owner:'composer'},deliveries:{[pending.state.queue.items[0].client_id]:'uncertain'}};};
await pending.refresh();await pending.sendNext();assert.equal(retries,0);assert.equal(pending.state.queue.items[0].uncertain,true);
assert.ok(!source.includes('voice.js'),'voice pane compact and imports no voice.js');
// Backend refusals use plain messages and preserve only genuinely uncertain pastes.
for(const [reason,pasted,message] of [['tmux',false,'Could not send to Terminal'],['tmux',true,'Could not send to Terminal'],['generation',false,'Take control'],['busy',false,'Wait until the session is ready'],['internal_detail',false,'Could not send the message']]){
 const refused=C.createComposer({session:()=>`refused-${reason}-${pasted}`,generation:()=>2,feedRequest:async type=>({ok:type!=='aug_send',reason:type==='aug_send'?reason:undefined,pasted,state:{state:'idle'},lease:{owner:'composer',generation:type==='aug_send'&&reason==='generation'?'1':'2'}})},M);
 refused.draft('hello');await refused.send();
 assert.equal(refused.state.error,message);assert.equal(refused.state.queue.items[0].uncertain,pasted);
 if(!pasted)assert.equal(refused.state.queue.items[0].error,message);
 if(reason==='generation')assert.equal(refused.state.lease.owner,null);
}
let staleSends=0,leaseGeneration='1';
const stale=C.createComposer({session:()=> 'stale',generation:()=>2,feedRequest:async type=>{
 if(type==='aug_take')leaseGeneration='2';
 if(type==='aug_send')staleSends++;
 return {ok:true,state:{state:'idle'},lease:{owner:'composer',generation:leaseGeneration}};
}},M);
stale.draft('after restart');await stale.send();assert.equal(staleSends,0);assert.equal(stale.state.lease.owner,null);assert.equal(stale.state.error,'Take control');
await stale.action('aug_take');await stale.sendNext();assert.equal(staleSends,1);
// Polling empty and terminal leases must preserve ownership and existing errors.
for(const [owner,generation] of [[null,''],['terminal',''],['terminal','1'],['outside','1']]){
 const leaseComposer=C.createComposer({session:()=>`lease-${owner}-${generation}`,generation:()=>2,feedRequest:async()=>({state:{state:'idle'},lease:{owner,generation}})},M);
 leaseComposer.state.error='Keep this error';await leaseComposer.refresh();
 assert.equal(leaseComposer.state.lease.owner,owner);assert.equal(leaseComposer.state.error,'Keep this error');
}
// Interrupt refusals are visible even when the lease itself is current.
for(const reason of ['owner','generation']){
 const interrupted=C.createComposer({session:()=>`interrupt-${reason}`,generation:()=>2,feedRequest:async()=>({ok:false,reason,state:{state:'idle'},lease:{owner:'terminal',generation:'2'}})},M);
 await interrupted.action('aug_interrupt');assert.equal(interrupted.state.error,'Take control');assert.equal(interrupted.state.lease.owner,'terminal');
}
// Failed items wait for manual retries; later failures replace the error and success clears it.
let retryAttempts=0;
const retry=C.createComposer({session:()=> 'manual-retry',generation:()=>2,feedRequest:async type=>{
 const response={state:{state:'idle'},lease:{owner:'composer',generation:'2'}};
 if(type!=='aug_send')return response;
 retryAttempts++;
 if(retryAttempts<3)return {...response,ok:false,reason:retryAttempts===1?'tmux':'busy',pasted:false};
 return {...response,ok:true,deliveries:{[retry.state.queue.items[0].client_id]:'pending'}};
}},{...M,autoSendDue:(status,auto)=>auto});
retry.draft('retry explicitly');await retry.send();const retryItem=retry.state.queue.items[0];
assert.equal(retryItem.error,'Could not send to Terminal');retry.state.auto=true;
await retry.refresh();await retry.refresh();assert.equal(retryAttempts,1);
await retry.sendNext();assert.equal(retryAttempts,2);assert.equal(retryItem.error,'Wait until the session is ready');
await retry.refresh();assert.equal(retryAttempts,2);
await retry.sendNext();assert.equal(retryAttempts,3);assert.equal(retryItem.error,'');assert.equal(retryItem.autoHeld,false);assert.equal(retryItem.pending,true);
// DOM fake exercises the actual handlers and permission renderer.
class Node{
 constructor(tag){this.tag=tag;this.children=[];this.listeners={};this.attributes={};this.hidden=false;this.classList={toggle(){},add(){},remove(){}};}
 append(...nodes){this.children.push(...nodes);}replaceChildren(...nodes){this.children=nodes;}
 setAttribute(k,v){this.attributes[k]=v;}addEventListener(k,fn){this.listeners[k]=fn;}
 removeEventListener(k,fn){if(this.listeners[k]===fn)delete this.listeners[k];}
 focus(){} remove(){this.removed=true;}
}
const walk=n=>[n,...n.children.flatMap(walk)];
const body=new Node('body'),ids=Object.fromEntries(['palette','palette-filter','palette-list'].map(id=>[id,new Node('div')]));
const docEvents=new Set();globalThis.document={body,createElement:t=>new Node(t),addEventListener(name){docEvents.add(name);},removeEventListener(){},getElementById:id=>ids[id],querySelector:()=>walk(body).find(n=>n.className?.includes('mp-overlay')&&!n.removed)};
let registration,domState='idle',domSent=[],requests=[];
const domHX={session:()=> 'dom',conn:()=>({online:true}),panes:{current:()=>({name:'voice'}),register:r=>{registration=r;}},feedRequest:async(type,fields)=>{
 requests.push(type);
 if(type==='aug_send')domSent.push(fields);
 if(type==='aug_refs')return {refs:[{id:'chosen',summary:'reference',path:'file'}]};
 if(type==='permissionsnapshot')return {permissions:[{permission:'p',tool:'Read',detail:'file',deadline:Date.now()/1000+60,capability:'cap',forever_ok:false}]};
 return {ok:true,state:{state:domState},lease:{owner:'composer'}};
}};
// No injected model: exercise the browser boot import branch.
const mounted=await C.mount(domHX);
assert.ok(!docEvents.has('hx:frame'),'composer must not refresh on every frame (aug_stream reply loop)');
const root=registration.el,input=root.children.find(n=>n.tag==='textarea');assert.equal(input.rows,1);assert.equal(root.children[3].hidden,true);
const key=(key,extra={})=>input.listeners.keydown({key,preventDefault(){},...extra});
const settle=async()=>{for(let i=0;i<20;i++)await new Promise(resolve=>setImmediate(resolve));};
input.value='keyboard send';await input.listeners.input();key('Enter');key('Enter');await settle();assert.equal(domSent.length,1);
for(let i=1;i<=4;i++){key(String(i),{altKey:true});assert.equal(mounted.state.intent,['ask','task','bug','rule'][i-1]);}
key('ArrowUp',{ctrlKey:true});assert.equal(mounted.state.text,'keyboard send');
for(const prefix of ['@','#']){input.value=prefix+'ch';await input.listeners.input();root.children[5].children[0].listeners.click();assert.equal(mounted.state.text,prefix+'chosen ');}
const palette=await load(await readFile(new URL('./mc_palette.js',import.meta.url),'utf8'));
// Palette does not expose query + selection callbacks. Exercise its composer adapter.
const other=await C.mount(domHX,{model:M,palette});
const otherRoot=registration.el,otherInput=otherRoot.children.find(n=>n.tag==='textarea');
for(const query of ['./','/']){
 const before=domSent.length;otherInput.value=query;await otherInput.listeners.input();
 const choice=ids['palette-list'].children[0];assert.ok(choice);choice.listeners.click();
 assert.equal(other.state.text,choice.textContent);assert.equal(domSent.length,before);
 assert.equal(ids.palette.hidden,true);
}
const queueNode=otherRoot.children[2];
other.state.queue.add({text:'editable'});other.state.queue.add({text:'uncertain',uncertain:true});other.state.queue.add({text:'pending',pending:true});
other.draft('render');assert.equal(queueNode.children.length,3);
for(const [i,item] of other.state.queue.items.entries())assert.equal(walk(queueNode.children[i]).some(n=>n.textContent==='Edit'),!item.uncertain&&!item.pending);
domState='permission';await other.refresh();await settle();
assert.ok(walk(body).some(n=>n.textContent==='Claude wants to use Read'),'actual permission card is mounted');
assert.ok(walk(body).some(n=>n.textContent==='Allow once'));
assert.equal(walk(otherRoot).find(n=>n.textContent==='Send').disabled,true);
const before=domSent.length;await other.sendNext();assert.equal(domSent.length,before);
domState='idle';await other.refresh();registration.onHide();
// Concurrent direct sends enqueue only once, and reconnect generations preserve queues.
let gen=1,queueSession='queue';
const queueHX={session:()=>queueSession,generation:()=>gen,feedRequest:async type=>({ok:true,state:{state:'idle'},lease:{owner:type==='aug_stream'?'terminal':'composer'}})};
const concurrent=C.createComposer(queueHX,M);concurrent.draft('once');await Promise.all([concurrent.send(),concurrent.send()]);assert.equal(concurrent.state.queue.items.length,1);
gen++;await concurrent.sendNext();assert.equal(concurrent.state.queue.items.length,0,'reconnect preserves queued identity');
concurrent.draft('stay');await concurrent.send();queueSession='different';await concurrent.sendNext();assert.equal(concurrent.state.error,'session changed');assert.equal(concurrent.state.queue.items.length,1);
let streams=0;const slowHX={session:()=> 'slow',generation:()=>1,feedRequest:async type=>{if(type==='aug_stream')streams++;await new Promise(r=>setTimeout(r,5));return {ok:true,state:{state:'idle'},lease:{owner:'composer'}};}};
const slow=C.createComposer(slowHX,M);await Promise.all([slow.refresh(),slow.refresh(),slow.refresh()]);assert.equal(streams,1,'overlapping refreshes share one aug_stream');await slow.refresh();assert.equal(streams,2);
delete globalThis.document;delete globalThis.localStorage;
console.log('PASS composer controller, boot mount, permission card, keyboard, completions, palette insertion, queue rendering and reconnect/session identity');
