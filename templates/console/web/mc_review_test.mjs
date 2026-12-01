import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
const src=await readFile(new URL('./mc_review.js',import.meta.url),'utf8');
const R=await import('data:text/javascript;base64,'+Buffer.from(src).toString('base64'));
assert.equal(R.mount({}),null);
assert.ok(!/^\s*import\s/m.test(src));
const natural={left:0,top:0,width:1600,height:900},small={left:10,top:30,width:400,height:225};
const pin=R.normalizePin(1000,225,natural);
assert.deepEqual(pin,{x:.625,y:.25});
assert.deepEqual(R.normalizePin(...Object.values(R.denormalizePin(pin,small)),small),pin);
assert.deepEqual(R.denormalizePin(pin,natural),{x:1000,y:225});
assert.deepEqual(R.normalizePin(-10,1000,natural),{x:0,y:1});
const a={source:'a',path:'a.png',mtime:1,kind:'image',sha256:'a'},b={source:'a',path:'b.png',mtime:2,kind:'image',sha256:'b'};
assert.deepEqual(R.groupImages([{...a,source:'z'},a,b]).map(g=>[g.source,g.images.map(i=>i.path)]),[['a',['b.png','a.png']],['z',['a.png']]]);
assert.deepEqual(R.markComments([{image:a.path,sha256:'old'},{image:'gone',sha256:'x'},{image:b.path,sha256:'b'}],[a,b]).map(c=>[c.stale,c.missing]),[[true,false],[false,true],[false,false]]);
const deferred=()=>{let resolve;const promise=new Promise(r=>resolve=r);return {promise,resolve};};
let session='A',calls=[],pending=[];
const review=R.createReview({session:()=>session,uuid:()=> 'draft-id',request:(type,data)=>{if(type==='review_completed')return Promise.resolve({assets:[]});calls.push({type,data});const d=deferred();pending.push(d);return d.promise;}});
const load=review.refresh();
session='B';review.sync();
pending[0].resolve({assets:[a]});pending[1].resolve({comments:[]});await load;
assert.deepEqual(review.state.images,[]);
// The accessor alone also invalidates replies before an event announces the switch.
const switched=review.refresh();session='C';pending[2].resolve({assets:[a]});pending[3].resolve({comments:[]});await switched;
assert.deepEqual(review.state.images,[]);
review.sync();
const failed=review.refresh();pending[4].resolve({error:'offline'});pending[5].resolve({comments:[]});await failed;
assert.equal(review.state.error,'offline');
const retry=review.refresh();pending[6].resolve({assets:[a,b]});pending[7].resolve({comments:[]});await retry;
assert.equal(review.state.error,'');assert.equal(review.state.images.length,2);
const first=review.open(a),second=review.open(b);
pending[9].resolve({mime:'image/png',data_b64:'new'});await second;
pending[8].resolve({mime:'image/png',data_b64:'old'});await first;
assert.equal(review.state.data,'data:image/png;base64,new');
const bad=review.open(a);pending[10].resolve({error:'stale'});await new Promise(resolve=>setImmediate(resolve));pending[11].resolve({assets:[a,b]});pending[12].resolve({comments:[]});await bad;pending.splice(11,2);
assert.match(review.state.imageError,/changed since the list was loaded; refresh/);
const again=review.open(a);pending[11].resolve({mime:'image/png',data_b64:'ok'});await again;
assert.equal(review.state.imageError,'');review.pin(pin);
const draft=review.state.drafts[0];draft.text='Keep this';
const save=review.save(draft);pending[12].resolve({error:'disk full'});await save;
assert.equal(review.state.drafts[0].text,'Keep this');assert.equal(draft.error,'disk full');assert.equal(draft.saving,false);
session='away';review.sync();assert.equal(review.state.drafts.length,0);
session='C';review.sync();assert.equal(review.state.drafts[0].text,'Keep this');
const saved=review.save(draft);pending[13].resolve({record:{...draft,status:'open'}});await saved;
assert.equal(review.state.drafts.length,0);assert.equal(review.state.comments.length,1);
// A save reply after another image was opened (same session) still lands.
const reopen=review.open(a);pending[14].resolve({mime:'image/png',data_b64:'ok'});await reopen;
review.pin(pin);const late=review.state.drafts[0];late.text='late';
const lateSave=review.save(late),otherOpen=review.open(b);
pending[15].resolve({record:{...late,status:'open'}});await lateSave;
assert.equal(review.state.drafts.length,0);assert.equal(review.state.comments[0].text,'late');
// A reply whose sha differs from the listed one is refused.
pending[16].resolve({mime:'image/png',sha256:'changed',data_b64:'x'});await new Promise(resolve=>setImmediate(resolve));pending[17].resolve({assets:[a,b]});pending[18].resolve({comments:[]});await otherOpen;
assert.match(review.state.imageError,/changed/);assert.equal(review.state.data,null);
// A project root change under the same session invalidates pending work too.
let project='one';const waiting=deferred();
const projectReview=R.createReview({session:()=> 'same',context:()=>project,request:()=>waiting.promise});
const projectLoad=projectReview.refresh();project='two';
waiting.resolve({assets:[a],comments:[]});await projectLoad;
assert.deepEqual(projectReview.state.images,[]);
// Mount and exercise real event handlers using a minimal DOM fake.
class Node{
  constructor(tag){this.tag=tag;this.children=[];this.listeners={};this.style={};this.attributes={};}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){for(const node of this.querySelectorAll('audio'))node.pause();this.children=nodes;}
  setAttribute(k,v){this.attributes[k]=v;}
  getAttribute(k){return this.attributes[k];}
  focus(){globalThis.document.activeElement=this;}
  querySelectorAll(selector){const nodes=this.children.flatMap(n=>[n,...n.querySelectorAll()]);return !selector?nodes:selector==='[data-focus-key]'?nodes.filter(n=>n.attributes['data-focus-key']):nodes.filter(n=>n.tag===selector);}
  pause(){this.paused=true;}
  load(){this.loaded=true;}
  removeAttribute(key){delete this.attributes[key];delete this[key];}
  setSelectionRange(start,end){this.selectionStart=start;this.selectionEnd=end;}
  addEventListener(k,fn){this.listeners[k]=fn;}
  getBoundingClientRect(){return small;}
}
const events={};globalThis.document={createElement:tag=>new Node(tag),addEventListener:(k,fn)=>{events[k]=fn;}};
let registration;
const mounted=R.mount({session:()=> 'mounted',panes:{register:r=>{registration=r;}},feedRequest:async type=>type==='review_queue'?{assets:[a]}:type==='review_comments'?{comments:[]}:type==='review_completed'?{assets:[]}:{mime:'image/png',data_b64:'ok'}});
registration.onShow();await mounted.refresh();await mounted.open(a);
const root=registration.el;
assert.equal(registration.id,'review');
const find=(n,p)=>p(n)?n:n.children.map(c=>find(c,p)).find(Boolean);
assert.equal(find(root,n=>n.tag==='img').src,'data:image/png;base64,ok');
let img=find(root,n=>n.className==='image-large');
img.listeners.click({clientX:90,clientY:70});assert.equal(mounted.state.drafts.length,0);
const toggle=find(root,n=>n.tag==='button'&&n.textContent==='Comment');toggle.listeners.click();
globalThis.crypto ||= {randomUUID:()=> 'dom-pin'};
img=find(root,n=>n.className==='image-large');img.listeners.click({clientX:90,clientY:70});
assert.equal(mounted.state.drafts.length,1);
assert.ok(find(root,n=>n.className==='review-pin'),'pin renders on the image');
assert.ok(find(root,n=>n.className==='review-comment review-inline'));
root.listeners.keydown({key:'Escape',stopPropagation(){}});
assert.equal(find(root,n=>n.className==='review-comment review-inline'),undefined);
assert.equal(mounted.state.drafts.length,1,'Escape keeps the draft');
toggle.listeners.click();assert.ok(find(root,n=>n.className==='review-pin'),'pin remains in viewer mode');
img=find(root,n=>n.className==='image-large');
// Avoid relying on Node crypto availability for this DOM check.
img.listeners.error();assert.equal(mounted.state.imageError,'Could not display image');
assert.ok(find(root,n=>n.tag==='button'&&n.textContent==='Retry image'));
let prevented=false;
root.listeners.keydown({key:'ArrowRight',target:{tagName:'SECTION'},preventDefault(){prevented=true;},stopPropagation(){}});
assert.ok(prevented,'Right switches images');
registration.onHide();delete globalThis.document;
const feedCalls=[];
const feeds=R.createReview({session:()=> 'feeds',request:async type=>{feedCalls.push(type);return type==='review_queue'?{assets:[a]}:type==='review_completed'?{assets:[]}:{comments:[]};}});
await feeds.refresh();assert.equal(feeds.state.images.length,1);
assert.ok(!feedCalls.includes('images'));

// More images than the thumbnail budget must settle, without fetching/evicting a displayed thumbnail.
const many=Array.from({length:65},(_,i)=>({...a,path:`image-${i}.png`,sha256:`sha-${i}`}));
const imageRequests=[];let bulkRegistration,bulkRefreshes=0;
globalThis.document={createElement:tag=>new Node(tag),addEventListener(){},activeElement:null};
const bulk=R.mount({session:()=> 'bulk',panes:{register:r=>{bulkRegistration=r;}},feedRequest:async(type,data)=>{
  if(type==='review_queue'){bulkRefreshes++;return {assets:many};}
  if(type==='review_comments')return {comments:[]};
  if(type==='review_completed')return {assets:[]};
  if(type==='images')return {assets:[]};
  const wait=deferred();imageRequests.push({data,wait});return wait.promise;
}});
await bulk.refresh();assert.equal(imageRequests.length,40,'fetches share the 40-entry cache budget');
const bulkRoot=bulkRegistration.el;
const opening=bulk.open(many[0]);
assert.equal(imageRequests.length,41,'large image request is separate from thumbnails');
imageRequests[40].wait.resolve({mime:'image/png',data_b64:'large'});await opening;
const largeBefore=find(bulkRoot,n=>n.className==='image-large');largeBefore.focus();
const thumbBefore=find(bulkRoot,n=>n.tag==='nav').children[0].children[0];
const optionsBefore=find(bulkRoot,n=>n.tag==='select').children;
imageRequests[0].wait.resolve({mime:'image/png',data_b64:'thumb'});
await new Promise(resolve=>setImmediate(resolve));
assert.equal(thumbBefore.src,'data:image/png;base64,thumb','completion updates the existing thumbnail');
assert.equal(find(bulkRoot,n=>n.className==='image-large'),largeBefore,'thumbnail completion never rebuilds the viewer');
assert.equal(globalThis.document.activeElement,largeBefore,'thumbnail completion preserves focus');
assert.equal(find(bulkRoot,n=>n.tag==='nav').children[0].children[0],thumbBefore);
imageRequests[1].wait.resolve({mime:'image/svg+xml',data_b64:'invalid'});
for(const {wait} of imageRequests.slice(2,40))wait.resolve({mime:'image/png',data_b64:'thumb'});
await new Promise(resolve=>setImmediate(resolve));
assert.equal(find(bulkRoot,n=>n.tag==='nav').children[1].children[0].src,undefined,'thumbnail MIME whitelist matches the viewer');
for(let i=0;i<3;i++)await bulk.refresh();
assert.equal(imageRequests.length,41,'unchanged refreshes neither evict nor refetch displayed thumbnails');
assert.equal(find(bulkRoot,n=>n.className==='image-large'),largeBefore,'unchanged poll preserves image');
assert.equal(find(bulkRoot,n=>n.tag==='select').children,optionsBefore,'unchanged poll preserves open select options');
let escaped=false;bulkRoot.listeners.keydown({key:'Escape',stopPropagation(){escaped=true;}});
assert.equal(escaped,false,'Escape propagates when no inline draft is active');
const bulkToggle=find(bulkRoot,n=>n.textContent==='Comment');bulkToggle.listeners.click();
find(bulkRoot,n=>n.className==='image-large').listeners.click({clientX:90,clientY:70});
bulk.state.selected={...bulk.state.selected,sha256:'changed'};bulkToggle.listeners.click();
assert.ok(find(bulkRoot,n=>n.textContent==='stale image'),'drafts without a current-image dot have a stale badge');
bulk.state.drafts[0].asset='another.png';bulkToggle.listeners.click();
assert.ok(find(bulkRoot,n=>n.textContent==='1 unsaved on other images'),'header counts drafts on other images');
// The actual scheduled callback must keep polling paused for drafts on any image.
const originalInterval=globalThis.setInterval,originalClear=globalThis.clearInterval;
let tick;globalThis.setInterval=fn=>{tick=fn;return 1;};globalThis.clearInterval=()=>{};
bulkRegistration.onShow();await new Promise(resolve=>setImmediate(resolve));
const pausedRequests=bulkRefreshes;
tick();await new Promise(resolve=>setImmediate(resolve));
assert.equal(bulkRefreshes,pausedRequests,'scheduled poll stays paused for drafts on another image');
bulkRegistration.onHide();globalThis.setInterval=originalInterval;globalThis.clearInterval=originalClear;
delete globalThis.document;
console.log('PASS bounded thumbnail fetches, in-place completion, MIME, polling focus, Escape and stale drafts');
console.log('PASS review geometry, grouping, stale/missing, project/image races, retry, drafts, DOM mount');

// Exercise the public controller against an in-memory v2 backend.
const audio={path:'voice.ogg',kind:'audio',sha256:'audio',open:0};
const text={path:'notes.txt',kind:'text',sha256:'text',open:0};
let queue=[a,audio,text],completed=[],records=[],approvalError='',serial=0;
const v2calls=[],snapshots=[];
const v2=R.createReview({session:()=> 'v2',uuid:()=>`v2-${++serial}`,changed:s=>snapshots.push({selected:s.selected?.path,data:s.data,text:s.text,range:s.range}),request:async(type,data)=>{
  v2calls.push({type,data});
  if(type==='review_queue')return {assets:queue,setup:'Review roots',truncated:true};
  if(type==='review_completed')return {assets:completed};
  if(type==='review_comments')return {comments:records};
  if(type==='review_asset')return data.path===audio.path?{mime:'audio/ogg',sha256:audio.sha256,data_b64:'YQ=='}:data.path===text.path?{mime:'text/plain',sha256:text.sha256,data_b64:Buffer.from('α\n<script>alert(1)</script>\nlast').toString('base64')}:{mime:'image/png',sha256:a.sha256,data_b64:'aQ=='};
  if(type==='review_save'){const record={...data.record,status:'open'};records.push(record);return {record};}
  if(type==='review_status'){const record={...records.find(c=>c.id===data.id),status:data.status};records=records.map(c=>c.id===record.id?record:c);return {record};}
  if(type==='review_approve'){
    if(approvalError)return {error:approvalError};
    const row=queue.find(row=>row.path===data.asset);queue=queue.filter(item=>item!==row);completed.unshift({...row,approved_at:'now'});return {approval:{}};
  }
  if(type==='review_reopen'){queue.push(completed.find(row=>row.path===data.asset));completed=completed.filter(row=>row.path!==data.asset);return {ok:true};}
  throw Error(`Unexpected request ${type}`);
}});
await v2.refresh();assert.equal(v2.state.images.length,3);assert.equal(v2.state.setup,'Review roots');assert.ok(v2.state.truncated);
await v2.open(a);v2.pin({x:.2,y:.8});assert.deepEqual(v2.state.drafts[0].anchor,{x:.2,y:.8});
assert.match(v2.approveReason(),/draft/i);await v2.approve();assert.ok(!v2calls.some(c=>c.type==='review_approve'));
const imageDraft=v2.state.drafts[0];imageDraft.text='Image note';await v2.save(imageDraft);
assert.deepEqual(v2calls.find(c=>c.type==='review_save').data.record,{id:imageDraft.id,asset:a.path,kind:'image',sha256:a.sha256,anchor:{x:.2,y:.8},text:'Image note'});
assert.match(v2.approveReason(),/comments/i);await v2.approve();assert.ok(!v2calls.some(c=>c.type==='review_approve'));
await v2.status(v2.state.comments[0],'claimed');assert.match(v2.approveReason(),/comments/i);
await v2.status(v2.state.comments[0],'done');assert.equal(v2.approveReason(),'');
approvalError='approval denied';await v2.approve();assert.equal(v2.state.error,'approval denied');assert.equal(v2.state.selected.path,a.path);assert.equal(v2.state.images.length,3);
approvalError='';await v2.approve();assert.equal(v2.state.images.length,2);assert.equal(v2.state.completed[0].path,a.path);assert.equal(v2.state.selected.path,audio.path);
assert.ok(snapshots.some(s=>!s.selected&&s.data===null&&s.text===null&&s.range===null));
assert.deepEqual(v2calls.filter(c=>c.type==='review_approve').at(-1).data,{session:'v2',asset:a.path,sha256:a.sha256});
v2.pin({t:83.25});assert.deepEqual(v2.state.drafts.at(-1).anchor,{t:83.25});await v2.save(v2.state.drafts.at(-1));
await v2.open(text);assert.equal(v2.state.text,'α\n<script>alert(1)</script>\nlast');
v2.selectLine(3);v2.selectLine(1,true);assert.deepEqual(v2.state.range,{start:3,line:1,end:3});
v2.pin(v2.state.range);assert.deepEqual(v2.state.drafts.at(-1).anchor,{line:1,end:3});await v2.save(v2.state.drafts.at(-1));
await v2.open(v2.state.completed[0]);const before=v2.state.drafts.length;v2.pin({x:.5,y:.5});assert.equal(v2.state.drafts.length,before);
await v2.reopen();assert.equal(v2.state.completed.length,0);assert.ok(v2.state.images.some(row=>row.path===a.path));assert.equal(v2.state.data,null);
assert.ok(!v2calls.some(c=>['images','image','review_images','review_image'].includes(c.type)));
// Approval of the last text asset releases both its content and its range.
queue=[text];records=[];await v2.refresh();await v2.open(text);v2.selectLine(1);await v2.approve();
assert.equal(v2.state.selected,null);assert.equal(v2.state.data,null);assert.equal(v2.state.text,null);assert.equal(v2.state.range,null);

// Independent feed types serialize, and rejected requests do not poison a queue.
let firstImage=true;const feedOrder=[],feedWait=deferred();
const queued=R.queueFeeds(async type=>{feedOrder.push(type);if(type==='image'&&firstImage){firstImage=false;await feedWait.promise;throw Error('probe failed');}return type;});
const rejected=queued('image',{}).catch(e=>e.message),following=queued('image',{}),independent=queued('images',{});
assert.equal(await independent,'images');assert.deepEqual(feedOrder,['image','images']);feedWait.resolve();assert.equal(await rejected,'probe failed');assert.equal(await following,'image');

for(const operation of ['refresh','open','approve','reopen']){
  let project='first';const wait=deferred();let delayed=false;
  const race=R.createReview({session:()=> 'same-session',context:()=>project,request:async type=>{
    if(delayed)return wait.promise;
    if(type==='review_queue')return {assets:[a]};if(type==='review_completed')return {assets:[]};if(type==='review_comments')return {comments:[]};
    return {mime:'image/png',data_b64:'aQ=='};
  }});
  await race.refresh();await race.open(a);if(operation==='reopen')race.state.selected.completed=true;
  delayed=true;const inflight=race[operation](a);project='second';race.sync();wait.resolve({assets:[a],comments:[],mime:'image/png',data_b64:'late'});await inflight;
  assert.equal(race.state.selected,null,operation);assert.equal(race.state.data,null,operation);assert.deepEqual(race.state.images,[],operation);
}
const invalidAudio=R.createReview({session:()=> 'mime',request:async()=>({mime:'text/html',data_b64:'YQ=='})});
await invalidAudio.open(audio);assert.equal(invalidAudio.state.imageError,'Unsupported audio type');assert.equal(invalidAudio.state.data,null);
console.log('PASS v2 viewers, anchors, UTF-8, approval blockers/errors/success, reopen, late replies and per-type feed recovery');

// Native viewer handlers and resource disposal, using the same fake DOM as images.
let viewerRegistration;
globalThis.document={createElement:tag=>new Node(tag),addEventListener(){},activeElement:null};
const viewerReview=R.mount({session:()=> 'viewers',panes:{register:r=>{viewerRegistration=r;}},feedRequest:async(type,data)=>{
  if(type==='review_queue')return {assets:[audio,text]};
  if(type==='review_completed')return {assets:[{...a,approved_at:'now'}]};
  if(type==='review_comments')return {comments:[{id:'time',asset:audio.path,kind:'audio',sha256:audio.sha256,anchor:{t:83},text:'Listen',status:'done'},{id:'lines',asset:text.path,kind:'text',sha256:text.sha256,anchor:{line:1,end:2},text:'Read',status:'done'}]};
  if(type==='review_save')return {record:{...data.record,status:'done'}};
  if(type==='review_status')return {record:{id:'time',asset:audio.path,kind:'audio',sha256:audio.sha256,anchor:{t:83},text:'Listen',status:data.status}};
  return data.path===audio.path?{mime:'audio/ogg',data_b64:'YQ=='}:data.path===text.path?{mime:'text/plain',data_b64:Buffer.from('<b>literal</b>\nβ\nthree').toString('base64')}:{mime:'image/png',data_b64:'aQ=='};
}});
await viewerReview.refresh();await viewerReview.open(audio);
const viewerRoot=viewerRegistration.el;
const audioNode=find(viewerRoot,n=>n.tag==='audio');assert.ok(audioNode.controls);audioNode.currentTime=7.5;
find(viewerRoot,n=>n.textContent==='Comment at current time').listeners.click();
assert.deepEqual(viewerReview.state.drafts[0].anchor,{t:7.5});assert.ok(!audioNode.paused,'draft creation never detaches playing audio');assert.equal(find(viewerRoot,n=>n.tag==='audio'),audioNode,'draft edits preserve playback');
await viewerReview.refresh();assert.ok(!audioNode.paused,'list refresh preserves playing audio');
await viewerReview.status(viewerReview.state.comments[0],'done');assert.ok(!audioNode.paused,'status preserves playing audio');
await viewerReview.save(viewerReview.state.drafts[0]);assert.equal(viewerReview.state.drafts.length,0);assert.ok(!audioNode.paused,'save preserves playback');assert.equal(audioNode.currentTime,7.5);
audioNode.pause();await viewerReview.refresh();assert.ok(audioNode.paused);assert.equal(audioNode.currentTime,7.5);
find(viewerRoot,n=>n.textContent==='1:23').listeners.click();assert.equal(audioNode.currentTime,83);
await viewerReview.open(text);assert.ok(audioNode.paused);assert.ok(audioNode.loaded);assert.equal(audioNode.src,undefined);
assert.equal(find(viewerRoot,n=>n.textContent==='<b>literal</b>').tag,'span');
const lineNode=number=>find(viewerRoot,n=>n.className?.startsWith('review-line')&&n.children[0]?.textContent===String(number));
lineNode(3).listeners.click({shiftKey:false});lineNode(1).listeners.click({shiftKey:true});
assert.deepEqual(viewerReview.state.range,{start:3,line:1,end:3});
find(viewerRoot,n=>n.textContent==='Comment on selection').listeners.click();assert.deepEqual(viewerReview.state.drafts.at(-1).anchor,{line:1,end:3});
find(viewerRoot,n=>n.textContent==='Lines 1–2').listeners.click();assert.equal(viewerReview.state.range.end,2);
assert.ok(find(viewerRoot,n=>n.className==='review-line selected commented'));
let textReads=0;const renderedText=viewerReview.state.text;
Object.defineProperty(viewerReview.state,'text',{configurable:true,get(){textReads++;return renderedText;},set(){}});
viewerReview.selectLine(2);assert.equal(textReads,1,'view key does not read the text body');
Object.defineProperty(viewerReview.state,'text',{configurable:true,writable:true,value:renderedText});
await viewerReview.open(viewerReview.state.completed[0]);assert.ok(find(viewerRoot,n=>n.textContent==='Reopen'));assert.equal(find(viewerRoot,n=>n.textContent==='Approve'),undefined);assert.equal(find(viewerRoot,n=>n.tag==='textarea'),undefined);
delete globalThis.document;
console.log('PASS audio playback/seek/release, escaped numbered text, range handlers, markers and completed read-only DOM');

// Decision replies belong to the project, even when the viewer moves on.
for(const operation of ['approve','reopen'])for(const fails of [false,true]){
  let work=[a,b],done=operation==='reopen'?[{...a,completed:true}]:[];
  if(operation==='reopen')work=[b];
  const wait=deferred();
  const race=R.createReview({session:()=> 'decision',request:async type=>{
    if(type==='review_queue')return {assets:work};
    if(type==='review_completed')return {assets:done};
    if(type==='review_comments')return {comments:[]};
    if(type===`review_${operation}`){await wait.promise;if(fails)return {error:'decision failed'};
      if(operation==='approve'){work=[b];done=[a];}else{work=[a,b];done=[];}return {ok:true};}
    return {mime:'image/png',data_b64:'YQ=='};
  }});
  await race.refresh();await race.open(operation==='reopen'?race.state.completed[0]:race.state.images[0]);
  const decision=race[operation]();await race.open(b);wait.resolve();await decision;
  assert.equal(race.state.selected.path,b.path,`${operation} preserves the newer selection`);
  assert.equal(race.state.error,fails?'decision failed':'');
  assert.equal(race.state.completed.some(row=>row.path===a.path),fails?operation==='reopen':operation==='approve');
  assert.equal(race.state.images.some(row=>row.path===a.path),fails?operation==='approve':operation==='reopen');
}
// Stale and mismatched bytes both reload the selected path with its fresh SHA, despite drafts.
for(const mismatch of [false,true])for(const removed of [false,true]){
  let fresh=false;const requested=[];
  const retry=R.createReview({session:()=> 'stale-retry',request:async(type,data)=>{
    if(type==='review_queue')return {assets:fresh?(removed?[]:[{...a,sha256:'new'}]):[a]};
    if(type==='review_completed')return {assets:[]};
    if(type==='review_comments')return {comments:[]};
    requested.push(data.sha256);
    if(!fresh){fresh=true;return mismatch?{mime:'image/png',sha256:'new',data_b64:'YQ=='}:{error:'stale'};}
    return {mime:'image/png',sha256:'new',data_b64:'YQ=='};
  }});
  await retry.refresh();retry.state.drafts.push({asset:a.path,sha256:'old'});await retry.open(a);
  if(removed){assert.equal(retry.state.selected,null);assert.equal(retry.state.data,null);}
  else{assert.equal(retry.state.selected.sha256,'new');assert.ok(retry.state.data);assert.deepEqual(requested,['a','new']);}
}
// Empty sources have a distinct option from All feeds, and approval advances within that filter.
let sourceRegistration,sourceQueue=[a,{...b,source:'other'},{...a,source:undefined,path:'none.txt',kind:'text',sha256:'none'}],sourceDone=[];
globalThis.document={createElement:tag=>new Node(tag),addEventListener(){},activeElement:null};
const sourceReview=R.mount({session:()=> 'sources',panes:{register:r=>{sourceRegistration=r;}},feedRequest:async(type,data)=>{
  if(type==='review_queue')return {assets:sourceQueue};if(type==='review_completed')return {assets:sourceDone};if(type==='review_comments')return {comments:[]};
  if(type==='review_reopen'){sourceQueue.push(sourceDone.find(row=>row.path===data.asset));sourceDone=sourceDone.filter(row=>row.path!==data.asset);return {ok:true};}
  if(type==='review_approve'){sourceDone.push(sourceQueue.find(row=>row.path===data.asset));sourceQueue=sourceQueue.filter(row=>row.path!==data.asset);return {ok:true};}
  return {mime:data.path==='none.txt'?'text/plain':'image/png',data_b64:'YQ=='};
}});
await sourceReview.refresh();assert.equal(sourceReview.state.images.at(-1).source,'');
const sourceFilter=find(sourceRegistration.el,n=>n.tag==='select');
assert.ok(sourceFilter.children.some(n=>n.textContent==='(none)'&&n.value==='""'));
sourceFilter.value='""';sourceFilter.listeners.change();await new Promise(resolve=>setImmediate(resolve));
assert.equal(sourceReview.state.selected.path,'none.txt');
sourceFilter.value='"a"';sourceFilter.listeners.change();await new Promise(resolve=>setImmediate(resolve));
await sourceReview.approve();assert.equal(sourceReview.state.selected,null,'no next asset outside the active source');
sourceFilter.value='';sourceFilter.listeners.change();await new Promise(resolve=>setImmediate(resolve));
await sourceReview.open(sourceReview.state.completed[0]);await sourceReview.reopen();
assert.equal(sourceReview.state.images.find(row=>row.path===a.path).source,'a');
delete globalThis.document;
console.log('PASS decision selection races/errors, stale SHA recovery/removal, optional sources and filtered approval');

let releaseRegistration,releaseQueue=[audio];
globalThis.document={createElement:tag=>new Node(tag),addEventListener(){},activeElement:null};
const releaseReview=R.mount({session:()=> 'release',panes:{register:r=>{releaseRegistration=r;}},feedRequest:async type=>{
  if(type==='review_queue')return {assets:releaseQueue};if(type==='review_completed')return {assets:releaseQueue.length?[]:[audio]};if(type==='review_comments')return {comments:[]};
  if(type==='review_approve'){releaseQueue=[];return {ok:true};}return {mime:'audio/ogg',data_b64:'YQ=='};
}});
await releaseReview.refresh();await releaseReview.open(releaseReview.state.images[0]);
const releasedAudio=find(releaseRegistration.el,n=>n.tag==='audio');releasedAudio.currentTime=9;
await releaseReview.approve();assert.ok(releasedAudio.paused);assert.ok(releasedAudio.loaded);assert.equal(releasedAudio.src,undefined);
assert.equal(find(releaseRegistration.el,n=>n.tag==='audio'),undefined);delete globalThis.document;
console.log('PASS approval releases attached audio');
