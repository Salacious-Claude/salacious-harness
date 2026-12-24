import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';

const jsSrc = readFileSync(new URL('./mc_snow.js', import.meta.url), 'utf8');
const cssSrc = readFileSync(new URL('./mc_snow.css', import.meta.url), 'utf8');
const { isSnowSeason, snowEnabled, applySnow, toggleSnow, startSnow, loadSnowPlayAssets } = await import(
  'data:text/javascript;base64,' + Buffer.from(jsSrc).toString('base64')
);

// mc_snow.css plus every mc_snowplay*.css in this directory.
const cssFiles = ['mc_snow.css'].concat(
  readdirSync(new URL('.', import.meta.url)).filter((f) => /^mc_snowplay.*\.css$/.test(f)).sort()
).map((name) => ({ name, src: readFileSync(new URL('./' + name, import.meta.url), 'utf8') }));

const SNOWPLAY_CSS = ['mc_snowplay.css', 'mc_snowplay_santa.css', 'mc_snowplay_frost.css'];
const SNOWPLAY_JS = ['mc_snowplay.js', 'mc_snowplay_santa.js', 'mc_snowplay_frost.js'];

// Problems in one stylesheet's @keyframes: only transform may be animated,
// except opacity inside @keyframes mc-frost-* of mc_snowplay_frost.css.
function keyframeProblems(css, fileName) {
  const plain = css.replace(/\/\*[\s\S]*?\*\//g, '');
  const problems = [];
  const headerRe = /@keyframes\s+([^\s{]+)\s*\{/g;
  let m;
  while ((m = headerRe.exec(plain)) !== null) {
    const name = m[1];
    const open = m.index + m[0].length - 1;
    let depth = 0;
    let end = -1;
    for (let i = open; i < plain.length; i++) {
      if (plain[i] === '{') depth++;
      else if (plain[i] === '}' && --depth === 0) { end = i; break; }
    }
    if (end < 0) { problems.push(`${fileName} ${name}: unclosed @keyframes`); break; }
    const frostOk = fileName === 'mc_snowplay_frost.css' && name.startsWith('mc-frost-');
    let declCount = 0;
    for (const match of plain.slice(open + 1, end).matchAll(/\{([^}]*)\}/g)) {
      for (const decl of match[1].split(';').map((s) => s.trim()).filter(Boolean)) {
        const colon = decl.indexOf(':');
        const prop = colon > 0 ? decl.slice(0, colon).trim().toLowerCase() : '';
        if (prop !== 'transform' && !(frostOk && prop === 'opacity')) {
          problems.push(`${fileName} ${name}: only transform allowed in @keyframes, got ${prop || decl}`);
        }
        declCount++;
      }
    }
    if (declCount < 2) problems.push(`${fileName} ${name}: keyframes block should declare stops`);
    headerRe.lastIndex = end + 1;
  }
  return problems;
}

function snowPlayAssets(doc) {
  const marked = doc.head.children.filter((c) => c.getAttribute('data-mc-snowplay') !== null);
  return {
    links: marked.filter((c) => c.tagName === 'link'),
    scripts: marked.filter((c) => c.tagName === 'script'),
  };
}

const baseName = (url) => String(url).split('/').pop();

function makeClassList() {
  const set = new Set();
  return {
    add(c) { set.add(c); },
    remove(c) { set.delete(c); },
    contains(c) { return set.has(c); },
    toggle(c, force) {
      const on = force === undefined ? !set.has(c) : !!force;
      if (on) set.add(c);
      else set.delete(c);
      return on;
    },
  };
}

function makeElement(tagName) {
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    tagName: String(tagName).toLowerCase(),
    id: '',
    className: '',
    type: '',
    title: '',
    rel: '',
    href: '',
    textContent: '',
    children: [],
    parentNode: null,
    classList: makeClassList(),
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent(ev) {
      for (const fn of listeners.get(ev.type) || []) fn(ev);
    },
    click() {
      el.dispatchEvent({ type: 'click', target: el });
    },
    appendChild(child) {
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    querySelector(sel) {
      if (sel.startsWith('#')) {
        const targetId = sel.slice(1);
        for (const c of el.children) {
          if (c.id === targetId) return c;
          const found = c.querySelector(sel);
          if (found) return found;
        }
      }
      return null;
    },
  };
  return el;
}

function makeFakeDoc() {
  const documentElement = makeElement('html');
  const head = makeElement('head');
  const header = makeElement('header');
  header.className = 'glass';
  header.classList.add('glass');
  const observers = [];
  class FakeMutationObserver {
    constructor(cb) {
      this.cb = cb;
      this.target = null;
      observers.push(this);
    }
    observe(target, opts) {
      this.target = target;
      this.opts = opts;
    }
    disconnect() {
      this.target = null;
    }
    trigger() {
      this.cb([], this);
    }
  }
  const findById = (root, id) => {
    if (root.id === id) return root;
    for (const c of root.children) {
      const found = findById(c, id);
      if (found) return found;
    }
    return null;
  };
  const doc = {
    documentElement,
    head,
    defaultView: { MutationObserver: FakeMutationObserver },
    createElement: (tag) => makeElement(tag),
    getElementById(id) {
      return findById(head, id) || findById(header, id);
    },
    querySelector(sel) {
      if (sel === 'header.glass' || sel === 'header') return header;
      if (sel.startsWith('#')) return doc.getElementById(sel.slice(1));
      return null;
    },
    _header: header,
    _observers: observers,
  };
  return doc;
}

function makeStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem(k) { return data.has(k) ? data.get(k) : null; },
    setItem(k, v) { data.set(k, String(v)); },
  };
}

function extractAtBlocks(css, headerRe) {
  const blocks = [];
  let m;
  while ((m = headerRe.exec(css)) !== null) {
    const idx = m.index + m[0].length - 1;
    let depth = 0;
    let end = -1;
    for (let i = idx; i < css.length; i++) {
      if (css[i] === '{') depth++;
      else if (css[i] === '}') {
        depth--;
        if (depth === 0) {
          end = i;
          break;
        }
      }
    }
    assert.ok(end > idx, 'unclosed CSS block');
    blocks.push(css.slice(idx + 1, end));
    headerRe.lastIndex = end + 1;
  }
  return blocks;
}

function test_season_boundaries() {
  assert.equal(isSnowSeason(new Date(2026, 10, 30)), false);
  assert.equal(isSnowSeason(new Date(2026, 11, 1)), true);
  assert.equal(isSnowSeason(new Date(2026, 11, 25)), true);
  assert.equal(isSnowSeason(new Date(2027, 0, 6)), true);
  assert.equal(isSnowSeason(new Date(2027, 0, 7)), false);

  const doc = makeFakeDoc();
  const storage = makeStorage();
  startSnow({ doc, storage, now: new Date(2026, 10, 30) });
  assert.equal(doc.documentElement.classList.contains('mc-snow'), false);
  assert.equal(doc.getElementById('mc-snow-css'), null);
  assert.equal(doc.getElementById('mc-snow-toggle'), null);
}

function test_stored_off_switch() {
  const inSeason = new Date(2026, 11, 23);
  const offStorage = makeStorage({ 'mc.snow': 'off' });
  assert.equal(snowEnabled(inSeason, offStorage), false);

  const docOff = makeFakeDoc();
  startSnow({ doc: docOff, storage: offStorage, now: inSeason });
  assert.equal(docOff.documentElement.classList.contains('mc-snow'), false);
  const btnOff = docOff.getElementById('mc-snow-toggle');
  assert.ok(btnOff, 'toggle button added in season');
  assert.equal(btnOff.getAttribute('aria-pressed'), 'false');
  assert.equal(btnOff.title, 'Snow on/off');
  assert.ok(docOff.getElementById('mc-snow-css'), 'stylesheet appended in season');

  const badStorage = {
    getItem() { throw new Error('storage read blocked'); },
    setItem() { throw new Error('storage write blocked'); },
  };
  assert.equal(snowEnabled(inSeason, badStorage), true);

  const docBad = makeFakeDoc();
  assert.doesNotThrow(() => startSnow({ doc: docBad, storage: badStorage, now: inSeason }));
  assert.equal(docBad.documentElement.classList.contains('mc-snow'), true);
  assert.doesNotThrow(() => toggleSnow(docBad, badStorage));
  assert.equal(docBad.documentElement.classList.contains('mc-snow'), false);
}

function test_toggle_flips_root_class_and_storage() {
  const inSeason = new Date(2026, 11, 23);
  const doc = makeFakeDoc();
  const storage = makeStorage();

  startSnow({ doc, storage, now: inSeason });
  assert.equal(doc.documentElement.classList.contains('mc-snow'), true);
  const btn = doc.getElementById('mc-snow-toggle');
  assert.ok(btn);
  assert.equal(btn.getAttribute('aria-pressed'), 'true');

  assert.equal(toggleSnow(doc, storage), false);
  assert.equal(doc.documentElement.classList.contains('mc-snow'), false);
  assert.equal(storage.getItem('mc.snow'), 'off');
  assert.equal(btn.getAttribute('aria-pressed'), 'false');

  assert.equal(toggleSnow(doc, storage), true);
  assert.equal(doc.documentElement.classList.contains('mc-snow'), true);
  assert.equal(storage.getItem('mc.snow'), 'on');
  assert.equal(btn.getAttribute('aria-pressed'), 'true');

  btn.click();
  assert.equal(doc.documentElement.classList.contains('mc-snow'), false);
  assert.equal(storage.getItem('mc.snow'), 'off');
  assert.equal(btn.getAttribute('aria-pressed'), 'false');

  applySnow(doc, true);
  assert.equal(doc.documentElement.classList.contains('mc-snow'), true);

  doc._header.children.length = 0;
  assert.equal(doc.getElementById('mc-snow-toggle'), null);
  assert.ok(doc._observers.length >= 1);
  doc._observers[0].trigger();
  assert.ok(doc.getElementById('mc-snow-toggle'));
  doc._observers[0].trigger();
  assert.equal(doc._header.children.filter((c) => c.id === 'mc-snow-toggle').length, 1);
}

function test_keyframes_transform_only_except_frost_opacity() {
  assert.ok(!/canvas/i.test(cssSrc), 'css must not contain canvas');
  assert.ok(!/filter/i.test(cssSrc), 'css must not contain filter');
  assert.ok(!/blur/i.test(cssSrc), 'css must not contain blur');

  const plain = cssSrc.replace(/\/\*[\s\S]*?\*\//g, '');
  assert.ok(plain.includes('steps('), 'css must contain steps(');

  const kfBlocks = extractAtBlocks(plain, /@keyframes\s+[^{]+\{/g);
  assert.ok(kfBlocks.length >= 1, 'expected at least one @keyframes block');

  for (const name of SNOWPLAY_CSS) {
    assert.ok(cssFiles.some((f) => f.name === name), 'scan covers ' + name);
  }
  for (const { name, src } of cssFiles) {
    assert.deepEqual(keyframeProblems(src, name), [], 'keyframes in ' + name);
  }

  // Synthetic CSS: opacity is refused everywhere but @keyframes mc-frost-* in the frost file.
  const fade = (kf) => `@keyframes ${kf} { 0% { opacity: 0; transform: scale(1); } 100% { opacity: 1; transform: scale(1); } }`;
  assert.deepEqual(keyframeProblems(fade('mc-frost-x'), 'mc_snowplay_frost.css'), []);
  assert.equal(keyframeProblems(fade('mc-play-x'), 'mc_snowplay_frost.css').length, 2, 'opacity outside mc-frost-* fails');
  assert.equal(keyframeProblems(fade('mc-frost-x'), 'mc_snowplay.css').length, 2, 'mc-frost-* outside the frost file fails');
  assert.equal(keyframeProblems(fade('mc-snow-far'), 'mc_snow.css').length, 2, 'opacity in mc_snow.css keyframes fails');
  assert.equal(keyframeProblems(fade('mc-santa-pass'), 'mc_snowplay_santa.css').length, 2, 'opacity in santa keyframes fails');
}

function test_snowplay_css_no_filter_blur_canvas() {
  assert.ok(cssFiles.length >= 1 + SNOWPLAY_CSS.length, 'scan covers mc_snow.css and every mc_snowplay*.css');
  for (const { name, src } of cssFiles) {
    for (const word of ['backdrop-filter', 'filter', 'blur', 'canvas']) {
      assert.ok(!src.toLowerCase().includes(word), `${name} must not contain ${word}`);
    }
  }
}

function test_loads_snowplay_assets_once() {
  const doc = makeFakeDoc();
  const storage = makeStorage();
  startSnow({ doc, storage, now: new Date(2026, 11, 23) });
  assert.equal(toggleSnow(doc, storage), false);
  assert.equal(toggleSnow(doc, storage), true);
  applySnow(doc, true);
  assert.equal(loadSnowPlayAssets(doc), true);

  const { links, scripts } = snowPlayAssets(doc);
  assert.equal(links.length, 3, 'exactly three snow-play stylesheets');
  assert.equal(scripts.length, 3, 'exactly three snow-play scripts');
  assert.deepEqual(links.map((l) => baseName(l.href)), SNOWPLAY_CSS);
  assert.deepEqual(scripts.map((s) => baseName(s.src)), SNOWPLAY_JS);
  assert.deepEqual(links.map((l) => l.getAttribute('data-mc-snowplay')), SNOWPLAY_CSS);
  assert.deepEqual(scripts.map((s) => s.getAttribute('data-mc-snowplay')), SNOWPLAY_JS);
  for (const l of links) assert.equal(l.rel, 'stylesheet');
  // mc_boot.js loads mc_snow.js with import(), so the scripts are modules as well.
  for (const s of scripts) assert.equal(s.type, 'module');
  assert.equal(doc.head.children.filter((c) => c.tagName === 'script').length, 3);
  assert.equal(doc.head.children.filter((c) => c.tagName === 'link').length, 4, 'mc_snow.css plus three');
}

function test_no_assets_loaded_when_snow_off() {
  const count = (doc) => {
    const { links, scripts } = snowPlayAssets(doc);
    return links.length + scripts.length + doc.head.children.filter((c) => c.tagName === 'script').length;
  };

  const outOfSeason = makeFakeDoc();
  startSnow({ doc: outOfSeason, storage: makeStorage(), now: new Date(2026, 10, 30) });
  assert.equal(count(outOfSeason), 0, 'nothing loads out of season');

  const doc = makeFakeDoc();
  const storage = makeStorage({ 'mc.snow': 'off' });
  startSnow({ doc, storage, now: new Date(2026, 11, 23) });
  assert.equal(doc.documentElement.classList.contains('mc-snow'), false);
  assert.equal(count(doc), 0, 'nothing loads before the first toggle-on');
  applySnow(doc, false);
  assert.equal(count(doc), 0, 'turning off loads nothing');

  assert.equal(toggleSnow(doc, storage), true);
  assert.equal(snowPlayAssets(doc).links.length, 3);
  assert.equal(snowPlayAssets(doc).scripts.length, 3);
  assert.equal(toggleSnow(doc, storage), false);
  assert.equal(snowPlayAssets(doc).scripts.length, 3, 'toggle-off only removes the class');
}

function test_css_reduced_motion_rule() {
  const plain = cssSrc.replace(/\/\*[\s\S]*?\*\//g, '');
  const mediaBlocks = extractAtBlocks(plain, /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{/g);
  assert.ok(mediaBlocks.length >= 1, 'expected prefers-reduced-motion: reduce media block');
  assert.ok(
    mediaBlocks.some((block) => /animation\s*:\s*none\b/.test(block)),
    'prefers-reduced-motion: reduce block must contain animation: none'
  );
}

const tests = [
  test_season_boundaries,
  test_stored_off_switch,
  test_toggle_flips_root_class_and_storage,
  test_keyframes_transform_only_except_frost_opacity,
  test_snowplay_css_no_filter_blur_canvas,
  test_loads_snowplay_assets_once,
  test_no_assets_loaded_when_snow_off,
  test_css_reduced_motion_rule,
];

let failed = 0;
for (const fn of tests) {
  try {
    fn();
    console.log('PASS ' + fn.name);
  } catch (e) {
    failed++;
    console.log('FAIL ' + fn.name);
    console.log(e && e.stack || e);
  }
}
console.log(failed ? `fails=${failed}` : 'fails=0');
{
  const { flakeTile, paintFlakes, LAYERS } = await import('./mc_snow.js');
  const a = flakeTile(LAYERS[0]);
  assert.ok(a.startsWith('url("data:image/svg+xml,'), 'tile is an inline SVG url');
  assert.equal((decodeURIComponent(a).match(/<circle/g) || []).length, LAYERS[0].count);
  assert.notEqual(a, flakeTile(LAYERS[0]), 'two draws differ');
  const set = {};
  assert.ok(paintFlakes({ documentElement: { style: { setProperty: (k, v) => { set[k] = v; } } } }));
  assert.deepEqual(Object.keys(set), LAYERS.map((l) => l.name));
  assert.ok(!paintFlakes({}), 'no style object: nothing to paint');
  console.log('ok random flake tiles');
}

{
  const { snowSidebar } = await import('./mc_snow.js');
  const kids = [];
  const side = {
    appendChild: (el) => kids.push(el),
    querySelector: () => kids.find((el) => el.className === 'mc-snow-layer') || null,
  };
  const doc = { getElementById: (id) => (id === 'sessions' ? side : null), createElement: () => ({}) };
  assert.ok(snowSidebar(doc));
  snowSidebar(doc);
  assert.equal(kids.length, 1, 'one layer however often it is asked');
  assert.ok(!snowSidebar({ getElementById: () => null }), 'no sidebar, nothing added');
  console.log('ok sidebar snow layer');
}

// The timer steps only the holiday animations, and not while the window is hidden.
{
  const { stepSnow, FRAME_MS } = await import('./mc_snow.js');
  const make = (animationName) => ({ animationName, currentTime: 50, paused: false, pause() { this.paused = true; } });
  const snow = make('mc-snow-far');
  const other = make('spin');
  const doc = { hidden: true, getAnimations: () => [snow, other] };
  stepSnow(doc);
  if (snow.paused || snow.currentTime !== 50) throw new Error('hidden window must not be stepped');
  doc.hidden = false;
  stepSnow(doc);
  if (!snow.paused || snow.currentTime !== 50 + FRAME_MS) throw new Error('snow animation not stepped');
  if (other.paused || other.currentTime !== 50) throw new Error('other animation touched');
  console.log('snow clock: PASS');
}

process.exit(failed ? 1 : 0);
