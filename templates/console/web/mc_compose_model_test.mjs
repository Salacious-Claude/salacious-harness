import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
const src = await readFile(new URL('./mc_compose_model.js', import.meta.url), 'utf8');
const M = await import('data:text/javascript;base64,' + Buffer.from(src).toString('base64'));
assert.ok(!/^\s*import\s/m.test(src));
// ask message has intent line
assert.equal(M.buildMessage({intent:'ask', text:'Why?'}), 'Intent: Ask\n\nWhy?');
assert.equal(M.buildMessage({intent:'task', text:'Fix it'}), 'Intent: Task\n\nFix it');
// bug message names harness-bug
assert.equal(M.buildMessage({intent:'bug', text:'Broken "title"\n  Some "detail"\nnext  '}),
  'Intent: Bug\nFile this as a harness bug with ./hx harness-bug "Broken \\"title\\"" --detail "Some \\"detail\\"\nnext".\n\nBroken "title"\n  Some "detail"\nnext  ');
assert.equal(M.buildMessage({intent:'bug', text:'Title'}), 'Intent: Bug\nFile this as a harness bug with ./hx harness-bug "Title" --detail "".\n\nTitle');
// rule message names STANDING.md
assert.equal(M.buildMessage({intent:'rule', text:'Always test.'}),
  'Intent: Standing rule\nWrite this owner instruction to docs/STANDING.md verbatim in this turn:\n\nAlways test.');
// empty sections left out
assert.equal(M.buildMessage({text:'Hello', refs:[], chips:[]}), 'Intent: Ask\n\nHello');
assert.equal(M.buildMessage({text:'Look', refs:[{id:'P-0142',summary:'Proposal',path:'docs/p.md'}], chips:[{label:'Test',text:'failed'}]}),
  'Intent: Ask\n\nLook\n\nReferences:\n- P-0142 Proposal (docs/p.md)\n\nContext:\n- Test: failed');
// missing ref detected
assert.deepEqual(M.missingRefs('#P-0142, @src/a.js). #cx-035! #inbox-stem; #P-0142 @docs/p.md: @src/a.js #?!', new Set(['cx-035'])),
  ['P-0142','src/a.js','inbox-stem','docs/p.md']);
assert.deepEqual(M.missingRefs('plain words # @', new Set()), []);
// queue move and cancel keep order
const q = M.queueModel();
const a = q.add('a'), b = q.add({text:'b', intent:'ask'}), c = q.add('c');
assert.deepEqual(q.items.map(x=>x.id), ['1','2','3']);
q.edit(b.id, 'edited'); assert.equal(b.text,'edited');
q.move(c.id,-1); assert.deepEqual(q.items.map(x=>x.text), ['a','c','edited']);
q.cancel(a.id); q.move(b.id,-100); assert.deepEqual(q.items.map(x=>x.text), ['edited','c']);
q.move(b.id,100); assert.deepEqual(q.items.map(x=>x.text), ['c','edited']);
q.cancel('missing'); q.edit('missing','no'); q.move('missing',1);
assert.equal(q.next(),c); assert.equal(q.next(),b); assert.equal(q.next(),null);
assert.equal(q.add('d').id,'4');
// autoSendDue needs 2 s idle
assert.equal(M.autoSendDue('idle',true,10,2009),false);
assert.equal(M.autoSendDue('idle',true,10,2010),true);
assert.equal(M.autoSendDue('working',true,10,3000),false);
assert.equal(M.autoSendDue('idle',false,10,3000),false);
const data = new Map();
const ls = {getItem:k=>data.get(k) ?? null, setItem:(k,v)=>data.set(k,v)};
const s = M.store(ls,'one');
assert.equal(s.loadDraft(),''); assert.deepEqual(s.loadQueue(),[]);
s.saveDraft('draft'); assert.equal(s.loadDraft(),'draft');
s.saveQueue(q.items); assert.deepEqual(s.loadQueue(),q.items);
assert.equal(M.store(ls,'two').loadDraft(),'');
// history capped at 100
for (let i=0;i<105;i++) s.pushHistory(String(i));
s.pushHistory('104'); assert.equal(s.loadHistory().length,100);
assert.equal(s.loadHistory()[0],'5'); assert.equal(s.loadHistory().at(-1),'104');
s.pushHistory('5'); assert.equal(s.loadHistory().at(-1),'5');
// throwing localStorage gives empty draft
const broken = M.store({getItem(){throw Error('blocked');},setItem(){throw Error('quota');}},'one');
assert.equal(broken.loadDraft(),''); assert.deepEqual(broken.loadHistory(),[]); assert.deepEqual(broken.loadQueue(),[]);
assert.doesNotThrow(()=>{broken.saveDraft('x'); broken.pushHistory('x'); broken.saveQueue([]);});
for (const value of ['{','null','42','{}']) {
  data.set('hx.compose.one.draft',value); data.set('hx.compose.one.history',value); data.set('hx.compose.one.queue',value);
  assert.equal(s.loadDraft(),''); assert.deepEqual(s.loadHistory(),[]); assert.deepEqual(s.loadQueue(),[]);
}
assert.equal(M.store(undefined,'no-browser').loadDraft(),'');
// auto-send not persisted
assert.ok([...data.keys()].every(k=>/^hx\.compose\.one\.(draft|history|queue)$/.test(k)));
assert.equal(M.store(ls,'one').autoSend,undefined);
// review fixes: restored queue ids, shell-safe bug line, sigil boundary, blank history, corrupt queue rows
const restored = M.queueModel([{id: '7', text: 'a'}]);
assert.equal(restored.add('b').id, '8');
assert.match(M.buildMessage({intent: 'bug', text: '\nt`x` $y\\'}), /harness-bug "t\\`x\\` \\\$y\\\\" --detail ""/);
assert.deepEqual(M.missingRefs('mail a@b.com foo#bar #P-1', new Set()), ['P-1']);
const mem = new Map(), ls2 = {getItem: k => mem.get(k) ?? null, setItem: (k, v) => mem.set(k, v)};
const st = M.store(ls2, 's');
st.pushHistory('  '); assert.deepEqual(st.loadHistory(), []);
ls2.setItem('hx.compose.s.queue', JSON.stringify([{id: '1', text: 'ok'}, null, {id: 2}]));
assert.deepEqual(st.loadQueue(), [{id: '1', text: 'ok'}]);
console.log('PASS composer messages, references, queue, idle delay, session storage, history and storage failures');
