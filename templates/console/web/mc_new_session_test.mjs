import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
const source=await readFile(new URL('./mc_new_session.js',import.meta.url),'utf8');
const {targetPath,rootOptions,nameFromURL,nameFromPath,pathHint,validate,statusModel,buttonsFor,mount,sessionId,blockedNotice}=await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
assert.equal(mount({}),null);
for(const url of ['https://host/team/project.git','git@host:team/project.git','https://host/project.git/','https://host/project.git?branch=main'])assert.equal(nameFromURL(url),'project');
assert.equal(nameFromURL(''),'');
assert.equal(validate({mode:'new',name:'Project_1-x'}),'');
for(const name of ['','../bad','a b','a.b','é'])assert(validate({mode:'new',name}));
for(const url of ['https://host/a','git@host:team/a.git'])assert.equal(validate({mode:'clone',name:'a',url}),'');
for(const url of ['http://host/a','file:///a','git@host:','https://host/a b'])assert(validate({mode:'clone',name:'a',url}));
assert(validate({mode:'open'}));assert.equal(validate({mode:'open',scan_id:'s',folder_id:'f'}),'');
const model=statusModel({state:'failed',error:'bad',retryable:true,steps:[{name:'folder',state:'done'},{name:'git init',state:'done'},{name:'clone',state:'running'},{name:'install',state:'failed'},{name:'update',state:'running'},{name:'launch',state:'running'}]});
assert.deepEqual(model.steps.map(s=>s.label),['creating folder','initializing git','cloning','installing harness','updating harness','starting']);
assert.deepEqual(model.steps.map(s=>s.mark),['✓','✓','◌','✕','◌','◌']);assert.equal(model.error,'bad');
assert.deepEqual(buttonsFor(),{launch:true,retry:false,send:false,discard:false});
// A kept job (unsent prompt or retryable failure) can be discarded for a fresh form.
assert.equal(buttonsFor({state:'done',prompt:'not_sent'}).discard,true);
assert.equal(buttonsFor({state:'failed',retryable:true}).discard,true);
assert.equal(buttonsFor({state:'running',prompt:'pending'}).discard,false);
for(const state of ['running','lost','done'])assert.equal(buttonsFor({state,retryable:true}).retry,false);
assert.equal(buttonsFor({state:'failed',retryable:true}).retry,true);
assert.equal(buttonsFor({state:'failed',retryable:false}).retry,false);
for(const prompt of ['none','pending','sent'])assert.equal(buttonsFor({state:'done',prompt}).send,false);
assert.equal(buttonsFor({state:'done',prompt:'not_sent'}).send,true);
assert.equal(buttonsFor({state:'lost',prompt:'not_sent'}).send,false);
const rows=[{session:'$4',name:'hg'},{session:'$5',name:'proj'}];
assert.equal(sessionId(rows,'proj'),'$5');assert.equal(sessionId(rows,'$4'),'$4');assert.equal(sessionId(rows,'nope'),null);assert.equal(sessionId(null,'x'),null);
console.log('PASS new session pure functions');

assert.equal(targetPath({label:'~'},'demo'),'~/demo');
assert.equal(targetPath({label:'~/projects/'},'demo'),'~/projects/demo');
assert.equal(targetPath({label:'~/projects'},''),'~/projects/');
assert.equal(targetPath(null,'demo'),'');
assert.deepEqual(rootOptions([{id:'r0',label:'~',exists:true},{id:'r1',label:'~/projects',exists:false}]),[{value:'r0',label:'~'},{value:'r1',label:'~/projects (will be created)'}]);
assert.deepEqual(rootOptions(null),[]);

assert.equal(blockedNotice(), '');
assert.equal(blockedNotice({blocked:null}), '');
assert.equal(blockedNotice({blocked:'trust',path:'~/my-project'}), 'Claude is asking you to trust ~/my-project. Answer it in the session.');
assert.equal(blockedNotice({blocked:'login'}), 'Claude needs you to sign in in the session.');
assert.equal(blockedNotice({blocked:'other'}), '');

// nameFromPath derives a safe name
assert.equal(nameFromPath('E:\\Code\\My Game'),'My-Game');
assert.equal(nameFromPath('/mnt/e/x/'),'x');
assert.equal(nameFromPath('/home/user/--My.App--/'),'My-App');
assert.equal(nameFromPath(''),'');

// validate import
assert(validate({mode:'import',path:'',name:'proj'}));
assert(validate({mode:'import',path:'   ',name:'proj'}));
assert(validate({mode:'import',path:'/mnt/e/x',name:'bad name'}));
assert.equal(validate({mode:'import',path:'/mnt/e/x',name:'proj_1-x'}),'');
assert(validate({mode:'unknown',name:'a'}));
assert.equal(validate({mode:'open',scan_id:'s',folder_id:'f'}),'');
assert.equal(validate({mode:'new',name:'proj'}),'');
assert.equal(validate({mode:'clone',name:'proj',url:'https://host/a'}),'');

// pathHint only for /mnt and drive paths
assert(pathHint('/mnt/e/x/'));
assert(pathHint('E:\\Code\\My Game'));
assert(pathHint('E:/Code/My Game'));
assert.equal(pathHint('/home/user/project'),'');
assert.equal(pathHint(''),'');

// source has the Import folder tab and sends mode import with path
assert(source.includes("['import','Import folder']"));
assert(source.includes('tabButtons.length'));
assert(source.includes("mode:'import',path:"));
assert(source.includes('reply.imported'));
assert(source.includes('event?.detail?.mode'));
