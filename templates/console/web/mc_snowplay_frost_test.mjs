import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const jsSrc = readFileSync(new URL('./mc_snowplay_frost.js', import.meta.url), 'utf8');
const cssSrc = readFileSync(new URL('./mc_snowplay_frost.css', import.meta.url), 'utf8');
const plainCss = cssSrc.replace(/\/\*[\s\S]*?\*\//g, '');
const load = (src) => import('data:text/javascript;base64,' + Buffer.from(src).toString('base64'));
const { attachFrost, installFrost } = await load(jsSrc);

const KEYFRAMES = /@keyframes\s+[^{]+\{/g;
const REDUCED = /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{/g;

const classesOf = (el) => el.className.split(/\s+/).filter(Boolean);

function makeElement(doc, tagName, className = '') {
  const attrs = new Map();
  const props = new Map();
  const el = {
    tagName: String(tagName).toLowerCase(),
    ownerDocument: doc,
    id: '',
    className,
    innerHTML: '',
    children: [],
    parentNode: null,
    classList: { contains: (c) => classesOf(el).includes(c) },
    style: {
      setProperty(k, v) { props.set(k, String(v)); },
      getPropertyValue(k) { return props.get(k) || ''; },
    },
    get firstElementChild() { return el.children[0] || null; },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    appendChild(child) {
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    querySelectorAll(sel) {
      const out = [];
      for (const c of el.children) {
        if (classesOf(c).includes(sel.slice(1))) out.push(c);
        out.push(...c.querySelectorAll(sel));
      }
      return out;
    },
  };
  return el;
}

function makeFakeDoc() {
  const observers = [];
  class FakeMutationObserver {
    constructor(cb) { this.cb = cb; observers.push(this); }
    observe(target, opts) { this.target = target; this.opts = opts; }
    trigger(...addedNodes) { this.cb([{ addedNodes, removedNodes: [] }], this); }
  }
  const doc = {
    defaultView: { MutationObserver: FakeMutationObserver },
    createElement: (tag) => makeElement(doc, tag),
    getElementById: (id) => doc.head.children.find((c) => c.id === id) || null,
    querySelectorAll: (sel) => doc.body.querySelectorAll(sel),
    _observers: observers,
  };
  doc.head = makeElement(doc, 'head');
  doc.body = makeElement(doc, 'body');
  return doc;
}

const makePane = (doc) => makeElement(doc, 'section', 'pane glass');
const layersOf = (pane) => pane.children.filter((c) => classesOf(c).includes('mc-frost-layer'));
const flakesOf = (layer) => layer.querySelectorAll('.mc-frost-flake');
const propOf = (el, name) => el.style.getPropertyValue(name);
const edgeDelayOf = (layer) => propOf(layer, '--mc-frost-edge-delay');

function extractAtBlocks(css, headerRe) {
  const blocks = [];
  for (const m of css.matchAll(headerRe)) {
    const open = m.index + m[0].length - 1;
    let depth = 0;
    let end = -1;
    for (let i = open; i < css.length; i++) {
      if (css[i] === '{') depth++;
      else if (css[i] === '}' && --depth === 0) {
        end = i;
        break;
      }
    }
    assert.ok(end > open, 'unclosed CSS block');
    blocks.push({ header: m[0], body: css.slice(open + 1, end), text: css.slice(m.index, end + 1) });
  }
  return blocks;
}

// Innermost rules as { selectors, decls: [[prop, value]] }.
function rulesOf(css) {
  return [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map((m) => ({
    selectors: m[1].split(',').map((s) => s.trim()),
    decls: m[2].split(';').map((s) => s.trim()).filter(Boolean).map((d) => {
      const colon = d.indexOf(':');
      assert.ok(colon > 0, 'valid declaration: ' + d);
      return [d.slice(0, colon).trim().toLowerCase(), d.slice(colon + 1).trim()];
    }),
  }));
}

// The rules outside @keyframes and the reduced-motion block.
function baseRules() {
  let css = plainCss;
  for (const re of [KEYFRAMES, REDUCED]) {
    for (const block of extractAtBlocks(plainCss, re)) css = css.replace(block.text, '');
  }
  assert.ok(!css.includes('@'), 'no other at-rules');
  return rulesOf(css);
}

function declsFor(rules, selector) {
  return Object.fromEntries(rules.filter((r) => r.selectors.includes(selector)).flatMap((r) => r.decls));
}

function test_frost_layer_added_once_per_pane() {
  const doc = makeFakeDoc();
  const pane = doc.body.appendChild(makePane(doc));
  const layer = attachFrost(pane, 0);
  assert.equal(pane.children.length, 1, 'exactly one child appended');
  assert.equal(pane.children[0], layer);
  assert.equal(attachFrost(pane, 0), layer);
  assert.equal(attachFrost(pane, 5), layer);
  assert.equal(pane.children.length, 1, 'repeated calls add nothing');

  assert.equal(layer.tagName, 'div');
  assert.equal(layer.className, 'mc-frost-layer');
  assert.equal(layer.getAttribute('aria-hidden'), 'true');

  const edges = layer.querySelectorAll('.mc-frost-edge');
  assert.equal(edges.length, 1);
  const art = edges[0].innerHTML;
  assert.match(art, /^<svg [\s\S]*<path [\s\S]*<\/svg>$/);
  const anchors = [...art.matchAll(/<svg x="(\d+)%" y="(\d+)%"/g)].map((m) => [Number(m[1]), Number(m[2])]);
  const onRim = (v) => v === 0 || v === 100;
  assert.equal(anchors.filter(([x, y]) => onRim(x) && onRim(y)).length, 4, 'a crystal in every corner');
  assert.ok(anchors.length > 4, 'crystals along the edges too');
  for (const [x, y] of anchors) assert.ok(onRim(x) || onRim(y), `crystal at ${x}%,${y}% must sit on the rim`);
  for (const [, d] of art.matchAll(/ d="([^"]+)"/g)) {
    for (const n of d.match(/-?\d+(?:\.\d+)?/g)) assert.ok(Math.abs(n) <= 80, 'crystals stay near the rim, got ' + n);
  }

  const second = doc.body.appendChild(makePane(doc));
  assert.equal(installFrost(doc), true);
  assert.equal(installFrost(doc), true);
  for (const el of [pane, second]) assert.equal(layersOf(el).length, 1);
  assert.equal(doc._observers.length, 1, 'a second install adds no observer');
  assert.deepEqual(doc.head.children.map((l) => [l.rel, l.href]), [['stylesheet', 'mc_snowplay_frost.css']]);

  for (const banned of ['requestAnimationFrame', 'setTimeout', 'setInterval', '<img', 'url(']) {
    assert.ok(!jsSrc.includes(banned), 'mc_snowplay_frost.js must not contain ' + banned);
  }
}

async function test_frost_later_pane_gets_layer() {
  const doc = makeFakeDoc();
  const first = doc.body.appendChild(makePane(doc));
  installFrost(doc);
  assert.equal(layersOf(first).length, 1, 'an existing pane gets a layer');
  const [observer] = doc._observers;
  assert.equal(observer.target, doc.body);
  assert.deepEqual(observer.opts, { childList: true, subtree: true });

  const later = doc.body.appendChild(makePane(doc));
  assert.equal(layersOf(later).length, 0);
  observer.trigger(later);
  assert.equal(layersOf(later).length, 1);
  assert.notEqual(edgeDelayOf(layersOf(later)[0]), edgeDelayOf(layersOf(first)[0]), 'a later pane gets the next index');

  const wrapper = doc.body.appendChild(makeElement(doc, 'div', 'ws'));
  const nested = wrapper.appendChild(makePane(doc));
  observer.trigger({ nodeType: 3 }, wrapper);
  assert.equal(layersOf(nested).length, 1, 'a pane inside an added node is found');
  assert.equal(layersOf(wrapper).length, 0, 'only panes get a layer');

  observer.trigger(first, later, wrapper);
  for (const pane of [first, later, nested]) assert.equal(layersOf(pane).length, 1, 'a moved pane keeps one layer');

  const page = makeFakeDoc();
  const pane = page.body.appendChild(makePane(page));
  globalThis.document = page;
  globalThis.window = page.defaultView;
  try {
    await load(jsSrc + '\n// second copy, loaded as in a browser');
  } finally {
    delete globalThis.document;
    delete globalThis.window;
  }
  assert.equal(layersOf(pane).length, 1, 'the module installs itself when loaded');
}

function test_frost_flakes_sparse_and_staggered() {
  const doc = makeFakeDoc();
  const layers = Array.from({ length: 12 }, (_, i) => attachFrost(makePane(doc), i));
  const names = ['--mc-frost-x', '--mc-frost-y', '--mc-frost-size', '--mc-frost-delay'];
  const placesOf = (layer) => flakesOf(layer).map((f) => names.map((name) => propOf(f, name)));

  for (const layer of layers) {
    const flakes = flakesOf(layer);
    assert.ok(flakes.length >= 3 && flakes.length <= 5, '3 to 5 flakes, got ' + flakes.length);
    for (const flake of flakes) {
      assert.match(propOf(flake, '--mc-frost-x'), /^\d+%$/);
      assert.match(propOf(flake, '--mc-frost-y'), /^\d+%$/);
      assert.match(propOf(flake, '--mc-frost-size'), /^\d+px$/);
      assert.match(propOf(flake, '--mc-frost-delay'), /^-\d+\.\d+s$/);
      assert.match(flake.innerHTML, /^<svg [\s\S]*<\/svg>$/);
      const arms = [...flake.innerHTML.matchAll(/<path [^>]*rotate\((\d+)\)/g)].map((m) => Number(m[1]));
      assert.deepEqual(arms, [0, 60, 120, 180, 240, 300], 'six arms');
      const drops = flake.children.filter((c) => classesOf(c).includes('mc-frost-drop'));
      assert.equal(drops.length, 1, 'one drop per flake');
      assert.match(drops[0].innerHTML, /^<svg [\s\S]*<path [\s\S]*<\/svg>$/);
    }
    for (const name of ['--mc-frost-delay', '--mc-frost-size']) {
      assert.equal(new Set(flakes.map((f) => propOf(f, name))).size, flakes.length, name + ' is distinct within a pane');
    }
    const spots = flakes.map((f) => [parseFloat(propOf(f, '--mc-frost-x')), parseFloat(propOf(f, '--mc-frost-y'))]);
    spots.forEach(([x, y], i) => {
      assert.ok(x >= 0 && x <= 90 && y >= 0 && y <= 90, 'flake lands inside the pane');
      for (const [ox, oy] of spots.slice(i + 1)) assert.ok(Math.hypot(x - ox, y - oy) >= 12, 'flakes keep apart');
    });
  }

  assert.match(edgeDelayOf(layers[0]), /^-\d+s$/);
  assert.match(edgeDelayOf(layers[1]), /^-\d+s$/);
  assert.notEqual(edgeDelayOf(layers[0]), edgeDelayOf(layers[1]));
  assert.equal(new Set(layers.map(edgeDelayOf)).size, layers.length, 'every pane has its own edge delay');
  assert.equal(new Set(layers.map((l) => JSON.stringify(placesOf(l)))).size, layers.length, 'flakes differ per pane');

  const again = attachFrost(makePane(doc), 1);
  assert.equal(edgeDelayOf(again), edgeDelayOf(layers[1]), 'same index, same edge delay');
  assert.deepEqual(placesOf(again), placesOf(layers[1]), 'same index, same flakes');
}

function test_frost_css_gpu_rules() {
  for (const banned of ['filter', 'blur', 'canvas']) {
    assert.ok(!cssSrc.toLowerCase().includes(banned), 'css must not contain ' + banned);
  }

  const frames = {};
  for (const { header, body } of extractAtBlocks(plainCss, KEYFRAMES)) {
    const name = header.match(/^@keyframes\s+(mc-frost-[\w-]+)\s*\{$/);
    assert.ok(name, '@keyframes must be named mc-frost-*, got ' + header);
    frames[name[1]] = rulesOf(body);
    for (const [prop] of frames[name[1]].flatMap((r) => r.decls)) {
      assert.ok(prop === 'transform' || prop === 'opacity', 'only transform and opacity allowed in @keyframes, got ' + prop);
    }
  }
  assert.deepEqual(Object.keys(frames).sort(), ['mc-frost-edge', 'mc-frost-hit', 'mc-frost-melt']);

  const decls = rulesOf(plainCss).flatMap((r) => r.decls);
  const opacities = decls.filter(([prop]) => prop.endsWith('opacity'));
  assert.ok(opacities.length >= 1, 'expected opacity declarations');
  for (const [prop, value] of opacities) {
    assert.match(value, /^(?:0|0?\.\d+)$/, `${prop} must be a plain number: ${value}`);
    assert.ok(Number(value) <= 0.35, `${prop} must not exceed .35: ${value}`);
  }

  // animation:none only switches one off, in the reduced-motion block.
  const [reduced] = extractAtBlocks(plainCss, REDUCED);
  const animations = rulesOf(plainCss.replace(reduced.text, '')).flatMap((r) => r.decls).filter(([prop]) => prop.startsWith('animation'));
  assert.equal(animations.length, 3);
  for (const [prop, value] of animations) assert.ok(value.includes('steps('), `${prop} must use steps(: ${value}`);

  const rules = baseRules();
  assert.match(declsFor(rules, '.mc-frost-edge').animation, /^mc-frost-edge 120s .*var\(--mc-frost-edge-delay\b/);
  assert.match(declsFor(rules, '.mc-frost-flake > svg').animation, /^mc-frost-hit 48s .*var\(--mc-frost-delay\b/);
  assert.match(declsFor(rules, '.mc-frost-drop').animation, /^mc-frost-melt 48s .*var\(--mc-frost-delay\b/);
  const flake = declsFor(rules, '.mc-frost-flake');
  for (const [prop, name] of [['left', 'x'], ['top', 'y'], ['width', 'size'], ['height', 'size']]) {
    assert.ok(flake[prop].startsWith(`var(--mc-frost-${name},`), `${prop} follows --mc-frost-${name}`);
  }

  const scales = frames['mc-frost-hit'].map((r) => Number(Object.fromEntries(r.decls).transform.match(/^scale\(([\d.]+)\)$/)[1]));
  assert.ok(scales[0] > 1 && scales[0] <= 1.5, 'the flake lands from slightly larger');
  assert.ok(scales.slice(1).every((s) => s === 1), 'then keeps its size');
  const slides = frames['mc-frost-melt'].map((r) => parseFloat(Object.fromEntries(r.decls).transform.match(/^translateY\(([\d.]+)(?:px)?\)$/)[1]));
  assert.ok(slides.every((y, i) => i === 0 || y >= slides[i - 1]) && slides.at(-1) > 0, 'the drop only slides down');
}

function test_frost_hidden_without_snow_and_reduced_motion() {
  const rules = baseRules();
  const layer = declsFor(rules, '.mc-frost-layer');
  assert.equal(layer.display, 'none');
  assert.equal(layer.position, 'absolute');
  assert.equal(layer.inset, '0');
  assert.equal(layer.overflow, 'hidden');
  assert.equal(layer['pointer-events'], 'none');

  const shown = rules.filter((r) => r.selectors.some((s) => s.endsWith('.mc-frost-layer'))
    && r.decls.some(([prop, value]) => prop === 'display' && value !== 'none'));
  assert.deepEqual(shown.map((r) => r.selectors), [['html.mc-snow .mc-frost-layer']], 'shown only under html.mc-snow');

  const blocks = extractAtBlocks(plainCss, REDUCED);
  assert.equal(blocks.length, 1, 'expected one prefers-reduced-motion: reduce block');
  const still = rulesOf(blocks[0].body);
  // The html.mc-snow prefix makes it outrank every rule that starts an animation.
  assert.equal(declsFor(still, 'html.mc-snow .mc-frost-layer *').animation, 'none');
  assert.equal(declsFor(still, '.mc-frost-flake').display, 'none');
  assert.equal(declsFor(rules, '.mc-frost-flake').display, undefined, 'no other rule shows the flakes');
  assert.ok(plainCss.trim().endsWith(blocks[0].text), 'the reduced-motion block comes last');
}

const tests = [
  test_frost_layer_added_once_per_pane,
  test_frost_later_pane_gets_layer,
  test_frost_flakes_sparse_and_staggered,
  test_frost_css_gpu_rules,
  test_frost_hidden_without_snow_and_reduced_motion,
];

let failed = 0;
for (const fn of tests) {
  try {
    await fn();
    console.log('PASS ' + fn.name);
  } catch (e) {
    failed++;
    console.log('FAIL ' + fn.name);
    console.log(e && e.stack || e);
  }
}
console.log(failed ? `fails=${failed}` : 'fails=0');
process.exit(failed ? 1 : 0);
