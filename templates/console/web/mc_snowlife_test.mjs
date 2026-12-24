import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const lifeSrc = readFileSync(new URL('./mc_snowlife.js', import.meta.url), 'utf8');

// Purity check on the source text: no DOM, no timers, no ambient randomness.
for (const banned of ['Math.random', 'document', 'window', 'setInterval', 'setTimeout', 'requestAnimationFrame']) {
  assert.ok(!lifeSrc.includes(banned), `mc_snowlife.js must not contain ${banned}`);
}

let life;
try {
  life = await import('./mc_snowlife.js');
} catch {
  // Node versions that do not detect ES module syntax in a bare .js file.
  life = await import('data:text/javascript;base64,' + Buffer.from(lifeSrc).toString('base64'));
}
const { create, step, resize, targetPopulation } = life;

const STEP_MS = 100;
const MINUTES = (m) => Math.round(m * 60000 / STEP_MS);
const ALL_TYPES = ['snowball', 'snowman', 'igloo', 'hockey', 'carols', 'presents', 'decorate', 'sled', 'wander'];

function run(width, seed, steps, onStep) {
  const world = create(width, seed);
  for (let i = 0; i < steps; i++) {
    step(world, STEP_MS);
    if (onStep) onStep(world, i);
  }
  return world;
}

const childCount = (world) => world.actors.filter((a) => a.kind === 'child').length;

function testActorsMoveAndTurnOver() {
  const world = create(600, 11);
  const firstIds = new Set(world.actors.map((a) => a.id));
  const firstX = new Map(world.actors.map((a) => [a.id, a.x]));
  assert.ok(firstIds.size > 0, 'a wide pane starts with actors');
  let moved = false;
  const left = new Set();
  const arrived = new Set();
  for (let i = 0; i < MINUTES(5); i++) {
    step(world, STEP_MS);
    const now = new Set(world.actors.map((a) => a.id));
    for (const a of world.actors) {
      assert.equal(typeof a.id, 'string');
      assert.ok(['child', 'dog', 'elf', 'penguin', 'reindeer'].includes(a.kind), `kind ${a.kind}`);
      assert.ok(a.dir === 1 || a.dir === -1, 'facing direction is 1 or -1');
      assert.ok(Number.isFinite(a.x) && Number.isFinite(a.phase));
      if (firstX.has(a.id) && a.x !== firstX.get(a.id)) moved = true;
      if (!firstIds.has(a.id)) arrived.add(a.id);
    }
    for (const id of firstIds) if (!now.has(id)) left.add(id);
  }
  assert.ok(moved, 'actor x positions change');
  assert.ok(left.size >= 1, 'at least one actor leaves');
  assert.ok(arrived.size >= 1, 'an actor with a new id arrives');
}

function testPartnersChange() {
  const partners = new Map();
  run(600, 7, MINUTES(5), (world) => {
    for (const act of world.activities) {
      for (const a of act.members) {
        for (const b of act.members) {
          if (a === b) continue;
          if (!partners.has(a)) partners.set(a, new Set());
          partners.get(a).add(b);
        }
      }
    }
  });
  const most = Math.max(0, ...[...partners.values()].map((s) => s.size));
  assert.ok(most >= 2, `some actor shares an activity with at least two different partners (max ${most})`);
}

function testHockeyOnlyOnWidePanes() {
  const hockeySteps = (width, seed) => {
    let seen = 0;
    run(width, seed, MINUTES(6), (world) => {
      if (world.activities.some((act) => act.type === 'hockey')) seen += 1;
    });
    return seen;
  };
  assert.ok(hockeySteps(320, 5) > 0, 'hockey occurs at width 320');
  assert.ok(hockeySteps(800, 5) > 0, 'hockey occurs at width 800');
  for (const width of [319, 300, 240, 160]) {
    for (const seed of [1, 2, 3]) {
      assert.equal(hockeySteps(width, seed), 0, `no hockey at width ${width} seed ${seed}`);
    }
  }
  // Shrinking a wide pane below 320 ends any hockey and never starts one again.
  const world = create(800, 5);
  for (let i = 0; i < MINUTES(3); i++) step(world, STEP_MS);
  resize(world, 300);
  for (let i = 0; i < MINUTES(3); i++) {
    step(world, STEP_MS);
    assert.ok(!world.activities.some((act) => act.type === 'hockey'), 'no hockey after shrinking below 320');
  }
}

function testAllActivitiesOccur() {
  const seen = new Set();
  run(900, 3, MINUTES(6), (world) => {
    for (const act of world.activities) {
      seen.add(act.type);
      assert.equal(typeof act.id, 'string');
      assert.ok(Number.isFinite(act.x) && Number.isFinite(act.progress));
      assert.ok(Array.isArray(act.members));
    }
  });
  for (const type of ALL_TYPES) assert.ok(seen.has(type), `activity ${type} occurs on a wide pane`);
  for (const type of seen) assert.ok(ALL_TYPES.includes(type), `unknown activity type ${type}`);
}

function testPopulationBoundsAndDeterminism() {
  assert.equal(targetPopulation(0), 0);
  assert.equal(targetPopulation(159), 0);
  assert.ok(targetPopulation(160) >= 1);
  assert.equal(targetPopulation(700), 4);
  assert.equal(targetPopulation(5000), 4);
  for (const width of [0, 60, 159]) {
    assert.equal(childCount(create(width, 9)), 0);
    run(width, 9, MINUTES(2), (world) => assert.equal(childCount(world), 0, `no children at width ${width}`));
  }
  for (const width of [160, 300, 900, 2400]) {
    run(width, 9, MINUTES(3), (world) => assert.ok(childCount(world) <= 8, `at most 8 children at width ${width}`));
  }
  const target = targetPopulation(900);
  run(900, 21, MINUTES(5), (world) => {
    const n = childCount(world);
    assert.ok(Math.abs(n - target) <= 1, `child count ${n} stays near target ${target}`);
  });

  const scripted = (seed) => {
    const world = create(700, seed);
    for (let i = 0; i < MINUTES(4); i++) {
      if (i === MINUTES(2)) resize(world, 420);
      step(world, STEP_MS);
      assert.ok(childCount(world) <= 8);
    }
    return world;
  };
  const a = scripted(42);
  const b = scripted(42);
  const c = scripted(43);
  assert.deepStrictEqual(a, b, 'same width, seed and steps give an identical world');
  assert.notDeepStrictEqual(a, c, 'a different seed gives a different world');
  assert.notDeepStrictEqual(create(700, 42).scenery, create(700, 43).scenery, 'scenery placement differs by seed');
  assert.equal(a.width, 420);
  assert.equal(a.groundY, 44);
  assert.equal(a.height, 48);
  assert.ok(a.elapsed > 0);
  const tree = a.scenery.find((s) => s.type === 'tree');
  assert.ok(tree && tree.h <= 48, 'the decorated tree fits the 48px height');
  for (const s of a.scenery) if (s.type !== 'tree' && s.h) assert.ok(s.h < tree.h, 'the tree is the tallest thing');
}

function testLivelySceneWithinFiveMinutes() {
  const observe = (seed) => {
    let largestChoir = 0;
    const world = run(600, seed, MINUTES(5), (scene) => {
      for (const act of scene.activities) {
        if (act.type !== 'carols') continue;
        const singing = scene.actors.filter((a) => a.activityId === act.id && a.pose === 'sing');
        largestChoir = Math.max(largestChoir, singing.length);
      }
    });
    return { ...world.reactions, largestChoir, elapsed: world.elapsed };
  };
  for (const seed of [3, 11, 21]) {
    const result = observe(seed);
    assert.equal(result.elapsed, 300000, `seed ${seed} played for five simulated minutes`);
    assert.ok(result.cheers > 0, `seed ${seed} had a cheer`);
    assert.ok(result.dodges > 0 || result.throwBacks > 0, `seed ${seed} had a dodge or throw-back`);
    assert.ok(result.chases > 0, `seed ${seed} had a chase`);
    assert.ok(result.clappingOnlookers > 0, `seed ${seed} had a clapping onlooker`);
    assert.ok(result.carolGroups > 0 && result.largestChoir >= 3, `seed ${seed} had a group of at least three singers`);
    assert.deepEqual(observe(seed), result, `seed ${seed} repeated the same reactions`);
  }
}

const tests = [
  testActorsMoveAndTurnOver,
  testPartnersChange,
  testHockeyOnlyOnWidePanes,
  testAllActivitiesOccur,
  testPopulationBoundsAndDeterminism,
  testLivelySceneWithinFiveMinutes,
];
let failed = 0;
for (const test of tests) {
  try {
    test();
    console.log(`ok ${test.name}`);
  } catch (err) {
    failed += 1;
    console.error(`FAIL ${test.name}: ${err && err.stack ? err.stack : err}`);
  }
}
if (failed) process.exit(1);
console.log('mc_snowlife: all tests passed');
