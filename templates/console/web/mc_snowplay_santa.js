// Santa's sleigh crossing the upper part of each Mission Control pane now and then.
// The art is inline SVG built here; all motion and visibility live in mc_snowplay_santa.css.

const LAYER_CLASS = 'mc-santa-layer';
const SLEIGH_CLASS = 'mc-santa-sleigh';
const STYLE_ID = 'mc-snowplay-santa-css';
const STYLE_HREF = 'mc_snowplay_santa.css';

// ---- art: 122x40, flying to the right ----

const at = (x, y, inner) => `<g transform="translate(${x} ${y})">${inner}</g>`;

// Body centre at 0,0, about 30px long.
const REINDEER = '<path d="M-6 3L-11 9M-4 3L-6 10M5 3L10 8M7 2L13 5" stroke="#6b4226" stroke-width="1.700" stroke-linecap="round"/>'
  + '<path d="M-8 -2L-12 -4.500L-10.500 0Z" fill="#f3e3cf"/>'
  + '<ellipse rx="9" ry="4.400" fill="#9a6238"/>'
  + '<path d="M4 -3L9 -11L13 -8.500L9 2Z" fill="#9a6238"/>'
  + '<path d="M10.500 -12L8 -18M9.300 -15L6 -16M12 -12L12.500 -18.500M12.200 -15.500L15 -17.500" stroke="#d9b98a" stroke-width="1.100" stroke-linecap="round"/>'
  + '<path d="M10 -11.500L6.500 -12L9 -9.500Z" fill="#7d4d2a"/>'
  + '<ellipse cx="13" cy="-10" rx="4.200" ry="2.500" transform="rotate(14 13 -10)" fill="#a87044"/>'
  + '<circle cx="13.200" cy="-10.700" r=".7" fill="#22160d"/><circle cx="17" cy="-9" r="1.100" fill="#3a2417"/>'
  + '<path d="M5 -5L10.500 -2" stroke="#c8323c" stroke-width="1.800"/><circle cx="8" cy="-2.500" r="1" fill="#f2c14e"/>';

const SACK = '<path d="M3 20Q0 8 7 5L6 2H11L10 5Q17 9 14 20Z" fill="#8a5a34"/><path d="M6 5H11" stroke="#f2c14e" stroke-width="1.200"/>';

const SANTA = '<path d="M14 22Q13 10 20.500 10Q28 10 27 22Z" fill="#d8343f"/>'
  + '<path d="M14 18.500H27" stroke="#2b2226" stroke-width="1.800"/><path d="M19.500 17.500h2.500v2h-2.500z" fill="#f2c14e"/>'
  + '<circle cx="21" cy="7" r="3.800" fill="#f3c9a5"/>'
  + '<path d="M17.500 7.500Q21 9 25 7.500Q25.500 14 21.500 14.500Q17 13.500 17.500 7.500Z" fill="#ffffff"/>'
  + '<circle cx="22.600" cy="6.300" r=".6" fill="#22303f"/>'
  + '<path d="M17.500 4.500Q18 0 22 .5Q16 -.5 13.500 4.500Q15.500 2.800 17.500 4.500L25 4.500Q24.500 .5 21 .5Z" fill="#d8343f"/>'
  + '<path d="M17 3.800h8.200v1.900h-8.200z" fill="#ffffff"/><circle cx="13.700" cy="5" r="1.400" fill="#ffffff"/>';

const SLEIGH = '<path d="M9 28V33M27 28V33M2 33.500H32Q39 33.500 39 28" stroke="#f2c14e" stroke-width="1.600" stroke-linecap="round" fill="none"/>'
  + '<path d="M2 21Q-1 12 5 13Q7 19 12 19H26Q31 19 32 13Q33 8 37 9.500Q39 12 36 13Q36 28 27 28.500H9Q3 28 2 21Z" fill="#b3202c" stroke="#f2c14e" stroke-width=".9"/>'
  + '<path d="M7 24H29" stroke="#f2c14e" stroke-width=".9" stroke-linecap="round"/>';

const ARM = '<path d="M23.500 13.500L29.500 16" stroke="#d8343f" stroke-width="3.200" stroke-linecap="round"/><circle cx="31" cy="16.500" r="1.700" fill="#ffffff"/>';

const REINS = '<path d="M31 16.500Q50 24 70 21.500M31 16.500Q70 12 108 19.500M37 24L54 24M71 24L92 22" stroke="#7a2b22" stroke-width=".8" fill="none"/>';

const ART = '<svg viewBox="0 0 122 40" width="122" height="40" focusable="false">'
  + at(1, 1, SACK + SANTA + SLEIGH + ARM) + at(62, 24, REINDEER) + at(100, 22, REINDEER) + REINS + '</svg>';

// ---- layers ----

const hasClass = (el, name) => !!(el && el.classList && el.classList.contains(name));
const layerOf = (pane) => [...pane.children].find((el) => hasClass(el, LAYER_CLASS)) || null;

// A pass is the first 12% of a cycle, so at most 12s of 100s. Every pane starts
// between 12s and 69s into its cycle: off screen, and at its own point.
function timingOf(index) {
  const n = Math.abs(Math.trunc(Number(index) || 0));
  return {
    duration: `${70 + ((n * 13) % 31)}s`,
    delay: `-${12 + ((47 + n * 23) % 58)}s`,
  };
}

// Adds the one layer of a pane; a pane that already has it is left alone.
export function attachSanta(pane, index = 0) {
  if (!pane || typeof pane.appendChild !== 'function') return null;
  const existing = layerOf(pane);
  if (existing) return existing;
  const doc = pane.ownerDocument;
  const { duration, delay } = timingOf(index);
  const layer = doc.createElement('div');
  layer.className = LAYER_CLASS;
  layer.setAttribute('aria-hidden', 'true');
  layer.style.setProperty('--mc-santa-duration', duration);
  layer.style.setProperty('--mc-santa-delay', delay);
  const sleigh = doc.createElement('div');
  sleigh.className = SLEIGH_CLASS;
  sleigh.innerHTML = ART;
  layer.appendChild(sleigh);
  pane.appendChild(layer);
  return layer;
}

function ensureStyle(doc) {
  if (!doc.head || (doc.getElementById && doc.getElementById(STYLE_ID))) return;
  const link = doc.createElement('link');
  link.id = STYLE_ID;
  link.rel = 'stylesheet';
  link.href = STYLE_HREF;
  doc.head.appendChild(link);
}

export function installSanta(root) {
  if (!root || typeof root.querySelectorAll !== 'function') return false;
  if (root.__mcSanta) return true;
  root.__mcSanta = true;
  const doc = root.ownerDocument || root;
  const view = doc.defaultView || globalThis;
  ensureStyle(doc);

  let next = 0;
  const attach = (pane) => {
    if (!layerOf(pane)) attachSanta(pane, next++);
  };
  for (const pane of root.querySelectorAll('.pane')) attach(pane);

  if (view.MutationObserver) {
    new view.MutationObserver((records) => {
      for (const record of records) {
        for (const node of record.addedNodes) {
          if (hasClass(node, 'pane')) attach(node);
          if (node.firstElementChild) for (const pane of node.querySelectorAll('.pane')) attach(pane);
        }
      }
    }).observe(root.body || root, { childList: true, subtree: true });
  }
  return true;
}

if (typeof document !== 'undefined' && typeof window !== 'undefined') installSanta(document);
