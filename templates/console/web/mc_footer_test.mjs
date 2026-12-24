import assert from 'node:assert/strict';
import {footerFacts,findFooter,cropDecision} from './mc_footer.js';

function testFooterFactsAutoMode(){
  assert.deepEqual(footerFacts('⏵⏵ auto mode on (shift+tab to cycle) · 2 shells'),{mode:'auto',shells:2});
  assert.deepEqual(footerFacts('⏵⏵ auto mode on (shift+tab to cycle)'),{mode:'auto',shells:null});
  assert.deepEqual(footerFacts('  ⏵⏵ auto mode on (shift+tab to cycle) · 2 shells  '),{mode:'auto',shells:2},'outer space is trimmed');
}

function testFooterFactsBypass(){
  assert.deepEqual(footerFacts('⏵⏵ bypass permissions on (shift+tab to cycle)'),{mode:'bypassPermissions',shells:null});
}

function testFooterFactsPromptMentionIsNull(){
  assert.equal(footerFacts('> please check that auto mode on this machine works with 2 shells'),null);
}

function testFindFooter(){
  const foot='  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt';
  assert.equal(findFooter(['─────',foot]).rows,1);
  assert.equal(findFooter([foot,'']).rows,2,'Claude Code leaves an empty row under the footer');
  assert.equal(findFooter([foot,'Do you want to proceed?']),null);
  assert.equal(findFooter(['','']),null);
  assert.equal(findFooter(['text',foot,'','']).rows,3,'two empty rows under the footer');
  assert.equal(findFooter(['text',foot,...Array(28).fill('')]).rows,29,'a screen that is not full yet');
}

function testCropDecision(){
  assert.deepEqual(cropDecision(2,42,40),{top:0,bottom:2});
  assert.deepEqual(cropDecision(1,42,40),{top:1,bottom:1});
  assert.deepEqual(cropDecision(0,42,40),{top:2,bottom:0});
  assert.deepEqual(cropDecision(0,40,40),{top:0,bottom:0});
  assert.deepEqual(cropDecision(29,42,40),{top:-27,bottom:29},'a screen that is not full moves down to the bottom');
}

// A failed assert throws at top level, so node exits non-zero.
testFooterFactsAutoMode();
testFooterFactsBypass();
testFooterFactsPromptMentionIsNull();
testFindFooter();
testCropDecision();
console.log('mc_footer: ok');
