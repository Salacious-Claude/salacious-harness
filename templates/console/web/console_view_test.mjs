// Tests for the 'ui' frame view driver in console.js: node templates/console/web/console_view_test.mjs
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';

const source=await readFile(new URL('./console.js',import.meta.url),'utf8');
const cut=source.match(/\/\/ <ui-view>\n([\s\S]*?)\/\/ <\/ui-view>/);
assert(cut,'console.js has no ui-view block');

const {uiFrameToActions,applyUiActions}=new Function(
  cut[1]+'\nreturn {uiFrameToActions,applyUiActions};'
)();

// Layout views: same names as the #layouts data-l buttons.
assert.deepEqual(uiFrameToActions({type:'ui',view:'terminal'}),[{kind:'layout',name:'focus'}],'terminal -> layout focus');
assert.deepEqual(uiFrameToActions({type:'ui',view:'ops'}),[{kind:'layout',name:'ops'}],'ops -> layout ops');
assert.deepEqual(uiFrameToActions({type:'ui',view:'voice'}),[{kind:'layout',name:'voice'}],'voice -> layout voice');
assert.deepEqual(uiFrameToActions({type:'ui',view:'night'}),[{kind:'layout',name:'night'}],'night -> layout night');

// Route and colab: close the other first, then open.
assert.deepEqual(uiFrameToActions({type:'ui',view:'route'}),[{kind:'colab',op:'close'},{kind:'route',op:'open'}],'route -> close colab, open route');
assert.deepEqual(uiFrameToActions({type:'ui',view:'colab'}),[{kind:'route',op:'close'},{kind:'colab',op:'open'}],'colab -> close route, open colab');

// Unknown or malformed frames: no actions.
assert.deepEqual(uiFrameToActions({type:'ui',view:'nope'}),[],'unknown view -> no actions');
assert.deepEqual(uiFrameToActions({type:'ui',view:'toString'}),[],'prototype key -> no actions');
assert.deepEqual(uiFrameToActions({type:'ui'}),[],'missing view -> no actions');
assert.deepEqual(uiFrameToActions({type:'ui',view:3}),[],'non-string view -> no actions');
assert.deepEqual(uiFrameToActions({type:'reload',view:'ops'}),[],'non-ui frame -> no actions');
assert.deepEqual(uiFrameToActions(null),[],'null frame -> no actions');
assert.deepEqual(uiFrameToActions(undefined),[],'undefined frame -> no actions');
assert.deepEqual(uiFrameToActions('ui'),[],'string frame -> no actions');

// applyUiActions calls the existing hooks in order.
const calls=[];
const HX={
  panes:{setLayout:n=>calls.push(['setLayout',n])},
  routeView:{open:()=>calls.push(['route','open']),close:()=>calls.push(['route','close'])},
  colabView:{open:()=>calls.push(['colab','open']),close:()=>calls.push(['colab','close'])},
};
applyUiActions(uiFrameToActions({type:'ui',view:'terminal'}),HX);
assert.deepEqual(calls.splice(0),[['setLayout','focus']],'terminal calls panes.setLayout("focus")');
applyUiActions(uiFrameToActions({type:'ui',view:'route'}),HX);
assert.deepEqual(calls.splice(0),[['colab','close'],['route','open']],'route closes colab then opens route');
applyUiActions(uiFrameToActions({type:'ui',view:'colab'}),HX);
assert.deepEqual(calls.splice(0),[['route','close'],['colab','open']],'colab closes route then opens colab');
applyUiActions(uiFrameToActions({type:'ui',view:'nope'}),HX);
assert.deepEqual(calls,[],'unknown view calls nothing');
applyUiActions(uiFrameToActions({type:'ui',view:'route'}),{});
applyUiActions(uiFrameToActions({type:'ui',view:'ops'}),undefined);

// Handler branch wired in the message handler; no focus call in the block.
assert(/if\(m\.type==='ui'\)\{applyUiActions\(uiFrameToActions\(m\),window\.HX\);return;\}/.test(source),'console.js handles m.type===\'ui\'');
assert(!/focus\(|SetForegroundWindow|activate\(/.test(cut[1]),'ui-view block never focuses');

console.log('console_view_test ok');
