import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
const uri=src=>'data:text/javascript;base64,'+Buffer.from(src).toString('base64');
const source=await readFile(new URL('./mc_session_view.js',import.meta.url),'utf8');
const IMPORT="import('./mc_compose.js')";
assert.ok(source.includes(IMPORT),'mount loads the markdown renderer dynamically');
// mount() gets a fake markdown module that records what it was given; nothing here comes from a real transcript.
globalThis.markdownCalls=[];
const fakeCompose=uri("export const renderMarkdown=text=>{globalThis.markdownCalls.push(text);return '[md]';};");
const V=await import(uri(source.replace(IMPORT,`import('${fakeCompose}')`)));

// No real timer runs: mount's interval is recorded only.
const intervals=[];
globalThis.setInterval=(fn,ms)=>intervals.push({fn,ms});
globalThis.clearInterval=()=>{};
const settle=async()=>{for(let i=0;i<30;i++)await Promise.resolve();};
const fakeStorage=()=>{const data=new Map();return {data,getItem:k=>data.get(k)??null,setItem:(k,v)=>{data.set(k,String(v));}};};
const answer=(wait,items=[],more={})=>({items,reset:false,facts:{},wait,...more});

function setup(replies=[],storage=fakeStorage()){
  const calls=[],HX={current:'s-one',session(){return this.current;}};
  const ask=async(kind,payload)=>{calls.push({kind,payload});const r=replies.shift()??answer('input');if(r instanceof Error)throw r;return r;};
  return {HX,calls,replies,storage,view:V.createSessionView(HX,{ask,markdown:text=>text,storage})};
}

// Small DOM stub: only what mount() uses.
class El{
  constructor(tag){Object.assign(this,{tagName:tag,children:[],parentNode:null,attrs:{},listeners:{},className:'',own:'',markup:'',style:{}});
    const names=()=>this.className.split(' ').filter(Boolean);
    this.classList={contains:c=>names().includes(c),toggle:(c,on)=>{this.className=[...names().filter(n=>n!==c),...(on?[c]:[])].join(' ');}};}
  get textContent(){return this.own+this.children.map(c=>c.textContent).join('');}
  set textContent(v){this.replaceChildren();this.own=String(v);}
  setAttribute(k,v){this.attrs[k]=String(v);}
  addEventListener(k,fn){this.listeners[k]=fn;}
  remove(){if(this.parentNode)this.parentNode.children=this.parentNode.children.filter(c=>c!==this);this.parentNode=null;}
  insertBefore(n,ref){n.remove();this.children.splice(ref?this.children.indexOf(ref):this.children.length,0,n);n.parentNode=this;}
  append(...list){for(const n of list)this.insertBefore(n,null);}
  appendChild(n){this.append(n);}
  after(n){const all=this.parentNode.children;this.parentNode.insertBefore(n,all[all.indexOf(this)+1]||null);}
  replaceChildren(...list){for(const c of [...this.children])c.remove();this.own='';this.append(...list);}
  insertAdjacentHTML(where,html){assert.equal(where,'beforeend');this.markup+=html;}
  all(match){return this.children.flatMap(c=>[...(match(c)?[c]:[]),...c.all(match)]);}
  querySelector(sel){return this.all(c=>sel[0]==='.'?c.classList.contains(sel.slice(1)):c.tagName===sel)[0]||null;}
}
async function mounted(reply,{image=()=>({media_type:'image/png',data:'AAAA'}),links=[]}={}){
  const pane=new El('section'),head=new El('h3'),act=new El('span'),body=new El('div'),term=new El('div'),docHead=new El('head'),events={};
  act.className='act';head.append(act);body.append(term);pane.append(head,body);
  globalThis.document={head:docHead,createElement:tag=>new El(tag),getElementById:()=>term,
    addEventListener:(k,fn)=>{events[k]=fn;},querySelectorAll:()=>[...links,...docHead.children]};
  globalThis.localStorage=fakeStorage();globalThis.markdownCalls.length=0;intervals.length=0;
  const calls=[],HX={current:'s-dom',session(){return this.current;},fits:0,fit(){this.fits++;},terminalEl:term,panes:{get:id=>id==='terminal'?{pane,body,el:term}:null},
    feedRequest:async(kind,payload)=>{calls.push({kind,payload});return kind==='aug_view_image'?image(payload.ref):reply;}};
  const api=await V.mount(HX);
  return {HX,api,calls,pane,head,act,body,term,docHead,events,one:cls=>pane.querySelector('.'+cls),
    every:cls=>pane.all(n=>n.classList.contains(cls))};
}

let failed=0;
async function block(name,fn){
  try{await fn();console.log('PASS '+name);}catch(e){failed++;console.error('FAIL '+name,e);}
}

await block('merges_items_and_clears_on_reset',async()=>{
  const {view,calls,replies}=setup([answer('busy',[{id:'a',text:'1'},{id:'b',text:'2'}],{facts:{model:'m1'}})]);
  const seen=[];view.onReply(r=>seen.push([r.wait,view.state().items.length]));
  view.setMode('view');assert.equal(await view.poll(),true);
  assert.deepEqual(view.state().items,[{id:'a',text:'1'},{id:'b',text:'2'}]);
  assert.equal(view.state().lastId,'b');assert.equal(view.state().facts.model,'m1');assert.equal(view.state().wait,'busy');
  replies.push(answer('busy',[{id:'a',text:'1 new'},{id:'c',text:'3'}]));await view.poll();
  assert.deepEqual(view.state().items,[{id:'a',text:'1 new'},{id:'b',text:'2'},{id:'c',text:'3'}],'a known id is replaced in place');
  replies.push(answer('input',[{id:'x',text:'9'}],{reset:true}));await view.poll();
  assert.deepEqual(view.state().items,[{id:'x',text:'9'}]);assert.equal(view.state().lastId,'x');
  assert.deepEqual(calls.map(c=>c.payload.after),[null,'b','c']);
  assert.deepEqual(seen,[['busy',2],['busy',3],['input',1]],'listeners run after the merge');
  replies.push(answer('input',[],{reset:true}));await view.poll();
  assert.deepEqual(view.state().items,[]);assert.equal(view.state().lastId,null);
});

await block('card_summary_is_one_line_and_diff_lines_are_signed',async()=>{
  assert.equal(V.cardSummary({name:'Bash',summary:'echo one\n  echo two\r\necho three'}),'Bash · echo one echo two echo three');
  assert.equal(V.cardSummary({name:'Bash',input:'a\nb'}),'Bash · a b');
  for(const item of [{name:'A\nB',summary:'x\u2028y\rz'},{name:'Bash',summary:'word\n'.repeat(5000)},{name:'n\n'.repeat(5000)},{},null]){
    const line=V.cardSummary(item);assert.ok(line.length>0&&line.length<=160,'bounded');assert.ok(!/[\n\r\u2028\u2029]/.test(line),'one line');
  }
  assert.deepEqual(V.diffLines('same\nold\nend','same\nnew\nmore\nend'),
    [{sign:' ',text:'same'},{sign:'-',text:'old'},{sign:'+',text:'new'},{sign:'+',text:'more'},{sign:' ',text:'end'}]);
  assert.deepEqual(V.diffLines('a\nb\nc\nd','b\nx\nd'),
    [{sign:'-',text:'a'},{sign:' ',text:'b'},{sign:'-',text:'c'},{sign:'+',text:'x'},{sign:' ',text:'d'}]);
  assert.deepEqual(V.diffLines(null,'one\n'),[{sign:'+',text:'one'}]);assert.deepEqual(V.diffLines('',''),[]);
  const big=V.diffLines('p\n'.repeat(600),'q\n'.repeat(600));
  assert.equal(big.length,1200);assert.equal(big[0].sign,'-');assert.equal(big[1199].sign,'+');
});

await block('raw_html_in_transcript_text_is_never_markup',async()=>{
  const raw='<img src=x onerror=alert(1)><script>bad()</script>';
  const {api,pane,one}=await mounted(answer('busy',[{id:'1',kind:'owner',text:raw},{id:'2',kind:'reply',text:raw},
    {id:'3',kind:'tool',name:'Edit',summary:raw,input:raw,diff:{old:raw,new:'keep'},result:raw}],{facts:{model:raw}}));
  api.setMode('view');await settle();
  assert.equal(one('mc-sv-owner').own,raw);
  assert.equal(one('mc-sv-card').tagName,'details');assert.equal(one('mc-sv-card').querySelector('summary').own,'Edit · '+raw);
  assert.equal(one('mc-sv-input').own,raw);assert.equal(one('mc-sv-result').own,raw);
  assert.equal(one('mc-sv-diff-del').own,'-'+raw);assert.equal(one('mc-sv-diff-add').own,'+keep');
  assert.equal(one('mc-sv-cell').textContent,'Model'+raw);
  assert.deepEqual(globalThis.markdownCalls,[raw],'only the reply text reaches the markdown renderer');
  assert.deepEqual(pane.all(n=>n.markup).map(n=>[n.className,n.markup]),[['mc-sv-reply','[md]']],'only its output is markup');
  assert.equal(one('mc-sv-reply').own,'');
  assert.equal(pane.all(n=>['img','script'].includes(n.tagName)).length,0);
});

await block('manual_terminal_choice_is_not_reverted_by_auto',async()=>{
  for(const wait of ['permission','question','menu','trust','login'])for(const back of ['input','busy']){
    const {view,replies,storage}=setup([answer(wait)]);
    view.setMode('view');await view.poll();
    assert.equal(view.mode(),'terminal',wait+' flips to Terminal');assert.equal(view.state().auto,true);
    assert.deepEqual([...storage.data.values()],['view'],'an automatic flip is not stored');
    replies.push(answer(back));await view.poll();
    assert.equal(view.mode(),'view',back+' flips back');
  }
  // Manual Terminal while an automatic flip is pending.
  const {view,replies,storage,HX}=setup([answer('permission')]);
  view.setMode('view');await view.poll();view.setMode('terminal');
  assert.equal(view.state().auto,false);assert.deepEqual([...storage.data.values()],['terminal']);
  view.setMode('view',{auto:true});assert.equal(view.mode(),'terminal');
  view.setMode('terminal',{auto:true});view.setMode('view',{auto:true});assert.equal(view.mode(),'terminal','auto never takes over a manual choice');
  // Manual Terminal while a poll is under way: its reply must not undo the choice.
  for(const wait of ['input','permission']){
    view.setMode('view');replies.push(answer(wait));const step=view.poll();view.setMode('terminal');
    assert.equal(await step,true);assert.equal(view.state().wait,wait);assert.equal(view.mode(),'terminal');assert.equal(view.state().auto,false);
  }
  // The choice is per session and read back from storage.
  view.setMode('view');HX.current='s-two';assert.equal(view.mode(),'terminal');HX.current='s-one';assert.equal(view.mode(),'view');
  assert.equal(setup([],storage).view.mode(),'view');
});

await block('no_poll_while_hidden_and_not_auto_flipped',async()=>{
  const {view,calls,replies}=setup();
  assert.equal(view.mode(),'terminal','default');assert.equal(view.shouldPoll(),false);
  assert.equal(await view.poll(),false);assert.equal(calls.length,0);
  view.setMode('terminal');await view.poll();assert.equal(calls.length,0,'manual Terminal');
  replies.push(answer('menu',[{id:'a'}]));view.setMode('view');assert.equal(view.shouldPoll(),true);await view.poll();
  assert.equal(view.mode(),'terminal');assert.equal(view.shouldPoll(),true,'an automatic flip is pending');
  replies.push(answer('menu'));await view.poll();
  assert.deepEqual(calls,[{kind:'aug_view',payload:{session:'s-one',after:null}},{kind:'aug_view',payload:{session:'s-one',after:'a'}}]);
  view.setMode('terminal');assert.equal(view.shouldPoll(),false);await view.poll();assert.equal(calls.length,2);
});

await block('unknown_wait_blocks_without_a_flip',async()=>{
  const {view,replies,HX}=setup([answer('input')]);
  view.setMode('view');assert.equal(view.blocked(),true,'nothing read yet');await view.poll();assert.equal(view.blocked(),false);
  for(const reply of [answer('unknown'),answer('something new'),new Error('offline')]){
    replies.push(reply);await view.poll();
    assert.equal(view.mode(),'view');assert.equal(view.state().unknown,true);assert.equal(view.blocked(),true);
  }
  assert.equal(view.state().error,'offline');
  await view.poll();assert.equal(view.blocked(),false);
  HX.current='s-two';view.mode();HX.current='s-one';assert.equal(view.blocked(),true,'an old wait does not open the input');
});

await block('header_cells_are_blank_for_absent_facts',async()=>{
  const cells=V.headerCells({model:'m1',effort:null,bg_shells:0});
  assert.deepEqual(cells.map(c=>c.key),['model','effort','context','five_hour','week','tokens','permission_mode','bg_shells','park','wait']);
  assert.deepEqual(cells.map(c=>c.text),['m1','','','','','','','0','','']);
  assert.ok(V.headerCells(null).every(c=>c.text===''));
});

await block('mount_toggles_classes_and_renders_cards',async()=>{
  const refs=[{id:'t',index:0,media_type:'image/png'},{id:'t',index:1,media_type:'image/png'}];
  const {HX,api,calls,head,act,body,term,docHead,events,one,every}=await mounted(
    answer('unknown',[{id:'t',kind:'tool',name:'Read',summary:'pic',result:'bad',is_error:true,truncated:true,images:refs}]),
    {image:ref=>ref.index?{error:'too large'}:{media_type:'image/png',data:'AAAA'}});
  const host=one('mc-sv-host'),hidden=n=>n.classList.contains('mc-sv-hidden');
  assert.equal(HX.sessionView,api);assert.deepEqual(Object.keys(api),['mode','setMode','slot','onReply']);
  assert.deepEqual(head.children,[one('mc-sv-toggle'),act]);assert.deepEqual(body.children,[term,host]);
  assert.deepEqual(docHead.children.map(l=>[l.rel,l.href]),[['stylesheet','mc_session_view.css']]);
  assert.deepEqual(intervals.map(t=>t.ms),[1500]);
  intervals[0].fn();await settle();assert.equal(calls.length,0,'the timer does nothing in Terminal');
  assert.equal(hidden(host),true);assert.equal(hidden(term),false);
  const [viewButton,terminalButton]=one('mc-sv-toggle').children;
  viewButton.listeners.click();await settle();
  assert.equal(hidden(host),false);assert.equal(hidden(term),true);
  assert.equal(one('mc-sv-unknown').textContent,'state unknown');assert.equal(hidden(one('mc-sv-unknown')),false);
  assert.equal(api.slot,one('mc-sv-slot'));assert.equal(api.slot.inert,true);assert.equal(api.slot.children.length,0);
  assert.equal(one('mc-sv-card').classList.contains('mc-sv-error'),true);assert.equal(one('mc-sv-truncated').textContent,'truncated');
  assert.deepEqual(calls.filter(c=>c.kind==='aug_view_image').map(c=>c.payload),refs.map(ref=>({session:'s-dom',ref})));
  const [first,second]=every('mc-sv-image');
  assert.equal(first.querySelector('img').src,'data:image/png;base64,AAAA');assert.equal(second.textContent,'Image not available');
  HX.current='s-other';events['hx:conn']();assert.equal(hidden(term),false,'another session shows its own mode');
  HX.current='s-dom';events['hx:conn']();await settle();assert.equal(hidden(term),true);
  const fits=HX.fits;terminalButton.listeners.click();
  assert.equal(hidden(term),false);assert.equal(hidden(host),true);assert.equal(HX.fits,fits+1);
  assert.deepEqual(body.children,[term,host],'the terminal host never moves');assert.deepEqual(term.style,{});
  const again=await mounted(answer('input'),{links:[{href:'http://localhost/web/mc_session_view.css'}]});
  assert.equal(again.docHead.children.length,0,'an existing stylesheet link is kept');
});

if(failed)process.exit(1);
