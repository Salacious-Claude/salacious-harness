// Tests for the Jarvis voice client (V0 spike): node web/voice_test.mjs
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
const load=async name=>import('data:text/javascript;base64,'+Buffer.from(await readFile(new URL('./'+name,import.meta.url),'utf8')).toString('base64'));

// --- worklet: 16 kHz int16 frames of 320 samples ---
globalThis.AudioWorkletProcessor=class{constructor(){this.port={posted:[],postMessage(m){this.posted.push(m);}};}};
let registered=null;globalThis.registerProcessor=(name,cls)=>{registered={name,cls};};
globalThis.sampleRate=48000;
const {Downsampler}=await load('voice-worklet.js');
assert.equal(registered.name,'jarvis-voice');
function feed(ds,signal,chunk=128){const out=[];for(let i=0;i<signal.length;i+=chunk)out.push(...ds.push(signal.subarray(i,i+chunk)));return out;}
const sine=(rate,sec,f=440,a=0.5)=>Float32Array.from({length:rate*sec},(_,i)=>a*Math.sin(2*Math.PI*f*i/rate));
{
  const frames=feed(new Downsampler(48000),sine(48000,1));
  assert.equal(frames.length,50);assert(frames.every(f=>f instanceof Int16Array&&f.length===320));
  const all=frames.flatMap(f=>[...f]);
  // A 3-sample average centred one 48 kHz sample later than the 16 kHz instant.
  const worst=Math.max(...all.map((v,n)=>Math.abs(v-0.5*32767*Math.sin(2*Math.PI*440*(3*n+1)/48000))));
  assert(worst<0.01*32767,'48k sine error '+worst);
}
{
  const frames=feed(new Downsampler(44100),sine(44100,1),441);
  const n=frames.length*320;assert(n>=15680&&n<=16000,'44.1k gave '+n);
}
{
  const [f]=feed(new Downsampler(16000),Float32Array.from({length:320},(_,i)=>i%2?2:-2));
  assert.equal(f[0],-32767);assert.equal(f[1],32767);
}
{
  const p=new registered.cls();
  for(let i=0;i<15;i++)assert.equal(p.process([[new Float32Array(128)]]),true);
  assert.equal(p.port.posted.length,2);
  assert.equal(p.process([[]]),true);
}

{ // play worklet queue
  const {PcmQueue}=await load('voice-play-worklet.js');assert.equal(registered.name,'jarvis-play');
  const q=new PcmQueue(24000),o=new Float32Array(4);
  q.push(Int16Array.from([16384,-32768,0]));q.push(Int16Array.from([8192,8192]));
  assert.equal(q.fill(o),false);assert.deepEqual([...o],[0.5,-1,0,0.25].map(v=>Math.fround(v*0.3)));/* volume -70%, owner 2026-11-20 */
  assert.equal(q.fill(o),false);assert.deepEqual([...o],[0.25,0,0,0].map(v=>Math.fround(v*0.3)));
  let drains=0;for(let i=0;i<2000;i++)if(q.fill(o))drains++;assert.equal(drains,1,'one drain after grace');
  q.push(Int16Array.from([1]));q.fill(o);q.flush();assert.equal(q.fill(o),false);assert.deepEqual([...o],[0,0,0,0]);
}

// --- client ---
const {createVoice}=await load('voice.js');
const tick=()=>new Promise(r=>setTimeout(r,0));
function rig({deny=false,hold=false}={}){
  const t={nodes:{},now:0,sockets:[],streams:[],contexts:[],gum:[],states:[]};
  t.release=null;t.releases=[];
  const deps={
    now:()=>t.now,workletUrl:'voice-worklet.js',playWorkletUrl:'voice-play-worklet.js',
    getUserMedia:c=>{t.gum.push(c);
      const stream={tracks:[{stopped:false,stop(){this.stopped=true;}}],getTracks(){return this.tracks;}};t.streams.push(stream);
      if(deny)return Promise.reject(Object.assign(new Error('no'),{name:'NotAllowedError'}));
      if(hold)return new Promise(r=>{t.release=()=>r(stream);t.releases.push(t.release);});
      return Promise.resolve(stream);},
    AudioContext:class{constructor(o){this.opts=o;this.closed=false;this.modules=[];this.destination={};this.audioWorklet={addModule:async u=>{this.modules.push(u);}};t.contexts.push(this);}
      createMediaStreamSource(){return {connect(){},disconnect(){}};} resume(){return Promise.resolve();} close(){this.closed=true;return Promise.resolve();}},
    AudioWorkletNode:class{constructor(ctx,name,o){this.name=name;this.opts=o;this.port={onmessage:null,posted:[],postMessage(m){this.posted.push(m);}};t.nodes[name]=this;if(name==='jarvis-voice')t.node=this;} connect(){} disconnect(){this.disconnected=true;}},
    WebSocket:class{constructor(url){this.url=url;this.sent=[];this.readyState=0;this.closed=null;t.sockets.push(this);}
      send(x){this.sent.push(x);} close(){this.readyState=3;this.closed=true;}
      _open(){this.readyState=1;this.onopen?.();} _msg(m){this.onmessage?.({data:JSON.stringify(m)});} _bin(a){this.onmessage?.({data:a.buffer});} _drop(code){this.readyState=3;this.onclose?.({code});}},
  };
  t.actions=[];t.voice=createVoice({onState:(s,info)=>t.states.push(info?[s,info]:s),onAction:a=>t.actions.push(a),deps});
  t.frame=()=>t.node.port.onmessage?.({data:new Int16Array(320)});
  return t;
}
const last=t=>t.states[t.states.length-1];
{ // start: mic constraints, auth first, frames after ready
  const t=rig();t.voice.start(5555,'tok');await tick();await tick();
  assert.deepEqual(t.gum[0],{audio:{echoCancellation:true,noiseSuppression:true,channelCount:1}});
  const ws=t.sockets[0];assert.equal(ws.url,'ws://127.0.0.1:5555');assert.equal(ws.binaryType,'arraybuffer');
  assert.equal(last(t),'waking');ws._open();
  assert.deepEqual(JSON.parse(ws.sent[0]),{type:'auth',token:'tok'});
  t.frame();assert.equal(ws.sent.length,1,'no frames before ready');
  ws._msg({type:'ready',model:'base.en'});assert.equal(last(t),'mic-live');
  t.frame();assert.equal(ws.sent.length,2);assert(ws.sent[1] instanceof ArrayBuffer);assert.equal(ws.sent[1].byteLength,640);
  // listening, transcribing, transcript with round trip
  ws._msg({type:'vad',speaking:true});assert.equal(last(t),'listening');
  t.now=1000;ws._msg({type:'vad',speaking:false,kept:true});assert.equal(last(t),'transcribing');
  t.now=1650;ws._msg({type:'stt',text:'hello',audio_ms:900,stt_ms:500});
  assert.deepEqual(last(t),['mic-live',{text:'hello',audio_ms:900,stt_ms:500,rt_ms:650}]);
  // a dropped utterance goes straight back to mic-live
  ws._msg({type:'vad',speaking:true});ws._msg({type:'vad',speaking:false,kept:false});assert.equal(last(t),'mic-live');
  // a worker error is shown, listening goes on
  ws._msg({type:'error',message:'whisper: boom'});assert.equal(last(t),'error:whisper: boom');
  ws._msg({type:'vad',speaking:true});assert.equal(last(t),'listening');
  // the same worker again does not restart the mic
  t.voice.start(5555,'tok');await tick();assert.equal(t.gum.length,1);assert.equal(t.sockets.length,1);
  // stop releases everything
  t.voice.stop();assert(t.streams[0].tracks[0].stopped);assert(t.contexts[0].closed);assert(ws.closed);
  assert.equal(last(t),'mic-off');const n=ws.sent.length;t.frame();assert.equal(ws.sent.length,n);
  ws._drop(1006);assert.equal(last(t),'mic-off','close after stop is quiet');
}
{ // stop while the microphone is still being granted
  const t=rig({hold:true});t.voice.start(1,'tok');await tick();t.voice.stop();t.release();await tick();await tick();
  assert(t.streams[0].tracks[0].stopped);assert.equal(t.sockets.length,0);assert.equal(t.contexts.length,0);assert.equal(last(t),'mic-off');
}
{ // mute keeps the worker, releases the mic; unmute takes it again
  const t=rig();t.voice.start(2,'tok');await tick();await tick();const ws=t.sockets[0];ws._open();ws._msg({type:'ready',model:'m'});
  t.voice.setMuted(true);assert.equal(last(t),'muted');assert(t.streams[0].tracks[0].stopped);assert(t.contexts[0].closed);assert.equal(ws.closed,null);
  const n=ws.sent.length;t.frame();assert.equal(ws.sent.length,n);
  t.voice.setMuted(false);await tick();await tick();assert.equal(t.gum.length,2);assert.equal(last(t),'mic-live');
  t.frame();assert.equal(ws.sent.length,n+1);
  t.voice.stop();t.voice.start(2,'tok');await tick();await tick();t.sockets[1]._open();t.sockets[1]._msg({type:'ready',model:'m'});
  assert.equal(last(t),'mic-live','mute is not kept across visits');
}
{ // refused token and lost worker
  const t=rig();t.voice.start(3,'bad');await tick();await tick();t.sockets[0]._open();t.sockets[0]._drop(4401);
  assert.equal(last(t),'error:voice token refused');assert(t.streams[0].tracks[0].stopped);
  const u=rig();u.voice.start(3,'tok');await tick();await tick();u.sockets[0]._open();u.sockets[0]._msg({type:'ready',model:'m'});u.sockets[0]._drop(1006);
  assert.equal(last(u),'error:voice worker disconnected');assert(u.contexts[0].closed);
}
{ // no microphone
  const t=rig({deny:true});t.voice.start(4,'tok');await tick();await tick();
  assert.equal(last(t),'error:microphone unavailable (NotAllowedError)');assert.equal(t.sockets.length,0);
}
{ // fail() from the backend
  const t=rig();t.voice.waking();assert.equal(last(t),'waking');t.voice.fail('voice venv python missing: /x');assert.equal(last(t),'error:voice venv python missing: /x');
}
{ // mute while the mic is still being granted: the worker still connects; unmute then goes live
  const t=rig({hold:true});t.voice.start(6,'tok');await tick();t.voice.setMuted(true);t.release();await tick();await tick();
  assert.equal(t.sockets.length,1,'socket opened although muted during waking');assert(t.streams[0].tracks[0].stopped);
  const ws=t.sockets[0];ws._open();ws._msg({type:'ready',model:'m'});assert.equal(last(t),'muted');
  t.voice.setMuted(false);await tick();t.release();await tick();await tick();
  assert.equal(last(t),'mic-live');const n=ws.sent.length;t.frame();assert.equal(ws.sent.length,n+1);
}
{ // fast unmute, mute, unmute: one live microphone, not two
  const t=rig({hold:true});t.voice.start(7,'tok');await tick();t.release();await tick();await tick();
  t.sockets[0]._open();t.sockets[0]._msg({type:'ready',model:'m'});
  t.voice.setMuted(true);t.voice.setMuted(false);await tick();t.voice.setMuted(true);t.voice.setMuted(false);await tick();
  for(const r of t.releases.slice(1))r();await tick();await tick();await tick();
  const liveStreams=t.streams.filter(s=>!s.tracks[0].stopped).length,openCtx=t.contexts.filter(c=>!c.closed).length;
  assert.equal(liveStreams,1,'live streams '+liveStreams);assert.equal(openCtx,1,'open contexts '+openCtx);assert.equal(last(t),'mic-live');
  t.voice.stop();assert.equal(t.streams.filter(s=>!s.tracks[0].stopped).length,0,'stop left a stream live');
}
{ // playback: binary PCM reaches the player, barge-in flush, playback flag
  const t=rig();t.voice.start(8,'tok');await tick();await tick();const ws=t.sockets[0];ws._open();ws._msg({type:'ready',model:'m'});
  const sentJson=()=>ws.sent.filter(x=>typeof x==='string').map(JSON.parse);
  assert.equal(t.nodes['jarvis-play'],undefined,'player is lazy');
  ws._bin(Int16Array.from([1,2,3,4]));await tick();await tick();await tick();
  const pc=t.contexts[1];assert.equal(pc.opts.sampleRate,24000);assert.deepEqual(pc.modules,['voice-play-worklet.js']);
  const pn=t.nodes['jarvis-play'];assert.equal(pn.opts.outputChannelCount[0],1);
  const pcm=pn.port.posted.filter(m=>m.pcm);assert.equal(pcm.length,1);assert.deepEqual([...pcm[0].pcm],[1,2,3,4]);
  ws._bin(Int16Array.from([5,6]));await tick();
  assert.equal(pn.port.posted.filter(m=>m.pcm).length,2);
  assert.deepEqual(sentJson().filter(m=>m.type==='playback'),[{type:'playback',active:true}],'true once per burst');
  // drain ends the burst; next burst announces again
  pn.port.onmessage({data:{drain:true}});
  assert.deepEqual(sentJson().filter(m=>m.type==='playback').pop(),{type:'playback',active:false});
  ws._bin(Int16Array.from([7,8]));await tick();
  assert.equal(sentJson().filter(m=>m.type==='playback'&&m.active).length,2);
  // stop flushes at once and sends playback false
  ws._msg({type:'stop'});
  assert.deepEqual(pn.port.posted.pop(),{flush:true});
  assert.deepEqual(sentJson().filter(m=>m.type==='playback').pop(),{type:'playback',active:false});
  const before=sentJson().length;ws._msg({type:'stop'});assert.equal(sentJson().length,before,'no false twice');
  // wire messages reach onState; labels
  ws._msg({type:'state',state:'thinking',escalations:2});
  assert.deepEqual(last(t),['thinking',{escalations:2}]);
  ws._msg({type:'say',text:'Right away, sir.'});assert.deepEqual(last(t),['say',{text:'Right away, sir.'}]);
  ws._msg({type:'tts',engine:'piper'});assert.deepEqual(last(t),['tts',{engine:'piper'}]);
  // action and result
  ws._msg({type:'action',id:'a1',session:'session',text:'run the tests'});
  assert.deepEqual(t.actions,[{id:'a1',session:'session',text:'run the tests'}]);
  t.voice.actionResult('a1',false,'no such session');
  assert.deepEqual(sentJson().pop(),{type:'action_result',id:'a1',ok:false,error:'no such session'});
  t.voice.actionResult('a2',true);assert.deepEqual(sentJson().pop(),{type:'action_result',id:'a2',ok:true});
  // mute keeps the player; stop releases mic and player
  t.voice.setMuted(true);assert(!pc.closed);t.voice.setMuted(false);await tick();await tick();
  t.voice.stop();assert(pc.closed,'playback context closed');assert(pn.disconnected);assert(t.contexts[0].closed);
  const nb=pn.port.posted.length;ws.onmessage?.({data:Int16Array.from([1]).buffer});assert.equal(pn.port.posted.length,nb);
}
{ // thinking label wins over mic-live until the worker goes idle
  const t=rig();t.voice.start(9,'tok');await tick();await tick();const ws=t.sockets[0];ws._open();ws._msg({type:'ready',model:'m'});
  ws._msg({type:'state',state:'speaking',escalations:0});assert.equal(last(t)[0],'speaking');
  ws._msg({type:'state',state:'idle',escalations:0});assert.equal(last(t)[0],'idle');
}
console.log('voice client tests PASS');
