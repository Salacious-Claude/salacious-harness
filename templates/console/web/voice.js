// Jarvis voice client (V0 spike): microphone -> voice-worklet.js (16 kHz int16 frames) -> the local voice
// worker over ws://127.0.0.1:<port>; reports the tab's listening state. Wire protocol: jarvis_voice.py.
const CLOSE_TEXT={4401:'voice token refused',4409:'voice worker busy'};
const BUSY=['thinking','speaking','claude'];
const LABEL={'idle':'idle','thinking':'thinking…','speaking':'speaking…','claude':'asking claude…','waking':'waking voice…','mic-off':'mic off','muted':'muted','mic-live':'mic live','listening':'listening…','transcribing':'transcribing…'};

export function createVoice({host=null,onState=()=>{},onAction=()=>{},deps={}}={}){
  const d={getUserMedia:c=>navigator.mediaDevices.getUserMedia(c),AudioContext:globalThis.AudioContext,
    AudioWorkletNode:globalThis.AudioWorkletNode,WebSocket:globalThis.WebSocket,now:()=>performance.now(),
    ...deps};
  d.workletUrl??=new URL('./voice-worklet.js',import.meta.url).href;
  d.playWorkletUrl??=new URL('./voice-play-worklet.js',import.meta.url).href;
  // run changes on every start/stop, so a late await or socket event from an older run does nothing.
  let run=0,active=false,port=null,token=null,ws=null,mic=null,muted=false,ready=false,speaking=false,ends=[],agent='idle',player=null,playing=false;
  const el=sel=>host?.querySelector(sel);
  const muteButton=el('.voice-mute');
  if(muteButton)muteButton.onclick=()=>setMuted(!muted);

  function set(state,info,notify=true){
    const micEl=el('.voice-mic');
    if(micEl){micEl.dataset.state=state.startsWith('error:')?'error':state;micEl.textContent=LABEL[state]||state.slice(6);}
    if(muteButton){muteButton.textContent=muted?'Unmute':'Mute';muteButton.setAttribute('aria-pressed',String(muted));}
    const text=el('.voice-text');
    if(text&&info)text.textContent=`“${info.text}” · audio ${info.audio_ms} ms · stt ${info.stt_ms} ms · round trip ${info.rt_ms??'?'} ms${info.truncated?' · cut at 30 s':''}`;
    if(notify)onState(state,info);
  }
  const live=()=>muted?'muted':BUSY.includes(agent)?agent:speaking?'listening':ends.length?'transcribing':ready?'mic-live':'waking';

  function releaseMic(){
    const m=mic;mic=null;if(!m)return;
    if(m.node){m.node.port.onmessage=null;m.node.disconnect();}
    m.source?.disconnect();
    for(const t of m.stream.getTracks())t.stop();
    m.ctx?.close().catch(()=>{});
  }
  async function openMic(mine){
    const stream=await d.getUserMedia({audio:{echoCancellation:true,noiseSuppression:true,channelCount:1}});
    const m={stream};
    // mic set: a faster openMic of a quick mute toggle already holds the microphone; keep one.
    if(mine!==run||muted||mic){for(const t of stream.getTracks())t.stop();return false;}
    mic=m;
    m.ctx=new d.AudioContext();
    await m.ctx.audioWorklet.addModule(d.workletUrl);
    if(mic!==m)return false;
    m.node=new d.AudioWorkletNode(m.ctx,'jarvis-voice');
    m.source=m.ctx.createMediaStreamSource(stream);
    m.source.connect(m.node);
    m.node.connect(m.ctx.destination); // pulls the graph; the node writes no output, so this is silence
    m.node.port.onmessage=e=>{if(mic===m&&ready&&!muted&&ws?.readyState===1)ws.send(e.data.buffer);};
    await m.ctx.resume?.();
    return true;
  }
  const sendJson=o=>{if(ws?.readyState===1)ws.send(JSON.stringify(o));};
  function setPlaying(on){if(on===playing)return;playing=on;sendJson({type:'playback',active:on});}
  // Playback context at the worker's 24 kHz, made on the first PCM frame; the mic context is separate.
  async function openPlayer(){
    const p={queue:[]};player=p;
    p.ctx=new d.AudioContext({sampleRate:24000});
    await p.ctx.audioWorklet.addModule(d.playWorkletUrl);
    if(player!==p)return;
    p.node=new d.AudioWorkletNode(p.ctx,'jarvis-play',{numberOfInputs:0,numberOfOutputs:1,outputChannelCount:[1]});
    p.node.port.onmessage=e=>{if(player===p&&e.data?.drain)setPlaying(false);};
    p.node.connect(p.ctx.destination);
    await p.ctx.resume?.();
    if(player!==p)return;
    for(const c of p.queue)p.node.port.postMessage({pcm:c},[c.buffer]);
    p.queue=null;
  }
  function play(buf){
    const pcm=new Int16Array(buf,0,buf.byteLength>>1);
    if(!pcm.length)return;
    if(!player)openPlayer().catch(e=>{console.warn('voice playback',e);releasePlayer();});
    const p=player;if(!p)return;
    if(p.queue)p.queue.push(pcm);else p.node.port.postMessage({pcm},[pcm.buffer]);
    setPlaying(true);
  }
  function flushPlayer(){
    if(player){if(player.queue)player.queue=[];else player.node.port.postMessage({flush:true});}
    setPlaying(false);
  }
  function releasePlayer(){
    const p=player;player=null;playing=false;if(!p)return;
    if(p.node){p.node.port.onmessage=null;p.node.disconnect();}
    p.ctx?.close().catch(()=>{});
  }
  function teardown(){
    run++;active=false;ready=false;speaking=false;ends=[];agent='idle';
    releaseMic();releasePlayer();
    if(ws){const s=ws;ws=null;s.onopen=s.onmessage=s.onclose=null;s.close();}
  }
  function fail(text){teardown();set('error:'+text);}

  function receive(m){
    if(m.type==='ready')ready=true;
    else if(m.type==='vad'){speaking=!!m.speaking;if(!m.speaking&&m.kept!==false)ends.push(d.now());}
    else if(m.type==='stt'){
      const at=ends.shift();
      const info={text:m.text,audio_ms:m.audio_ms,stt_ms:m.stt_ms,rt_ms:at==null?null:Math.round(d.now()-at)};
      if(m.truncated)info.truncated=true;
      set(live(),info);return;
    }
    else if(m.type==='error'){set('error:'+m.message);return;}
    else if(m.type==='state'){
      agent=String(m.state);set(live(),undefined,false);onState(agent,{escalations:m.escalations|0});return;
    }
    else if(m.type==='say'){onState('say',{text:m.text});return;}
    else if(m.type==='tts'){onState('tts',{engine:m.engine});return;}
    else if(m.type==='stop'){flushPlayer();return;}
    else if(m.type==='action'){onAction({id:m.id,session:m.session,text:m.text});return;}
    else return;
    set(live());
  }

  async function start(p,t){
    if(active&&p===port&&t===token)return;
    teardown();
    const mine=run;active=true;port=p;token=t;muted=false;
    set('waking');
    try{await openMic(mine);} // false when muted meanwhile: the worker still connects, unmute opens the mic
    catch(e){if(mine===run)fail(`microphone unavailable (${e?.name||e})`);return;}
    if(mine!==run)return;
    const s=ws=new d.WebSocket(`ws://127.0.0.1:${p}`);
    s.binaryType='arraybuffer';
    s.onopen=()=>s.send(JSON.stringify({type:'auth',token:t}));
    s.onmessage=e=>{if(ws!==s)return;
      if(typeof e.data==='string'){try{receive(JSON.parse(e.data));}catch(err){console.warn('voice frame',err);}}
      else if(e.data instanceof ArrayBuffer)play(e.data);};
    s.onclose=e=>{if(ws===s)fail(CLOSE_TEXT[e.code]||'voice worker disconnected');};
  }
  function stop(){teardown();muted=false;set('mic-off');}
  async function setMuted(on){
    if(on===muted)return;
    muted=on;
    if(!active){set(muted?'muted':'mic-off');return;}
    if(muted){releaseMic();set('muted');return;}
    const mine=run;
    try{if(await openMic(mine)&&mine===run)set(live());}
    catch(e){if(mine===run)fail(`microphone unavailable (${e?.name||e})`);}
  }
  function actionResult(id,ok,error){sendJson(ok?{type:'action_result',id,ok:true}:{type:'action_result',id,ok:false,error:error??''});}
  return {start,stop,setMuted,actionResult,waking:()=>set('waking'),fail};
}
