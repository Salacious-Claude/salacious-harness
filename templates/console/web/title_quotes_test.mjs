import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {createRequire} from 'node:module';

const require=createRequire(import.meta.url);
const TQ=require('./title_quotes.js');
const data=require('./science_quotes.js');
const measure=s=>[...s].reduce((w,c)=>w+(c==='\u2003'?24:6),0);

let failed=0;
function check(name,fn){try{fn();console.log('PASS '+name);}catch(e){failed++;console.log('FAIL '+name);console.log(e&&e.stack||e);}}

check('data file has quotes with author and a licence',()=>{
  assert.ok(data.quotes.length>=100);
  assert.match(data.license,/MIT/);
  for(const q of data.quotes){assert.ok(q.text&&q.author);assert.ok(q.text.length<=160);}
});
check('quote is centred on the window width',()=>{
  const base='Salacious Harness · version 1.0.160',quote=TQ.format({text:'E = mc2',author:'Albert Einstein'});
  const t=TQ.centred(base,quote,2560,measure);
  assert.ok(t.startsWith(base)&&t.endsWith(quote));
  const centre=32+measure(t.slice(0,t.length-quote.length))+measure(quote)/2;
  assert.ok(Math.abs(centre-1280)<=6,'centre at '+centre);
});
check('wide window stays under the caption character limit',()=>{
  const base='Salacious Harness · version 1.0.162',quote=TQ.format({text:'Without freedom of thought there can be no such thing as wisdom.',author:'Benjamin Franklin'});
  const t=TQ.centred(base,quote,3840,measure);
  assert.ok(t.length<=250,'length '+t.length);assert.ok(t.endsWith(quote));
  const centre=32+measure(t.slice(0,t.length-quote.length))+measure(quote)/2;
  assert.ok(Math.abs(centre-1920)<=6,'centre at '+centre);
});
check('narrow window falls back to a separator',()=>{
  const t=TQ.centred('Salacious Harness','“'+'x'.repeat(150)+'” — A',400,measure);
  assert.ok(t.includes('   ·   '));
});
check('no quote leaves the base title',()=>assert.equal(TQ.centred('Base','',2000,measure),'Base'));
check('order is a permutation',()=>assert.deepEqual([...TQ.order(10)].sort((a,b)=>a-b),[...Array(10).keys()]));
{
  const applied=[];let period=0,tick=null;
  const n=await TQ.start(q=>applied.push(q),{data,setIntervalFn:(f,ms)=>{tick=f;period=ms;}});
  check('start applies a quote now and every 30 s',()=>{
    assert.equal(n,data.quotes.length);assert.equal(period,30000);assert.equal(applied.length,1);
    tick();assert.equal(applied.length,2);assert.notEqual(applied[0],applied[1]);
  });
}
const html=await readFile(new URL('./index.html',import.meta.url),'utf8');
check('index.html loads science_quotes.js, then title_quotes.js, before console.js',()=>{const s=html.indexOf('science_quotes.js'),t=html.indexOf('title_quotes.js');assert.ok(s>0&&s<t&&t<html.indexOf('<script src="console.js"'));});
if(failed){console.log(failed+' failed');process.exit(1);}
