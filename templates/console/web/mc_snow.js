// Seasonal CSS-only snow layer behind Mission Control panes (Dec 1 - Jan 6).

const STORAGE_KEY = 'mc.snow';
const ROOT_CLASS = 'mc-snow';
const STYLE_ID = 'mc-snow-css';
const TOGGLE_ID = 'mc-snow-toggle';
const HEADER_SELECTOR = 'header.glass';
const SNOWFLAKE = '\u2744';

function defaultStorage() {
  try {
    return typeof localStorage !== 'undefined' ? localStorage : null;
  } catch {
    return null;
  }
}

export function isSnowSeason(date = new Date()) {
  const d = date instanceof Date ? date : new Date(date);
  if (Number.isNaN(d.getTime())) return false;
  const month = d.getMonth();
  const day = d.getDate();
  return (month === 11 && day >= 1) || (month === 0 && day >= 1 && day <= 6);
}

export function snowEnabled(date, storage) {
  if (!isSnowSeason(date)) return false;
  const store = storage === undefined ? defaultStorage() : storage;
  let value = null;
  try {
    value = store && typeof store.getItem === 'function' ? store.getItem(STORAGE_KEY) : null;
  } catch {
    value = null;
  }
  return value !== 'off';
}

// Each load draws its own flakes: one seamless SVG tile per layer, set as a CSS
// variable so the animation stays a compositor-only transform.
export const LAYERS = Object.freeze([
  Object.freeze({ name: '--mc-snow-far', size: 480, count: 46, minR: 0.6, maxR: 1.5 }),
  Object.freeze({ name: '--mc-snow-near', size: 360, count: 16, minR: 1.4, maxR: 2.8 }),
]);

export function flakeTile({ size, count, minR, maxR }, rand = Math.random) {
  // One flake per jittered grid cell: random, but without clumps or bald patches.
  const cols = Math.ceil(Math.sqrt(count));
  const cell = size / cols;
  const cells = Array.from({ length: cols * cols }, (_, i) => i);
  let circles = '';
  for (let i = 0; i < count; i++) {
    const c = cells.splice(Math.floor(rand() * cells.length), 1)[0];
    const r = minR + rand() * (maxR - minR);
    const x = Math.min(size - r, Math.max(r, ((c % cols) + rand()) * cell));
    const y = Math.min(size - r, Math.max(r, (Math.floor(c / cols) + rand()) * cell));
    const alpha = 0.45 + rand() * 0.55;
    circles += `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${r.toFixed(2)}" fill-opacity="${alpha.toFixed(2)}"/>`;
  }
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" fill="#eaf4ff">${circles}</svg>`;
  return `url("data:image/svg+xml,${encodeURIComponent(svg)}")`;
}

export function paintFlakes(doc, rand = Math.random) {
  const style = doc && doc.documentElement && doc.documentElement.style;
  if (!style || typeof style.setProperty !== 'function') return false;
  for (const layer of LAYERS) style.setProperty(layer.name, flakeTile(layer, rand));
  return true;
}

// The sidebar lets its popouts overflow, so it cannot clip the snow itself:
// it gets a clipped layer of its own, put back whenever the rail redraws.
export function snowSidebar(doc) {
  const side = doc && typeof doc.getElementById === 'function' ? doc.getElementById('sessions') : null;
  if (!side || typeof side.appendChild !== 'function' || typeof doc.createElement !== 'function') return false;
  const ensure = () => {
    if (side.querySelector && side.querySelector('.mc-snow-layer')) return;
    const layer = doc.createElement('div');
    layer.className = 'mc-snow-layer';
    if (typeof layer.setAttribute === 'function') layer.setAttribute('aria-hidden', 'true');
    side.appendChild(layer);
  };
  ensure();
  const Observer = (doc.defaultView && doc.defaultView.MutationObserver)
    || (typeof MutationObserver !== 'undefined' ? MutationObserver : null);
  if (Observer && !side.__mcSnowObserver) {
    side.__mcSnowObserver = new Observer(ensure);
    side.__mcSnowObserver.observe(side, { childList: true });
  }
  return true;
}

// Snow-play extras (figures, Santa, frost). Loaded only once snow is turned on;
// their own CSS hides every layer again when html.mc-snow is removed.
const SNOWPLAY_ATTR = 'data-mc-snowplay';
const SNOWPLAY_STYLES = Object.freeze(['mc_snowplay.css', 'mc_snowplay_santa.css', 'mc_snowplay_frost.css']);
const SNOWPLAY_SCRIPTS = Object.freeze(['mc_snowplay.js', 'mc_snowplay_santa.js', 'mc_snowplay_frost.js']);
// mc_snow.js is an ES module (mc_boot.js imports it), so its scripts are modules too.
const SNOWPLAY_SCRIPT_TYPE = 'module';

// Same directory mc_snow.js is served from (as mc_boot.js resolves its assets).
function snowPlayUrl(name) {
  try {
    return new URL('./' + name, import.meta.url).href;
  } catch {
    return name;
  }
}

export function loadSnowPlayAssets(doc) {
  const d = doc !== undefined ? doc : (typeof document !== 'undefined' ? document : null);
  const head = d && d.head;
  if (!head || typeof head.appendChild !== 'function' || typeof d.createElement !== 'function') return false;
  const loaded = new Set();
  for (const el of Array.from(head.children || [])) {
    const mark = el && typeof el.getAttribute === 'function' ? el.getAttribute(SNOWPLAY_ATTR) : null;
    if (mark) loaded.add(mark);
  }
  for (const name of SNOWPLAY_STYLES) {
    if (loaded.has(name)) continue;
    const link = d.createElement('link');
    link.rel = 'stylesheet';
    link.href = snowPlayUrl(name);
    link.setAttribute(SNOWPLAY_ATTR, name);
    head.appendChild(link);
  }
  for (const name of SNOWPLAY_SCRIPTS) {
    if (loaded.has(name)) continue;
    const script = d.createElement('script');
    script.type = SNOWPLAY_SCRIPT_TYPE;
    script.src = snowPlayUrl(name);
    script.setAttribute(SNOWPLAY_ATTR, name);
    head.appendChild(script);
  }
  return true;
}

// A running CSS animation makes WebView2 redraw the whole window at every screen
// refresh (about 15% GPU). The holiday animations are stepped by a timer instead.
export const FRAME_MS = 33;
let clock = null;

export function stepSnow(doc, ms = FRAME_MS) {
  if (doc.hidden) return;
  for (const anim of doc.getAnimations()) {
    if (!String(anim.animationName).startsWith('mc-')) continue;
    anim.pause();
    anim.currentTime = (Number(anim.currentTime) || 0) + ms;
  }
}

function runSnowClock(doc, on) {
  if (clock) clearInterval(clock);
  clock = null;
  if (on && typeof doc.getAnimations === 'function') clock = setInterval(() => stepSnow(doc), FRAME_MS);
}

export function applySnow(doc, on) {
  const root = doc && doc.documentElement;
  if (!root || !root.classList) return;
  if (on) {
    root.classList.add(ROOT_CLASS);
    loadSnowPlayAssets(doc);
  } else root.classList.remove(ROOT_CLASS);
  runSnowClock(doc, on);
}

export function toggleSnow(doc, storage) {
  const root = doc && doc.documentElement;
  const wasOn = !!(root && root.classList && root.classList.contains(ROOT_CLASS));
  const next = !wasOn;
  applySnow(doc, next);
  const store = storage === undefined ? defaultStorage() : storage;
  try {
    if (store && typeof store.setItem === 'function') {
      store.setItem(STORAGE_KEY, next ? 'on' : 'off');
    }
  } catch {
    // Ignore storage write errors.
  }
  const btn = doc && typeof doc.getElementById === 'function' ? doc.getElementById(TOGGLE_ID) : null;
  if (btn && typeof btn.setAttribute === 'function') {
    btn.setAttribute('aria-pressed', next ? 'true' : 'false');
  }
  return next;
}

export function startSnow(opts = {}) {
  const options = opts && typeof opts === 'object' ? opts : {};
  const doc = options.doc !== undefined ? options.doc : (typeof document !== 'undefined' ? document : null);
  const storage = options.storage !== undefined ? options.storage : defaultStorage();
  const now = options.now !== undefined ? options.now : new Date();

  if (!isSnowSeason(now) || !doc) return false;

  if (doc.head && !(doc.getElementById && doc.getElementById(STYLE_ID))) {
    const link = doc.createElement('link');
    link.id = STYLE_ID;
    link.rel = 'stylesheet';
    link.href = 'mc_snow.css';
    doc.head.appendChild(link);
  }

  paintFlakes(doc);
  snowSidebar(doc);
  const enabled = snowEnabled(now, storage);
  applySnow(doc, enabled);

  const isOn = () => !!(doc.documentElement && doc.documentElement.classList && doc.documentElement.classList.contains(ROOT_CLASS));

  const ensureButton = () => {
    const header = typeof doc.querySelector === 'function' ? doc.querySelector(HEADER_SELECTOR) : null;
    if (!header) return null;
    const existing = (typeof doc.getElementById === 'function' && doc.getElementById(TOGGLE_ID))
      || (typeof header.querySelector === 'function' && header.querySelector('#' + TOGGLE_ID));
    if (existing) {
      if (typeof existing.setAttribute === 'function') {
        existing.setAttribute('aria-pressed', isOn() ? 'true' : 'false');
      }
      return existing;
    }
    const btn = doc.createElement('button');
    btn.id = TOGGLE_ID;
    btn.type = 'button';
    btn.className = 'kbd';
    btn.title = 'Snow on/off';
    btn.textContent = SNOWFLAKE;
    if (typeof btn.setAttribute === 'function') {
      btn.setAttribute('aria-pressed', isOn() ? 'true' : 'false');
    }
    if (typeof btn.addEventListener === 'function') {
      btn.addEventListener('click', () => {
        const next = toggleSnow(doc, storage);
        if (typeof btn.setAttribute === 'function') {
          btn.setAttribute('aria-pressed', next ? 'true' : 'false');
        }
      });
    }
    header.appendChild(btn);
    return btn;
  };

  ensureButton();

  const header = typeof doc.querySelector === 'function' ? doc.querySelector(HEADER_SELECTOR) : null;
  const Observer = (doc.defaultView && doc.defaultView.MutationObserver)
    || (typeof MutationObserver !== 'undefined' ? MutationObserver : null);
  if (header && Observer && !header.__mcSnowObserver) {
    const observer = new Observer(() => {
      ensureButton();
    });
    observer.observe(header, { childList: true });
    header.__mcSnowObserver = observer;
  }

  return true;
}
