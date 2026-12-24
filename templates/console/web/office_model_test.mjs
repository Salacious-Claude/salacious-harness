// Run with: node office/web/office_model_test.mjs
import assert from 'node:assert';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

// A data: URL makes the .js file load as an ES module without a package.json.
const source = readFileSync(fileURLToPath(new URL('./office_model.js', import.meta.url)), 'utf8');
assert.doesNotMatch(source, /document|window|requestAnimationFrame|setInterval/);
const model = await import(
  `data:text/javascript;base64,${Buffer.from(source, 'utf8').toString('base64')}`
);

const NOW = 1000;

function makeRow(status, extra = {}) {
  return {
    session: 'sess-1',
    name: 'alpha',
    path: '/tmp/alpha',
    attention: '',
    parked: false,
    archived: false,
    route_run: null,
    harness: true,
    status: status && {
      busy: 'idle',
      tool: null,
      time: 990,
      stale: false,
      model: 'opus',
      tokens: 50000,
      zone: 'green',
      session_id: 'id-1',
      ...status,
    },
    ...extra,
  };
}

function test_derive_state() {
  const check = (row, state, label) => {
    assert.strictEqual(model.deriveState(row, NOW), state);
    assert.strictEqual(model.stateLabel(row, NOW), label);
  };
  check(makeRow({ busy: 'busy' }), 'working', 'working');
  check(makeRow({ busy: 'busy', tool: 'mcp__plugin_context-mode_context-mode__ctx_execute' }), 'tool', 'ctx_execute');
  check(makeRow({ busy: 'busy', tool: 'mcp__x__a_very_long_tool_name' }), 'tool', 'a_very_long_t…');
  check(makeRow({ busy: 'busy', tool: '' }), 'working', 'working');
  check(makeRow({ busy: 'compacting' }), 'working', 'compacting');
  for (const tool of ['Grep', 'Glob', 'WebSearch', 'WebFetch']) {
    check(makeRow({ busy: 'busy', tool }), 'tool', 'searching');
  }
  check(makeRow({ busy: 'busy', tool: 'Bash' }), 'tool', 'Bash');
  check(makeRow({ busy: 'busy', tool: 'Bash' }, { attention: 'question' }), 'waiting', 'needs you');
  check(makeRow({}), 'idle', 'idle');
  check(makeRow({ tool: 'Bash' }), 'idle', 'idle');
  check(makeRow(null), 'offline', 'offline');
  check(makeRow({ busy: 'busy', stale: true }), 'offline', 'offline');
  check(makeRow({ busy: 'busy' }, { parked: true }), 'offline', 'offline');
  check(makeRow({ busy: 'busy' }, { archived: true, attention: 'question' }), 'offline', 'offline');
  check(null, 'gone', 'gone');
  check(undefined, 'gone', 'gone');

  assert.strictEqual(model.deskKey(makeRow({})), 'alpha');
  assert.strictEqual(model.deskKey(makeRow({}, { name: '' })), 'sess-1');

  assert.strictEqual(model.CONTEXT_WINDOW_TOKENS, 200000);
  assert.deepStrictEqual(model.tooltipModel(makeRow({ busy: 'busy', tool: 'Grep' }), NOW), {
    key: 'alpha',
    name: 'alpha',
    state: 'tool',
    label: 'searching',
    model: 'opus',
    tool: 'Grep',
    contextPercent: 25,
    age: 10,
  });
  assert.deepStrictEqual(model.tooltipModel(makeRow(null), NOW), {
    key: 'alpha',
    name: 'alpha',
    state: 'offline',
    label: 'offline',
    model: null,
    tool: null,
    contextPercent: null,
    age: null,
  });
  assert.strictEqual(model.tooltipModel(makeRow({ tokens: 900000 }), NOW).contextPercent, 100);
  assert.strictEqual(model.tooltipModel(makeRow({ tokens: 0 }), NOW).contextPercent, 0);
}

function test_assign_desks_stable() {
  const first = Object.freeze(model.assignDesks(null, ['a', 'b', 'c']));
  assert.deepStrictEqual(first, { a: 0, b: 1, c: 2 });

  const added = Object.freeze(model.assignDesks(first, ['d', 'c', 'b', 'a']));
  assert.deepStrictEqual(added, { a: 0, b: 1, c: 2, d: 3 });
  assert.deepStrictEqual(first, { a: 0, b: 1, c: 2 });
  assert.notStrictEqual(added, first);

  // The desk of the absent "b" stays reserved, also when a new key arrives.
  const removed = Object.freeze(model.assignDesks(added, ['a', 'c', 'e']));
  assert.deepStrictEqual(removed, { a: 0, b: 1, c: 2, d: 3, e: 4 });
  assert.deepStrictEqual(model.assignDesks(removed, ['b', 'a']), removed);

  // New keys fill the lowest gaps in the order given.
  const gaps = { a: 0, c: 2 };
  assert.deepStrictEqual(model.assignDesks(gaps, ['y', 'x', 'c']), { a: 0, c: 2, y: 1, x: 3 });
  assert.deepStrictEqual(gaps, { a: 0, c: 2 });
  assert.strictEqual(model.assignDesks({}, ['constructor']).constructor, 0);
}

function test_grid_dims_and_layout() {
  assert.deepStrictEqual(model.gridDims(1), { cols: 2, rows: 2 });
  assert.deepStrictEqual(model.gridDims(7), { cols: 3, rows: 3 });
  assert.deepStrictEqual(model.gridDims(50), { cols: 6, rows: 9 });
  assert.deepStrictEqual(model.isoProject(3, 1, 10), { x: 20, y: 20 });

  const checkLayout = (map, dims, viewport) => {
    const layout = model.deskLayout(map, dims, viewport);
    assert.strictEqual(layout.length, Object.keys(map).length);
    assert.strictEqual(new Set(layout.map((d) => `${d.x},${d.y}`)).size, layout.length);
    layout.forEach((desk, i) => {
      assert.strictEqual(desk.index, map[desk.key]);
      assert.strictEqual(desk.col, desk.index % dims.cols);
      assert.strictEqual(desk.row, Math.floor(desk.index / dims.cols));
      assert.ok(desk.x >= 0 && desk.x <= viewport.width, `x of ${desk.key}`);
      assert.ok(desk.y >= 0 && desk.y <= viewport.height, `y of ${desk.key}`);
      assert.ok(desk.w > 0 && desk.h > 0);
      if (i > 0) assert.ok(layout[i - 1].col + layout[i - 1].row <= desk.col + desk.row);
    });
    return layout;
  };

  const viewports = [{ width: 1280, height: 720 }, { width: 390, height: 844 }];
  for (let n = 1; n <= 30; n += 1) {
    const dims = model.gridDims(n);
    assert.ok(dims.cols >= 2 && dims.cols <= 6, `cols for n = ${n}`);
    assert.ok(dims.rows * dims.cols >= Math.max(n, 4), `capacity for n = ${n}`);
    const map = model.assignDesks(null, Array.from({ length: n }, (_, i) => `desk-${i}`));
    for (const viewport of viewports) checkLayout(map, dims, viewport);
  }

  // A full grid is centred in the viewport.
  const full = model.assignDesks(null, ['a', 'b', 'c', 'd']);
  const layout = checkLayout(full, model.gridDims(4), viewports[0]);
  const middle = (axis) => {
    const values = layout.map((desk) => desk[axis]);
    return (Math.min(...values) + Math.max(...values)) / 2;
  };
  assert.ok(Math.abs(middle('x') - 640) < 1e-6);
  assert.ok(Math.abs(middle('y') - 360) < 1e-6);

  // Reserved desks can leave an index beyond the rows of dims.
  checkLayout({ a: 0, late: 11 }, model.gridDims(2), viewports[0]);

  assert.strictEqual(model.MAX_PARALLAX_PX, 6);
  assert.deepStrictEqual(model.layerOffset(null, viewports[0], 1), { x: 0, y: 0 });
  assert.deepStrictEqual(model.layerOffset({ x: 1280, y: 0 }, viewports[0], 0.5), { x: 3, y: -3 });
  assert.deepStrictEqual(model.layerOffset({ x: 640, y: 360 }, viewports[0], 1), { x: 0, y: 0 });
}

function test_frame_gate_30fps() {
  const countPassed = (hz, stamp) => {
    let last = stamp(0);
    let passed = 0;
    for (let i = 1; i <= hz; i += 1) {
      const nowMs = stamp((i * 1000) / hz);
      if (model.frameGate(last, nowMs)) {
        last = nowMs;
        passed += 1;
      }
    }
    return passed;
  };
  const exact = (ms) => ms;
  const rounded = (ms) => Math.round((ms + 12345.67) * 10) / 10;
  for (const stamp of [exact, rounded]) {
    assert.strictEqual(countPassed(60, stamp), 30);
    const fast = countPassed(144, stamp);
    assert.ok(fast > 0 && fast <= 30, `144 Hz passed ${fast} frames`);
  }
  assert.strictEqual(model.frameGate(0, 1000 / 60), false);
  assert.strictEqual(model.frameGate(0, 1000 / 60, 60), true);
}

function test_transitions_and_hit() {
  const busy = model.deriveState(makeRow({ busy: 'busy' }), NOW);
  const offline = model.deriveState(makeRow(null), NOW);
  const prev = Object.freeze({ alpha: busy });
  assert.deepStrictEqual(model.stepTransitions(prev, { alpha: offline }, 5000), {
    states: { alpha: 'offline' },
    walkouts: [
      { key: 'alpha', from: 'working', to: 'offline', start: 5000, duration: model.WALK_OUT_MS },
    ],
  });
  assert.deepStrictEqual(model.stepTransitions(null, { alpha: offline }, 5000), {
    states: { alpha: 'offline' },
    walkouts: [],
  });

  // An absent key becomes 'gone' and walks out once, from any live state.
  for (const from of ['working', 'tool', 'waiting', 'idle']) {
    const next = Object.freeze({});
    const step = model.stepTransitions({ beta: from }, next, 7);
    assert.deepStrictEqual(step.states, { beta: 'gone' });
    assert.deepStrictEqual(step.walkouts, [
      { key: 'beta', from, to: 'gone', start: 7, duration: model.WALK_OUT_MS },
    ]);
    assert.deepStrictEqual(model.stepTransitions(step.states, next, 8).walkouts, []);
  }
  assert.deepStrictEqual(model.stepTransitions({ a: 'offline' }, {}, 7).walkouts, []);
  assert.deepStrictEqual(model.stepTransitions({ a: 'idle' }, { a: 'working' }, 7).walkouts, []);

  assert.strictEqual(model.walkPose(0).progress, 0);
  assert.strictEqual(model.walkPose(1).progress, 1);
  assert.deepStrictEqual(model.walkPose(-1), model.walkPose(0));
  assert.deepStrictEqual(model.walkPose(2), model.walkPose(1));
  assert.deepStrictEqual(Object.keys(model.walkPose(0.5)), ['progress', 'bob', 'legPhase', 'alpha']);

  const map = model.assignDesks(null, ['a', 'b', 'c', 'd', 'e', 'f', 'g']);
  const layout = model.deskLayout(map, model.gridDims(7), { width: 1280, height: 720 });
  for (const desk of layout) {
    assert.strictEqual(model.hitTest(desk.x, desk.y, layout), desk.key);
  }
  assert.strictEqual(model.hitTest(0, 0, layout), null);
  assert.strictEqual(model.hitTest(640, 360, []), null);
  const stacked = [
    { key: 'back', x: 10, y: 10, w: 10, h: 10 },
    { key: 'front', x: 12, y: 12, w: 10, h: 10 },
  ];
  assert.strictEqual(model.hitTest(11, 11, stacked), 'front');
  assert.strictEqual(model.hitTest(5, 5, stacked), 'back');
}

for (const test of [
  test_derive_state,
  test_assign_desks_stable,
  test_grid_dims_and_layout,
  test_frame_gate_30fps,
  test_transitions_and_hit,
]) {
  test();
  console.log(`ok ${test.name}`);
}
