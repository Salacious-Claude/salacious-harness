import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const jsSrc = readFileSync(new URL('./mc_snowplay.js', import.meta.url), 'utf8');
const cssSrc = readFileSync(new URL('./mc_snowplay.css', import.meta.url), 'utf8');
const plainCss = cssSrc.replace(/\/\*[\s\S]*?\*\//g, '');

// A data: module cannot resolve ./mc_snowlife.js, so the import is pointed at a data:
// module that passes every call on to the real simulation and counts it.
const dataUrl = (src) => 'data:text/javascript;base64,' + Buffer.from(src).toString('base64');
const lifeUrl = dataUrl(readFileSync(new URL('./mc_snowlife.js', import.meta.url), 'utf8'));
const spyUrl = dataUrl(`import * as life from '${lifeUrl}';
export const calls = { worlds: [], step: 0, dt: 0, resize: 0 };
export const { HEIGHT, GROUND_Y } = life;
export const create = (width, seed) => {
  const world = life.create(width, seed);
  calls.worlds.push(world);
  return world;
};
export const step = (world, dt) => { calls.step++; calls.dt = dt; return life.step(world, dt); };
export const resize = (world, width) => { calls.resize++; return life.resize(world, width); };
`);
const LIFE_IMPORT = "from './mc_snowlife.js'";
assert.equal(jsSrc.split(LIFE_IMPORT).length, 2, 'mc_snowplay.js imports ./mc_snowlife.js once');
const { calls } = await import(spyUrl);
const { sceneCount, attachSnowPlay, installSnowPlay } = await import(
  dataUrl(jsSrc.replace(LIFE_IMPORT, () => `from '${spyUrl}'`))
);

const classesOf = (el) => el.className.split(/\s+/).filter(Boolean);

function makeElement(doc, tagName, className = '', clientWidth = 0) {
  const attrs = new Map();
  const props = new Map();
  let html = '';
  const el = {
    tagName: String(tagName).toLowerCase(),
    ownerDocument: doc,
    id: '',
    className,
    clientWidth,
    get innerHTML() { return html; },
    set innerHTML(v) { doc.log.html++; html = String(v); },
    children: [],
    parentNode: null,
    get isConnected() {
      let top = el;
      while (top.parentNode) top = top.parentNode;
      return top === doc.documentElement;
    },
    classList: { contains: (c) => classesOf(el).includes(c) },
    style: {
      setProperty(k, v) { props.set(k, String(v)); },
      getPropertyValue(k) { return props.get(k) || ''; },
    },
    get firstElementChild() { return el.children[0] || null; },
    setAttribute(k, v) {
      assert.doesNotMatch(String(v), /NaN|undefined|Infinity|\[object/, `${tagName} ${k}`);
      doc.log.attrs++;
      attrs.set(k, String(v));
      if (k === 'class') el.className = String(v);
    },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    appendChild(child) {
      if (child.parentNode) child.remove();
      doc.log.appended++;
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    remove() {
      const kids = el.parentNode ? el.parentNode.children : [];
      const i = kids.indexOf(el);
      if (i >= 0) kids.splice(i, 1);
      el.parentNode = null;
    },
    querySelectorAll(sel) {
      const out = [];
      for (const c of el.children) {
        if (sel[0] === '#' ? c.id === sel.slice(1) : classesOf(c).includes(sel.slice(1))) out.push(c);
        out.push(...c.querySelectorAll(sel));
      }
      return out;
    },
    querySelector(sel) { return el.querySelectorAll(sel)[0] || null; },
  };
  return el;
}

function makeFakeDoc({ snow = true, reduced = false } = {}) {
  const mutations = [];
  const resizes = [];
  const timers = [];
  class FakeMutationObserver {
    constructor(cb) { this.cb = cb; mutations.push(this); }
    observe(target, opts) { this.target = target; this.opts = opts; }
    trigger(...addedNodes) { this.cb([{ addedNodes, removedNodes: [] }], this); }
  }
  class FakeResizeObserver {
    constructor(cb) { this.cb = cb; this.targets = []; resizes.push(this); }
    observe(target) { this.targets.push(target); }
    unobserve(target) { this.targets = this.targets.filter((t) => t !== target); }
    trigger(target) { this.cb([{ target }], this); }
  }
  const doc = {
    defaultView: {
      MutationObserver: FakeMutationObserver,
      ResizeObserver: FakeResizeObserver,
      setInterval(fn, ms) { return timers.push({ fn, ms }); },
      matchMedia: (query) => ({ matches: reduced && /prefers-reduced-motion:\s*reduce/.test(query) }),
    },
    hidden: false,
    log: { attrs: 0, appended: 0, html: 0 },
    createElement: (tag) => makeElement(doc, tag),
    createElementNS: (ns, tag) => {
      assert.equal(ns, 'http://www.w3.org/2000/svg');
      return makeElement(doc, tag);
    },
    getElementById: (id) => doc.head.querySelector('#' + id) || doc.body.querySelector('#' + id),
    querySelectorAll: (sel) => doc.body.querySelectorAll(sel),
    querySelector: (sel) => doc.body.querySelector(sel),
    _mutations: mutations,
    _resizes: resizes,
    _timers: timers,
  };
  doc.documentElement = makeElement(doc, 'html', snow ? 'mc-snow' : '');
  doc.head = doc.documentElement.appendChild(makeElement(doc, 'head'));
  doc.body = doc.documentElement.appendChild(makeElement(doc, 'body'));
  return doc;
}

const tick = (doc, times = 1) => {
  for (let i = 0; i < times; i++) for (const timer of doc._timers) timer.fn();
};
// Everything a tick could do: simulation steps, attribute writes, new nodes, innerHTML.
const work = (doc) => ({ step: calls.step, resize: calls.resize, worlds: calls.worlds.length, ...doc.log });
const group = (pane, name) => layersOf(pane)[0].querySelector('.mc-snowplay-' + name);
const transforms = (el) => [el.getAttribute('transform'), ...el.children.flatMap(transforms)];

const makePane = (doc, width) => makeElement(doc, 'section', 'pane glass', width);
const layersOf = (pane) => pane.children.filter((c) => classesOf(c).includes('mc-snowplay-layer'));
const scenesOf = (pane) => pane.querySelectorAll('.mc-snowplay-scene');

function extractAtBlocks(css, headerRe) {
  const blocks = [];
  let m;
  while ((m = headerRe.exec(css)) !== null) {
    const idx = m.index + m[0].length - 1;
    let depth = 0;
    let end = -1;
    for (let i = idx; i < css.length; i++) {
      if (css[i] === '{') depth++;
      else if (css[i] === '}' && --depth === 0) {
        end = i;
        break;
      }
    }
    assert.ok(end > idx, 'unclosed CSS block');
    blocks.push({ header: m[0], body: css.slice(idx + 1, end), start: m.index, end: end + 1 });
    headerRe.lastIndex = end + 1;
  }
  return blocks;
}

// Innermost rules as { selector, decls: [[prop, value]] }.
function rulesOf(css) {
  return [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map((m) => ({
    selector: m[1].trim(),
    decls: m[2].split(';').map((s) => s.trim()).filter(Boolean).map((d) => {
      const colon = d.indexOf(':');
      assert.ok(colon > 0, 'valid declaration: ' + d);
      return [d.slice(0, colon).trim().toLowerCase(), d.slice(colon + 1).trim()];
    }),
  }));
}

function testOneLayerPerPane() {
  const doc = makeFakeDoc();
  const pane = doc.body.appendChild(makePane(doc, 800));
  attachSnowPlay(pane, 0);
  assert.equal(pane.children.length, 1, 'exactly one child appended');
  attachSnowPlay(pane, 0);
  attachSnowPlay(pane, 5);
  assert.equal(pane.children.length, 1, 'repeated calls add nothing');

  const [layer] = layersOf(pane);
  assert.equal(layer.tagName, 'div');
  const drifts = layer.querySelectorAll('.mc-snowplay-drift');
  assert.equal(drifts.length, 1);
  assert.match(drifts[0].innerHTML, /^<svg[^>]*height="18"[\s\S]*<path /);
  const [scene, ...more] = scenesOf(pane);
  assert.equal(more.length, 0, 'one scene per layer');
  assert.deepEqual(scene.children.map((c) => c.tagName), ['svg'], 'with one SVG');
  assert.equal(scene.children[0].getAttribute('width'), '800', 'that spans the pane');
  assert.equal(scene.children[0].getAttribute('height'), '48');

  const terminal = doc.body.appendChild(makeElement(doc, 'div', '', 800));
  terminal.id = 'terminal';
  const second = doc.body.appendChild(makePane(doc, 400));
  installSnowPlay(doc);
  installSnowPlay(doc);
  for (const el of [pane, second, terminal]) {
    assert.equal(layersOf(el).length, 1);
    assert.equal(layersOf(el)[0].getAttribute('aria-hidden'), 'true');
  }
  assert.equal(doc._mutations.length, 1, 'a second install adds no observer');
  assert.deepEqual(doc._resizes[0].targets, [pane, second, terminal]);

  for (const banned of ['requestAnimationFrame', 'setTimeout', '<img', 'url(']) {
    assert.ok(!jsSrc.includes(banned), 'mc_snowplay.js must not contain ' + banned);
  }
}

function testLatePaneGetsLayer() {
  const doc = makeFakeDoc();
  const first = doc.body.appendChild(makePane(doc, 400));
  installSnowPlay(doc);
  const [observer] = doc._mutations;
  assert.equal(observer.target, doc.body);
  assert.deepEqual(observer.opts, { childList: true, subtree: true });

  const later = doc.body.appendChild(makePane(doc, 400));
  assert.equal(layersOf(later).length, 0);
  observer.trigger(later);
  observer.trigger(later);
  assert.equal(layersOf(later).length, 1);
  assert.equal(layersOf(first).length, 1);

  const wrap = doc.body.appendChild(makeElement(doc, 'div'));
  const nested = wrap.appendChild(makePane(doc, 400));
  observer.trigger({ nodeType: 3 }, wrap);
  assert.equal(layersOf(nested).length, 1, 'pane inside an added subtree');

  const delays = [first, later, nested].map((p) => layersOf(p)[0].style.getPropertyValue('--mc-play-delay'));
  assert.equal(new Set(delays).size, 3, 'each pane has its own phase');
  assert.deepEqual(doc._resizes[0].targets, [first, later, nested]);

  const terminal = makeElement(doc, 'div', '', 400);
  terminal.id = 'terminal';
  doc.body.appendChild(terminal);
  observer.trigger(terminal);
  observer.trigger(terminal);
  assert.equal(layersOf(terminal).length, 1, 'a late terminal');
}

function testNoTickWhenDocumentHidden() {
  const doc = makeFakeDoc();
  const pane = doc.body.appendChild(makePane(doc, 600));
  installSnowPlay(doc);
  const idle = (what) => {
    const before = work(doc);
    tick(doc, 3);
    assert.deepEqual(work(doc), before, what + ': a tick steps and renders nothing');
  };
  const active = () => {
    const before = calls.step;
    tick(doc);
    assert.equal(calls.step, before + 1, 'a visible pane is stepped once per tick');
  };

  active();
  doc.hidden = true;
  idle('hidden document');
  doc.hidden = false;
  active();

  pane.clientWidth = 0;
  idle('0px-wide pane');
  pane.clientWidth = 600;
  active();

  pane.remove();
  idle('removed pane');
  assert.equal(layersOf(pane).length, 0, 'the layer of a removed pane is dropped');
  assert.deepEqual(doc._resizes[0].targets, []);
  doc.body.appendChild(pane);
  doc._mutations[0].trigger(pane);
  assert.equal(layersOf(pane).length, 1, 'a pane that returns gets one layer again');
  active();
}

function testNoTickWhenSnowOff() {
  const doc = makeFakeDoc({ snow: false });
  doc.body.appendChild(makePane(doc, 600));
  installSnowPlay(doc);
  const before = work(doc);
  tick(doc, 3);
  assert.deepEqual(work(doc), before, 'no work without html.mc-snow');

  doc.documentElement.className = 'mc-snow';
  tick(doc, 3);
  assert.equal(calls.step, before.step + 3, 'ticking starts with the class');
  assert.ok(doc.log.attrs > before.attrs);
}

function testReducedMotionStillScene() {
  const doc = makeFakeDoc({ reduced: true });
  const steps = calls.step;
  const pane = doc.body.appendChild(makePane(doc, 600));
  installSnowPlay(doc);
  const world = calls.worlds.at(-1);
  const [scenery] = group(pane, 'scenery').children;
  assert.ok(scenery.children.length > world.scenery.length, 'every piece of scenery and the snow are drawn');
  assert.ok(world.scenery.some((s) => s.type === 'tree') && world.scenery.some((s) => s.type === 'cabin'));
  assert.ok(world.actors.length > 0);
  assert.equal(group(pane, 'actors').children.length, world.actors.length, 'the children stand in the still scene');

  const before = work(doc);
  const still = transforms(layersOf(pane)[0]);
  tick(doc, 5);
  assert.deepEqual(work(doc), before, 'ticks change nothing');
  assert.deepEqual(transforms(layersOf(pane)[0]), still);
  assert.equal(calls.step, steps, 'the simulation is never stepped');
}

function testSharedTimerAndActiveTick() {
  const doc = makeFakeDoc();
  const panes = [800, 600, 400, 200].map((width) => doc.body.appendChild(makePane(doc, width)));
  installSnowPlay(doc);
  const late = doc.body.appendChild(makePane(doc, 500));
  doc._mutations[0].trigger(late);
  panes.push(late);
  assert.equal(doc._timers.length, 1, 'one timer for five layers');
  assert.equal(doc._timers[0].ms, 33, 'about 30 steps a second');
  assert.equal(jsSrc.split('setInterval(').length, 2, 'one place registers a timer');

  const steps = calls.step;
  tick(doc);
  assert.equal(calls.step, steps + panes.length, 'one step per layer');
  assert.equal(calls.dt, 33);

  const html = doc.log.html;
  const [pane] = panes;
  const [layer] = layersOf(pane);
  const svg = scenesOf(pane)[0].children[0];
  const [scenery] = group(pane, 'scenery').children;
  const actors = [...group(pane, 'actors').children];
  const before = actors.map((el) => el.getAttribute('transform'));
  assert.ok(actors.length > 0);
  tick(doc, 3);
  const after = group(pane, 'actors').children;
  assert.ok(actors.every((el, i) => after[i] === el), 'the same actor nodes stay');
  assert.ok(actors.some((el, i) => el.getAttribute('transform') !== before[i]), 'and get new transforms');
  assert.equal(layersOf(pane)[0], layer);
  assert.equal(scenesOf(pane)[0].children[0], svg);
  assert.equal(group(pane, 'scenery').children[0], scenery, 'scenery is built once');
  assert.equal(doc.log.html, html, 'no tick assigns innerHTML');
}

function testNodesFollowTheWorld() {
  const doc = makeFakeDoc();
  const pane = doc.body.appendChild(makePane(doc, 800));
  installSnowPlay(doc);
  const world = calls.worlds.at(-1);
  const drawn = new Set(['snowball', 'snowman', 'igloo', 'hockey', 'decorate']);
  const kinds = new Set();
  const [actors, flying, built] = ['actors', 'props', 'activities'].map((name) => group(pane, name).children);
  let props = 0;
  // Ten minutes: the fake elements refuse every NaN or undefined attribute on the way.
  for (let i = 0; i < 6000; i++) {
    tick(doc);
    for (const a of world.actors) kinds.add(a.kind);
    props += world.props.length;
    assert.equal(actors.length, world.actors.length);
    assert.equal(flying.length, world.props.length);
    assert.equal(built.length, world.activities.filter((c) => drawn.has(c.type)).length);
  }
  for (const kind of ['child', 'dog', 'elf']) assert.ok(kinds.has(kind), kind + ' appeared');
  assert.ok(props > 0, 'snowballs or notes flew');
}

function testCarolGroupVisuals() {
  const doc = makeFakeDoc();
  const pane = doc.body.appendChild(makePane(doc, 800));
  attachSnowPlay(pane);
  const world = calls.worlds.at(-1);
  const [svg] = scenesOf(pane)[0].children;
  assert.equal(svg.getAttribute('height'), '48');
  assert.equal(svg.getAttribute('viewBox'), '0 0 800 48');

  const drawnActors = group(pane, 'actors').children;
  const props = group(pane, 'props');
  const noteY = (note) => Number(note.getAttribute('transform').match(/^translate\([\d.-]+ ([\d.-]+)\)$/)[1]);
  const previous = new Map();
  const rising = new Set();
  let choir = null;
  for (let i = 0; i < 3000; i++) {
    tick(doc);
    const singers = world.actors.filter((a) => a.pose === 'sing');
    if (!singers.length) {
      if (choir) break;
      continue;
    }
    assert.ok(singers.length >= 3 && singers.length <= 5, 'the group has three to five singers');
    choir ??= singers.map((a) => a.id);
    assert.deepEqual(singers.map((a) => a.id), choir, 'the singers stay together for the song');
    const xs = singers.map((actor) => {
      const singer = drawnActors.find((el) => el.getAttribute('data-actor') === actor.id);
      assert.ok(singer, 'each singer is drawn');
      const standing = singer.getAttribute('transform').match(
        /^translate\(([\d.-]+) ([\d.-]+)\) scale\([\d.-]+ ([\d.]+)\) rotate\(0\)$/);
      assert.ok(standing, 'the singer stands upright');
      const [x, y, scale] = standing.slice(1).map(Number);
      assert.equal(y, world.groundY, 'the singer stands on the snow');
      // The actor art fits from 40px above the origin (including the elf hat) to 1px below.
      assert.ok(y - 40 * scale >= 0 && y + scale <= 48, 'the singer fits within the scene');

      const mouth = singer.querySelector('.mc-snowplay-mouth');
      assert.equal(mouth?.getAttribute('display'), 'inline', 'the singing mouth is visible');
      assert.ok(Number(mouth.getAttribute('rx')) > 0 && Number(mouth.getAttribute('ry')) > 0, 'the mouth is open');
      const book = singer.querySelector('.mc-snowplay-songbook');
      assert.equal(book?.getAttribute('display'), 'inline', 'the song book is visible');
      assert.ok(book.children.some((page) => page.tagName === 'path' && page.getAttribute('d')), 'the book has drawn pages');

      const notes = props.querySelectorAll('.mc-snowplay-note').filter((el) => el.getAttribute('data-singer') === actor.id);
      assert.ok(notes.length > 0, 'a note is drawn for each singer');
      for (const note of notes) {
        const py = noteY(note);
        const [head, stem] = note.children[0].children;
        const top = Number(stem.getAttribute('d').match(/V([\d.-]+)/)[1]);
        const halfStroke = Number(stem.getAttribute('stroke-width')) / 2;
        const cy = Number(head.getAttribute('cy'));
        const r = Number(head.getAttribute('r'));
        assert.ok(py + Math.min(top - halfStroke, cy - r) >= 0 && py + cy + r <= 48,
          'the note head and stem fit within the scene');
        if (previous.has(note) && py < previous.get(note)) rising.add(actor.id);
        previous.set(note, py);
      }
      return x;
    }).sort((a, b) => a - b);
    for (let n = 1; n < xs.length; n++) {
      assert.ok(xs[n] > xs[n - 1] && xs[n] - xs[n - 1] <= 20, 'singers stand side by side');
    }
  }
  assert.ok(choir, 'a group of carollers appears');
  for (const id of choir) assert.ok(rising.has(id), `${id} has a rising note`);
}

function testWorldPerPaneAndResize() {
  for (const [width, count] of [[0, 0], [1, 1], [160, 1], [800, 1]]) assert.equal(sceneCount(width), count, 'width ' + width);

  const doc = makeFakeDoc();
  const first = calls.worlds.length;
  const panes = [800, 800].map((width) => doc.body.appendChild(makePane(doc, width)));
  const hidden = doc.body.appendChild(makePane(doc, 0));
  installSnowPlay(doc);
  assert.equal(calls.worlds.length, first + 2, 'a 0px pane has no world yet');
  assert.equal(scenesOf(hidden).length, 0);
  const [a, b] = calls.worlds.slice(first);
  assert.notEqual(a.seed, b.seed);
  assert.notDeepEqual(transforms(group(panes[0], 'scenery')), transforms(group(panes[1], 'scenery')), 'panes differ');

  const resizes = calls.resize;
  for (const width of [700, 200, 90, 800]) {
    panes[0].clientWidth = width;
    doc._resizes[0].trigger(panes[0]);
    assert.equal(a.width, width, 'the existing world is resized');
    assert.equal(scenesOf(panes[0])[0].children[0].getAttribute('width'), String(width));
    assert.equal(group(panes[0], 'scenery').children.length, 1);
    tick(doc);
  }
  assert.equal(calls.resize, resizes + 4);
  assert.equal(calls.worlds.length, first + 2, 'no world is recreated');

  hidden.clientWidth = 300;
  doc._resizes[0].trigger(hidden);
  assert.equal(calls.worlds.length, first + 3, 'a shown pane gets its world');
  assert.equal(scenesOf(hidden).length, 1);
}

function test_css_gpu_rules() {
  for (const banned of ['filter', 'blur', 'canvas']) {
    assert.ok(!cssSrc.toLowerCase().includes(banned), 'css must not contain ' + banned);
  }

  const frames = extractAtBlocks(plainCss, /@keyframes\s+[^{]+\{/g);
  assert.ok(frames.length >= 1, 'expected @keyframes blocks');
  const names = new Set();
  for (const { header, body } of frames) {
    const name = header.replace(/@keyframes\s+/, '').replace('{', '').trim();
    assert.match(name, /^mc-play-[\w-]+$/);
    names.add(name);
    const stops = rulesOf(body);
    assert.ok(stops.length >= 2, name + ' has stops');
    for (const { decls } of stops) {
      assert.ok(decls.length >= 1);
      for (const [prop] of decls) assert.equal(prop, 'transform', name + ' animates ' + prop);
    }
  }

  let animated = 0;
  for (const { selector, decls } of rulesOf(plainCss)) {
    for (const [prop, value] of decls) {
      assert.notEqual(prop, 'animation-timing-function', selector);
      if (prop !== 'animation' || value === 'none') continue;
      assert.ok(value.includes('steps('), selector + ' must use steps(): ' + value);
      assert.ok(names.has(value.split(/\s+/)[0]), selector + ' names a known @keyframes: ' + value);
      animated++;
    }
  }
  assert.ok(animated >= 1, 'expected animations');
}

function test_css_hidden_without_snow_and_reduced_motion() {
  const rules = rulesOf(plainCss);
  const base = rules.find((r) => r.selector === '.mc-snowplay-layer');
  assert.ok(base, 'base layer rule');
  const decls = Object.fromEntries(base.decls);
  assert.equal(decls.display, 'none');
  assert.equal(decls['pointer-events'], 'none');
  assert.equal(decls.position, 'absolute');
  assert.equal(decls.inset, '0');
  assert.equal(decls.overflow, 'hidden');
  assert.equal(decls.opacity, '.85');

  const layerRules = rules.filter((r) => /\.mc-snowplay-layer$/.test(r.selector));
  const shown = layerRules.filter((r) => r.decls.some(([p, v]) => p === 'display' && v !== 'none'));
  assert.ok(shown.length >= 1, 'layer is shown under html.mc-snow');
  for (const { selector } of shown) assert.match(selector, /^html\.mc-snow /);

  const paneRules = rules.filter((r) => /\.pane$/.test(r.selector));
  assert.deepEqual(paneRules, [{ selector: 'html.mc-snow .pane', decls: [['position', 'relative']] }]);

  const media = extractAtBlocks(plainCss, /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{/g);
  assert.ok(media.length >= 1, 'expected prefers-reduced-motion: reduce block');
  assert.ok(
    media.some(({ body }) => rulesOf(body).some((r) => /\.mc-snowplay-layer \*$/.test(r.selector)
      && r.decls.some(([p, v]) => p === 'animation' && v === 'none'))),
    'reduced motion must set animation: none on the layer descendants'
  );
}

const tests = [
  testOneLayerPerPane,
  testLatePaneGetsLayer,
  testNoTickWhenDocumentHidden,
  testNoTickWhenSnowOff,
  testReducedMotionStillScene,
  testSharedTimerAndActiveTick,
  testNodesFollowTheWorld,
  testCarolGroupVisuals,
  testWorldPerPaneAndResize,
  test_css_gpu_rules,
  test_css_hidden_without_snow_and_reduced_motion,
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
process.exit(failed ? 1 : 0);
