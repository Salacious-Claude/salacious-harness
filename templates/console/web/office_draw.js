// Procedural 2D canvas layers for the isometric office scene.
// Pure with respect to module state: output depends only on arguments.

import { gridDims, isoProject, walkPose } from './office_model.js';

const DEFAULT_VIEWPORT = Object.freeze({ width: 800, height: 450 });
const MARGIN_RATIO = 0.08;

function hasOwn(obj, key) {
  return obj != null && Object.prototype.hasOwnProperty.call(obj, key);
}

function tok(tokens, ...keys) {
  for (const key of keys) {
    if (hasOwn(tokens, key) && tokens[key] != null) return tokens[key];
  }
  return undefined;
}

function palette(tokens) {
  const bg0 = tok(tokens, 'bg0', 'bg-0', 'bg', 'bg1', 'bg-1');
  const bg1 = tok(tokens, 'bg1', 'bg-1', 'bg', 'bg0', 'bg-0');
  const bg2 = tok(tokens, 'bg2', 'bg-2', 'bg1', 'bg-1', 'bg');
  const bg3 = tok(tokens, 'bg3', 'bg-3', 'bg2', 'bg-2', 'bg');
  const borderSubtle = tok(tokens, 'borderSubtle', 'border-subtle', 'border', 'borderDefault', 'border-default', 'inkMuted', 'ink-muted');
  const borderDefault = tok(tokens, 'borderDefault', 'border-default', 'border', 'borderSubtle', 'border-subtle', 'inkMuted', 'ink-muted');
  const borderStrong = tok(tokens, 'borderStrong', 'border-strong', 'borderDefault', 'border-default', 'border', 'inkSecondary', 'ink-secondary');
  const inkPrimary = tok(tokens, 'inkPrimary', 'ink-primary', 'inkSecondary', 'ink-secondary');
  const inkSecondary = tok(tokens, 'inkSecondary', 'ink-secondary', 'inkMuted', 'ink-muted');
  const inkMuted = tok(tokens, 'inkMuted', 'ink-muted', 'inkSecondary', 'ink-secondary');
  return {
    bg0,
    bg1,
    bg2,
    bg3,
    borderSubtle,
    borderDefault,
    borderStrong,
    inkPrimary,
    inkSecondary,
    inkMuted,
    ok: tok(tokens, 'ok'),
    accent: tok(tokens, 'accent'),
    warn: tok(tokens, 'warn'),
    crit: tok(tokens, 'crit'),
    mono: tok(tokens, 'mono') || 'monospace',
    sans: tok(tokens, 'sans') || 'sans-serif',
  };
}

function gridCorner(gc, gr, tile, originX, originY) {
  const p = isoProject(gc, gr, tile);
  return { x: originX + p.x, y: originY + p.y - tile / 2 };
}

function resolveGeometry(layout, opts) {
  const desks = Array.isArray(layout)
    ? layout
    : layout && Array.isArray(layout.desks)
      ? layout.desks
      : [];
  const options = opts || {};
  const layoutObj = Array.isArray(layout) || layout == null ? null : layout;
  const minDims = gridDims(desks.length);
  const explicitDims = (layoutObj && (layoutObj.dims || layoutObj.grid)) || options.dims || null;

  let cols = explicitDims && explicitDims.cols ? explicitDims.cols : minDims.cols;
  let rows = explicitDims && explicitDims.rows ? explicitDims.rows : minDims.rows;
  for (const desk of desks) {
    if (desk.col + 1 > cols) cols = desk.col + 1;
    if (desk.row + 1 > rows) rows = desk.row + 1;
  }

  let tile;
  let originX;
  let originY;
  if (desks.length > 0) {
    const first = desks[0];
    tile = first.w;
    const p = isoProject(first.col, first.row, tile);
    originX = first.x - p.x;
    originY = first.y - p.y;
  } else {
    const vp = (layoutObj && layoutObj.viewport) || options.viewport || DEFAULT_VIEWPORT;
    const steps = cols + rows - 2;
    const margin = Math.min(vp.width, vp.height) * MARGIN_RATIO;
    tile = Math.min(
      (vp.width - 2 * margin) / (steps + 1),
      (vp.height - 2 * margin) / (steps / 2 + 1),
    );
    originX = vp.width / 2 - ((cols - rows) * tile) / 2;
    originY = vp.height / 2 - (steps * tile) / 4;
  }

  const door =
    layoutObj && layoutObj.door
      ? layoutObj.door
      : gridCorner(cols - 0.5, 0, tile, originX, originY);

  return { desks, cols, rows, tile, originX, originY, door };
}

function deskState(desk, opts) {
  if (desk && typeof desk.state === 'string' && desk.state.length > 0) {
    return desk.state;
  }
  const states = opts && opts.states;
  if (hasOwn(states, desk.key)) return states[desk.key];
  return 'idle';
}

function deskLabel(desk, opts) {
  if (desk && typeof desk.label === 'string' && desk.label.length > 0) {
    return desk.label;
  }
  const labels = opts && opts.labels;
  if (hasOwn(labels, desk.key) && typeof labels[desk.key] === 'string') {
    return labels[desk.key];
  }
  return '';
}

function deskWalk(desk, opts) {
  if (desk && typeof desk.walk === 'number' && Number.isFinite(desk.walk)) {
    return desk.walk;
  }
  const walk = opts && opts.walk;
  if (hasOwn(walk, desk.key) && typeof walk[desk.key] === 'number' && Number.isFinite(walk[desk.key])) {
    return walk[desk.key];
  }
  return null;
}

function tracePoly(ctx, points) {
  ctx.beginPath();
  ctx.moveTo(points[0].x, points[0].y);
  for (let i = 1; i < points.length; i += 1) {
    ctx.lineTo(points[i].x, points[i].y);
  }
  ctx.closePath();
}

function isoBoxPoints(cx, cy, halfU, halfV) {
  return [
    { x: cx + (halfU - halfV), y: cy + (halfU + halfV) * 0.5 },
    { x: cx + (-halfU - halfV), y: cy + (-halfU + halfV) * 0.5 },
    { x: cx + (-halfU + halfV), y: cy + (-halfU - halfV) * 0.5 },
    { x: cx + (halfU + halfV), y: cy + (halfU - halfV) * 0.5 },
  ];
}

export function drawFloor(ctx, layout, tokens, time, opts) {
  const c = palette(tokens);
  const { cols, rows, tile, originX, originY, door } = resolveGeometry(layout, opts);
  const wallH = tile * 0.95;

  ctx.save();
  ctx.lineWidth = 1;
  ctx.lineJoin = 'round';

  // Isometric 2:1 floor tiles
  for (let r = 0; r < rows; r += 1) {
    for (let col = 0; col < cols; col += 1) {
      const quad = [
        gridCorner(col, r, tile, originX, originY),
        gridCorner(col + 1, r, tile, originX, originY),
        gridCorner(col + 1, r + 1, tile, originX, originY),
        gridCorner(col, r + 1, tile, originX, originY),
      ];
      tracePoly(ctx, quad);
      ctx.fillStyle = (col + r) % 2 === 0 ? c.bg1 : c.bg2;
      ctx.fill();
      ctx.strokeStyle = c.borderSubtle;
      ctx.stroke();
    }
  }

  // Back-left and back-right walls
  const backCorner = gridCorner(0, 0, tile, originX, originY);
  const leftCorner = gridCorner(0, rows, tile, originX, originY);
  const rightCorner = gridCorner(cols, 0, tile, originX, originY);

  const leftWall = [
    leftCorner,
    backCorner,
    { x: backCorner.x, y: backCorner.y - wallH },
    { x: leftCorner.x, y: leftCorner.y - wallH },
  ];
  tracePoly(ctx, leftWall);
  ctx.fillStyle = c.bg2;
  ctx.fill();
  ctx.strokeStyle = c.borderDefault;
  ctx.stroke();

  const rightWall = [
    backCorner,
    rightCorner,
    { x: rightCorner.x, y: rightCorner.y - wallH },
    { x: backCorner.x, y: backCorner.y - wallH },
  ];
  tracePoly(ctx, rightWall);
  ctx.fillStyle = c.bg1;
  ctx.fill();
  ctx.strokeStyle = c.borderDefault;
  ctx.stroke();

  // Baseboard accents
  const trimH = wallH * 0.1;
  ctx.fillStyle = c.bg3;
  tracePoly(ctx, [
    leftCorner,
    backCorner,
    { x: backCorner.x, y: backCorner.y - trimH },
    { x: leftCorner.x, y: leftCorner.y - trimH },
  ]);
  ctx.fill();
  tracePoly(ctx, [
    backCorner,
    rightCorner,
    { x: rightCorner.x, y: rightCorner.y - trimH },
    { x: backCorner.x, y: backCorner.y - trimH },
  ]);
  ctx.fill();

  // Door on the back-right wall
  const doorH = wallH * 0.76;
  const halfSpan = tile * 0.28;
  const dLeft = { x: door.x - halfSpan, y: door.y - halfSpan * 0.5 };
  const dRight = { x: door.x + halfSpan, y: door.y + halfSpan * 0.5 };
  const doorFrame = [
    dLeft,
    dRight,
    { x: dRight.x, y: dRight.y - doorH },
    { x: dLeft.x, y: dLeft.y - doorH },
  ];
  tracePoly(ctx, doorFrame);
  ctx.fillStyle = c.bg0;
  ctx.fill();
  ctx.strokeStyle = c.borderStrong;
  ctx.lineWidth = 1.5;
  ctx.stroke();

  const inset = 0.12;
  const pLeft = {
    x: dLeft.x + (dRight.x - dLeft.x) * inset,
    y: dLeft.y + (dRight.y - dLeft.y) * inset,
  };
  const pRight = {
    x: dRight.x - (dRight.x - dLeft.x) * inset,
    y: dRight.y - (dRight.y - dLeft.y) * inset,
  };
  const panelH = doorH * (1 - inset);
  tracePoly(ctx, [
    pLeft,
    pRight,
    { x: pRight.x, y: pRight.y - panelH },
    { x: pLeft.x, y: pLeft.y - panelH },
  ]);
  ctx.fillStyle = c.bg3;
  ctx.fill();
  ctx.strokeStyle = c.borderDefault;
  ctx.lineWidth = 1;
  ctx.stroke();

  // Door handle
  ctx.beginPath();
  ctx.arc(
    pLeft.x + (pRight.x - pLeft.x) * 0.25,
    pLeft.y + (pRight.y - pLeft.y) * 0.25 - panelH * 0.48,
    Math.max(1.5, tile * 0.025),
    0,
    Math.PI * 2,
  );
  ctx.fillStyle = c.inkSecondary;
  ctx.fill();

  ctx.restore();
}

export function drawDesksBack(ctx, layout, tokens, time, opts) {
  const c = palette(tokens);
  const { desks } = resolveGeometry(layout, opts);
  if (desks.length === 0) return;

  ctx.save();
  ctx.lineJoin = 'round';
  ctx.lineCap = 'round';

  for (const desk of desks) {
    const s = desk.w;
    const cx = desk.x;
    const cy = desk.y;

    // Ergonomic chair behind the desk
    const chairX = cx - s * 0.14;
    const chairY = cy - s * 0.12;

    // Chair caster base
    ctx.strokeStyle = c.borderDefault;
    ctx.lineWidth = Math.max(1.5, s * 0.022);
    ctx.beginPath();
    ctx.moveTo(chairX - s * 0.1, chairY + s * 0.11);
    ctx.lineTo(chairX + s * 0.1, chairY + s * 0.11);
    ctx.moveTo(chairX, chairY + s * 0.06);
    ctx.lineTo(chairX, chairY + s * 0.14);
    ctx.stroke();

    // Seat cushion
    const seat = isoBoxPoints(chairX, chairY + s * 0.03, s * 0.12, s * 0.11);
    tracePoly(ctx, seat);
    ctx.fillStyle = c.bg3;
    ctx.fill();
    ctx.strokeStyle = c.borderDefault;
    ctx.lineWidth = 1;
    ctx.stroke();

    // Ergonomic curved backrest
    const backW = s * 0.13;
    const backH = s * 0.2;
    const backTopY = chairY - backH;
    ctx.beginPath();
    ctx.moveTo(chairX - backW * 0.85, chairY);
    ctx.quadraticCurveTo(chairX - backW, chairY - backH * 0.55, chairX - backW * 0.55, backTopY);
    ctx.lineTo(chairX + backW * 0.45, backTopY - s * 0.03);
    ctx.quadraticCurveTo(chairX + backW * 0.75, chairY - backH * 0.45, chairX + backW * 0.55, chairY - s * 0.02);
    ctx.closePath();
    ctx.fillStyle = c.bg3;
    ctx.fill();
    ctx.strokeStyle = c.borderStrong;
    ctx.stroke();

    // Lumbar ridge line
    ctx.beginPath();
    ctx.moveTo(chairX - backW * 0.55, chairY - backH * 0.42);
    ctx.lineTo(chairX + backW * 0.42, chairY - backH * 0.48);
    ctx.strokeStyle = c.borderSubtle;
    ctx.stroke();

    // Desk slab (isometric top + front thickness + legs)
    const deskX = cx + s * 0.08;
    const deskY = cy + s * 0.02;
    const topPts = isoBoxPoints(deskX, deskY, s * 0.26, s * 0.18);
    const thick = s * 0.055;
    const legH = s * 0.2;

    // Desk legs
    ctx.strokeStyle = c.borderDefault;
    ctx.lineWidth = Math.max(1.5, s * 0.025);
    for (const pt of topPts) {
      ctx.beginPath();
      ctx.moveTo(pt.x, pt.y + thick * 0.5);
      ctx.lineTo(pt.x, pt.y + legH);
      ctx.stroke();
    }

    // Front-left apron
    tracePoly(ctx, [
      topPts[1],
      topPts[0],
      { x: topPts[0].x, y: topPts[0].y + thick },
      { x: topPts[1].x, y: topPts[1].y + thick },
    ]);
    ctx.fillStyle = c.bg2;
    ctx.fill();
    ctx.strokeStyle = c.borderDefault;
    ctx.lineWidth = 1;
    ctx.stroke();

    // Front-right apron
    tracePoly(ctx, [
      topPts[0],
      topPts[3],
      { x: topPts[3].x, y: topPts[3].y + thick },
      { x: topPts[0].x, y: topPts[0].y + thick },
    ]);
    ctx.fillStyle = c.bg1;
    ctx.fill();
    ctx.strokeStyle = c.borderDefault;
    ctx.stroke();

    // Tabletop surface
    tracePoly(ctx, topPts);
    ctx.fillStyle = c.bg3;
    ctx.fill();
    ctx.strokeStyle = c.borderStrong;
    ctx.stroke();
  }

  ctx.restore();
}

function drawCoffeeMug(ctx, x, y, s, c, steamAlpha, t) {
  const mw = s * 0.065;
  const mh = s * 0.075;
  ctx.fillStyle = c.inkPrimary;
  ctx.fillRect(x, y, mw, mh);
  ctx.strokeStyle = c.borderStrong;
  ctx.lineWidth = 1;
  ctx.strokeRect(x, y, mw, mh);

  // Mug handle
  ctx.beginPath();
  ctx.arc(x + mw, y + mh * 0.5, mh * 0.3, -Math.PI * 0.5, Math.PI * 0.5);
  ctx.strokeStyle = c.inkSecondary;
  ctx.stroke();

  // Subtle rising steam curl
  ctx.save();
  ctx.globalAlpha = steamAlpha;
  ctx.strokeStyle = c.inkSecondary;
  ctx.lineWidth = 1;
  const sway = Math.sin(t * 0.004) * s * 0.015;
  ctx.beginPath();
  ctx.moveTo(x + mw * 0.5, y - s * 0.01);
  ctx.quadraticCurveTo(x + mw * 0.5 + sway, y - s * 0.05, x + mw * 0.5 - sway, y - s * 0.09);
  ctx.stroke();
  ctx.restore();
}

function drawWalkingAgent(ctx, x, y, s, c, pose) {
  const stride = Math.sin(pose.legPhase) * s * 0.07;
  const swing = -stride * 0.8;
  const headR = s * 0.065;
  const bodyTop = y - s * 0.24;
  const hipY = y - s * 0.08;

  ctx.save();
  ctx.globalAlpha = pose.alpha;
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';

  // Legs
  ctx.strokeStyle = c.inkMuted;
  ctx.lineWidth = Math.max(2, s * 0.036);
  ctx.beginPath();
  ctx.moveTo(x - s * 0.02, hipY);
  ctx.lineTo(x - s * 0.02 + stride, y + s * 0.04);
  ctx.moveTo(x + s * 0.02, hipY);
  ctx.lineTo(x + s * 0.02 - stride, y + s * 0.04);
  ctx.stroke();

  // Torso
  ctx.fillStyle = c.bg3;
  ctx.strokeStyle = c.borderStrong;
  ctx.lineWidth = 1.2;
  tracePoly(ctx, [
    { x: x - s * 0.07, y: bodyTop },
    { x: x + s * 0.07, y: bodyTop },
    { x: x + s * 0.05, y: hipY },
    { x: x - s * 0.05, y: hipY },
  ]);
  ctx.fill();
  ctx.stroke();

  // Swinging arms
  ctx.strokeStyle = c.inkSecondary;
  ctx.lineWidth = Math.max(1.8, s * 0.03);
  ctx.beginPath();
  ctx.moveTo(x - s * 0.06, bodyTop + s * 0.03);
  ctx.lineTo(x - s * 0.07 + swing, hipY + s * 0.01);
  ctx.moveTo(x + s * 0.06, bodyTop + s * 0.03);
  ctx.lineTo(x + s * 0.07 - swing, hipY + s * 0.01);
  ctx.stroke();

  // Head
  ctx.beginPath();
  ctx.arc(x, bodyTop - headR * 0.9, headR, 0, Math.PI * 2);
  ctx.fillStyle = c.inkSecondary;
  ctx.fill();
  ctx.strokeStyle = c.borderStrong;
  ctx.lineWidth = 1;
  ctx.stroke();

  ctx.restore();
}

export function drawAgents(ctx, layout, tokens, time, opts) {
  const c = palette(tokens);
  const { desks, door } = resolveGeometry(layout, opts);
  const t = typeof time === 'number' && Number.isFinite(time) ? time : 0;

  for (const desk of desks) {
    const s = desk.w;
    const walkT = deskWalk(desk, opts);

    if (walkT !== null) {
      if (walkT >= 1) continue;
      const pose = walkPose(walkT);
      if (pose.alpha <= 0) continue;
      const wx = desk.x + (door.x - desk.x) * pose.progress;
      const wy = desk.y + (door.y - desk.y) * pose.progress - pose.bob * s * 0.08;
      drawWalkingAgent(ctx, wx, wy, s, c, pose);
      continue;
    }

    const state = deskState(desk, opts);
    if (state === 'offline' || state === 'gone') continue;

    const ax = desk.x - s * 0.1;
    const ay = desk.y - s * 0.1;
    const headR = s * 0.068;

    ctx.save();
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';

    if (state === 'working') {
      const bob = Math.sin(t * 0.008) * s * 0.008;
      const leftType = Math.sin(t * 0.02) * s * 0.025;
      const rightType = Math.cos(t * 0.02) * s * 0.025;

      // Upright torso
      tracePoly(ctx, [
        { x: ax - s * 0.08, y: ay - s * 0.13 },
        { x: ax + s * 0.08, y: ay - s * 0.13 },
        { x: ax + s * 0.06, y: ay + s * 0.03 },
        { x: ax - s * 0.06, y: ay + s * 0.03 },
      ]);
      ctx.fillStyle = c.bg3;
      ctx.fill();
      ctx.strokeStyle = c.borderStrong;
      ctx.lineWidth = 1.2;
      ctx.stroke();

      // Working collar accent
      ctx.beginPath();
      ctx.moveTo(ax - s * 0.05, ay - s * 0.12);
      ctx.lineTo(ax + s * 0.05, ay - s * 0.12);
      ctx.strokeStyle = c.ok;
      ctx.lineWidth = Math.max(1.5, s * 0.022);
      ctx.stroke();

      // Animated typing arms reaching onto desk
      ctx.strokeStyle = c.inkSecondary;
      ctx.lineWidth = Math.max(2, s * 0.032);
      ctx.beginPath();
      ctx.moveTo(ax - s * 0.06, ay - s * 0.09);
      ctx.lineTo(ax + s * 0.04, ay - s * 0.01 + leftType);
      ctx.lineTo(ax + s * 0.11, ay + s * 0.01 + leftType * 0.6);
      ctx.moveTo(ax + s * 0.06, ay - s * 0.09);
      ctx.lineTo(ax + s * 0.11, ay - s * 0.04 + rightType);
      ctx.lineTo(ax + s * 0.16, ay - s * 0.01 + rightType * 0.6);
      ctx.stroke();

      // Head
      ctx.beginPath();
      ctx.arc(ax + s * 0.01, ay - s * 0.2 + bob, headR, 0, Math.PI * 2);
      ctx.fillStyle = c.inkPrimary;
      ctx.fill();
      ctx.strokeStyle = c.borderStrong;
      ctx.lineWidth = 1;
      ctx.stroke();
    } else if (state === 'tool') {
      // Lean forward toward the monitor
      const leanX = s * 0.06;
      const leanY = s * 0.025;

      tracePoly(ctx, [
        { x: ax - s * 0.06 + leanX, y: ay - s * 0.12 + leanY },
        { x: ax + s * 0.09 + leanX, y: ay - s * 0.11 + leanY },
        { x: ax + s * 0.05, y: ay + s * 0.03 },
        { x: ax - s * 0.07, y: ay + s * 0.03 },
      ]);
      ctx.fillStyle = c.bg3;
      ctx.fill();
      ctx.strokeStyle = c.borderStrong;
      ctx.lineWidth = 1.2;
      ctx.stroke();

      // Tool accent shoulder stripe
      ctx.beginPath();
      ctx.moveTo(ax - s * 0.04 + leanX, ay - s * 0.11 + leanY);
      ctx.lineTo(ax + s * 0.07 + leanX, ay - s * 0.1 + leanY);
      ctx.strokeStyle = c.accent;
      ctx.lineWidth = Math.max(1.5, s * 0.024);
      ctx.stroke();

      // Braced forward arms
      ctx.strokeStyle = c.inkSecondary;
      ctx.lineWidth = Math.max(2, s * 0.032);
      ctx.beginPath();
      ctx.moveTo(ax + s * 0.05 + leanX, ay - s * 0.08 + leanY);
      ctx.lineTo(ax + s * 0.14 + leanX, ay + s * 0.01);
      ctx.moveTo(ax - s * 0.02 + leanX, ay - s * 0.08 + leanY);
      ctx.lineTo(ax + s * 0.09 + leanX, ay + s * 0.02);
      ctx.stroke();

      // Forward-pitched head
      ctx.beginPath();
      ctx.arc(ax + s * 0.03 + leanX, ay - s * 0.18 + leanY, headR, 0, Math.PI * 2);
      ctx.fillStyle = c.inkPrimary;
      ctx.fill();
      ctx.strokeStyle = c.accent;
      ctx.lineWidth = 1.2;
      ctx.stroke();
    } else if (state === 'waiting') {
      // Lean back with coffee mug, alert warn trim
      const reclineX = -s * 0.045;
      const reclineY = -s * 0.01;

      tracePoly(ctx, [
        { x: ax - s * 0.08 + reclineX, y: ay - s * 0.14 + reclineY },
        { x: ax + s * 0.07 + reclineX, y: ay - s * 0.13 + reclineY },
        { x: ax + s * 0.06, y: ay + s * 0.03 },
        { x: ax - s * 0.06, y: ay + s * 0.03 },
      ]);
      ctx.fillStyle = c.bg3;
      ctx.fill();
      ctx.strokeStyle = c.borderStrong;
      ctx.lineWidth = 1.2;
      ctx.stroke();

      ctx.beginPath();
      ctx.moveTo(ax - s * 0.05 + reclineX, ay - s * 0.13 + reclineY);
      ctx.lineTo(ax + s * 0.04 + reclineX, ay - s * 0.12 + reclineY);
      ctx.strokeStyle = c.warn;
      ctx.lineWidth = Math.max(1.5, s * 0.024);
      ctx.stroke();

      // Arm holding coffee mug
      ctx.strokeStyle = c.inkSecondary;
      ctx.lineWidth = Math.max(2, s * 0.03);
      ctx.beginPath();
      ctx.moveTo(ax + s * 0.04 + reclineX, ay - s * 0.08 + reclineY);
      ctx.lineTo(ax + s * 0.11, ay - s * 0.07);
      ctx.stroke();

      drawCoffeeMug(ctx, ax + s * 0.1, ay - s * 0.11, s, c, 0.5, t);

      // Head tilted back slightly
      ctx.beginPath();
      ctx.arc(ax + reclineX, ay - s * 0.21 + reclineY, headR, 0, Math.PI * 2);
      ctx.fillStyle = c.inkPrimary;
      ctx.fill();
      ctx.strokeStyle = c.warn;
      ctx.lineWidth = 1.2;
      ctx.stroke();
    } else {
      // Idle: relaxed lean back with coffee mug
      const reclineX = -s * 0.065;
      const reclineY = -s * 0.02;

      tracePoly(ctx, [
        { x: ax - s * 0.08 + reclineX, y: ay - s * 0.13 + reclineY },
        { x: ax + s * 0.06 + reclineX, y: ay - s * 0.12 + reclineY },
        { x: ax + s * 0.06, y: ay + s * 0.03 },
        { x: ax - s * 0.06, y: ay + s * 0.03 },
      ]);
      ctx.fillStyle = c.bg3;
      ctx.fill();
      ctx.strokeStyle = c.borderDefault;
      ctx.lineWidth = 1.2;
      ctx.stroke();

      ctx.beginPath();
      ctx.moveTo(ax - s * 0.05 + reclineX, ay - s * 0.12 + reclineY);
      ctx.lineTo(ax + s * 0.03 + reclineX, ay - s * 0.11 + reclineY);
      ctx.strokeStyle = c.inkSecondary;
      ctx.lineWidth = Math.max(1.5, s * 0.02);
      ctx.stroke();

      // Relaxed arm holding coffee mug
      ctx.strokeStyle = c.inkMuted;
      ctx.lineWidth = Math.max(2, s * 0.03);
      ctx.beginPath();
      ctx.moveTo(ax + s * 0.03 + reclineX, ay - s * 0.07 + reclineY);
      ctx.lineTo(ax + s * 0.09, ay - s * 0.05);
      ctx.stroke();

      drawCoffeeMug(ctx, ax + s * 0.08, ay - s * 0.09, s, c, 0.35, t);

      // Head
      ctx.beginPath();
      ctx.arc(ax + reclineX - s * 0.01, ay - s * 0.2 + reclineY, headR, 0, Math.PI * 2);
      ctx.fillStyle = c.inkSecondary;
      ctx.fill();
      ctx.strokeStyle = c.borderDefault;
      ctx.lineWidth = 1;
      ctx.stroke();
    }

    ctx.restore();
  }
}

function monitorFrame(desk, dx = 0, dy = 0) {
  const s = desk.w;
  const mx = desk.x + s * 0.14 + dx;
  const my = desk.y - s * 0.05 + dy;
  const mw = s * 0.38;
  const mh = s * 0.25;
  return {
    mx,
    my,
    mw,
    mh,
    left: mx - mw * 0.5,
    top: my - mh * 0.5,
  };
}

function drawBadge(ctx, cx, cy, text, colour, s, c) {
  const fontSize = Math.max(9, Math.round(s * 0.11));
  const padX = Math.max(4, s * 0.055);
  const badgeH = fontSize + Math.max(5, s * 0.06);
  const badgeW = Math.max(s * 0.34, text.length * fontSize * 0.62 + padX * 2);
  const bx = cx - badgeW * 0.5;
  const by = cy - badgeH * 0.5;

  ctx.save();
  ctx.globalAlpha = 0.92;
  ctx.fillStyle = c.bg0;
  ctx.fillRect(bx, by, badgeW, badgeH);
  ctx.globalAlpha = 1;
  ctx.strokeStyle = colour;
  ctx.lineWidth = 1.2;
  ctx.strokeRect(bx, by, badgeW, badgeH);

  ctx.fillStyle = colour;
  ctx.font = `600 ${fontSize}px ${c.mono}`;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText(text, cx, cy + 0.5);
  ctx.restore();
}

function drawNamePlate(ctx, desk, opts, c) {
  const state = deskState(desk, opts);
  if (state === 'gone') return;
  const s = desk.w;
  const fontSize = Math.max(9, Math.round(s * 0.1));
  const name = desk.key.length > 16 ? `${desk.key.slice(0, 15)}…` : desk.key;
  const w = name.length * fontSize * 0.62 + 8;
  const h = fontSize + 5;
  const cy = desk.y + s * 0.44;

  ctx.save();
  ctx.globalAlpha = 0.85;
  ctx.fillStyle = c.bg0;
  ctx.fillRect(desk.x - w * 0.5, cy - h * 0.5, w, h);
  ctx.globalAlpha = 1;
  ctx.fillStyle = state === 'offline' ? c.inkMuted : c.inkSecondary;
  ctx.font = `${fontSize}px ${c.mono}`;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText(name, desk.x, cy + 0.5);
  ctx.restore();
}

export function drawFront(ctx, layout, tokens, time, opts) {
  const c = palette(tokens);
  const { desks } = resolveGeometry(layout, opts);
  if (desks.length === 0) return;

  const t = typeof time === 'number' && Number.isFinite(time) ? time : 0;
  const chromatic = !opts || opts.chromatic !== false;

  const badges = [];
  for (const desk of desks) {
    const s = desk.w;
    const state = deskState(desk, opts);
    const frame = monitorFrame(desk);
    const inset = Math.max(2, s * 0.025);
    const sx = frame.left + inset;
    const sy = frame.top + inset;
    const sw = frame.mw - inset * 2;
    const sh = frame.mh - inset * 2;

    ctx.save();
    ctx.lineJoin = 'round';
    ctx.lineCap = 'round';

    // Monitor stand
    ctx.fillStyle = c.bg2;
    ctx.fillRect(frame.mx - s * 0.03, frame.top + frame.mh, s * 0.06, s * 0.065);
    ctx.fillStyle = c.borderDefault;
    ctx.fillRect(frame.mx - s * 0.09, frame.top + frame.mh + s * 0.055, s * 0.18, s * 0.025);

    // Outer bezel
    ctx.fillStyle = c.bg1;
    ctx.fillRect(frame.left, frame.top, frame.mw, frame.mh);
    ctx.strokeStyle = c.borderStrong;
    ctx.lineWidth = 1.2;
    ctx.strokeRect(frame.left, frame.top, frame.mw, frame.mh);

    // Dark screen base
    ctx.fillStyle = c.bg0;
    ctx.fillRect(sx, sy, sw, sh);

    if (state === 'working') {
      // Soft screen glow
      ctx.save();
      ctx.globalAlpha = 0.16;
      ctx.fillStyle = c.ok;
      ctx.fillRect(sx, sy, sw, sh);
      ctx.restore();

      // Bright scrolling lines in tokens.ok, offset by time
      ctx.globalAlpha = 1;
      ctx.fillStyle = c.ok;
      ctx.strokeStyle = c.ok;
      ctx.lineWidth = Math.max(1, s * 0.016);
      const lineCount = 4;
      const scroll = ((t * 0.004) % 1 + 1) % 1;
      for (let i = 0; i < lineCount; i += 1) {
        const frac = (i + scroll) / lineCount;
        const ly = sy + sh * (0.14 + frac * 0.72);
        const len = sw * (0.35 + 0.45 * Math.abs(Math.sin(i * 1.7 + Math.floor(t * 0.004))));
        ctx.beginPath();
        ctx.moveTo(sx + sw * 0.08, ly);
        ctx.lineTo(sx + sw * 0.08 + len, ly);
        ctx.stroke();
      }
      // Bright cursor block
      const curY = sy + sh * 0.78;
      ctx.fillRect(sx + sw * 0.08, curY, sw * 0.12, Math.max(1.5, sh * 0.1));
    } else if (state === 'tool') {
      // Accent wash + active tool display in tokens.accent
      ctx.save();
      ctx.globalAlpha = 0.2;
      ctx.fillStyle = c.accent;
      ctx.fillRect(sx, sy, sw, sh);
      ctx.restore();

      ctx.globalAlpha = 1;
      ctx.fillStyle = c.accent;
      ctx.strokeStyle = c.accent;
      ctx.lineWidth = Math.max(1.2, s * 0.018);

      // Tool header bar + animated progress fill
      ctx.fillRect(sx + sw * 0.08, sy + sh * 0.14, sw * 0.84, Math.max(2, sh * 0.14));
      const pulse = 0.25 + 0.65 * (0.5 + 0.5 * Math.sin(t * 0.008));
      ctx.fillRect(sx + sw * 0.08, sy + sh * 0.44, sw * 0.84 * pulse, Math.max(2, sh * 0.16));
      ctx.beginPath();
      ctx.moveTo(sx + sw * 0.08, sy + sh * 0.76);
      ctx.lineTo(sx + sw * 0.72, sy + sh * 0.76);
      ctx.stroke();
    } else if (state === 'waiting') {
      // Dim screensaver using globalAlpha below 1
      ctx.save();
      ctx.globalAlpha = 0.35;
      ctx.fillStyle = c.inkSecondary;
      ctx.strokeStyle = c.inkSecondary;
      const driftX = sx + sw * (0.25 + 0.5 * (0.5 + 0.5 * Math.sin(t * 0.0018)));
      const driftY = sy + sh * (0.3 + 0.4 * (0.5 + 0.5 * Math.cos(t * 0.0014)));
      ctx.beginPath();
      ctx.arc(driftX, driftY, Math.max(2, sh * 0.14), 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();

      // Subtle warn bezel indicator
      ctx.save();
      ctx.globalAlpha = 0.8;
      ctx.fillStyle = c.warn;
      ctx.fillRect(frame.left + frame.mw - inset - 3, frame.top + frame.mh - inset, 3, 2);
      ctx.restore();
    } else if (state === 'idle') {
      // Dim screensaver using globalAlpha below 1
      ctx.save();
      ctx.globalAlpha = 0.25;
      ctx.fillStyle = c.inkSecondary;
      ctx.strokeStyle = c.inkSecondary;
      const driftX = sx + sw * (0.2 + 0.6 * (0.5 + 0.5 * Math.sin(t * 0.0012)));
      const driftY = sy + sh * 0.5;
      ctx.beginPath();
      ctx.arc(driftX, driftY, Math.max(1.8, sh * 0.12), 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    } else {
      // offline and gone: monitor off, no bright fill
      ctx.strokeStyle = c.borderSubtle;
      ctx.lineWidth = 1;
      ctx.strokeRect(sx, sy, sw, sh);

      ctx.save();
      ctx.globalAlpha = 0.35;
      ctx.fillStyle = c.inkMuted;
      ctx.fillRect(frame.left + frame.mw - inset - 3, frame.top + frame.mh - inset, 3, 2);
      ctx.restore();
    }

    // Foreground status badges
    const badgeY = desk.y - s * 0.44;
    if (state === 'waiting') {
      badges.push([desk.x, badgeY, 'needs you', c.warn, s]);
    } else if (state === 'tool') {
      const label = deskLabel(desk, opts) || 'tool';
      badges.push([desk.x, badgeY, label, c.accent, s]);
    }

    ctx.restore();
  }

  // Name plates go on after every desk, so a nearer desk never covers one.
  for (const desk of desks) {
    drawNamePlate(ctx, desk, opts, c);
  }
  // Badges go last: a status must not hide behind the plate of the row above.
  for (const [x, y, text, colour, s] of badges) {
    drawBadge(ctx, x, y, text, colour, s, c);
  }

  // Optional 1 px chromatic offset strokes on the front layer only
  if (chromatic) {
    ctx.save();
    ctx.globalCompositeOperation = 'lighter';
    ctx.globalAlpha = 0.35;
    ctx.lineWidth = 1;

    for (const desk of desks) {
      const leftShift = monitorFrame(desk, -1, 0);
      ctx.strokeStyle = c.crit;
      tracePoly(ctx, [
        { x: leftShift.left, y: leftShift.top },
        { x: leftShift.left + leftShift.mw, y: leftShift.top },
        { x: leftShift.left + leftShift.mw, y: leftShift.top + leftShift.mh },
        { x: leftShift.left, y: leftShift.top + leftShift.mh },
      ]);
      ctx.stroke();

      const rightShift = monitorFrame(desk, 1, 0);
      ctx.strokeStyle = c.accent;
      tracePoly(ctx, [
        { x: rightShift.left, y: rightShift.top },
        { x: rightShift.left + rightShift.mw, y: rightShift.top },
        { x: rightShift.left + rightShift.mw, y: rightShift.top + rightShift.mh },
        { x: rightShift.left, y: rightShift.top + rightShift.mh },
      ]);
      ctx.stroke();
    }

    ctx.restore();
  }
}
