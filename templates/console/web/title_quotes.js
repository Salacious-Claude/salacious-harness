// Owner 2026-11-23: a science/math/physics quote in the middle of the window title bar, changing about every 30 s.
// The title bar is the native Windows one (Tauri decorations), which draws its text left-aligned; the quote is moved
// to the middle by padding with spaces, measured in the title bar font. Data: science_quotes.js (quotable-io/data, MIT).
(function(root){
  'use strict';
  const PERIOD_MS=30000;
  const TITLE_FONT='12px "Segoe UI Variable Text","Segoe UI",sans-serif';
  const TEXT_LEFT=32;   // CSS px from the window edge to the start of the title text (icon and margins)
  const RIGHT_KEEP=150; // CSS px kept clear for the minimize/maximize/close buttons

  function format(q){return q?`“${q.text}” — ${q.author}`:'';}

  // base + spaces + quote, with the quote centred on `width`. measure(text) returns the text width in CSS px.
  // The native caption draws only about its first 255 characters, so the gap is mostly em spaces (U+2003, about 4
  // spaces wide), finished with plain spaces, and a title over MAX_CHARS falls back to the separator.
  const EM=' ',MAX_CHARS=250;
  function centred(base,quote,width,measure){
    if(!quote)return base;
    const space=measure(' ')||3,em=measure(EM)||space*4;
    const room=width-TEXT_LEFT-RIGHT_KEEP;
    const qw=measure(quote),bw=measure(base);
    const gap=width/2-qw/2-TEXT_LEFT-bw;
    const ne=Math.max(0,Math.floor(gap/em)),ns=Math.max(0,Math.floor((gap-ne*em)/space));
    const pad=EM.repeat(ne)+' '.repeat(ns);
    if(gap<4*space||bw+gap+qw>room||base.length+pad.length+quote.length>MAX_CHARS)return base+'   ·   '+quote;
    return base+pad+quote;
  }

  // A shuffled order that does not repeat a quote until all have been shown.
  function order(count,rand=Math.random){
    const a=[...Array(count).keys()];
    for(let i=a.length-1;i>0;i--){const j=Math.floor(rand()*(i+1));[a[i],a[j]]=[a[j],a[i]];}
    return a;
  }

  // Browser side: start(apply) loads the quotes and calls apply(quoteText) now and every PERIOD_MS.
  // The data comes from science_quotes.js (root.SCIENCE_QUOTES): the window CSP blocks fetch of local files.
  function start(apply,{data=root.SCIENCE_QUOTES,setIntervalFn=root.setInterval}={}){
    let quotes=[],seq=[],pos=0;
    const next=()=>{
      if(!quotes.length)return;
      if(pos>=seq.length){seq=order(quotes.length);pos=0;}
      apply(format(quotes[seq[pos++]]));
    };
    return Promise.resolve(data).then(d=>{
      quotes=(d&&Array.isArray(d.quotes)?d.quotes:[]).filter(q=>q&&q.text&&q.author);
      next();
      setIntervalFn(next,PERIOD_MS);
      return quotes.length;
    }).catch(()=>0);
  }

  let ctx=null;
  function measureTitle(text){
    if(!ctx){const c=root.document&&root.document.createElement('canvas');ctx=c&&c.getContext('2d');if(ctx)ctx.font=TITLE_FONT;}
    return ctx?ctx.measureText(text).width:text.length*6;
  }

  const api={PERIOD_MS,format,centred,order,start,measureTitle};
  if(typeof module!=='undefined'&&module.exports)module.exports=api;
  root.TitleQuotes=api;
})(typeof window!=='undefined'?window:globalThis);
