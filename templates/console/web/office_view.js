// Canvas office view. mountOffice() owns one canvas, one tooltip and one
// animation frame chain; everything it holds lives in its closure.

import { drawAgents, drawDesksBack, drawFloor, drawFront } from './office_draw.js';
import {
  assignDesks,
  deriveState,
  deskKey,
  deskLayout,
  frameGate,
  gridDims,
  hitTest,
  layerOffset,
  stateLabel,
  stepTransitions,
  tooltipModel,
} from './office_model.js';

const DESKS_KEY = 'office-desks';
const REDUCED_MOTION = '(prefers-reduced-motion: reduce)';
const MAX_PIXEL_RATIO = 2;
const FALLBACK_WIDTH = 800;
const FALLBACK_HEIGHT = 450;
const TOOLTIP_GAP = 14;
// Parallax strength per layer; the cached floor stays still.
const DEPTH = Object.freeze({ back: 0.35, agents: 0.65, front: 1 });
const TOKEN_NAMES = Object.freeze([
  'bg', 'bg-0', 'bg-1', 'bg-2', 'bg-3', 'bg0', 'bg1', 'bg2', 'bg3',
  'border', 'border-subtle', 'border-default', 'border-strong',
  'ink-primary', 'ink-secondary', 'ink-muted',
  'ok', 'accent', 'warn', 'crit', 'mono', 'sans',
]);

function resolveEnv(given) {
  const pick = (name) => (given && name in given ? given : globalThis);
  const method = (name) => {
    const owner = pick(name);
    return typeof owner[name] === 'function' ? owner[name].bind(owner) : null;
  };
  return {
    document: pick('document').document,
    window: pick('window').window,
    requestAnimationFrame: method('requestAnimationFrame'),
    cancelAnimationFrame: method('cancelAnimationFrame'),
    matchMedia: method('matchMedia'),
    ResizeObserver: pick('ResizeObserver').ResizeObserver,
  };
}

function readTokens(env, el) {
  const style = env.window.getComputedStyle(el);
  const tokens = {};
  for (const name of TOKEN_NAMES) {
    const value = style.getPropertyValue(`--${name}`).trim();
    if (value) tokens[name] = value;
  }
  return tokens;
}

// Bad or duplicate desk numbers are dropped; those sessions get a new desk.
function loadDesks(storage) {
  if (!storage) return {};
  let saved;
  try {
    saved = JSON.parse(storage.getItem(DESKS_KEY));
  } catch {
    return {};
  }
  if (saved === null || typeof saved !== 'object' || Array.isArray(saved)) return {};
  const used = new Set();
  return Object.fromEntries(
    Object.entries(saved).filter(([, desk]) => {
      if (!Number.isInteger(desk) || desk < 0 || used.has(desk)) return false;
      used.add(desk);
      return true;
    }),
  );
}

function saveDesks(storage, desks) {
  if (!storage) return;
  try {
    storage.setItem(DESKS_KEY, JSON.stringify(desks));
  } catch {
    // A full or blocked storage only costs the desk order on the next visit.
  }
}

function formatAge(seconds) {
  if (seconds === null) return '–';
  const age = Math.max(0, Math.floor(seconds));
  if (age < 60) return `${age}s`;
  if (age < 3600) return `${Math.floor(age / 60)}m`;
  if (age < 86400) return `${Math.floor(age / 3600)}h`;
  return `${Math.floor(age / 86400)}d`;
}

function tooltipText(row) {
  const tip = tooltipModel(row, Date.now() / 1000);
  return [
    tip.name || tip.key,
    tip.label,
    `model ${tip.model || '–'}`,
    `tool ${tip.tool || '–'}`,
    `context ${tip.contextPercent === null ? '–' : `${tip.contextPercent}%`}`,
    `age ${formatAge(tip.age)}`,
  ].join('\n');
}

export function mountOffice(el, source, opts = {}) {
  const env = resolveEnv(opts.env);
  const doc = env.document;
  const cleanups = [];

  const canvas = doc.createElement('canvas');
  canvas.className = 'office-canvas';
  canvas.style.display = 'block';
  canvas.style.width = '100%';
  const tooltip = doc.createElement('div');
  tooltip.className = 'office-tooltip';
  tooltip.style.position = 'absolute';
  tooltip.style.pointerEvents = 'none';
  tooltip.style.whiteSpace = 'pre';
  tooltip.style.display = 'none';
  el.appendChild(canvas);
  el.appendChild(tooltip);

  const ctx = canvas.getContext('2d');
  const floorCanvas = doc.createElement('canvas');
  const floorCtx = floorCanvas.getContext('2d');
  const tokens = opts.tokens || readTokens(env, el);
  const chromatic = opts.chromatic !== false;
  const motionQuery = env.matchMedia ? env.matchMedia(REDUCED_MOTION) : null;

  let mounted = true;
  let reduced = Boolean(motionQuery && motionQuery.matches);
  let rafId = null;
  let lastMs = -Infinity;
  let viewport = null;
  let ratio = 1;
  let canvasDirty = true;
  let floorKey = '';
  let desks = loadDesks(opts.storage);
  let dims = gridDims(0);
  let layout = [];
  let rowsByKey = new Map();
  let states = null;
  let labels = {};
  let pointer = null;
  const walks = new Map();

  function listen(target, type, fn) {
    target.addEventListener(type, fn);
    cleanups.push(() => target.removeEventListener(type, fn));
  }

  function updateLayout() {
    dims = gridDims(Object.keys(desks).length);
    layout = deskLayout(desks, dims, viewport);
  }

  // Returns whether the size changed. The canvas itself is resized in the next
  // draw pass, because resizing clears it.
  function measure() {
    const width = el.clientWidth || FALLBACK_WIDTH;
    const height = el.clientHeight || FALLBACK_HEIGHT;
    const nextRatio = Math.min(env.window.devicePixelRatio || 1, MAX_PIXEL_RATIO);
    if (viewport && viewport.width === width && viewport.height === height && ratio === nextRatio) {
      return false;
    }
    viewport = { width, height };
    ratio = nextRatio;
    canvasDirty = true;
    updateLayout();
    return true;
  }

  function applyRows(rows) {
    const epoch = Date.now() / 1000;
    const nextRows = new Map();
    for (const row of rows || []) {
      const key = deskKey(row);
      // A dead session must not hide a live one that has the same name.
      if (nextRows.has(key) && deriveState(row, epoch) === 'offline') continue;
      nextRows.set(key, row);
    }
    rowsByKey = nextRows;

    const nextDesks = assignDesks(desks, nextRows.keys());
    if (Object.keys(nextDesks).length !== Object.keys(desks).length) {
      desks = nextDesks;
      saveDesks(opts.storage, desks);
      updateLayout();
    }

    const nextStates = Object.fromEntries(
      Object.keys(desks).map((key) => [key, deriveState(nextRows.get(key), epoch)]),
    );
    labels = Object.fromEntries([...nextRows].map(([key, row]) => [key, stateLabel(row, epoch)]));
    // Without earlier states nothing walks out, so the first rows stay still.
    const step = stepTransitions(states, nextStates, 0);
    states = step.states;
    for (const [key, state] of Object.entries(states)) {
      if (state !== 'offline' && state !== 'gone') walks.delete(key);
    }
    if (!reduced) {
      // The walk starts at the first frame that draws it.
      for (const { key, duration } of step.walkouts) walks.set(key, { start: null, duration });
    }
  }

  function walkProgress(nowMs) {
    const progress = {};
    for (const [key, walk] of walks) {
      if (walk.start === null) walk.start = nowMs;
      const t = (nowMs - walk.start) / walk.duration;
      if (t >= 1) walks.delete(key);
      else progress[key] = t;
    }
    return progress;
  }

  function hoveredRow(point) {
    if (point === null) return null;
    return rowsByKey.get(hitTest(point.x, point.y, layout)) || null;
  }

  function updateTooltip() {
    const row = hoveredRow(pointer);
    canvas.style.cursor = row ? 'pointer' : 'default';
    if (!row) {
      tooltip.style.display = 'none';
      return;
    }
    const text = tooltipText(row);
    if (tooltip.textContent !== text) tooltip.textContent = text;
    // The tooltip opens toward the middle of the canvas.
    const toLeft = pointer.x > viewport.width / 2;
    const toTop = pointer.y > viewport.height / 2;
    const left = (canvas.offsetLeft || 0) + pointer.x + (toLeft ? -TOOLTIP_GAP : TOOLTIP_GAP);
    const top = (canvas.offsetTop || 0) + pointer.y + (toTop ? -TOOLTIP_GAP : TOOLTIP_GAP);
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${top}px`;
    tooltip.style.transform = `translate(${toLeft ? '-100%' : '0'}, ${toTop ? '-100%' : '0'})`;
    tooltip.style.display = 'block';
  }

  function drawLayer(paint, depth, nowMs, drawOpts) {
    const offset = layerOffset(pointer, viewport, depth);
    ctx.save();
    ctx.translate(offset.x, offset.y);
    paint(ctx, layout, tokens, nowMs, drawOpts);
    ctx.restore();
  }

  function draw(nowMs) {
    const { width, height } = viewport;
    if (canvasDirty) {
      canvasDirty = false;
      floorKey = '';
      canvas.width = Math.round(width * ratio);
      canvas.height = Math.round(height * ratio);
      canvas.style.height = `${height}px`;
      floorCanvas.width = canvas.width;
      floorCanvas.height = canvas.height;
    }

    const drawOpts = { states, labels, walk: walkProgress(nowMs), dims, viewport, chromatic };
    const rows = layout.reduce((most, desk) => Math.max(most, desk.row + 1), dims.rows);
    const gridKey = `${dims.cols}x${rows}`;
    if (floorKey !== gridKey) {
      floorKey = gridKey;
      floorCtx.setTransform(ratio, 0, 0, ratio, 0, 0);
      floorCtx.clearRect(0, 0, width, height);
      drawFloor(floorCtx, layout, tokens, nowMs, drawOpts);
    }

    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, width, height);
    ctx.drawImage(floorCanvas, 0, 0, width, height);
    drawLayer(drawDesksBack, DEPTH.back, nowMs, drawOpts);
    drawLayer(drawAgents, DEPTH.agents, nowMs, drawOpts);
    drawLayer(drawFront, DEPTH.front, nowMs, drawOpts);
    updateTooltip();
  }

  function schedule() {
    if (!mounted || reduced || doc.hidden || rafId !== null) return;
    rafId = env.requestAnimationFrame(onFrame);
  }

  function cancel() {
    if (rafId === null) return;
    env.cancelAnimationFrame(rafId);
    rafId = null;
  }

  function onFrame(nowMs) {
    rafId = null;
    if (typeof source.tick === 'function') source.tick(nowMs);
    // A push from the tick may have unmounted the view.
    if (!mounted) return;
    if (frameGate(lastMs, nowMs)) {
      lastMs = nowMs;
      draw(nowMs);
    }
    schedule();
  }

  // With reduced motion there is no loop, so each change draws its own frame.
  function drawIfStill() {
    if (reduced) draw(0);
  }

  function pointFrom(event) {
    const box = canvas.getBoundingClientRect();
    return { x: event.clientX - box.left, y: event.clientY - box.top };
  }

  function onPointerMove(event) {
    pointer = pointFrom(event);
    updateTooltip();
    drawIfStill();
  }

  function onPointerLeave() {
    pointer = null;
    updateTooltip();
    drawIfStill();
  }

  function onClick(event) {
    const row = hoveredRow(pointFrom(event));
    if (row && opts.onOpen) opts.onOpen(row);
  }

  function onVisibility() {
    if (doc.hidden) cancel();
    else schedule();
  }

  function onResize() {
    if (measure()) drawIfStill();
  }

  function onMotionChange(event) {
    reduced = event.matches;
    if (reduced) {
      cancel();
      walks.clear();
      draw(0);
    } else {
      schedule();
    }
  }

  function onPush(rows) {
    if (!mounted) return;
    applyRows(rows);
    updateTooltip();
    drawIfStill();
  }

  measure();
  applyRows(source.snapshot());
  const unsubscribe = source.subscribe(onPush);

  listen(doc, 'visibilitychange', onVisibility);
  listen(canvas, 'pointermove', onPointerMove);
  listen(canvas, 'pointerleave', onPointerLeave);
  listen(canvas, 'click', onClick);
  if (motionQuery && motionQuery.addEventListener) listen(motionQuery, 'change', onMotionChange);
  if (env.ResizeObserver) {
    const observer = new env.ResizeObserver(onResize);
    observer.observe(el);
    cleanups.push(() => observer.disconnect());
  } else {
    listen(env.window, 'resize', onResize);
  }

  drawIfStill();
  schedule();

  return {
    unmount() {
      if (!mounted) return;
      mounted = false;
      cancel();
      unsubscribe();
      for (const cleanup of cleanups) cleanup();
      walks.clear();
      for (const surface of [canvas, floorCanvas]) {
        surface.width = 0;
        surface.height = 0;
      }
      canvas.remove();
      tooltip.remove();
    },
  };
}
