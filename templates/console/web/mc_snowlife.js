// mc_snowlife.js: pure simulation of a living Christmas village.
// No DOM, no timers, no ambient randomness: every random choice comes from a
// seeded generator stored in the world (world.rng) and derived from the seed.
//
// World data for a renderer (all plain data):
//   width, elapsed (ms), height (48), groundY (44), target (child target)
//   scenery    back-to-front list of { id, type, x, ... }
//   actors     { id, kind, x, y, dir, pose, phase, look, activityId, carrying }
//   activities { id, type, x, members, progress, state, ... }
//   props      snowballs and notes: { id, type, x, y, ... }
//   reactions  counts of visible interactions within this world

export const HEIGHT = 48;
export const GROUND_Y = 44;
export const MAX_CHILDREN = 4;
export const HOCKEY_MIN_WIDTH = 320;
export const ACTIVITY_TYPES = [
  'snowball', 'snowman', 'igloo', 'hockey', 'carols', 'presents', 'decorate', 'sled', 'wander',
];

const CAP = { snowball: 4, snowman: 3, igloo: 3, hockey: 4, carols: 5, presents: 3, decorate: 3, sled: 3, wander: 3 };
const SINGLE = { hockey: true, sled: true, decorate: true, presents: true, igloo: true };
const BUILD_MS = { snowman: 22000, igloo: 38000, decorate: 26000 };
const CAROL_MS = 16000;
const BULBS = ['#ff4d4d', '#ffd24d', '#4dd2ff', '#7dff7a', '#ff8ad8'];
const COATS = ['#c0392b', '#2e86c1', '#27ae60', '#8e44ad', '#d68910', '#16a085', '#d35400', '#5d6d7e'];
const HATS = ['#e74c3c', '#f1c40f', '#3498db', '#2ecc71', '#9b59b6', '#ecf0f1', '#e67e22'];
const SCARVES = ['#f39c12', '#ecf0f1', '#e74c3c', '#1abc9c', '#f5b7b1', '#85c1e9'];
const SKINS = ['#f5d0b0', '#e8b98f', '#c68c5e', '#8d5a3b', '#5c3a21'];
const FURS = ['#8b5a2b', '#d9c8a9', '#4a4a4a', '#f4f4f4'];

function hashSeed(seed) {
  const s = String(seed);
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

// mulberry32 over a plain { s } state object, so the state lives in the world.
function next(r) {
  r.s = (r.s + 0x6D2B79F5) >>> 0;
  let t = r.s;
  t = Math.imul(t ^ (t >>> 15), t | 1);
  t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
  return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
}
const range = (r, a, b) => a + (b - a) * next(r);
const pick = (r, list) => list[Math.floor(next(r) * list.length)];
const clamp = (v, a, b) => (v < a ? a : v > b ? b : v);
const r1 = (v) => Math.round(v * 10) / 10;

export function targetPopulation(width) {
  const w = Number(width) || 0;
  if (w < 160) return 0;
  return Math.max(1, Math.min(MAX_CHILDREN, Math.round(w / 140)));
}

// Scenery is a function of (seed, width) only, so a resize keeps the village
// recognisable: anchors sit at seeded fractions of the width and the repeated
// pieces (hills, pines, lamps, canes) sit at seeded absolute positions.
function buildScenery(world) {
  const w = world.width;
  const base = (hashSeed(world.seed) ^ 0x51ed270b) >>> 0;
  const main = { s: base };
  const sub = (k, i) => ({ s: (base ^ Math.imul(k * 977 + i + 1, 0x9E3779B1)) >>> 0 });
  const flip = next(main) < 0.5;
  const jit = [0, 1, 2, 3, 4].map(() => range(main, -0.03, 0.03));
  const at = (f, j) => w * (flip ? 1 - (f + jit[j]) : f + jit[j]);
  const list = [];
  const lay = { treeX: null, pondX: null, pondW: 0, netX: null, slopeX: null, slopeEnd: null, slopeH: 0, cabins: [] };
  const add = (type, x, extra) => {
    const item = Object.assign({ id: 's' + list.length, type, x: r1(x) }, extra);
    list.push(item);
    return item;
  };

  if (w >= 80) lay.treeX = r1(at(0.42, 0));
  if (w >= 120) lay.cabins.push(r1(at(0.16, 1)));
  if (w >= 520) lay.cabins.push(r1(at(0.84, 2)));
  if (w >= HOCKEY_MIN_WIDTH) {
    lay.pondW = r1(Math.min(110, w * 0.26));
    lay.pondX = r1(at(0.68, 3));
    lay.netX = r1(lay.pondX + (flip ? -1 : 1) * (lay.pondW / 2 - 4));
  }
  if (w >= 200) {
    const len = Math.min(46, w * 0.12);
    lay.slopeX = r1(flip ? 0.03 * w : 0.97 * w);
    lay.slopeEnd = r1(lay.slopeX + (flip ? len : -len));
    lay.slopeH = 14;
  }
  const inPond = (x, pad) => lay.pondX !== null && Math.abs(x - lay.pondX) < lay.pondW / 2 + pad;

  for (let i = 0; i * 90 < w + 60; i++) {
    const r = sub(1, i);
    add('hill', i * 90 + range(r, -20, 20), { w: r1(range(r, 80, 140)), h: r1(range(r, 10, 22)), snow: true });
  }
  if (lay.slopeX !== null) add('slope', lay.slopeX, { x2: lay.slopeEnd, h: lay.slopeH, snow: true });
  for (let i = 0; i * 60 < w; i++) {
    const r = sub(2, i);
    const x = i * 60 + range(r, 0, 36);
    const h = r1(range(r, 14, 24));
    if (x > w || inPond(x, 6) || (lay.treeX !== null && Math.abs(x - lay.treeX) < 18)) continue;
    add('pine', x, { h, w: r1(h * 0.55), snow: true });
  }
  lay.cabins.forEach((cx, i) => {
    const r = sub(3, i);
    const cw = r1(range(r, 22, 28));
    const ch = r1(range(r, 11, 14));
    const top = GROUND_Y - ch;
    add('cabin', cx, {
      w: cw, h: ch, roofH: 8, wall: pick(r, ['#7b4a2d', '#8c5a3c', '#6e3f2a']),
      door: r1(range(r, -3, 3)),
      panes: [-1, 1].map((side) => ({ dx: r1(side * cw * 0.28), dy: -r1(ch * 0.55), glow: '#ffd27a', phase: r1(range(r, 0, 6)) })),
    });
    add('smoke', cx + cw * 0.25, { y: top - 9, phase: r1(range(r, 0, 6)) });
    const bulbs = [];
    for (let b = 0; b < 6; b++) {
      bulbs.push({ x: r1(cx - cw / 2 + (b + 0.5) * cw / 6), y: r1(top + 1 + (b % 2)), color: pick(r, BULBS), phase: r1(range(r, 0, 6)) });
    }
    add('lights', cx, { y: top, bulbs });
    add('wreath', cx + range(r, -3, 3), { y: r1(top + 3) });
  });
  for (let i = 0; 75 + i * 150 < w && w >= 100; i++) {
    const r = sub(4, i);
    const x = 75 + i * 150 + range(r, -25, 25);
    if (x > w - 6 || inPond(x, 4)) continue;
    add('lamp', x, { h: 20, glow: '#ffe9a8', phase: r1(range(r, 0, 6)) });
  }
  if (lay.treeX !== null) {
    const r = sub(5, 0);
    const h = r1(range(r, 36, 39));
    const lights = [];
    for (let b = 0; b < 12; b++) {
      const up = (b + 0.5) / 12;
      lights.push({ dx: r1(range(r, -1, 1) * 10 * (1 - up)), dy: -r1(3 + up * (h - 8)), color: pick(r, BULBS), phase: r1(range(r, 0, 6)) });
    }
    add('tree', lay.treeX, { h, w: 22, lights, star: { y: r1(GROUND_Y - h - 2), color: '#ffe066', phase: r1(range(r, 0, 6)) } });
    const count = 3 + Math.floor(next(r) * 3);
    for (let p = 0; p < count; p++) {
      add('present', lay.treeX + (p - (count - 1) / 2) * 6 + range(r, -1.5, 1.5), {
        w: r1(range(r, 3.5, 5.5)), h: r1(range(r, 3, 5)), color: pick(r, COATS), ribbon: pick(r, SCARVES),
      });
    }
  }
  if (lay.pondX !== null) {
    add('pond', lay.pondX, { w: lay.pondW });
    add('net', lay.netX, { dir: lay.netX > lay.pondX ? 1 : -1, h: 6 });
  }
  for (let i = 0; 40 + i * 110 < w; i++) {
    const r = sub(6, i);
    const x = 40 + i * 110 + range(r, -20, 20);
    if (x > w - 4 || inPond(x, 4)) continue;
    add('cane', x, { h: 9 });
  }
  world.scenery = list;
  world.layout = lay;
}

// ---- actors -------------------------------------------------------------

function makeLook(world, kind) {
  const r = world.rng;
  if (kind === 'child') {
    return { coat: pick(r, COATS), hat: pick(r, HATS), scarf: pick(r, SCARVES), skin: pick(r, SKINS), santaHat: next(r) < 0.25 };
  }
  if (kind === 'elf') {
    return { coat: '#2e8b57', hat: '#c0392b', scarf: '#f1c40f', skin: pick(r, SKINS), santaHat: false };
  }
  if (kind === 'dog') {
    return { coat: pick(r, FURS), hat: null, scarf: pick(r, SCARVES), skin: null, santaHat: next(r) < 0.3 };
  }
  if (kind === 'penguin') {
    return { coat: '#1c2833', hat: null, scarf: pick(r, SCARVES), skin: '#f4f4f4', santaHat: next(r) < 0.4 };
  }
  return { coat: '#8b5a2b', hat: null, scarf: pick(r, SCARVES), skin: '#c0392b', santaHat: false };
}

function addActor(world, kind, x, dir) {
  const r = world.rng;
  const actor = {
    id: kind + '-' + world.nextId++,
    kind, x, y: GROUND_Y, dir, pose: 'walk', phase: 0,
    look: makeLook(world, kind),
    activityId: null,
    state: 'seek', sub: '', speed: range(r, 16, 24), timer: 0, cool: 0,
    flash: '', poseT: 0, off: 0, goal: x, carrying: false,
    stints: 0, maxStints: 2 + Math.floor(next(r) * 3),
    lastType: null, lastActivity: null, targetId: null,
    reaction: null, watch: null, watchedId: null,
  };
  world.actors.push(actor);
  return actor;
}

const getActor = (world, id) => world.actors.find((a) => a.id === id) || null;
const getActivity = (world, id) => world.activities.find((c) => c.id === id) || null;

function flash(actor, pose, ms) {
  actor.flash = pose;
  actor.poseT = ms;
  actor.pose = pose;
}

function face(actor, other) {
  if (actor.x !== other.x) actor.dir = other.x > actor.x ? 1 : -1;
}

// Moves the actor toward gx; returns true once it stands on gx.
function walk(actor, gx, speed, dt) {
  const d = gx - actor.x;
  const px = speed * dt / 1000;
  if (Math.abs(d) <= px) {
    actor.x = gx;
    return true;
  }
  actor.dir = d > 0 ? 1 : -1;
  actor.x += actor.dir * px;
  actor.phase += px * 0.4;
  actor.pose = 'walk';
  return false;
}

const edgeX = (world, dir) => (dir > 0 ? world.width + 14 : -14);

function slopeY(world, x) {
  const lay = world.layout;
  if (lay.slopeX === null) return GROUND_Y;
  const t = clamp((x - lay.slopeEnd) / (lay.slopeX - lay.slopeEnd), 0, 1);
  return r1(GROUND_Y - lay.slopeH * t);
}

// ---- activities ---------------------------------------------------------

function allowed(world, type) {
  const lay = world.layout;
  if (world.target < 1) return false;
  if (type === 'hockey') return world.width >= HOCKEY_MIN_WIDTH && lay.pondX !== null;
  if (type === 'sled') return lay.slopeX !== null;
  if (type === 'presents' || type === 'decorate') return lay.treeX !== null;
  return true;
}

function freeSpot(world, x) {
  const lay = world.layout;
  const w = world.width;
  let v = clamp(x, 14, w - 14);
  if (lay.pondX !== null && Math.abs(v - lay.pondX) < lay.pondW / 2 + 10) {
    v = lay.pondX + (v < lay.pondX ? -1 : 1) * (lay.pondW / 2 + 12);
  }
  if (lay.treeX !== null && Math.abs(v - lay.treeX) < 14) v = lay.treeX + (v < lay.treeX ? -18 : 18);
  if (lay.slopeX !== null) {
    const lo = Math.min(lay.slopeX, lay.slopeEnd);
    const hi = Math.max(lay.slopeX, lay.slopeEnd);
    if (v > lo - 4 && v < hi + 4) v = lay.slopeX < lay.slopeEnd ? hi + 8 : lo - 8;
  }
  return r1(clamp(v, 14, w - 14));
}

// Puts an activity on its scenery anchor (pond, slope, tree) for this width.
function anchor(world, act) {
  const lay = world.layout;
  const w = world.width;
  if (act.type === 'hockey') {
    act.x = lay.pondX;
    act.w = lay.pondW;
    act.netX = lay.netX;
    act.puck.x = clamp(act.puck.x, act.x - act.w / 2 + 2, act.x + act.w / 2 - 2);
  } else if (act.type === 'sled') {
    act.x = lay.slopeX;
    act.x2 = lay.slopeEnd;
  } else if (act.type === 'presents' || act.type === 'decorate') {
    act.x = lay.treeX;
    if (act.type === 'presents') {
      const side = act.srcX !== null && act.srcX < act.x ? -1 : 1;
      let src = lay.treeX + side * 80;
      for (const cx of lay.cabins) if (Math.abs(cx - lay.treeX) < Math.abs(src - lay.treeX) + 60) src = cx;
      act.srcX = r1(clamp(src, 8, w - 8));
    }
  } else if (act.type === 'carols') {
    act.x = r1(clamp(act.x, 34, w - 34));
  } else {
    act.x = r1(clamp(act.x, 14, Math.max(14, w - 14)));
  }
}

function makeActivity(world, type, nearX) {
  const r = world.rng;
  const lay = world.layout;
  const act = {
    id: 'act-' + world.nextId++,
    type, x: nearX, members: [], progress: 0, state: 'active', age: 0, timer: 0, cool: 0,
    w: 0, x2: null, srcX: null, netX: null, puck: null, shot: false, score: 0, goalT: 0,
  };
  if (type === 'hockey') act.puck = { x: lay.pondX, y: GROUND_Y - 1, vx: 0 };
  else if (type === 'presents') act.srcX = next(r) < 0.5 ? -1e9 : 1e9;
  else if (type === 'carols') act.x = freeSpot(world, nearX);
  else if (type !== 'sled' && type !== 'decorate') act.x = freeSpot(world, nearX + range(r, -70, 70));
  anchor(world, act);
  world.started[type] += 1;
  world.activities.push(act);
  return act;
}

function slotOffset(world, act) {
  const r = world.rng;
  const n = act.members.length;
  const side = n % 2 ? 1 : -1;
  switch (act.type) {
    case 'snowball': return side * range(r, 16, 26);
    case 'snowman': return side * range(r, 7, 10);
    case 'igloo': return side * range(r, 12, 16);
    case 'hockey': return range(r, -0.3, 0.3) * act.w;
    case 'carols': return [0, -17, 17][n];
    case 'presents': return side * range(r, 8, 16);
    case 'decorate': return side * range(r, 7, 13);
    case 'sled': return 0;
    default: return range(r, -15, 15);
  }
}

function join(world, actor, act) {
  actor.off = r1(slotOffset(world, act));
  act.members.push(actor.id);
  if (act.state === 'done') act.state = 'active';
  actor.activityId = act.id;
  actor.state = 'goto';
  actor.sub = '';
  actor.cool = range(world.rng, 500, 2000);
  actor.reaction = null;
}

// Drops the actor out of its activity without counting a finished stint.
function release(world, actor) {
  const act = getActivity(world, actor.activityId);
  if (act) {
    act.members = act.members.filter((id) => id !== actor.id);
    actor.lastActivity = act.id;
    actor.lastType = act.type;
  }
  actor.activityId = null;
  actor.state = 'seek';
  actor.sub = '';
  actor.carrying = false;
  actor.y = GROUND_Y;
  actor.pose = 'idle';
  actor.reaction = null;
  if (actor.carolRoute) {
    Object.assign(actor, actor.carolRoute);
    actor.carolRoute = null;
  }
}

function leaveActivity(world, actor) {
  release(world, actor);
  actor.stints += 1;
}

// Sends the actor off the nearer edge (sometimes the far one).
function leave(world, actor) {
  if (actor.activityId !== null) release(world, actor);
  const near = actor.x < world.width / 2 ? -1 : 1;
  actor.dir = next(world.rng) < 0.25 ? -near : near;
  actor.state = 'leave';
  actor.pose = 'walk';
}

function startActivity(world, actor) {
  const r = world.rng;
  const acts = world.activities;
  const blocked = (t) => SINGLE[t] && acts.some((c) => c.type === t
    && (c.state === 'active' || (t === 'igloo' && c.progress >= 1)));
  const types = ACTIVITY_TYPES.filter((t) => t !== 'carols' && t !== actor.lastType && allowed(world, t) && !blocked(t));
  if (!types.length) return null;
  let min = Infinity;
  for (const t of types) min = Math.min(min, world.started[t]);
  const type = pick(r, types.filter((t) => world.started[t] === min));
  // A half-built snowman or igloo left standing is reused instead of starting anew.
  const old = acts.find((c) => c.type === type && c.state === 'done' && c.progress < 1 && c.id !== actor.lastActivity);
  if (old) {
    world.started[type] += 1;
    return old;
  }
  return makeActivity(world, type, actor.x);
}

// A free child picks its next group: join one that is running (never the one
// it just left, so partners change) or start the least-played activity.
function choose(world, actor) {
  const r = world.rng;
  if (actor.stints >= actor.maxStints || world.target < 1) {
    leave(world, actor);
    return;
  }
  const open = world.activities
    .filter((c) => c.state === 'active' && c.members.length > 0 && c.members.length < CAP[c.type]
      && c.type !== 'carols' && c.id !== actor.lastActivity && c.type !== actor.lastType && allowed(world, c.type))
    .sort((p, q) => Math.abs(p.x - actor.x) - Math.abs(q.x - actor.x))
    .slice(0, 3);
  let act = open.find((c) => c.type === 'snowball' && c.members.length === 1);
  if (!act) {
    if (open.length && next(r) < 0.6) act = pick(r, open);
    else act = startActivity(world, actor) || (open.length ? pick(r, open) : null);
  }
  if (!act) act = makeActivity(world, 'wander', actor.x);
  join(world, actor, act);
}

// ---- behaviour ----------------------------------------------------------

function cheer(world, act) {
  for (const id of act.members) {
    const actor = getActor(world, id);
    if (!actor || actor.state !== 'act') continue;
    flash(actor, 'cheer', 1000);
    world.reactions.cheers += 1;
  }
}

function throwBall(world, act, actor, target, kind = '') {
  face(actor, target);
  flash(actor, 'throw', 400);
  actor.cool = range(world.rng, 1200, 3200);
  world.props.push({
    id: 'prop-' + world.nextId++, type: 'snowball', activityId: act.id, fromId: actor.id, toId: target.id,
    x0: actor.x, x: actor.x, y: 31, t: 0, dur: 500 + Math.abs(target.x - actor.x) * 8, kind,
  });
  act.progress += 1;
  if (kind === 'return') world.reactions.throwBacks += 1;
}

const isWalker = (actor) => actor.pose === 'walk' && actor.y === GROUND_Y;
const canAmbush = (world, actor, act) => actor.kind === 'child' && isWalker(actor) && !actor.watch
  && actor.activityId !== act.id && getActivity(world, actor.activityId)?.type !== 'carols'
  && actor.x > 8 && actor.x < world.width - 8;

function sing(world, actor, act, dt) {
  actor.pose = 'idle';
  if (!act.singing) return;
  face(actor, act);
  actor.pose = 'sing';
  actor.phase += dt * 0.002;
  actor.cool -= dt;
  if (actor.cool > 0) return;
  actor.cool = range(world.rng, 1200, 1600);
  const x = actor.x + actor.dir * 8;
  world.props.push({
    id: 'prop-' + world.nextId++, type: 'note', activityId: act.id, fromId: actor.id,
    x0: x, x, y: 22, t: 0, dur: 2200, sway: range(world.rng, 0, 6),
  });
}

function actChild(world, a, act, dt) {
  const r = world.rng;
  if (act.type === 'carols') {
    sing(world, a, act, dt);
    return;
  }
  a.timer -= dt;
  a.cool -= dt;
  if (a.timer <= 0 && act.type !== 'sled') {
    const partnerComing = act.type === 'snowball' && a.timer > -12000 && act.members.some((id) =>
      getActor(world, id)?.state === 'goto');
    if (!partnerComing && !a.reaction) {
      leaveActivity(world, a);
      return;
    }
  }
  const mates = [];
  for (const id of act.members) {
    const m = id === a.id ? null : getActor(world, id);
    if (m && m.state === 'act') mates.push(m);
  }
  const partner = mates.reduce((near, m) =>
    !near || Math.abs(m.x - a.x) < Math.abs(near.x - a.x) ? m : near, null);
  const facePartner = () => face(a, partner || act);

  if (act.type === 'snowball') {
    if (a.reaction) {
      const { fromId, laugh } = a.reaction;
      const thrower = mates.find((m) => m.id === fromId);
      if (thrower) face(a, thrower);
      if (laugh) {
        a.reaction.laugh = false;
        flash(a, 'laugh', 600);
      } else {
        a.reaction = null;
        if (thrower) throwBall(world, act, a, thrower, 'return');
      }
      return;
    }
    facePartner();
    a.pose = mates.length ? 'idle' : 'build';
    if (a.cool <= 0) {
      const walker = !act.ambushed && act.members.length < CAP.snowball && world.actors.find((m) =>
        Math.abs(m.x - a.x) < 38 && canAmbush(world, m, act));
      if (walker) {
        act.ambushed = true;
        throwBall(world, act, a, walker, 'ambush');
      } else if (mates.length) throwBall(world, act, a, pick(r, mates));
    }
  } else if (act.type === 'snowman' || act.type === 'igloo' || act.type === 'decorate') {
    face(a, act);
    if (act.progress < 1) {
      a.pose = 'build';
      a.phase += dt * 0.004;
      act.progress = Math.min(1, act.progress + dt / BUILD_MS[act.type]);
      if (act.progress === 1 && act.type !== 'decorate') cheer(world, act);
    } else {
      a.pose = 'wave';
      a.timer = Math.min(a.timer, 1500);
    }
  } else if (act.type === 'presents') {
    if (a.sub === 'bring') {
      a.carrying = true;
      if (walk(a, act.x + a.off, a.speed * 0.85, dt)) {
        a.carrying = false;
        a.sub = '';
        act.progress += 1;
        flash(a, 'build', 500);
      } else {
        a.pose = 'carry';
      }
    } else {
      a.sub = 'fetch';
      if (walk(a, act.srcX, a.speed, dt)) a.sub = 'bring';
    }
  } else if (act.type === 'sled') {
    if (a.sub === 'ride') {
      const dir = act.x2 >= act.x ? 1 : -1;
      a.dir = dir;
      a.pose = 'sled';
      a.x += dir * 50 * dt / 1000;
      if ((act.x2 - a.x) * dir <= 0) {
        a.x = act.x2;
        a.sub = '';
        a.pose = 'idle';
        act.progress += 1;
        if (a.timer <= 0) {
          leaveActivity(world, a);
          return;
        }
      }
    } else {
      a.sub = 'climb';
      if (walk(a, act.x, a.speed * 0.8, dt)) a.sub = 'ride';
    }
    a.y = slopeY(world, a.x);
  } else if (act.type === 'hockey') {
    const p = act.puck;
    let chaser = a;
    for (const m of mates) if (Math.abs(m.x - p.x) < Math.abs(chaser.x - p.x)) chaser = m;
    const lo = act.x - act.w / 2 + 4;
    const hi = act.x + act.w / 2 - 4;
    if (walk(a, clamp(chaser === a ? p.x : act.x + a.off, lo, hi), 34, dt)) face(a, partner || p);
    a.pose = 'skate';
    if (chaser === a && Math.abs(a.x - p.x) < 2.5 && act.cool <= 0) {
      act.cool = 500;
      act.progress += 1;
      if (mates.length && next(r) < 0.7) {
        const m = pick(r, mates);
        const d = m.x - p.x;
        p.vx = (d >= 0 ? 1 : -1) * Math.max(45, Math.abs(d) * 1.3);
        act.shot = false;
      } else {
        p.vx = (act.netX >= p.x ? 1 : -1) * 95;
        act.shot = true;
      }
      a.dir = p.vx > 0 ? 1 : -1;
      a.off = r1(range(r, -0.3, 0.3) * act.w);
    }
  } else if (a.sub === 'pause') {
    if (partner) face(a, partner);
    a.pose = 'idle';
    if (a.cool <= 0) a.sub = '';
  } else if (a.sub === 'stroll') {
    if (walk(a, a.goal, a.speed * 0.7, dt)) {
      a.sub = 'pause';
      a.pose = 'idle';
      a.cool = range(r, 800, 2500);
      if (mates.length && next(r) < 0.4) flash(a, 'wave', 600);
    }
  } else {
    a.goal = r1(clamp(act.x + range(r, -45, 45), 8, Math.max(8, world.width - 8)));
    a.sub = 'stroll';
  }
}

function tickChild(world, a, dt) {
  if (a.kind === 'child' && a.state === 'leave') {
    walk(a, edgeX(world, a.dir), a.speed, dt);
    return;
  }
  if (a.state === 'seek') {
    choose(world, a);
    return;
  }
  const act = getActivity(world, a.activityId);
  if (!act || act.state === 'ended') {
    release(world, a);
    return;
  }
  if (act.chase && (act.chase.runner === a.id || act.chase.chaser === a.id)) return;
  if (act.type === 'carols' && a.x !== act.x + a.off) a.state = 'goto';
  if (a.state === 'goto') {
    const gx = act.type === 'sled' ? act.x2 : act.x + a.off;
    if (walk(a, gx, a.speed, dt)) {
      a.state = 'act';
      a.sub = '';
      a.pose = 'idle';
      a.timer = range(world.rng, 9000, 20000);
      // Meeting the group: a wave before joining in.
      if (act.type === 'carols') a.cool = 0;
      else if (act.members.length > 1) flash(a, 'wave', 700);
    }
    return;
  }
  actChild(world, a, act, dt);
}

// The dog runs after one child, then another, and trots off after a while.
function tickDog(world, a, dt) {
  const r = world.rng;
  a.timer -= dt;
  a.cool -= dt;
  const kids = world.actors.filter((k) => k.kind === 'child' && k.state !== 'leave');
  if (a.state !== 'leave' && (a.timer <= 0 || !kids.length)) {
    a.state = 'leave';
    a.dir = a.x < world.width / 2 ? -1 : 1;
  }
  if (a.state === 'leave') {
    a.fetch = null;
    walk(a, edgeX(world, a.dir), 30, dt);
    return;
  }
  if (a.fetch) {
    const owner = getActor(world, a.fetch);
    if (owner && owner.state !== 'leave' && !walk(a, owner.x - owner.dir * 13, 38, dt)) return;
    a.fetch = null;
    a.pose = 'idle';
  }
  const ball = world.props.find((p) => p.landed && Math.abs(p.x - a.x) < 65);
  if (ball) {
    if (walk(a, ball.x, 38, dt)) {
      ball.t = ball.dur;
      a.fetch = ball.fromId;
      world.reactions.fetches += 1;
    }
    return;
  }
  const chase = world.activities.find((act) => act.chase);
  const runner = chase && getActor(world, chase.chase.runner);
  if (runner && Math.abs(runner.x - a.x) < 90) {
    walk(a, runner.x - runner.dir * 14, 37, dt);
    return;
  }
  let t = getActor(world, a.targetId);
  if (!t || t.kind !== 'child' || t.state === 'leave' || a.cool <= 0) {
    t = pick(r, kids);
    a.targetId = t.id;
    a.cool = range(r, 5000, 10000);
  }
  const gx = t.x - t.dir * 9;
  if (Math.abs(gx - a.x) > 3) {
    walk(a, gx, 32, dt);
  } else {
    a.pose = 'idle';
    a.dir = t.x >= a.x ? 1 : -1;
    a.phase += dt * 0.01;
  }
}

// An elf carries a present to the tree, waves, and walks on off the far edge.
function tickElf(world, a, dt) {
  if (a.state === 'leave') {
    walk(a, edgeX(world, a.dir), a.speed, dt);
    return;
  }
  const dir = a.dir;
  if (walk(a, clamp(a.goal, 0, Math.max(0, world.width)), a.speed, dt)) {
    a.dir = dir;
    a.carrying = false;
    a.state = 'leave';
    flash(a, 'wave', 900);
  } else {
    a.pose = 'carry';
  }
}

// A penguin or reindeer wanders straight through, stopping now and then.
function tickVisitor(world, a, dt) {
  const r = world.rng;
  a.cool -= dt;
  if (a.sub === 'pause') {
    a.pose = 'idle';
    if (a.cool <= 0) {
      a.sub = '';
      a.cool = range(r, 4000, 9000);
    }
    return;
  }
  if (a.cool <= 0 && a.x > 10 && a.x < world.width - 10) {
    a.sub = 'pause';
    a.cool = range(r, 800, 2000);
    return;
  }
  walk(a, edgeX(world, a.dir), a.speed, dt);
}

function stopWatching(actor) {
  actor.dir = actor.watch.dir;
  actor.watch = null;
}

function watchCarols(world, actor, dt) {
  if (actor.kind === 'dog' || actor.y !== GROUND_Y) return false;
  const act = world.activities.find((c) => c.type === 'carols' && c.singerCount === 3
    && (c.singing || c.audienceId === actor.id));
  if (actor.watch && (!act || actor.watchedId !== act.id || actor.watch.left <= 0)) stopWatching(actor);
  if (!actor.watch) {
    if (!act || actor.activityId === act.id || actor.watchedId === act.id || actor.x < 8 || actor.x > world.width - 8) return false;
    const distance = Math.abs(actor.x - act.x);
    const passing = isWalker(actor) || actor.state === 'seek';
    const invited = act.audienceId === actor.id && (!act.singing || distance < 32 + actor.speed * (act.timer - 3300) / 1000);
    if (!passing || (distance > 45 && !invited)) return false;
    const side = actor.x < act.x ? -1 : 1;
    actor.watch = { x: clamp(act.x + side * 33, 8, world.width - 8), dir: actor.dir, left: 3300 };
    actor.watchedId = act.id;
  }
  if (walk(actor, actor.watch.x, actor.speed, dt)) {
    face(actor, act);
    actor.pose = 'idle';
    if (act.singing) {
      const before = actor.watch.left;
      actor.watch.left -= dt;
      if (actor.watch.left <= 2800) {
        if (before > 2800) world.reactions.clappingOnlookers += 1;
        actor.pose = 'clap';
      }
    }
  }
  return true;
}

function tickActor(world, a, dt) {
  if (a.poseT > 0) {
    a.poseT -= dt;
    a.pose = a.flash;
    return;
  }
  if (watchCarols(world, a, dt)) return;
  if (a.kind === 'child' || a.carolRoute) tickChild(world, a, dt);
  else if (a.kind === 'dog') tickDog(world, a, dt);
  else if (a.kind === 'elf') tickElf(world, a, dt);
  else tickVisitor(world, a, dt);
}

function tickChase(world, act, dt) {
  if (!act.chase && !act.tagged && (act.type === 'wander' || act.chaseReady)) {
    const players = act.members.map((id) => getActor(world, id)).filter((a) =>
      a && a.state === 'act' && !a.watch && !a.reaction && a.poseT <= 0 && a.timer > 3500);
    const [chaser, runner] = players;
    if (runner && Math.abs(runner.x - chaser.x) <= 62) {
      face(chaser, runner);
      const ahead = runner.x + chaser.dir * 40;
      const x = clamp(ahead, 10, world.width - 10);
      act.chase = { chaser: chaser.id, runner: runner.id, x, headStart: 450 };
      world.reactions.chases += 1;
    }
  }
  if (!act.chase) return;
  const runner = getActor(world, act.chase.runner);
  const chaser = getActor(world, act.chase.chaser);
  if (runner?.activityId === act.id && chaser?.activityId === act.id) {
    if (runner.poseT <= 0 && chaser.poseT <= 0 && !runner.reaction && !chaser.reaction && !runner.watch && !chaser.watch) {
      walk(runner, clamp(act.chase.x, 10, world.width - 10), 27, dt);
      if (act.chase.headStart > 0) {
        act.chase.headStart -= dt;
        face(chaser, runner);
        return;
      }
      walk(chaser, runner.x, 43, dt);
      if (Math.abs(chaser.x - runner.x) > 15) return;
      face(chaser, runner);
      face(runner, chaser);
      flash(chaser, 'highFive', 700);
      flash(runner, 'highFive', 700);
      world.reactions.tags += 1;
      world.reactions.highFives += 1;
      act.tagged = true;
    }
  }
  act.chase = null;
}

function tickActivity(world, act, dt) {
  const r = world.rng;
  act.age += dt;
  if (act.type === 'carols') {
    const singers = act.members.map((id) => getActor(world, id));
    if (singers.length === act.singerCount && act.timer > 0 && (act.singerCount === 3 || world.target === 1)) {
      act.singing = singers.every((a) => a?.state === 'act');
      if (act.singing) {
        if (act.singerCount === 3 && act.timer === CAROL_MS) world.reactions.carolGroups += 1;
        act.timer -= dt;
      }
      if (act.timer > 0) return;
    }
    for (const a of singers) {
      if (a?.kind === 'child') leaveActivity(world, a);
      else if (a) release(world, a);
    }
    act.state = 'ended';
    act.singing = false;
    return;
  }
  tickChase(world, act, dt);
  if (act.puck) {
    const p = act.puck;
    act.cool -= dt;
    if (act.goalT > 0) act.goalT -= dt;
    p.x += p.vx * dt / 1000;
    p.vx *= Math.exp(-1.3 * dt / 1000);
    if (Math.abs(p.vx) < 1) p.vx = 0;
    const lo = act.x - act.w / 2 + 2;
    const hi = act.x + act.w / 2 - 2;
    if (p.x <= lo || p.x >= hi) {
      const atNet = (act.netX > act.x) === (p.x >= hi);
      if (atNet && act.shot) {
        act.score += 1;
        act.goalT = 1500;
        cheer(world, act);
        p.x = act.x;
        p.vx = 0;
      } else {
        p.x = clamp(p.x, lo, hi);
        p.vx = -p.vx * 0.6;
      }
      act.shot = false;
    }
  }
  if (act.members.length > 0) return;
  if (act.state === 'active') {
    // A snowman or igloo stays a while after its builders leave; the rest end.
    if ((act.type === 'snowman' || act.type === 'igloo') && act.progress > 0.15) {
      act.state = 'done';
      act.timer = range(r, 20000, 40000);
    } else {
      act.state = 'ended';
    }
  } else if (act.state === 'done') {
    act.timer -= dt;
    if (act.timer <= 0) act.state = 'melt';
  } else if (act.state === 'melt') {
    act.progress -= dt / 6000;
    if (act.progress <= 0) {
      act.progress = 0;
      act.state = 'ended';
    }
  }
}

function landBall(world, ball, target) {
  const act = getActivity(world, ball.activityId);
  if (!act || act.state !== 'active') return false;
  const thrower = getActor(world, ball.fromId);
  if (ball.kind === 'ambush') {
    if (!canAmbush(world, target, act) || act.members.length >= CAP.snowball
        || !thrower || thrower.activityId !== act.id) return false;
    release(world, target);
    join(world, target, act);
    target.state = 'act';
    target.timer = range(world.rng, 9000, 20000);
    world.reactions.ambushes += 1;
  } else if (target.activityId !== act.id || target.state !== 'act' || target.reaction || target.pose === 'dodge') {
    return false;
  } else if (next(world.rng) < 0.27) {
    if (thrower) face(target, thrower);
    const back = target.x - target.dir * 8;
    if (back >= 8 && back <= world.width - 8) target.x = back;
    flash(target, 'dodge', 450);
    world.reactions.dodges += 1;
    act.chaseReady = true;
    ball.landed = true;
    ball.x = r1(clamp(target.x + target.dir * 5, 4, world.width - 4));
    ball.y = GROUND_Y - 2;
    ball.t = 0;
    ball.dur = 2400;
    return true;
  }
  if (thrower) face(target, thrower);
  flash(target, 'hit', 350);
  target.reaction = { fromId: ball.fromId, laugh: true };
  if (ball.kind === 'return') act.chaseReady = true;
  return false;
}

function tickProps(world, dt) {
  const keep = [];
  for (const p of world.props) {
    p.t += dt;
    const u = p.t / p.dur;
    if (p.landed) {
      if (u >= 1) continue;
    } else if (p.type === 'snowball') {
      // The ball flies from where it was thrown to where its target stands now.
      const target = getActor(world, p.toId);
      if (!target) continue;
      if (u >= 1) {
        if (landBall(world, p, target)) keep.push(p);
        continue;
      }
      p.x = r1(p.x0 + (target.x - p.x0) * u);
      p.y = r1(31 - Math.sin(Math.PI * u) * 7);
    } else {
      if (u >= 1) continue;
      p.x = r1(p.x0 + Math.sin(u * 6 + p.sway) * 3);
      p.y = r1(22 - u * 15);
    }
    keep.push(p);
  }
  world.props = keep;
}

function inviteCarollers(world, dt) {
  if (!allowed(world, 'carols') || world.activities.some((act) => act.type === 'carols')) return;
  world.timers.carols -= dt;
  if (world.timers.carols > 0) return;
  const kids = world.actors.filter((actor) => actor.kind === 'child' && actor.state !== 'leave');
  const singers = kids.slice(0, 3);
  // Two-child panes can borrow the visiting elf and resume its delivery route afterward.
  if (world.target === 2 && singers.length === 2) {
    const elf = world.actors.find((actor) => actor.kind === 'elf');
    if (elf) singers.push(elf);
  }
  const singerCount = world.target === 1 ? 1 : 3;
  if (singers.length !== singerCount) return;
  world.timers.carols = range(world.rng, 50000, 70000);
  const middle = singers.map((a) => a.x).sort((a, b) => a - b)[Math.floor(singerCount / 2)];
  const act = makeActivity(world, 'carols', middle);
  act.timer = CAROL_MS;
  act.singerCount = singerCount;
  act.audienceId = world.actors.find((a) => a.kind === 'child' && !singers.includes(a))?.id;
  for (const a of singers) {
    if (a.watch) stopWatching(a);
    if (a.kind === 'elf') {
      a.carolRoute = { state: a.state, dir: a.dir, carrying: a.carrying };
      a.carrying = false;
    }
    else if (a.activityId) release(world, a);
    join(world, a, act);
  }
}

function spawnOthers(world, dt) {
  const r = world.rng;
  const w = world.width;
  const T = world.timers;
  const count = (test) => world.actors.filter(test).length;
  const fromEdge = () => (next(r) < 0.5 ? 1 : -1);
  if (!count((a) => a.kind === 'dog')) {
    T.dog -= dt;
    if (T.dog <= 0) {
      T.dog = range(r, 15000, 40000);
      if (count((a) => a.kind === 'child' && a.state !== 'leave')) {
        const dir = fromEdge();
        const dog = addActor(world, 'dog', dir > 0 ? -10 : w + 10, dir);
        dog.state = 'chase';
        dog.timer = range(r, 40000, 70000);
      }
    }
  }
  T.elf -= dt;
  if (T.elf <= 0) {
    T.elf = range(r, 9000, 26000);
    const max = w >= 120 ? 1 : 0;
    if (count((a) => a.kind === 'elf') < max) {
      const dir = fromEdge();
      const elf = addActor(world, 'elf', dir > 0 ? -10 : w + 10, dir);
      elf.state = 'deliver';
      elf.carrying = true;
      elf.pose = 'carry';
      elf.speed = range(r, 14, 18);
      elf.goal = world.layout.treeX !== null ? r1(world.layout.treeX + range(r, -10, 10)) : r1(w / 2);
    }
  }
  T.visitor -= dt;
  if (T.visitor <= 0) {
    T.visitor = range(r, 25000, 60000);
    if (w >= 100 && !count((a) => a.kind === 'penguin' || a.kind === 'reindeer')) {
      const dir = fromEdge();
      const kind = next(r) < 0.5 ? 'penguin' : 'reindeer';
      const visitor = addActor(world, kind, dir > 0 ? -10 : w + 10, dir);
      visitor.state = 'leave';
      visitor.speed = kind === 'penguin' ? 9 : 15;
      visitor.cool = range(r, 3000, 8000);
    }
  }
}

// New children walk in from an edge until the count is back at the target.
function spawnChildren(world) {
  const r = world.rng;
  let kids = world.actors.filter((a) => a.kind === 'child').length;
  for (let k = 0; kids < world.target && kids < MAX_CHILDREN; k++, kids++) {
    const dir = next(r) < 0.5 ? 1 : -1;
    addActor(world, 'child', dir > 0 ? -10 - k * 14 : world.width + 10 + k * 14, dir);
  }
}

function tick(world, dt) {
  const w = world.width;
  world.elapsed += dt;
  spawnOthers(world, dt);
  inviteCarollers(world, dt);
  for (const a of world.actors.slice()) tickActor(world, a, dt);
  for (const act of world.activities) tickActivity(world, act, dt);
  tickProps(world, dt);
  world.actors = world.actors.filter((a) => !(a.state === 'leave' && (a.x < -12 || a.x > w + 12)));
  world.activities = world.activities.filter((act) => act.state !== 'ended');
  spawnChildren(world);
}

// ---- public API ---------------------------------------------------------

export function create(width, seed) {
  const w = Math.max(0, Number(width) || 0);
  const rng = { s: hashSeed(seed) };
  const started = {};
  for (const type of ACTIVITY_TYPES) started[type] = 0;
  const world = {
    width: w, seed, rng, elapsed: 0, height: HEIGHT, groundY: GROUND_Y,
    target: targetPopulation(w), nextId: 1,
    scenery: [], layout: null, actors: [], activities: [], props: [], started,
    reactions: { cheers: 0, dodges: 0, throwBacks: 0, chases: 0, tags: 0, highFives: 0,
      clappingOnlookers: 0, carolGroups: 0, ambushes: 0, fetches: 0 },
    timers: { dog: range(rng, 3000, 10000), elf: range(rng, 5000, 15000), visitor: range(rng, 8000, 25000), carols: 22000 },
  };
  buildScenery(world);
  // The village is already lived in when first shown.
  for (let i = 0; i < world.target; i++) {
    addActor(world, 'child', r1(range(rng, 10, w - 10)), next(rng) < 0.5 ? 1 : -1);
  }
  return world;
}

export function step(world, dtMs) {
  let left = Number(dtMs);
  if (!(left > 0) || !Number.isFinite(left)) return world;
  left = Math.min(left, 5000);
  while (left > 0) {
    const dt = Math.min(left, 100);
    tick(world, dt);
    left -= dt;
  }
  return world;
}

export function resize(world, width) {
  const w = Math.max(0, Number(width) || 0);
  if (w === world.width) return world;
  world.width = w;
  world.target = targetPopulation(w);
  buildScenery(world);
  // Activities that still fit move with their scenery; the rest let go of
  // their members, who look for something else on their next step.
  for (const act of world.activities) {
    if (allowed(world, act.type)) {
      anchor(world, act);
      continue;
    }
    for (const id of act.members.slice()) {
      const actor = getActor(world, id);
      if (actor) release(world, actor);
    }
    act.members = [];
    act.state = 'ended';
  }
  world.activities = world.activities.filter((act) => act.state !== 'ended');
  const kids = world.actors.filter((a) => a.kind === 'child' && a.state !== 'leave');
  for (let i = world.target; i < kids.length; i++) leave(world, kids[i]);
  return world;
}
