// Pure office model: turns session rows into plain data for the renderer.
// No DOM, no canvas and no clock reads; time always arrives as an argument.
// `now` in row functions is epoch seconds, the unit of status.time.

export const MAX_PARALLAX_PX = 6;
export const WALK_OUT_MS = 2400;
export const CONTEXT_WINDOW_TOKENS = 200000;

const MIN_DESKS = 4;
const MIN_COLS = 2;
const MAX_COLS = 6;
const MARGIN_RATIO = 0.08;
const FRAME_TOLERANCE_MS = 0.5;
const WALK_STRIDES = 4;
const WALK_FADE = 0.2;
const SEARCH_TOOLS = Object.freeze(['Grep', 'Glob', 'WebSearch', 'WebFetch']);
const LIVE_STATES = Object.freeze(['working', 'tool', 'waiting', 'idle']);
const LEFT_STATES = Object.freeze(['gone', 'offline']);

function clamp(value, low, high) {
  return Math.min(high, Math.max(low, value));
}

function isFilled(value) {
  return Boolean(value) && value.length !== 0;
}

export function deskKey(row) {
  return row.name || row.session;
}

// The first matching rule wins.
export function deriveState(row, now) {
  if (row == null) return 'gone';
  const status = row.status;
  if (row.archived || row.parked || status == null || status.stale) return 'offline';
  if (isFilled(row.attention)) return 'waiting';
  if (status.busy === 'busy' && isFilled(status.tool)) return 'tool';
  if (status.busy === 'busy' || status.busy === 'compacting') return 'working';
  return 'idle';
}

// A badge must fit over one desk, so MCP prefixes go and long names are cut.
function shortTool(tool) {
  const name = tool.startsWith('mcp__') ? tool.split('__').pop() : tool;
  return name.length > 14 ? `${name.slice(0, 13)}…` : name;
}

export function stateLabel(row, now) {
  const state = deriveState(row, now);
  if (state === 'waiting') return 'needs you';
  if (state === 'tool') {
    return SEARCH_TOOLS.includes(row.status.tool) ? 'searching' : shortTool(row.status.tool);
  }
  if (state === 'working' && row.status.busy === 'compacting') return 'compacting';
  return state;
}

// Desks of absent keys stay reserved. The work happens in a Map so that keys
// such as "constructor" are treated like any other name.
export function assignDesks(prevMap, keys) {
  const desks = new Map(Object.entries(prevMap || {}));
  const used = new Set(desks.values());
  let free = 0;
  for (const key of keys) {
    if (desks.has(key)) continue;
    while (used.has(free)) free += 1;
    desks.set(key, free);
    used.add(free);
  }
  return Object.fromEntries(desks);
}

export function gridDims(n) {
  const desks = Math.max(n, MIN_DESKS);
  const cols = clamp(Math.ceil(Math.sqrt(desks)), MIN_COLS, MAX_COLS);
  return { cols, rows: Math.ceil(desks / cols) };
}

export function isoProject(col, row, tile) {
  return { x: (col - row) * tile, y: ((col + row) * tile) / 2 };
}

// Each desk box is one tile wide and high, so neighbouring boxes only touch.
export function deskLayout(map, dims, viewport) {
  const { cols } = dims;
  const { width, height } = viewport;
  const desks = Object.entries(map).map(([key, index]) => ({
    key,
    index,
    col: index % cols,
    row: Math.floor(index / cols),
  }));
  // Reserved desks can push an index past dims.rows; those rows must fit too.
  const rows = desks.reduce((most, desk) => Math.max(most, desk.row + 1), dims.rows);
  const steps = cols + rows - 2;
  const margin = Math.min(width, height) * MARGIN_RATIO;
  const tile = Math.min(
    (width - 2 * margin) / (steps + 1),
    (height - 2 * margin) / (steps / 2 + 1),
  );
  const originX = width / 2 - ((cols - rows) * tile) / 2;
  const originY = height / 2 - (steps * tile) / 4;
  return desks
    .map((desk) => {
      const point = isoProject(desk.col, desk.row, tile);
      return { ...desk, x: originX + point.x, y: originY + point.y, w: tile, h: tile };
    })
    .sort((a, b) => a.col + a.row - (b.col + b.row) || a.index - b.index);
}

export function layerOffset(pointer, viewport, depth) {
  if (pointer == null) return { x: 0, y: 0 };
  const offset = (position, size) =>
    clamp((position - size / 2) / (size / 2), -1, 1) * depth * MAX_PARALLAX_PX;
  return { x: offset(pointer.x, viewport.width), y: offset(pointer.y, viewport.height) };
}

// The caller stores nowMs as the new lastMs when this returns true.
export function frameGate(lastMs, nowMs, fps = 30) {
  return nowMs - lastMs >= 1000 / fps - FRAME_TOLERANCE_MS;
}

export function stepTransitions(prevStates, nextStates, now) {
  const before = new Map(Object.entries(prevStates || {}));
  const after = new Map(Object.entries(nextStates));
  for (const key of before.keys()) {
    if (!after.has(key)) after.set(key, 'gone');
  }
  const walkouts = [];
  for (const [key, to] of after) {
    const from = before.get(key);
    if (LIVE_STATES.includes(from) && LEFT_STATES.includes(to)) {
      walkouts.push({ key, from, to, start: now, duration: WALK_OUT_MS });
    }
  }
  return { states: Object.fromEntries(after), walkouts };
}

// legPhase is in radians, bob is 0..1, alpha fades out at the end of the walk.
export function walkPose(t) {
  const time = clamp(t, 0, 1);
  const progress = time * time * (3 - 2 * time);
  const legPhase = progress * WALK_STRIDES * 2 * Math.PI;
  return {
    progress,
    bob: Math.abs(Math.sin(legPhase)),
    legPhase,
    alpha: Math.min(1, (1 - time) / WALK_FADE),
  };
}

// The layout is sorted back to front, so the last match is the front-most.
export function hitTest(x, y, layout) {
  for (let i = layout.length - 1; i >= 0; i -= 1) {
    const desk = layout[i];
    if (Math.abs(x - desk.x) <= desk.w / 2 && Math.abs(y - desk.y) <= desk.h / 2) {
      return desk.key;
    }
  }
  return null;
}

export function tooltipModel(row, now) {
  const status = row.status || {};
  return {
    key: deskKey(row),
    name: row.name,
    state: deriveState(row, now),
    label: stateLabel(row, now),
    model: status.model ?? null,
    tool: status.tool ?? null,
    contextPercent:
      status.tokens == null
        ? null
        : Math.min(100, Math.round((100 * status.tokens) / CONTEXT_WINDOW_TOKENS)),
    age: status.time == null ? null : now - status.time,
  };
}
