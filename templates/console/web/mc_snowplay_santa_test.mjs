import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const jsSrc = readFileSync(new URL('./mc_snowplay_santa.js', import.meta.url), 'utf8');
const cssSrc = readFileSync(new URL('./mc_snowplay_santa.css', import.meta.url), 'utf8');
const plainCss = cssSrc.replace(/\/\*[\s\S]*?\*\//g, '');
const load = (src) => import('data:text/javascript;base64,' + Buffer.from(src).toString('base64'));
const { attachSanta, installSanta } = await load(jsSrc);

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
const layersOf = (pane) => pane.children.filter((c) => classesOf(c).includes('mc-santa-layer'));
const delayOf = (layer) => layer.style.getPropertyValue('--mc-santa-delay');
const durationOf = (layer) => layer.style.getPropertyValue('--mc-santa-duration');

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

function test_santa_layer_added_once_per_pane() {
  const doc = makeFakeDoc();
  const pane = doc.body.appendChild(makePane(doc));
  const layer = attachSanta(pane, 0);
  assert.equal(pane.children.length, 1, 'exactly one child appended');
  assert.equal(pane.children[0], layer);
  assert.equal(attachSanta(pane, 0), layer);
  assert.equal(attachSanta(pane, 5), layer);
  assert.equal(pane.children.length, 1, 'repeated calls add nothing');

  assert.equal(layer.tagName, 'div');
  assert.equal(layer.className, 'mc-santa-layer');
  assert.equal(layer.getAttribute('aria-hidden'), 'true');
  const sleighs = layer.querySelectorAll('.mc-santa-sleigh');
  assert.equal(sleighs.length, 1);
  assert.match(sleighs[0].innerHTML, /^<svg [\s\S]*<path [\s\S]*<\/svg>$/);

  const second = doc.body.appendChild(makePane(doc));
  assert.equal(installSanta(doc), true);
  assert.equal(installSanta(doc), true);
  for (const el of [pane, second]) assert.equal(layersOf(el).length, 1);
  assert.equal(doc._observers.length, 1, 'a second install adds no observer');
  assert.deepEqual(doc.head.children.map((l) => [l.rel, l.href]), [['stylesheet', 'mc_snowplay_santa.css']]);

  for (const banned of ['requestAnimationFrame', 'setTimeout', 'setInterval', '<img', 'url(']) {
    assert.ok(!jsSrc.includes(banned), 'mc_snowplay_santa.js must not contain ' + banned);
  }
}

async function test_santa_later_pane_gets_layer() {
  const doc = makeFakeDoc();
  const first = doc.body.appendChild(makePane(doc));
  installSanta(doc);
  const [observer] = doc._observers;
  assert.equal(observer.target, doc.body);
  assert.deepEqual(observer.opts, { childList: true, subtree: true });

  const later = doc.body.appendChild(makePane(doc));
  assert.equal(layersOf(later).length, 0);
  observer.trigger(later);
  assert.equal(layersOf(later).length, 1);
  assert.notEqual(delayOf(layersOf(later)[0]), delayOf(layersOf(first)[0]), 'a later pane gets the next index');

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

function test_santa_timing_differs_per_pane() {
  const doc = makeFakeDoc();
  const layers = Array.from({ length: 12 }, (_, i) => attachSanta(makePane(doc), i));
  assert.match(delayOf(layers[0]), /^-\d+s$/);
  assert.match(delayOf(layers[1]), /^-\d+s$/);
  assert.notEqual(delayOf(layers[0]), delayOf(layers[1]));
  assert.notEqual(durationOf(layers[0]), durationOf(layers[1]));
  assert.equal(new Set(layers.map(delayOf)).size, layers.length, 'every pane has its own delay');

  for (const layer of layers) {
    const duration = parseFloat(durationOf(layer));
    const elapsed = -parseFloat(delayOf(layer));
    assert.ok(duration >= 60, 'long cycle');
    assert.ok(elapsed >= duration * 0.12 && elapsed < duration, 'starts in the off-screen part');
  }

  const again = attachSanta(makePane(doc), 1);
  assert.equal(delayOf(again), delayOf(layers[1]), 'same index, same delay');
  assert.equal(durationOf(again), durationOf(layers[1]), 'same index, same duration');
}

function test_santa_css_gpu_rules() {
  for (const banned of ['filter', 'blur', 'canvas']) {
    assert.ok(!cssSrc.toLowerCase().includes(banned), 'css must not contain ' + banned);
  }

  const blocks = extractAtBlocks(plainCss, KEYFRAMES);
  assert.ok(blocks.length >= 1, 'expected at least one @keyframes block');
  for (const { header, body } of blocks) {
    assert.match(header, /^@keyframes\s+mc-santa-[\w-]+\s*\{$/);
    const decls = rulesOf(body).flatMap((r) => r.decls);
    assert.ok(decls.length >= 2, 'keyframes block should declare transform stops');
    for (const [prop] of decls) assert.equal(prop, 'transform', 'only transform allowed in @keyframes, got ' + prop);
  }

  const animations = rulesOf(plainCss).flatMap((r) => r.decls).filter(([prop]) => prop.startsWith('animation'));
  assert.ok(animations.length >= 1, 'expected an animation');
  for (const [prop, value] of animations) assert.ok(value.includes('steps('), `${prop} must use steps(: ${value}`);

  const sleigh = declsFor(baseRules(), '.mc-santa-sleigh');
  assert.match(sleigh.animation, /var\(--mc-santa-duration\b/);
  assert.match(sleigh.animation, /var\(--mc-santa-delay\b/);
  assert.match(sleigh.top, /^\d+%$/);
  assert.ok(parseFloat(sleigh.top) >= 8 && parseFloat(sleigh.top) <= 20, 'sleigh sits in the upper part');
}

function test_santa_hidden_without_snow_and_reduced_motion() {
  const rules = baseRules();
  const layer = declsFor(rules, '.mc-santa-layer');
  assert.equal(layer.display, 'none');
  assert.equal(layer.position, 'absolute');
  assert.equal(layer.inset, '0');
  assert.equal(layer.overflow, 'hidden');
  assert.equal(layer['pointer-events'], 'none');

  const shown = rules.filter((r) => r.selectors.some((s) => s.endsWith('.mc-santa-layer'))
    && r.decls.some(([prop, value]) => prop === 'display' && value !== 'none'));
  assert.deepEqual(shown.map((r) => r.selectors), [['html.mc-snow .mc-santa-layer']], 'shown only under html.mc-snow');

  const reduced = extractAtBlocks(plainCss, REDUCED);
  assert.equal(reduced.length, 1, 'expected one prefers-reduced-motion: reduce block');
  const still = rulesOf(reduced[0].body);
  assert.equal(declsFor(still, '.mc-santa-layer').display, 'none');
  // Same selector as the rule that shows the layer, and later in the file: it wins.
  assert.equal(declsFor(still, 'html.mc-snow .mc-santa-layer').display, 'none');
  assert.ok(plainCss.indexOf(reduced[0].text) > plainCss.indexOf('html.mc-snow .mc-santa-layer'));
}

const tests = [
  test_santa_layer_added_once_per_pane,
  test_santa_later_pane_gets_layer,
  test_santa_timing_differs_per_pane,
  test_santa_css_gpu_rules,
  test_santa_hidden_without_snow_and_reduced_motion,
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
