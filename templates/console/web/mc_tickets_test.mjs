import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {test} from 'node:test';

const source=await readFile(new URL('./mc_tickets.js',import.meta.url),'utf8');
const {ticketsModel,render,mount}=await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));

function makePane(handler){
  const frames=[];
  const HX={
    async feedRequest(kind,message={}){
      frames.push({kind,message});
      return handler(kind,message);
    },
  };
  const nodes={};
  const anchor={after:node=>{nodes[node.id]=node;}};
  nodes.routebtn=nodes.routeview=anchor;
  const mainKids=[];
  const main={append:node=>{mainKids.push(node);nodes[node.id]=node;}};
  const doc={
    querySelector:sel=>sel==='main'?main:null,
    body:{classList:{add(){},remove(){}}},
    defaultView:{setInterval(){},clearInterval(){},MutationObserver:class{observe(){}},Event:class{},dispatchEvent(){}},
    getElementById:id=>nodes[id],
    createElement:()=>({setAttribute(){}}),
    addEventListener(){},
  };
  const api=mount(HX,{doc});
  assert.deepEqual(mainKids.map(n=>n.id),['ticketsview'],'#ticketsview is appended into <main>');
  assert.equal(nodes.ticketsview.hidden,true);
  return {HX,api,nodes,frames,view:nodes.ticketsview,tab:nodes.ticketsbtn};
}

async function testListNewestFirst(){
  const now=1700003600;
  const oldest={id:'T-0001',title:'Oldest item',kind:'task',status:'open',project:'alpha',ts:now-7200};
  const newest={id:'T-0003',title:'Fix <img src=x onerror=alert(1)> & "quote"',kind:'bug',status:'working',project:'beta',ts:now-120};
  const middle={id:'T-0002',title:'Middle item',kind:'request',status:'waiting',ts:now-3600};
  const reply={available:true,tickets:Object.freeze([oldest,newest,middle])};

  const model=ticketsModel(reply);
  assert.equal(model.available,true);
  assert.equal(model.mode,'list');
  assert.deepEqual(model.tickets.map(t=>t.id),['T-0003','T-0002','T-0001']);
  assert.equal(model.tickets[1].project,'');

  const actions=[];
  const body={};
  render(body,reply,(kind,value)=>actions.push([kind,value]),now);
  assert.match(body.innerHTML,/data-ticket-filter="status"/);
  assert.match(body.innerHTML,/data-ticket-filter="kind"/);
  assert.ok(body.innerHTML.indexOf('T-0003')<body.innerHTML.indexOf('T-0002'));
  assert.ok(body.innerHTML.indexOf('T-0002')<body.innerHTML.indexOf('T-0001'));
  assert.doesNotMatch(body.innerHTML,/<img src=x/);
  assert.match(body.innerHTML,/Fix &lt;img src=x onerror=alert\(1\)&gt; &amp; &quot;quote&quot;/);
  assert.match(body.innerHTML,/>2m</);
  assert.match(body.innerHTML,/>1h</);
  assert.match(body.innerHTML,/>2h</);
  assert.match(body.innerHTML,/data-status="working"/);

  body.onchange({target:{closest:()=>({dataset:{ticketFilter:'status'},value:'open'})}});
  body.onclick({target:{closest:()=>({dataset:{ticketAct:'ticket',ticketId:'T-0003'}})}});
  assert.deepEqual(actions,[['filter',{name:'status',value:'open'}],['ticket','T-0003']]);

  const {tab,view,frames,api}=makePane(async kind=>kind==='tickets'?reply:{available:true,ticket:{...newest,events:[]}});
  await tab.onclick();
  assert.equal(view.hidden,false);
  assert.deepEqual(frames,[{kind:'tickets',message:{}}]);

  await view.onchange({target:{closest:()=>({dataset:{ticketFilter:'status'},value:'open'})}});
  assert.deepEqual(frames[1],{kind:'tickets',message:{status:'open'}});
  await view.onchange({target:{closest:()=>({dataset:{ticketFilter:'kind'},value:'bug'})}});
  assert.deepEqual(frames[2],{kind:'tickets',message:{status:'open',kind:'bug'}});
  await view.onchange({target:{closest:()=>({dataset:{ticketFilter:'status'},value:''})}});
  assert.deepEqual(frames[3],{kind:'tickets',message:{kind:'bug'}});

  // Invalid ticket ids send no request.
  for(const bad of ['T-1','X-0001','../T-0001','T-0001\n','']){
    await view.onclick({target:{closest:()=>({dataset:{ticketAct:'ticket',ticketId:bad}})}});
  }
  assert.equal(frames.length,4);

  // Valid ticket id sends kind 'ticket' with {id}.
  await view.onclick({target:{closest:()=>({dataset:{ticketAct:'ticket',ticketId:'T-0003'}})}});
  assert.deepEqual(frames[4],{kind:'ticket',message:{id:'T-0003'}});

  // Optional project filter is sent only when non-empty string.
  api.close();
  await api.open({project:'beta',status:'',kind:''});
  assert.deepEqual(frames[5],{kind:'tickets',message:{project:'beta'}});
}

async function testEmptyList(){
  const reply={available:true,tickets:[]};
  const model=ticketsModel(reply);
  assert.equal(model.available,true);
  assert.equal(model.mode,'empty');
  assert.deepEqual(model.tickets,[]);

  const body={};
  render(body,reply,()=>{},1700000000);
  assert.match(body.innerHTML,/tickets-empty/);
  assert.match(body.innerHTML,/No tickets/);
  assert.doesNotMatch(body.innerHTML,/data-ticket-act="ticket"/);

  const {tab,view,frames}=makePane(async()=>reply);
  await tab.onclick();
  assert.deepEqual(frames,[{kind:'tickets',message:{}}]);
  assert.match(view.innerHTML,/No tickets/);
}

async function testUnavailable(){
  const reply={available:false};
  const model=ticketsModel(reply);
  assert.equal(model.available,false);
  assert.equal(model.mode,'unavailable');

  const body={};
  render(body,reply,()=>{},1700000000);
  assert.match(body.innerHTML,/ticket log unavailable/);
  assert.equal(body.onclick,null);
  assert.doesNotMatch(body.innerHTML,/<button/);

  const {tab,view}=makePane(async()=>reply);
  await tab.onclick();
  assert.match(view.innerHTML,/ticket log unavailable/);
  assert.equal(view.onclick,null);
}

async function testDetailEveryEventType(){
  const events=[
    {ts:'2026-12-22T10:00:00Z',type:'filed',session:'s-1',data:{kind:'bug',title:'Crash on boot'}},
    {ts:'2026-12-22T10:01:00Z',type:'triaged',session:'s-1',data:{kind:'bug',note:'Repro confirmed'}},
    {ts:'2026-12-22T10:02:00Z',type:'status',session:'s-1',data:{status:'waiting',on:'owner',note:'Need trace'}},
    {ts:'2026-12-22T10:03:00Z',type:'route_run',session:'s-2',data:{run:'run-9',status:'ok',wall_s:42}},
    {ts:'2026-12-22T10:04:00Z',type:'route_decision',session:'s-2',data:{slice:'s1',phase:'pick',pick:'pro',reason:'complex'}},
    {ts:'2026-12-22T10:05:00Z',type:'fallback_ask',session:'s-2',data:{question:'Retry slice?',answer:'Yes'}},
    {ts:'2026-12-22T10:06:00Z',type:'owner_message',session:'s-3',data:{text:'Ship it soon'}},
    {ts:'2026-12-22T10:07:00Z',type:'decision',session:'s-3',data:{decision:'Keep log append-only'}},
    {ts:'2026-12-22T10:08:00Z',type:'commit',session:'s-3',data:{sha:'abcdef1234567890',files:['a.js'],message:'Fix crash\n\nExtra details'}},
    {ts:'2026-12-22T10:09:00Z',type:'fix_released',session:'s-4',data:{version:'1.0.460'}},
    {ts:'2026-12-22T10:10:00Z',type:'closed',session:'s-4',data:{status:'fixed',note:'Verified live'}},
    {ts:'2026-12-22T10:11:00Z',type:'custom_unknown',session:'',data:{other:123}},
    {ts:'2026-12-22T10:12:00Z',type:'filed',session:'',data:'not-an-object'},
  ];
  const detailReply={
    available:true,
    ticket:{id:'T-0042',title:'Crash <b>boot</b>',kind:'bug',status:'fixed',project:'demo',ts:'2026-12-22T10:00:00Z',events},
  };
  const listReply={
    available:true,
    tickets:[{id:'T-0042',title:'Crash <b>boot</b>',kind:'bug',status:'fixed',project:'demo',ts:'2026-12-22T10:00:00Z'}],
  };

  const model=ticketsModel(detailReply);
  assert.equal(model.available,true);
  assert.equal(model.mode,'detail');
  assert.equal(model.ticket.id,'T-0042');
  assert.equal(model.ticket.events.length,13);
  const byType=new Map(model.ticket.events.slice(0,11).map(e=>[e.type,e]));
  for(const kind of ['filed','triaged','status','route_run','route_decision','fallback_ask','owner_message','decision','commit','fix_released','closed']){
    assert.ok(byType.has(kind),`has event type ${kind}`);
    assert.ok(byType.get(kind).summary.length>0,`non-empty summary for ${kind}`);
  }
  assert.match(byType.get('filed').summary,/Crash on boot/);
  assert.match(byType.get('triaged').summary,/Repro confirmed/);
  assert.match(byType.get('status').summary,/waiting/);
  assert.match(byType.get('route_run').summary,/run-9/);
  assert.match(byType.get('route_decision').summary,/pro/);
  assert.match(byType.get('fallback_ask').summary,/Retry slice\?/);
  assert.match(byType.get('owner_message').summary,/Ship it soon/);
  assert.match(byType.get('decision').summary,/Keep log append-only/);
  assert.match(byType.get('commit').summary,/abcdef1 Fix crash/);
  assert.match(byType.get('fix_released').summary,/1\.0\.460/);
  assert.match(byType.get('closed').summary,/Verified live/);
  assert.equal(model.ticket.events[11].summary,'');
  assert.equal(model.ticket.events[12].summary,'');

  const actions=[];
  const body={};
  render(body,detailReply,(kind,value)=>actions.push([kind,value]));
  assert.doesNotMatch(body.innerHTML,/<b>boot<\/b>/);
  assert.match(body.innerHTML,/Crash &lt;b&gt;boot&lt;\/b&gt;/);
  assert.match(body.innerHTML,/data-ticket-act="back"/);
  for(const kind of ['filed','triaged','status','route_run','route_decision','fallback_ask','owner_message','decision','commit','fix_released','closed']){
    assert.match(body.innerHTML,new RegExp(`>${kind}<`));
  }
  body.onclick({target:{closest:()=>({dataset:{ticketAct:'back'}})}});
  assert.deepEqual(actions,[['back',undefined]]);

  // End-to-end mount navigation: list -> detail -> back -> list.
  const {tab,view,frames}=makePane(async kind=>kind==='ticket'?detailReply:listReply);
  await tab.onclick();
  await view.onclick({target:{closest:()=>({dataset:{ticketAct:'ticket',ticketId:'T-0042'}})}});
  assert.match(view.innerHTML,/data-ticket-act="back"/);
  await view.onclick({target:{closest:()=>({dataset:{ticketAct:'back'}})}});
  assert.deepEqual(frames,[
    {kind:'tickets',message:{}},
    {kind:'ticket',message:{id:'T-0042'}},
    {kind:'tickets',message:{}},
  ]);
  assert.match(view.innerHTML,/tickets-list/);
}

function testMalformedInput(){
  const cases=[
    null,
    undefined,
    'not an object',
    '',
    42,
    [],
    {available:true},
    {available:true,tickets:'not-an-array'},
    {available:true,tickets:123},
    {available:true,tickets:{id:'T-0001'}},
    {available:true,tickets:[null,'bad',{}, {id:123,title:null,ts:NaN}]},
    {available:true,ticket:'not-an-object'},
    {available:true,ticket:{id:'T-0001',events:'not-an-array'}},
    {available:true,ticket:{id:'T-0001',events:{type:'filed'}}},
    {available:true,ticket:{id:'T-0001',events:[null,'bad',undefined,{},{type:'commit',data:null},{type:'route_run',data:[1,2]},{type:'status',data:'oops'},{type:'unknown',data:{a:1}}]}},
  ];
  for(const input of cases){
    assert.doesNotThrow(()=>{
      const model=ticketsModel(input);
      assert.equal(typeof model,'object');
      assert.ok(model!==null);
      const body={};
      render(body,input,()=>{},1700000000);
      assert.equal(typeof body.innerHTML,'string');
    });
  }
  assert.equal(ticketsModel(null).available,false);
  assert.equal(ticketsModel(undefined).available,false);
  assert.equal(ticketsModel('bad').available,false);
  assert.deepEqual(ticketsModel({available:true,tickets:'bad'}).tickets,[]);
  assert.deepEqual(ticketsModel({available:true,ticket:{id:'T-0001',events:'bad'}}).ticket.events,[]);
  assert.deepEqual(ticketsModel({available:true,ticket:{id:'T-0001',events:[{}]}}).ticket.events,[{ts:'',type:'',session:'',summary:''}]);
}

test('testListNewestFirst',testListNewestFirst);
test('testEmptyList',testEmptyList);
test('testUnavailable',testUnavailable);
test('testDetailEveryEventType',testDetailEveryEventType);
test('testMalformedInput',testMalformedInput);

test('testListWithoutTimestampsIsNewestFirst',async()=>{
  const {ticketsModel}=await import('./mc_tickets.js');
  const model=ticketsModel({available:true,tickets:[{id:'T-0001',age:'1d'},{id:'T-9999'},{id:'T-10000'}]});
  assert.deepEqual(model.tickets.map(t=>t.id),['T-10000','T-9999','T-0001']);
});
