// Run with: node office/web/office_draw_test.mjs
import test from 'node:test';
import assert from 'node:assert';
import * as draw from './office_draw.js';
import { assignDesks, deskLayout, gridDims } from './office_model.js';

const VIEWPORT = Object.freeze({ width: 1280, height: 720 });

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
  accent2: '#818cf8',
  ok: '#34d399',
  warn: '#f59e0b',
  crit: '#f43f5e',
});

const ALLOWED_COLOURS = new Set(Object.values(TOKENS));
const DRAW_METHODS = new Set(['beginPath', 'fill', 'fillRect', 'stroke']);

function makeFakeCtx() {
  const records = [];
  const state = {
    fillStyle: '',
    strokeStyle: '',
    globalAlpha: 1,
    globalCompositeOperation: 'source-over',
    lineWidth: 1,
    lineCap: 'butt',
    lineJoin: 'miter',
    font: '10px sans-serif',
    textAlign: 'start',
    textBaseline: 'alphabetic',
  };
  const stack = [];

  const target = {
    save() {
      stack.push({ ...state });
      records.push({ kind: 'call', name: 'save', args: [], state: { ...state } });
    },
    restore() {
      const prev = stack.pop();
      if (prev) Object.assign(state, prev);
      records.push({ kind: 'call', name: 'restore', args: [], state: { ...state } });
    },
  };

  return new Proxy(target, {
    get(obj, prop) {
      if (prop === 'records') return records;
      if (prop in obj) return obj[prop];
      if (prop in state) return state[prop];
      return (...args) => {
        records.push({ kind: 'call', name: String(prop), args, state: { ...state } });
      };
    },
    set(obj, prop, value) {
      state[prop] = value;
      records.push({ kind: 'set', name: String(prop), value, state: { ...state } });
      return true;
    },
  });
}

function buildLayout(count) {
  const keys = Array.from({ length: count }, (_, i) => `desk-${i}`);
  const map = assignDesks(null, keys);
  const dims = gridDims(count);
  return deskLayout(map, dims, VIEWPORT);
}

function countDrawOps(records) {
  return records.filter((r) => r.kind === 'call' && DRAW_METHODS.has(r.name)).length;
}

function test_layers_draw_without_dom() {
  assert.strictEqual(typeof globalThis.document, 'undefined');
  assert.strictEqual(typeof globalThis.window, 'undefined');
  assert.deepStrictEqual(Object.keys(draw).sort(), [
    'drawAgents',
    'drawDesksBack',
    'drawFloor',
    'drawFront',
  ]);

  const layers = [draw.drawFloor, draw.drawDesksBack, draw.drawAgents, draw.drawFront];
  for (const fn of layers) {
    assert.strictEqual(fn.length, 5);
  }

  for (const count of [0, 1, 12]) {
    const layout = buildLayout(count);
    const states = Object.fromEntries(layout.map((d) => [d.key, 'working']));
    const opts = { states, labels: {}, walk: {} };

    for (const fn of layers) {
      const ctx = makeFakeCtx();
      fn(ctx, layout, TOKENS, 1200, opts);

      const saves = ctx.records.filter((r) => r.kind === 'call' && r.name === 'save').length;
      const restores = ctx.records.filter((r) => r.kind === 'call' && r.name === 'restore').length;
      assert.strictEqual(saves, restores, `${fn.name} unbalanced save/restore for ${count} desks`);

      if (count > 0) {
        const ops = countDrawOps(ctx.records);
        assert.ok(
          ops >= count,
          `${fn.name} recorded ${ops} path/fill calls for ${count} desks (expected >= ${count})`,
        );
      }
    }
  }

  // Walk-out draws along the timeline and stops once complete.
  const one = buildLayout(1);
  const midCtx = makeFakeCtx();
  draw.drawAgents(midCtx, one, TOKENS, 0, {
    states: { 'desk-0': 'gone' },
    walk: { 'desk-0': 0.5 },
  });
  assert.ok(countDrawOps(midCtx.records) > 0, 'mid walk-out should draw agent');

  const doneCtx = makeFakeCtx();
  draw.drawAgents(doneCtx, one, TOKENS, 0, {
    states: { 'desk-0': 'gone' },
    walk: { 'desk-0': 1 },
  });
  assert.strictEqual(doneCtx.records.length, 0, 'completed walk-out should draw nothing');
}

function test_state_visuals_differ() {
  const layout = buildLayout(1);
  const states = ['working', 'tool', 'waiting', 'idle', 'offline'];
  const snapshots = new Map();

  for (const state of states) {
    const opts = {
      states: { 'desk-0': state },
      labels: { 'desk-0': state === 'tool' ? 'Bash' : '' },
      walk: {},
    };
    const agentsCtx = makeFakeCtx();
    const frontCtx = makeFakeCtx();
    draw.drawAgents(agentsCtx, layout, TOKENS, 500, opts);
    draw.drawFront(frontCtx, layout, TOKENS, 500, opts);

    if (state === 'offline') {
      assert.strictEqual(
        agentsCtx.records.length,
        0,
        `drawAgents must record zero ctx calls for offline, got ${agentsCtx.records.length}`,
      );
    }

    if (state === 'waiting') {
      const badge = frontCtx.records.find(
        (r) => r.kind === 'call' && r.name === 'fillText' && r.args[0] === 'needs you',
      );
      assert.ok(badge, 'waiting state should draw "needs you" badge');
      assert.strictEqual(badge.state.fillStyle, TOKENS.warn);
    }

    if (state === 'tool') {
      const badge = frontCtx.records.find(
        (r) => r.kind === 'call' && r.name === 'fillText' && r.args[0] === 'Bash',
      );
      assert.ok(badge, 'tool state should draw caller tool label badge');
      assert.strictEqual(badge.state.fillStyle, TOKENS.accent);
    }

    snapshots.set(state, JSON.stringify([...agentsCtx.records, ...frontCtx.records]));
  }

  for (let i = 0; i < states.length; i += 1) {
    for (let j = i + 1; j < states.length; j += 1) {
      assert.notStrictEqual(
        snapshots.get(states[i]),
        snapshots.get(states[j]),
        `visuals for ${states[i]} and ${states[j]} must differ`,
      );
    }
  }

  // Working animation responds to time.
  const t0 = makeFakeCtx();
  const t1 = makeFakeCtx();
  const workingOpts = { states: { 'desk-0': 'working' } };
  draw.drawAgents(t0, layout, TOKENS, 0, workingOpts);
  draw.drawAgents(t1, layout, TOKENS, 250, workingOpts);
  assert.notStrictEqual(JSON.stringify(t0.records), JSON.stringify(t1.records));
}

function test_monitor_colours_from_tokens() {
  const layout = buildLayout(1);

  const hasColour = (records, colour) =>
    records.some(
      (r) =>
        r.kind === 'set' &&
        (r.name === 'fillStyle' || r.name === 'strokeStyle') &&
        r.value === colour,
    );

  // working -> tokens.ok
  const workCtx = makeFakeCtx();
  draw.drawFront(workCtx, layout, TOKENS, 100, { states: { 'desk-0': 'working' } });
  assert.ok(hasColour(workCtx.records, TOKENS.ok), 'working monitor must use tokens.ok');

  // tool -> tokens.accent (checked with chromatic: false too so it comes from the monitor/badge)
  const toolCtx = makeFakeCtx();
  draw.drawFront(toolCtx, layout, TOKENS, 100, {
    states: { 'desk-0': 'tool' },
    labels: { 'desk-0': 'Grep' },
    chromatic: false,
  });
  assert.ok(hasColour(toolCtx.records, TOKENS.accent), 'tool monitor must use tokens.accent');

  // waiting & idle -> dim screensaver using globalAlpha < 1
  for (const state of ['waiting', 'idle']) {
    const dimCtx = makeFakeCtx();
    draw.drawFront(dimCtx, layout, TOKENS, 100, {
      states: { 'desk-0': state },
      chromatic: false,
    });
    const dimFill = dimCtx.records.some(
      (r) => r.kind === 'call' && (r.name === 'fill' || r.name === 'fillRect') && r.state.globalAlpha < 1,
    );
    assert.ok(dimFill, `${state} monitor should draw dim screensaver with globalAlpha < 1`);
  }

  // offline -> no fill with ok, accent, or warn at globalAlpha 1
  const brightSet = new Set([TOKENS.ok, TOKENS.accent, TOKENS.warn]);
  for (const chromatic of [true, false]) {
    const offCtx = makeFakeCtx();
    draw.drawFront(offCtx, layout, TOKENS, 100, {
      states: { 'desk-0': 'offline' },
      chromatic,
    });
    for (const r of offCtx.records) {
      if (r.kind === 'call' && (r.name === 'fill' || r.name === 'fillRect')) {
        assert.ok(
          !(brightSet.has(r.state.fillStyle) && r.state.globalAlpha === 1),
          `offline drawFront must not fill with bright token ${r.state.fillStyle} at alpha 1`,
        );
      }
    }
  }

  // Across all four functions and all states, every fillStyle/strokeStyle is from TOKENS.
  const allStates = ['working', 'tool', 'waiting', 'idle', 'offline', 'gone'];
  const layers = [draw.drawFloor, draw.drawDesksBack, draw.drawAgents, draw.drawFront];
  for (const state of allStates) {
    const opts = {
      states: { 'desk-0': state },
      labels: { 'desk-0': state === 'tool' ? 'Edit' : '' },
      walk: state === 'gone' ? { 'desk-0': 0.4 } : {},
    };
    for (const fn of layers) {
      const ctx = makeFakeCtx();
      fn(ctx, layout, TOKENS, 300, opts);
      for (const r of ctx.records) {
        if (r.kind === 'set' && (r.name === 'fillStyle' || r.name === 'strokeStyle')) {
          assert.ok(
            ALLOWED_COLOURS.has(r.value),
            `${fn.name} (${state}) set ${r.name} to non-token colour ${String(r.value)}`,
          );
        }
      }
    }
  }
}

function test_chromatic_optional() {
  const layout = buildLayout(1);

  // chromatic = false -> never sets 'lighter'
  const offCtx = makeFakeCtx();
  draw.drawFront(offCtx, layout, TOKENS, 100, {
    states: { 'desk-0': 'working' },
    chromatic: false,
  });
  const lighterWhenOff = offCtx.records.some(
    (r) => r.kind === 'set' && r.name === 'globalCompositeOperation' && r.value === 'lighter',
  );
  assert.strictEqual(lighterWhenOff, false, 'chromatic=false must not set lighter composite');

  // chromatic = true (and default omitted) -> sets 'lighter' then restores before returning
  for (const opts of [
    { states: { 'desk-0': 'working' }, chromatic: true },
    { states: { 'desk-0': 'working' } },
  ]) {
    const onCtx = makeFakeCtx();
    const initialComposite = onCtx.globalCompositeOperation;
    draw.drawFront(onCtx, layout, TOKENS, 100, opts);

    const lighterIdx = onCtx.records.findIndex(
      (r) => r.kind === 'set' && r.name === 'globalCompositeOperation' && r.value === 'lighter',
    );
    assert.ok(lighterIdx >= 0, 'chromatic=true must set globalCompositeOperation to lighter');

    const restoredAfter = onCtx.records
      .slice(lighterIdx + 1)
      .some(
        (r) =>
          (r.kind === 'call' && r.name === 'restore') ||
          (r.kind === 'set' &&
            r.name === 'globalCompositeOperation' &&
            r.value === initialComposite),
      );
    assert.ok(restoredAfter, 'chromatic=true must restore composite operation before returning');
    assert.strictEqual(onCtx.globalCompositeOperation, initialComposite);

    const critStroke = onCtx.records
      .slice(lighterIdx + 1)
      .some((r) => r.kind === 'set' && r.name === 'strokeStyle' && r.value === TOKENS.crit);
    const accentStroke = onCtx.records
      .slice(lighterIdx + 1)
      .some((r) => r.kind === 'set' && r.name === 'strokeStyle' && r.value === TOKENS.accent);
    assert.ok(critStroke && accentStroke, 'chromatic pass must stroke in tokens.crit and tokens.accent');
  }
}

try {
  for (const test of [
    test_layers_draw_without_dom,
    test_state_visuals_differ,
    test_monitor_colours_from_tokens,
    test_chromatic_optional,
  ]) {
    test();
    console.log(`ok ${test.name}`);
  }
} catch (err) {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
}

test('front layer draws a name plate per desk, none for a gone session', () => {
  const map = { alpha: 0, 'app-expanded-sim-platform': 1, ghost: 2 };
  const layout = deskLayout(map, gridDims(3), VIEWPORT);
  const ctx = makeFakeCtx();
  draw.drawFront(ctx, layout, TOKENS, 100, {
    states: { alpha: 'idle', 'app-expanded-sim-platform': 'offline', ghost: 'gone' },
  });
  const texts = ctx.records.filter((r) => r.name === 'fillText').map((r) => r.args[0]);
  assert.deepStrictEqual(texts.sort(), ['alpha', 'app-expanded-si…']);
});
