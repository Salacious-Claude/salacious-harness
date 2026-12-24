// Frosted glass on each Mission Control pane: ice at the rim, and now and then a flake that lands and melts.
// The art is inline SVG built here; all motion and visibility live in mc_snowplay_frost.css.

const LAYER_CLASS = 'mc-frost-layer';
const EDGE_CLASS = 'mc-frost-edge';
const FLAKE_CLASS = 'mc-frost-flake';
const DROP_CLASS = 'mc-frost-drop';
const STYLE_ID = 'mc-snowplay-frost-css';
const STYLE_HREF = 'mc_snowplay_frost.css';

// Seconds; the same as the animation durations in mc_snowplay_frost.css.
const EDGE_CYCLE = 120;
const FLAKE_CYCLE = 48;

// ---- edge art: soft rime with small six-armed crystals, fixed size and anchored to the rim ----

const point = (x, y) => `${x.toFixed(1)} ${y.toFixed(1)}`;

// A six-armed ice crystal centred on x,y.
function crystal([x, y, r, turn]) {
  return [0, 60, 120].map((step) => {
    const a = (turn + step) * Math.PI / 180;
    const dx = r * Math.cos(a);
    const dy = r * Math.sin(a);
    return `M${point(x - dx, y - dy)}L${point(x + dx, y + dy)}`;
  }).join('');
}

const ice = (patches, crystals, specks) => patches.map(([d, alpha]) => `<path d="${d}" fill="#dff3ff" fill-opacity="${alpha}"/>`).join('')
  + `<path d="${crystals.map(crystal).join('')}" stroke="#f4fbff" stroke-width="1.1" stroke-linecap="round" fill="none"/>`
  + specks.map(([x, y, r]) => `<circle cx="${x}" cy="${y}" r="${r}" fill="#f4fbff" fill-opacity=".8"/>`).join('');

// Banked into the top left corner.
const CORNER = ice(
  [['M0 0H54Q40 4 34 11Q24 12 19 20Q11 24 10 35Q3 40 0 56Z', '.2'], ['M0 0H30Q22 5 17 9Q10 11 8 18Q3 22 0 31Z', '.3']],
  [[13, 12, 6, 8], [34, 7, 4, 35], [8, 33, 4.5, 50], [27, 23, 3, 15], [52, 4, 2.5, 0], [5, 52, 2.5, 25]],
  [[23, 11, 1.2], [42, 13, 1], [15, 27, 1.4], [6, 20, 1], [38, 20, .8], [19, 40, .9], [62, 8, .8], [9, 64, .8]],
);
// Settled on the top edge.
const TUFT = ice(
  [['M-24 0H26Q16 3 11 7Q3 5 -3 9Q-10 4 -24 0Z', '.22']],
  [[-6, 5, 3.5, 20], [10, 4, 2.5, 45]],
  [[2, 11, 1], [-15, 4, .9], [18, 7, .8]],
);

const anchor = (x, y, transform, inner) => `<svg x="${x}" y="${y}" overflow="visible"><g transform="${transform}">${inner}</g></svg>`;

const EDGE_ART = '<svg width="100%" height="100%" focusable="false">'
  + anchor('0%', '0%', 'scale(1 1)', CORNER)
  + anchor('100%', '0%', 'scale(-1 1)', CORNER)
  + anchor('0%', '100%', 'scale(1 -1)', CORNER)
  + anchor('100%', '100%', 'scale(-1 -1)', CORNER)
  + anchor('38%', '0%', 'rotate(0)', TUFT)
  + anchor('67%', '0%', 'rotate(0) scale(.7)', TUFT)
  + anchor('100%', '57%', 'rotate(90)', TUFT)
  + anchor('59%', '100%', 'rotate(180)', TUFT)
  + anchor('29%', '100%', 'rotate(180) scale(.7)', TUFT)
  + anchor('0%', '46%', 'rotate(-90) scale(.8)', TUFT)
  + '</svg>';

// ---- flake art ----

// One arm each, pointing up from the centre.
const ARMS = [
  'M0 0V-11M-3 -10L0 -7L3 -10M-3.500 -6.500L0 -3.500L3.500 -6.500',
  'M0 0V-11M-2 -11H2M-4 -8L0 -5L4 -8M-2 -4.500L0 -3L2 -4.500',
  'M0 0V-11M0 -11L-1.800 -8.500L0 -6L1.800 -8.500ZM-3.500 -5.500L0 -3L3.500 -5.500',
];

const flakeArt = (variant) => '<svg viewBox="-12 -12 24 24" width="100%" height="100%" focusable="false">'
  + '<g stroke="#ffffff" stroke-width="1.100" stroke-linecap="round" stroke-linejoin="round" fill="none">'
  + [0, 60, 120, 180, 240, 300].map((deg) => `<path d="${ARMS[variant]}" transform="rotate(${deg})"/>`).join('')
  + '</g></svg>';

const DROPS = [
  // A droplet with a glint.
  '<path d="M5 0Q9 6 9 9A4 4 0 0 1 1 9Q1 6 5 0Z" fill="#d9f1ff"/><path d="M3 9Q3 11 5 11.500" stroke="#ffffff" stroke-width=".9" stroke-linecap="round" fill="none"/>',
  // A smudge of frost.
  '<path d="M1 5Q3 1 6 3Q10 3 9 7Q10 11 6 11Q2 13 2 9Q0 7 1 5Z" fill="#e8f6ff" fill-opacity=".6"/><circle cx="5" cy="7" r="2" fill="#ffffff"/>',
];

const dropArt = (variant) => `<svg viewBox="0 0 10 14" width="100%" height="100%" focusable="false">${DROPS[variant]}</svg>`;

// ---- layers ----

const hasClass = (el, name) => !!(el && el.classList && el.classList.contains(name));
const layerOf = (pane) => [...pane.children].find((el) => hasClass(el, LAYER_CLASS)) || null;
const paneNumber = (index) => Math.abs(Math.trunc(Number(index) || 0));

// The steps are coprime to, or well spread over, their ranges: the flakes of a pane keep
// apart in space, and share the cycle evenly so that rarely more than one shows at a time.
function placeOf(n, i, count) {
  return {
    x: `${6 + ((13 + n * 31 + i * 47) % 82)}%`,
    y: `${8 + ((7 + n * 43 + i * 29) % 74)}%`,
    size: `${14 + ((n * 4 + i * 7) % 15)}px`,
    delay: `-${((5 + n * 7 + i * (FLAKE_CYCLE / count)) % FLAKE_CYCLE).toFixed(1)}s`,
  };
}

function makePart(doc, className, art) {
  const el = doc.createElement('div');
  el.className = className;
  if (art) el.innerHTML = art;
  return el;
}

function makeFlake(doc, n, i, count) {
  const flake = makePart(doc, FLAKE_CLASS, flakeArt((n + i) % ARMS.length));
  const { x, y, size, delay } = placeOf(n, i, count);
  flake.style.setProperty('--mc-frost-x', x);
  flake.style.setProperty('--mc-frost-y', y);
  flake.style.setProperty('--mc-frost-size', size);
  flake.style.setProperty('--mc-frost-delay', delay);
  flake.appendChild(makePart(doc, DROP_CLASS, dropArt((n + i) % DROPS.length)));
  return flake;
}

// Adds the one layer of a pane; a pane that already has it is left alone.
export function attachFrost(pane, index = 0) {
  if (!pane || typeof pane.appendChild !== 'function') return null;
  const existing = layerOf(pane);
  if (existing) return existing;
  const doc = pane.ownerDocument;
  const n = paneNumber(index);
  const layer = makePart(doc, LAYER_CLASS);
  layer.setAttribute('aria-hidden', 'true');
  layer.style.setProperty('--mc-frost-edge-delay', `-${(20 + n * 37) % EDGE_CYCLE}s`);
  layer.appendChild(makePart(doc, EDGE_CLASS, EDGE_ART));
  const count = 3 + (n % 3);
  for (let i = 0; i < count; i++) layer.appendChild(makeFlake(doc, n, i, count));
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

export function installFrost(root) {
  if (!root || typeof root.querySelectorAll !== 'function') return false;
  if (root.__mcFrost) return true;
  root.__mcFrost = true;
  const doc = root.ownerDocument || root;
  const view = doc.defaultView || globalThis;
  ensureStyle(doc);

  let next = 0;
  const attach = (pane) => {
    if (!layerOf(pane)) attachFrost(pane, next++);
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

if (typeof document !== 'undefined' && typeof window !== 'undefined') installFrost(document);
