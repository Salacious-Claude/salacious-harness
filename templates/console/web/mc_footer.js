// Footer crop: the terminal is two rows taller than its pane. Claude Code's mode footer (and the empty rows
// under it) is hidden at the bottom and its facts are shown in the pane header; else the view moves up.
// This module only changes how the terminal is shown. Nothing here touches the DOM before mount().

// Ports of MODE, MODES and SHELLS in ../session_wait.py; keep them the same.
const MODE=/^(?:[⏵⏸]+\s*)?(bypass permissions|accept edits|plan mode|auto mode|don['’]t ask|manual mode) on\b/i;
const MODES=Object.freeze({'bypass permissions':'bypassPermissions','accept edits':'acceptEdits','plan mode':'plan',
  'auto mode':'auto',"don't ask":'dontAsk','manual mode':'default'});
const SHELLS=/(?:^|[·,(]\s*)(\d+) (?:background |bg )?(?:shells?|bash(?:es)?)\b/i;

// The footer row and the empty row under it.
const FOOT_ROWS=2;
// Top plus bottom padding of #terminal, as termSize() in console.js subtracts it.
const AREA_PADDING=16;
// The cell height is kept on the terminal host, so a font zoom needs no new style on term.element.
const CELL_VAR='--mc-foot-cell';

// {mode, shells} when the line is Claude Code's mode footer, else null. shells is null without a shell count.
export function footerFacts(line){
  const text=String(line??'').trim(),mode=MODE.exec(text);
  if(!mode)return null;
  const shells=SHELLS.exec(text);
  return {mode:MODES[mode[1].toLowerCase().replace('’',"'")],shells:shells?Number(shells[1]):null};
}

// The footer as the last non-empty row of the screen (lines run top to bottom): {facts, rows},
// rows being how many bottom rows to hide. null without one.
export function findFooter(lines){
  for(let i=lines.length-1;i>=0;i--){
    if(!String(lines[i]).trim())continue;
    const facts=footerFacts(lines[i]);
    return facts?{facts,rows:lines.length-i}:null;
  }
  return null;
}

// Rows to hide at the top and bottom: the footer rows, and from the top whatever else does not fit. A negative top
// moves the view down, so the input box of a screen that is not full yet sits at the bottom of the pane.
export function cropDecision(footRows,termRows,fitRows){
  const extra=Math.max(0,termRows-fitRows);
  return {top:footRows?extra-footRows:extra,bottom:footRows};
}

function factsText(facts){
  if(!facts)return '';
  return facts.shells===null?facts.mode:`${facts.mode} · ${facts.shells} ${facts.shells===1?'shell':'shells'}`;
}

export function mount(hx){
  if(!hx)return;
  hx.footRows=FOOT_ROWS;
  const term=hx.term;
  if(!term)return;
  let seen=null,applied=null,appliedCell=0;

  function crop(footRows){
    const host=hx.terminalEl,el=term.element;
    const cell=(el?.querySelector('.xterm-screen')?.clientHeight||0)/term.rows;
    // A hidden terminal has no size: keep the last crop until it is shown again.
    if(!host?.clientHeight||!(cell>0))return;
    if(cell!==appliedCell){host.style.setProperty(CELL_VAR,cell+'px');appliedCell=cell;}
    const next=cropDecision(footRows,term.rows,Math.floor((host.clientHeight-AREA_PADDING)/cell));
    if(applied&&applied.top===next.top&&applied.bottom===next.bottom)return;
    el.style.transform=next.top?`translateY(calc(${-next.top} * var(${CELL_VAR})))`:'';
    el.style.clipPath=next.top||next.bottom?`inset(calc(${Math.max(0,next.top)} * var(${CELL_VAR})) 0 calc(${next.bottom} * var(${CELL_VAR})) 0)`:'';
    applied=next;
  }

  // The layout moves the terminal into its pane after mount, so the pane is looked up on every render.
  function showFacts(){
    const head=hx.terminalEl?.closest('.pane')?.querySelector('h3');
    if(!head)return;
    let span=head.querySelector('span.mc-footfacts');
    if(!span){
      span=head.ownerDocument.createElement('span');span.className='mc-footfacts';
      head.insertBefore(span,head.querySelector('span.act'));
    }
    const text=factsText(seen);
    if(span.textContent!==text)span.textContent=text;
  }

  function update(){
    try{
      const buffer=term.buffer.active,lines=[];
      for(let row=0;row<term.rows;row++)
        lines.push(buffer.getLine(buffer.viewportY+row)?.translateToString(true)??'');
      const found=findFooter(lines);
      // A dialog replaces the footer: the last facts stay in the header.
      if(found)seen=found.facts;
      crop(found?found.rows:0);
      showFacts();
    }catch(e){/* A render or scroll handler must never throw into xterm. */}
  }

  term.onRender?.(update);
  term.onScroll?.(update);
}
