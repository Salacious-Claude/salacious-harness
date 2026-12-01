// Jarvis voice playback: AudioWorklet that plays 24 kHz mono int16 PCM chunks posted by voice.js. The context
// runs at 24 kHz, so no resampling. {pcm:Int16Array} queues a chunk, {flush:true} empties the queue at once
// (barge-in), and {drain:true} is posted once the queue has stayed empty for GRACE seconds after playing.
const GAIN=0.3/32768; // owner 2026-11-20: volume lowered by 70%
const GRACE=0.2;

export class PcmQueue{
  constructor(rate=24000){this.chunks=[];this.pos=0;this.idle=0;this.playing=false;this.grace=Math.round(rate*GRACE);}
  push(pcm){this.chunks.push(pcm);}
  flush(){this.chunks=[];this.pos=0;this.idle=0;this.playing=false;}
  // Fills out (Float32Array); returns true once when a played queue has been empty for the grace period.
  fill(out){
    let n=0;
    while(n<out.length&&this.chunks.length){
      const c=this.chunks[0];
      while(n<out.length&&this.pos<c.length)out[n++]=c[this.pos++]*GAIN;
      if(this.pos>=c.length){this.chunks.shift();this.pos=0;}
    }
    out.fill(0,n);
    if(n>0){this.playing=true;this.idle=0;return false;}
    if(!this.playing)return false;
    this.idle+=out.length;
    if(this.idle<this.grace)return false;
    this.playing=false;this.idle=0;return true;
  }
}

class JarvisPlay extends AudioWorkletProcessor{
  constructor(){
    super();this.q=new PcmQueue(sampleRate);
    this.port.onmessage=e=>{
      if(e.data.flush)this.q.flush();
      else if(e.data.pcm)this.q.push(e.data.pcm);
    };
  }
  process(inputs,outputs){
    const out=outputs[0]&&outputs[0][0];
    if(out&&this.q.fill(out))this.port.postMessage({drain:true});
    return true;
  }
}
registerProcessor('jarvis-play',JarvisPlay);
