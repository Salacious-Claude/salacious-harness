// Run with: node office/web/office_view_test.mjs
import assert from 'node:assert';
import { deriveState } from './office_model.js';
import { demoSource, hxSource, sseSource } from './office_source.js';
import { mountOffice } from './office_view.js';

const FRAME_MS = 1000 / 60;
const NOW = 1800000000;
const TOKENS = Object.freeze({
  bg0: '#07090d',
  bg1: '#0c1017',
  bg2: '#111620',
  bg3: '#171e2b',
  borderSubtle: '#1e293b',
  borderDefault: '#283548',
  borderStrong: '#3b4d66',
  inkPrimary: '#eef2f8',
  inkSecondary: '#94a3b8',
  inkMuted: '#5b677c',
  accent: '#38bdf8',
  ok: '#34d399',
  warn: '#f59e0b',
  crit: '#f43f5e',
});

const timers = { intervals: 0, timeouts: 0 };
const realSetInterval = globalThis.setInterval;
const realSetTimeout = globalThis.setTimeout;
globalThis.setInterval = (...args) => {
  timers.intervals += 1;
  return realSetInterval(...args);
};
globalThis.setTimeout = (...args) => {
  timers.timeouts += 1;
  return realSetTimeout(...args);
};

class FakeTarget {
  constructor(log = { added: [], removed: [] }) {
    this.log = log;
    this.listeners = [];
  }

  addEventListener(type, fn) {
    this.log.added.push({ target: this, type, fn });
    this.listeners.push({ type, fn });
  }

  removeEventListener(type, fn) {
    this.log.removed.push({ target: this, type, fn });
    this.listeners = this.listeners.filter((l) => l.type !== type || l.fn !== fn);
  }

  fire(type, event = {}) {
    for (const l of [...this.listeners]) if (l.type === type) l.fn(event);
  }
}

// A 2D context that counts calls and accepts every property write.
function makeStubContext() {
  const calls = {};
  return new Proxy({ calls }, {
    get(target, prop) {
      if (prop in target) return target[prop];
      return () => {
        calls[prop] = (calls[prop] || 0) + 1;
      };
    },
  });
}

class FakeElement extends FakeTarget {
  constructor(tag, log) {
    super(log);
    this.tag = tag;
    this.style = {};
    this.children = [];
    this.parent = null;
    this.textContent = '';
    this.clientWidth = 1000;
    this.clientHeight = 600;
    this.context = tag === 'canvas' ? makeStubContext() : null;
  }

  appendChild(child) {
    child.parent = this;
    this.children.push(child);
    return child;
  }

  remove() {
    if (!this.parent) return;
    this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }

  getContext() {
    return this.context;
  }

  getBoundingClientRect() {
    return { left: 0, top: 0, width: this.clientWidth, height: this.clientHeight };
  }
}

function makeFakeEnv({ resizeObserver = true } = {}) {
  const log = { added: [], removed: [] };
  const document = new FakeTarget(log);
  document.hidden = false;
  document.createElement = (tag) => new FakeElement(tag, log);
  const window = new FakeTarget(log);
  window.devicePixelRatio = 3;
  const motion = new FakeTarget(log);
  motion.matches = false;

  const pending = new Map();
  const cancelled = [];
  const observers = [];
  let lastId = 0;

  class FakeResizeObserver {
    constructor(fn) {
      this.fn = fn;
      this.observed = [];
      this.disconnected = false;
      observers.push(this);
    }

    observe(target) {
      this.observed.push(target);
    }

    disconnect() {
      this.disconnected = true;
    }
  }

  return {
    log,
    pending,
    cancelled,
    observers,
    el: new FakeElement('div', log),
    env: {
      document,
      window,
      requestAnimationFrame(fn) {
        lastId += 1;
        pending.set(lastId, fn);
        return lastId;
      },
      cancelAnimationFrame(id) {
        cancelled.push(id);
        pending.delete(id);
      },
      matchMedia: () => motion,
      ResizeObserver: resizeObserver ? FakeResizeObserver : undefined,
    },
    step(now) {
      const callbacks = [...pending.values()];
      pending.clear();
      for (const fn of callbacks) fn(now);
    },
  };
}

function makeRow(name, status = {}) {
  return {
    session: `$${name}`,
    name,
    path: `/p/${name}`,
    attention: '',
    parked: false,
    archived: false,
    route_run: '',
    harness: true,
    status: {
      busy: 'busy',
      tool: null,
      time: NOW,
      stale: false,
      model: 'model-x',
      tokens: 50000,
      zone: 'OK',
      session_id: name,
      ...status,
    },
  };
}

function makeFakeSource(rows = [makeRow('a'), makeRow('b', { tool: 'Bash' })]) {
  const source = {
    snapshots: 0,
    subscribes: 0,
    unsubscribes: 0,
    fn: null,
    snapshot() {
      source.snapshots += 1;
      return rows;
    },
    subscribe(fn) {
      source.subscribes += 1;
      source.fn = fn;
      return () => {
        source.unsubscribes += 1;
      };
    },
  };
  return source;
}

// Every draw pass clears the visible canvas once.
function drawPasses(canvas) {
  return canvas.context.calls.clearRect || 0;
}

function test_mount_reads_snapshot_then_subscribes() {
  const fake = makeFakeEnv();
  const source = makeFakeSource();
  timers.intervals = 0;
  timers.timeouts = 0;

  const view = mountOffice(fake.el, source, { env: fake.env, tokens: TOKENS });
  assert.strictEqual(source.snapshots, 1);
  assert.strictEqual(source.subscribes, 1);
  assert.strictEqual(fake.el.children.length, 2, 'one canvas and one tooltip');

  fake.step(0);
  source.fn([makeRow('a')]);
  fake.step(100);
  assert.strictEqual(drawPasses(fake.el.children[0]), 2);
  assert.strictEqual(fake.el.children[0].width, 2000, 'pixel ratio is capped at 2');
  assert.strictEqual(source.snapshots, 1, 'a push must not read the snapshot again');
  assert.strictEqual(source.subscribes, 1);
  view.unmount();
  assert.deepStrictEqual(timers, { intervals: 0, timeouts: 0 });
}

function test_unmount_releases_everything() {
  for (const resizeObserver of [true, false]) {
    const fake = makeFakeEnv({ resizeObserver });
    const source = makeFakeSource();
    const opts = { env: fake.env, tokens: TOKENS };
    const view = mountOffice(fake.el, source, opts);
    fake.step(0);
    const [canvas] = fake.el.children;
    assert.ok(canvas.width > 0 && canvas.height > 0);
    assert.strictEqual(fake.pending.size, 1);
    const [pendingId] = fake.pending.keys();

    view.unmount();
    assert.deepStrictEqual(fake.cancelled, [pendingId]);
    assert.strictEqual(fake.pending.size, 0);

    const { added, removed } = fake.log;
    const types = added.map((entry) => entry.type);
    for (const type of ['visibilitychange', 'pointermove', 'pointerleave', 'click', 'change']) {
      assert.ok(types.includes(type), `${type} listener expected`);
    }
    assert.strictEqual(types.includes('resize'), !resizeObserver);
    assert.strictEqual(removed.length, added.length);
    for (const entry of added) {
      assert.ok(
        removed.some((r) => r.target === entry.target && r.type === entry.type && r.fn === entry.fn),
        `${entry.type} listener was not removed`,
      );
    }
    assert.strictEqual(fake.observers.length, resizeObserver ? 1 : 0);
    assert.ok(fake.observers.every((o) => o.observed[0] === fake.el && o.disconnected));

    assert.strictEqual(source.unsubscribes, 1);
    assert.strictEqual(canvas.width, 0);
    assert.strictEqual(canvas.height, 0);
    assert.strictEqual(fake.el.children.length, 0);

    const second = makeFakeSource();
    const again = mountOffice(fake.el, second, opts);
    assert.strictEqual(second.snapshots, 1);
    assert.strictEqual(second.subscribes, 1);
    assert.strictEqual(fake.el.children.length, 2);
    assert.strictEqual(fake.pending.size, 1);
    fake.step(1000);
    assert.strictEqual(drawPasses(fake.el.children[0]), 1);
    again.unmount();
    assert.strictEqual(fake.pending.size, 0);
    assert.strictEqual(fake.el.children.length, 0);
  }
}

function test_hidden_pauses_loop() {
  const fake = makeFakeEnv();
  const { document } = fake.env;
  const view = mountOffice(fake.el, makeFakeSource(), { env: fake.env, tokens: TOKENS });
  fake.step(0);
  assert.strictEqual(fake.pending.size, 1);

  document.hidden = true;
  document.fire('visibilitychange');
  assert.strictEqual(fake.pending.size, 0);

  document.hidden = false;
  document.fire('visibilitychange');
  assert.strictEqual(fake.pending.size, 1);
  document.fire('visibilitychange');
  assert.strictEqual(fake.pending.size, 1, 'a repeated event must not start a second chain');
  view.unmount();
}

function test_frame_cap() {
  const fake = makeFakeEnv();
  const view = mountOffice(fake.el, makeFakeSource(), { env: fake.env, tokens: TOKENS });
  const [canvas] = fake.el.children;
  for (let i = 0; i < 60; i += 1) {
    fake.step(i * FRAME_MS);
    assert.strictEqual(fake.pending.size, 1, 'exactly one frame is pending');
  }
  const passes = drawPasses(canvas);
  assert.ok(passes <= 30, `${passes} draw passes in one second`);
  assert.ok(passes >= 25, `only ${passes} draw passes in one second`);
  view.unmount();
}

function test_sources() {
  // demoSource
  const demo = demoSource(NOW);
  const first = demo.snapshot();
  assert.strictEqual(first.length, 8);
  assert.strictEqual(first.filter((row) => deriveState(row, NOW) === 'offline').length, 1);

  const periodMs = 40000;
  const startStates = first.map((row) => deriveState(row, NOW));
  const paths = new Map(first.map((row, i) => [row.name, [startStates[i]]]));
  let pushes = 0;
  const stopDemo = demo.subscribe((rows) => {
    pushes += 1;
    for (const row of rows) {
      const path = paths.get(row.name);
      const state = deriveState(row, NOW);
      if (path[path.length - 1] !== state) path.push(state);
    }
  });
  demo.tick(5000);
  assert.strictEqual(pushes, 0, 'the first tick only starts the script');
  for (let ms = 250; ms <= periodMs; ms += 250) demo.tick(5000 + ms);
  assert.ok(pushes > 0);
  const cycle = ['working', 'tool', 'waiting', 'idle', 'offline'];
  for (const [name, path] of paths) {
    const from = cycle.indexOf(path[0]);
    const expected = [0, 1, 2, 3, 4, 5].map((i) => cycle[(from + i) % cycle.length]);
    assert.deepStrictEqual(path, expected, `${name} must go once around the cycle`);
  }
  assert.deepStrictEqual(demo.snapshot().map((row) => deriveState(row, NOW)), startStates);
  stopDemo();
  const before = pushes;
  demo.tick(5000 + periodMs * 1.5);
  assert.strictEqual(pushes, before, 'no push after unsubscribe');

  // hxSource
  const sessions = [makeRow('hx')];
  const doc = new FakeTarget();
  const hx = hxSource({ sessions: () => sessions }, doc);
  assert.strictEqual(hx.snapshot(), sessions);
  const hxPushes = [];
  const stopHx = hx.subscribe((rows) => hxPushes.push(rows));
  doc.fire('hx:frame', { detail: { type: 'other' } });
  assert.strictEqual(hxPushes.length, 0);
  doc.fire('hx:frame', { detail: { type: 'inventory' } });
  assert.strictEqual(hxPushes.length, 1);
  assert.strictEqual(hxPushes[0], sessions);
  stopHx();
  assert.strictEqual(doc.log.added.length, 1);
  assert.strictEqual(doc.log.added[0].type, 'hx:frame');
  assert.deepStrictEqual(doc.log.removed, doc.log.added);
  assert.strictEqual(doc.listeners.length, 0);

  // sseSource
  const streams = [];
  class FakeEventSource extends FakeTarget {
    constructor(url) {
      super();
      this.url = url;
      this.closed = false;
      streams.push(this);
    }

    close() {
      this.closed = true;
    }
  }
  const sse = sseSource('/api/events', FakeEventSource);
  assert.deepStrictEqual(sse.snapshot(), []);
  assert.strictEqual(streams.length, 0, 'opens on the first subscribe');
  const got = [];
  const stopA = sse.subscribe((rows) => got.push(rows));
  const stopB = sse.subscribe(() => {});
  assert.strictEqual(streams.length, 1);
  assert.strictEqual(streams[0].url, '/api/events');
  const rows = [makeRow('sse')];
  streams[0].fire('inventory', { data: JSON.stringify(rows) });
  assert.deepStrictEqual(got, [rows]);
  assert.deepStrictEqual(sse.snapshot(), rows);
  stopA();
  assert.strictEqual(streams[0].closed, false);
  stopB();
  assert.strictEqual(streams[0].closed, true);
}

const tests = [
  test_mount_reads_snapshot_then_subscribes,
  test_unmount_releases_everything,
  test_hidden_pauses_loop,
  test_frame_cap,
  test_sources,
];

let failed = 0;
for (const test of tests) {
  try {
    test();
    console.log(`ok ${test.name}`);
  } catch (error) {
    failed += 1;
    console.error(`FAIL ${test.name}`);
    console.error(error);
  }
}
if (failed > 0) process.exit(1);
