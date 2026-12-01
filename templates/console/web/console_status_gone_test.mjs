// Tests for gone-session status polling guard in console.js: node templates/console/web/console_status_gone_test.mjs
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';

const source=await readFile(new URL('./console.js',import.meta.url),'utf8');
const cut=source.match(/\/\/ <status-gone>\n([\s\S]*?)\/\/ <\/status-gone>/);
assert(cut,'console.js has no status-gone block');

const {goneSessions,markSessionGone,clearSessionGone,shouldPollStatus}=new Function(
  cut[1]+'\nreturn {goneSessions,markSessionGone,clearSessionGone,shouldPollStatus};'
)();

assert.equal(shouldPollStatus('a'),true,'shouldPollStatus("a") is true initially');
assert.equal(shouldPollStatus(''),false,'shouldPollStatus("") is false');
assert.equal(shouldPollStatus(null),false,'shouldPollStatus(null) is false');
assert.equal(shouldPollStatus(undefined),false,'shouldPollStatus(undefined) is false');

markSessionGone('a');
assert.equal(shouldPollStatus('a'),false,'after markSessionGone("a"), shouldPollStatus("a") is false');
assert.equal(shouldPollStatus('b'),true,'after markSessionGone("a"), shouldPollStatus("b") is true');
assert.equal(goneSessions.has('a'),true,'goneSessions tracks "a"');

clearSessionGone('a');
assert.equal(shouldPollStatus('a'),true,'after clearSessionGone("a"), shouldPollStatus("a") is true');

markSessionGone('');
markSessionGone(null);
assert.equal(shouldPollStatus(''),false,'empty string stays non-pollable');
assert.equal(shouldPollStatus(null),false,'null stays non-pollable');
assert.equal(shouldPollStatus('b'),true,'live session unaffected by empty/null mark');

const pollMatch=source.match(/setInterval\(\(\)=>\{[^\n]*send\('status'[^\n]*\},2000\);/);
assert(pollMatch,'console.js has a 2000 ms status poll');
assert(pollMatch[0].includes('shouldPollStatus('),'status poll calls shouldPollStatus(');

const statusHandler=source.match(/else if\(m\.type==='status'\)\{([\s\S]*?)\n    \}/);
assert(statusHandler,'console.js has a status reply handler');
assert(/m\.gone\s*===\s*true/.test(statusHandler[1]),'status reply handler checks reply.gone === true');
assert(/markSessionGone\(m\.session\)/.test(statusHandler[1]),'status reply handler calls markSessionGone(');

const invHandler=source.match(/if\(m\.type==='inventory'\)\{([\s\S]*?)else if\(/);
assert(invHandler,'console.js has an inventory handler');
assert(invHandler[1].includes('clearSessionGone('),'inventory handler calls clearSessionGone(');

const errHandler=source.match(/else if\(m\.type==='error'\)\{([\s\S]*?)\n    \}/);
assert(errHandler,'console.js has an error handler');
assert(errHandler[1].includes("'tmux command failed: display-message'"),'error handler has defensive display-message fallback');
assert(errHandler[1].includes('markSessionGone('),'error handler marks session gone on fallback');

console.log('PASS status-gone: goneSessions helpers, 2s status poll guard, reply.gone handler, inventory clear, error fallback');
