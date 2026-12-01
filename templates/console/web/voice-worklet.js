// Jarvis voice capture (V0 spike): AudioWorklet that turns the microphone into 16 kHz mono int16 frames
// of 320 samples (20 ms) and posts each frame to the main thread (voice.js).
const OUT_RATE=16000,FRAME=320;

// Box filter: each output sample is the mean of the input samples in its slot (3 samples at 48 kHz).
export class Downsampler{
  constructor(inRate,outRate=OUT_RATE){
    this.ratio=inRate/outRate;this.acc=0;this.count=0;this.seen=0;this.made=0;this.next=this.ratio;
    this.frame=new Int16Array(FRAME);this.fill=0;
  }
  push(input){
    const frames=[];
    for(let i=0;i<input.length;i++){
      this.acc+=input[i];this.count++;this.seen++;
      if(this.seen<this.next)continue;
      const v=Math.max(-1,Math.min(1,this.acc/this.count));
      this.frame[this.fill++]=Math.round(v*32767);
      this.acc=0;this.count=0;this.made++;this.next=(this.made+1)*this.ratio;
      if(this.fill===FRAME){frames.push(this.frame);this.frame=new Int16Array(FRAME);this.fill=0;}
    }
    return frames;
  }
}

class JarvisVoice extends AudioWorkletProcessor{
  constructor(){super();this.down=new Downsampler(sampleRate);}
  process(inputs){
    const channel=inputs[0]&&inputs[0][0];
    if(channel)for(const f of this.down.push(channel))this.port.postMessage(f,[f.buffer]);
    return true;
  }
}
registerProcessor('jarvis-voice',JarvisVoice);
