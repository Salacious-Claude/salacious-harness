// Snow drift and a living Christmas village along the bottom of each Mission
// Control pane. mc_snowlife.js simulates the village; this file draws it as inline
// SVG and runs the one shared timer. mc_snowplay.css holds visibility and the slow
// ambient effects (twinkling lights, chimney smoke, window glow).

import { create, step, resize, HEIGHT, GROUND_Y } from './mc_snowlife.js';

const LAYER_CLASS = 'mc-snowplay-layer';
const STYLE_ID = 'mc-snowplay-css';
const STYLE_HREF = 'mc_snowplay.css';
const TERMINAL_SELECTOR = '#terminal';
const SNOW_CLASS = 'mc-snow';
const STILL_QUERY = '(prefers-reduced-motion: reduce)';
const SVG_NS = 'http://www.w3.org/2000/svg';
const TICK_MS = 33;

// One village spans the whole pane; a hidden (0px) pane has none yet.
export function sceneCount(width) {
  return Number(width) > 0 ? 1 : 0;
}

// ---- art ----
// A piece of art is a spec [tag, attrs, ...children] that mount() turns into nodes.
// attrs.ref names a node for later updates, attrs.phase shifts its CSS animation.

const clamp01 = (v) => Math.max(0, Math.min(1, v));
const num = (v) => Math.round(v * 100) / 100;
const at = (x, y, ...kids) => ['g', { transform: `translate(${num(x)} ${num(y)})` }, ...kids];
const part = (ref, ...kids) => ['g', { ref }, ...kids];
const path = (d, fill, more) => ['path', { d, fill, ...more }];
const line = (d, stroke, width) => ['path', { d, fill: 'none', stroke, 'stroke-width': width, 'stroke-linecap': 'round' }];
const dot = (cx, cy, r, fill, more) => ['circle', { cx, cy, r, fill, ...more }];
const SNOW = Object.freeze({ stroke: '#a9c3dc', 'stroke-width': 0.8 });

function mount(doc, [tag, attrs, ...kids], refs) {
  const el = doc.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (name === 'ref') refs[value] = { el, last: {} };
    else if (name === 'phase') el.style.setProperty('--mc-play-phase', `-${value}s`);
    else el.setAttribute(name, String(value));
  }
  for (const kid of kids) el.appendChild(mount(doc, kid, refs));
  return el;
}

// ---- art: actors, feet at 0,0, facing right ----

const santaHat = () => [
  path('M5.5 -26.5Q4.5 -33 -1 -33Q-6.5 -32.5 -8.5 -26Q-6.5 -28.5 -5.5 -26.5Z', '#d8443c'),
  path('M-6 -28h12v2.2h-12z', '#ffffff'),
  dot(-8.6, -25.2, 1.7, '#ffffff'),
];
const bobbleHat = (color) => [
  path('M-5.5 -26.5Q-5 -32.5 0 -32.5Q5 -32.5 5.5 -26.5Z', color),
  path('M-6 -28h12v2.2h-12z', '#ffffff'),
  dot(0, -32.5, 1.7, '#ffffff'),
];
const elfHat = (color, skin) => [
  path('M-5.5 -26.5Q-4 -33 -7 -38Q4 -35 5.5 -26.5Z', color),
  path('M-6 -28h12v2.2h-12z', '#ffffff'),
  dot(-7, -38, 1.5, '#f1c40f'),
  path('M-4.5 -25L-8.5 -27L-5 -22.5Z', skin),
];

const giftBox = (w, h, color, ribbon) => [
  path(`M${num(-w / 2)} 0v${-h}h${w}v${h}z`, color),
  path(`M-.6 0v${-h}h1.2v${h}z`, ribbon),
  line(`M0 ${-h}l-1.6 -1.4M0 ${-h}l1.6 -1.4`, ribbon, 0.8),
];

// About 34px tall. The arm hangs from the shoulder, the legs swing from the hip.
function childArt({ coat, hat, scarf, skin, santaHat: santa }, kind) {
  const topping = kind === 'elf' ? elfHat(hat, skin) : santa ? santaHat() : bobbleHat(hat);
  const blade = (ref, x) => ['g', { ref }, line(`M${x} 8.6h6`, '#8fa3b8', 0.9)];
  return ['g', { ref: 'root' },
    part('sled',
      line('M-11 -.6h21q4 0 4 -4M-7 -.6v-4M6 -.6v-4', '#7a5236', 1.2),
      path('M-11 -5.6h22v1.8h-22z', '#d8443c'),
      part('rope', line('M14 -4.6L22 -12', '#7a5236', 0.6))),
    at(-3, -8, part('legA', path('M-2 0h4v6h-4z', '#2f3b52'), path('M-3 5h5v3h-5z', '#5a3b28'), blade('bladeA', -3.5))),
    at(3, -8, part('legB', path('M-2 0h4v6h-4z', '#2f3b52'), path('M-2 5h6v3h-6z', '#5a3b28'), blade('bladeB', -2))),
    at(-3, -17.5, part('backArm', line('M0 0V7', coat, 3.6), dot(0, 9, 2, scarf))),
    path('M-5 -20Q0 -22 5 -20L7.5 -6Q0 -4.5 -7.5 -6Z', coat),
    ['path', { d: 'M0.5 -20V-5.5', stroke: '#ffffff', 'stroke-opacity': 0.5, 'stroke-width': 0.8 }],
    dot(0, -25, 5, skin),
    dot(2.6, -25.3, 0.8, '#22303f'),
    dot(3, -23, 1, '#f08a80'),
    ['ellipse', { ref: 'mouth', class: 'mc-snowplay-mouth', cx: 4, cy: -21.8, rx: 1.05, ry: 1.25, fill: '#66352d' }],
    ...topping,
    path('M-5 -21.5h10v3h-10zM-5 -20h-3.500l-1.500 6h3z', scarf),
    part('stick', line('M7 -12L14 -.4h4', '#a8713a', 1.4)),
    part('gift', at(11.5, -13, ...giftBox(7, 6, '#d8443c', '#f4c542'))),
    at(3, -17.5, part('arm',
      line('M0 0V7', coat, 3.6),
      dot(0, 9, 2, scarf))),
    ['g', { ref: 'book', class: 'mc-snowplay-songbook' },
      path('M5 -16l4 1 4 -1v6l-4 1 -4 -1z', '#9b333a'),
      path('M5 -17l4 1 4 -1v5l-4 1 -4 -1z', '#fff2d5'),
      line('M9 -16v5', '#bb9a7f', 0.55)],
  ];
}

const leg = (ref, x, y, length, color, width) => at(x, y, part(ref, line(`M0 0V${length}`, color, width)));

function dogArt({ coat, scarf, santaHat: santa }) {
  return ['g', { ref: 'root' },
    leg('legA', 5, -5, 4.2, '#3b2f2a', 1.8),
    leg('legB', -5, -5, 4.2, '#3b2f2a', 1.8),
    at(-8, -9, part('tail', line('M0 0Q-4 -1.500 -4 -5.500', coat, 2))),
    path('M-8 -11.500h14q3 0 3 3v2q0 2.500 -3 2.500h-13q-3 0 -3 -3z', coat),
    leg('legC', 6.5, -5, 4.2, coat, 1.8),
    leg('legD', -6.5, -5, 4.2, coat, 1.8),
    dot(9.5, -13, 3.8, coat),
    path('M10 -13.500h4.500v3h-4.500z', coat),
    dot(14.6, -13, 0.9, '#22303f'),
    part('fetch', dot(16, -10.8, 2.2, '#ffffff', SNOW)),
    dot(10.6, -14.2, 0.7, '#22303f'),
    path('M6 -16l3 -.6l-1.500 6z', '#3b2f2a'),
    path('M5.500 -10.500l5.500 1.500l-.6 1.800l-5.500 -1.500z', scarf),
    ...(santa ? [at(9, 1, ['g', { transform: 'scale(.6)' }, ...santaHat()])] : []),
  ];
}

function penguinArt({ coat, scarf, skin, santaHat: santa }) {
  return ['g', { ref: 'root' },
    path('M-5 -1.500h5v1.500h-5zM1 -1.500h6v1.500h-6z', '#f08a2c'),
    path('M-6.500 -2Q-8.500 -19 0 -19.500Q8.500 -19 6.500 -2Q0 .5 -6.500 -2Z', coat),
    path('M-1.500 -2Q-2.500 -13 3 -13Q7.500 -12 5.800 -2.200Q2 -.8 -1.500 -2Z', skin),
    dot(3, -15.6, 1.4, '#ffffff'),
    dot(3.4, -15.6, 0.7, '#22303f'),
    path('M5.500 -15.500l4.500 1.200l-4.500 1.200z', '#f08a2c'),
    path('M-6.500 -12.800h13v2.200h-13z', scarf),
    at(-3, -9.5, part('flipper', line('M0 0L-2 5', '#33475b', 2.2))),
    ...(santa ? [at(0, 1, ['g', { transform: 'scale(.65)' }, ...santaHat()])] : []),
  ];
}

function reindeerArt({ coat, scarf, skin }) {
  return ['g', { ref: 'root' },
    leg('legA', 6, -11, 10, '#6d4522', 2.2),
    leg('legB', -7, -11, 10, '#6d4522', 2.2),
    path('M-10 -18.500h17q3 0 3 3v3q0 2.500 -3 2.500h-16q-3 0 -3 -3z', coat),
    leg('legC', 8, -11, 10, coat, 2.2),
    leg('legD', -8.5, -11, 10, coat, 2.2),
    dot(-11.5, -17.5, 1.6, '#ffffff'),
    path('M5 -17L10 -28h5l-3 12z', coat),
    path('M10 -29.500h7q3 0 3 2.500q0 2.500 -3 2.500h-7z', coat),
    dot(20, -27.2, 1.5, skin),
    dot(14.6, -27.8, 0.8, '#22303f'),
    line('M12 -29.500Q9 -33 10 -38M10.300 -34L7 -36M13.500 -29.500Q15 -33 14 -38M14.400 -34L17.500 -36', '#d9c8a9', 1.1),
    path('M6.500 -20l7 2l-.8 2.600l-7 -2z', scarf),
  ];
}

const ACTOR_ART = Object.freeze({ child: childArt, elf: childArt, dog: dogArt, penguin: penguinArt, reindeer: reindeerArt });

// ---- art: what the activities build ----
// Stage i of an activity is the part named grow<i>; it grows from nothing to full
// size while the progress runs through stages[i].

function snowmanArt() {
  return {
    stages: [[0, 0.35], [0.3, 0.6], [0.55, 0.85], [0.85, 1]],
    art: [
      at(0, 0, part('grow0', dot(0, -9, 9.5, '#ffffff', SNOW))),
      at(0, -16, part('grow1', dot(0, -6, 7, '#ffffff', SNOW), dot(0, -8, 0.9, '#33415a'), dot(0, -4.5, 0.9, '#33415a'))),
      at(0, -27, part('grow2', dot(0, -4, 5, '#ffffff', SNOW), dot(-2, -5, 0.8, '#22303f'), dot(1.5, -5, 0.8, '#22303f'))),
      at(0, -27, part('grow3',
        path('M-1 -4L-8 -3L-1 -2Z', '#f08a2c'),
        path('M-6 -8.5h12v1.6h-12zM-4 -14h8v5.5h-8z', '#3a4256'),
        path('M-5 -.5h10v2h-10z', '#d8443c'),
        line('M6 6L15 0M-6 6L-14 1', '#7a5236', 1.2))),
    ],
  };
}

// Rows of blocks under a dome: [bottom y, top y, half width below, half width above, blocks].
const IGLOO_ROWS = [[0, -9, 23, 21, 4], [-9, -17, 21, 14, 3]];

function iglooArt() {
  const shapes = [];
  for (const [y0, y1, w0, w1, n] of IGLOO_ROWS) {
    for (let k = 0; k < n; k++) {
      const edge = (w, i) => -w + (2 * w * i) / n;
      const mid = (edge(w0, k) + edge(w0, k + 1)) / 2;
      const px = (v) => (v - mid).toFixed(1);
      const h = y1 - y0;
      shapes.push([mid, y0,
        path(`M${px(edge(w0, k))} 0L${px(edge(w1, k))} ${h}L${px(edge(w1, k + 1))} ${h}L${px(edge(w0, k + 1))} 0Z`, '#ffffff', SNOW)]);
    }
  }
  shapes.push([0, -17, path('M-14 0Q0 -12 14 0Z', '#ffffff', SNOW)]);
  shapes.push([0, 0, path('M-7 0V-6Q0 -15 7 -6V0Z', '#dcebf8', SNOW), path('M-4.5 0V-5Q0 -11 4.5 -5V0Z', '#3d5a78')]);
  return {
    stages: shapes.map((_, i) => [i / shapes.length, (i + 1) / shapes.length]),
    art: shapes.map(([x, y, ...shape], i) => at(x, y, part('grow' + i, ...shape))),
  };
}

// Baubles hung on the tree one after the other: [x, y] from the foot of the tree.
const BAUBLES = [[-7, -8, '#ff4d4d'], [6, -11, '#ffd24d'], [-3, -16, '#4dd2ff'], [4, -20, '#ff8ad8'], [-3, -25, '#ffd24d'], [1, -30, '#ff4d4d']];

const decorateArt = () => ({
  stages: BAUBLES.map((_, i) => [i / BAUBLES.length, (i + 1) / BAUBLES.length]),
  art: BAUBLES.map(([x, y, color], i) => at(x, y, part('grow' + i, dot(0, 0, 1.8, color), dot(-0.5, -0.6, 0.5, '#ffffff')))),
});

const snowballArt = () => ({
  stages: [],
  art: [[-3.6, -1.8], [0, -1.8], [3.6, -1.8], [-1.8, -4.8], [1.8, -4.8]].map(([x, y]) => dot(x, y, 2.2, '#ffffff', SNOW)),
});

const hockeyArt = () => ({
  stages: [],
  art: [part('puck', path('M-2.4 -1.4h4.8v1.6h-4.8z', '#22303f'))],
});

// Carols, presents, sledding and strolling need nothing beyond the actors' own gear.
const ACTIVITY_ART = Object.freeze({
  snowman: snowmanArt, igloo: iglooArt, decorate: decorateArt, snowball: snowballArt, hockey: hockeyArt,
});

const PROP_ART = Object.freeze({
  snowball: () => dot(0, 0, 2.4, '#ffffff', { stroke: '#a9c3dc', 'stroke-width': 0.6 }),
  note: () => ['g', {}, dot(-1.2, 2, 1.5, '#ffd24d'), line('M.2 2V-3.5Q2.6 -3 2.6 -.6', '#ffd24d', 0.9)],
});

// ---- art: scenery ----

// The sledding slope is drawn flatter than it is simulated, so that a child on top
// of it still fits into the 48px scene.
const RISE = 0.68;
const slopeY = (y) => GROUND_Y - (GROUND_Y - y) * RISE;

const lit = (x, y, r, color, phase) => at(x, y, dot(0, 0, r, color, { class: 'mc-snowplay-twinkle', phase }));

// Overlapping triangles up to height h, each tipped with snow.
function firTiers(h, half, count, fill) {
  const rise = (h - 5) / count;
  const tiers = [];
  for (let i = 0; i < count; i++) {
    const base = -3 - i * rise;
    const wide = half * (1 - i / (count + 0.6));
    const top = Math.max(-h, base - rise * 1.6);
    const tip = (base - top) * 0.3;
    tiers.push(path(`M${num(-wide)} ${num(base)}L0 ${num(top)}L${num(wide)} ${num(base)}Z`, fill));
    tiers.push(path(`M${num(-wide * 0.3)} ${num(top + tip)}L0 ${num(top)}L${num(wide * 0.3)} ${num(top + tip)}Z`, '#ffffff'));
  }
  return tiers;
}

function hillArt({ x, w, h }) {
  const half = w / 2;
  return at(x, GROUND_Y, path(
    `M${num(-half)} 4Q${num(-half * 0.45)} ${-h} 0 ${-h}Q${num(half * 0.45)} ${-h} ${num(half)} 4Z`, '#cfe0f0'));
}

function slopeArt({ x, x2, h }) {
  const out = x > x2 ? 1 : -1;
  return at(0, 0, path(`M${num(x2)} 48V${GROUND_Y}L${num(x)} ${num(slopeY(GROUND_Y - h))}h${out * 60}V48Z`, '#eaf3fb', SNOW));
}

const pineArt = ({ x, w, h }) => at(x, GROUND_Y, path('M-1.2 -4h2.4v4h-2.4z', '#6b4a32'), ...firTiers(h, w / 2, 3, '#2f7a55'));

function cabinArt({ x, w, h, roofH, wall, door, panes }) {
  const half = w / 2;
  return at(x, GROUND_Y,
    path(`M${num(-half)} 0v${-h}h${w}v${h}z`, wall),
    path(`M${num(-half)} ${num(-h * 0.33)}h${w}M${num(-half)} ${num(-h * 0.66)}h${w}`, 'none', { stroke: '#000000', 'stroke-opacity': 0.18, 'stroke-width': 0.6 }),
    path(`M${num(door - 2.5)} 0v-8h5v8z`, '#4a2f1e'),
    dot(door + 1.4, -3.8, 0.5, '#f4c542'),
    ...panes.flatMap(({ dx, dy, glow, phase }) => [
      at(dx, dy,
        path('M-2.6 -2.6h5.2v5.2h-5.2z', '#4a2f1e'),
        path('M-2 -2h4v4h-4z', glow),
        path('M-1.6 -1.6h3.2v3.2h-3.2z', '#fff1b8', { class: 'mc-snowplay-glow', phase }),
        line('M0 -2V2M-2 0H2', '#4a2f1e', 0.5)),
    ]),
    path(`M${num(-half - 3)} ${-h}L0 ${num(-h - roofH)}L${num(half + 3)} ${-h}Z`, '#ffffff', SNOW));
}

// The chimney stands in front of the roof; three puffs of smoke rise out of it.
const smokeArt = ({ x, y, phase }) => at(x, y,
  ...[0, 1, 2].map((k) => at(k, -1 - k * 2.5, dot(0, 0, 2.2, '#dfe6ee', { class: 'mc-snowplay-smoke', phase: num(phase + k * 2) }))),
  path('M-1.8 0h3.6v5.5h-3.6z', '#8a4b3c'),
  path('M-2.3 -1h4.6v1.6h-4.6z', '#ffffff'));

function lightsArt({ bulbs }) {
  const wire = bulbs.map((b, i) => `${i ? 'L' : 'M'}${b.x} ${num(b.y - 0.6)}`).join('');
  return at(0, 0, line(wire, '#2f3b52', 0.5), ...bulbs.map((b) => lit(b.x, b.y, 1.1, b.color, b.phase)));
}

const wreathArt = ({ x, y }) => at(x, y,
  ['circle', { r: 2, fill: 'none', stroke: '#2e8b57', 'stroke-width': 1.3 }],
  path('M0 1.600l-1.800 -.8v2zM0 1.600l1.800 -.8v2z', '#d8443c'));

const lampArt = ({ x, h, glow, phase }) => at(x, GROUND_Y,
  line(`M0 0V${-h + 4}M-1.6 0h3.2`, '#33415a', 1.3),
  at(0, -h + 2, dot(0, 0, 3.6, glow, { 'fill-opacity': 0.35, class: 'mc-snowplay-glow', phase })),
  path(`M-1.700 ${-h + 4}l-.5 -4h4.400l-.5 4z`, glow),
  path(`M-2.800 ${-h}h5.600l-2.800 -2.200z`, '#33415a'));

const STAR = 'M0 -3L.8 -.9L3 -.9L1.300 .5L1.900 2.700L0 1.400L-1.900 2.700L-1.300 .5L-3 -.9L-.8 -.9Z';

const treeArt = ({ x, h, w, lights, star }) => at(x, GROUND_Y,
  path('M-1.800 -4h3.600v4h-3.600z', '#6b4a32'),
  ...firTiers(h, w / 2, 4, '#1f7a4a'),
  ...lights.map((l) => lit(l.dx, l.dy, 1.2, l.color, l.phase)),
  at(0, star.y - GROUND_Y, path(STAR, star.color, { class: 'mc-snowplay-twinkle', phase: star.phase })));

const caneArt = ({ x, h }) => {
  const hook = `M0 0V${-h + 2}q0 -2 2 -2t2 2`;
  return at(x, GROUND_Y, line(hook, '#ffffff', 1.8), ['path', { d: hook, fill: 'none', stroke: '#d8443c', 'stroke-width': 1.8, 'stroke-dasharray': '1.5 1.5' }]);
};

const pondArt = ({ x, w }) => at(x, GROUND_Y + 1,
  ['ellipse', { rx: num(w / 2), ry: 2.8, fill: '#a9d3ee', stroke: '#ffffff', 'stroke-width': 0.8 }],
  line(`M${num(-w * 0.3)} -.6h${num(w * 0.16)}M${num(w * 0.06)} 1h${num(w * 0.2)}`, '#e6f4fd', 0.6));

const netArt = ({ x, dir, h }) => at(x, GROUND_Y,
  line(`M${dir * 1.5} 0v${-h}M${dir * 3.2} 0v${-h}M0 ${-h * 0.66}h${dir * 4.6}M0 ${-h * 0.33}h${dir * 5.4}`, '#ffffff', 0.4),
  line(`M0 .6V${-h}h${dir * 4}L${dir * 6.5} .6`, '#d8443c', 1.1));

const SCENERY_ART = Object.freeze({
  hill: hillArt, slope: slopeArt, pine: pineArt, cabin: cabinArt, smoke: smokeArt, lights: lightsArt, wreath: wreathArt,
  lamp: lampArt, tree: treeArt, pond: pondArt, net: netArt, cane: caneArt,
  present: ({ x, w, h, color, ribbon }) => at(x, GROUND_Y, ...giftBox(w, h, color, ribbon)),
});

// Hills and slope, then the snow they stand in, then everything that stands on it.
function sceneryArt({ scenery, width }) {
  const far = (item) => item.type === 'hill' || item.type === 'slope';
  const draw = (item) => SCENERY_ART[item.type](item);
  const waves = 'q15 -1.600 30 0t30 0'.repeat(Math.ceil((width + 4) / 60));
  return ['g', {},
    ...scenery.filter(far).map(draw),
    path(`M-2 48V${GROUND_Y}${waves}V48Z`, '#ffffff'),
    ...scenery.filter((item) => !far(item)).map(draw)];
}

const DRIFT = '<svg viewBox="0 0 400 18" width="100%" height="18" preserveAspectRatio="none" focusable="false">'
  + '<path d="M0 18V9C30 3 62 4 96 9S150 14 184 8S250 1 290 6S352 13 400 5V18Z" fill="#dbe9f6"/>'
  + '<path d="M0 18V13C40 7 74 9 112 13S176 15 214 11S282 6 322 11S374 15 400 10V18Z" fill="#ffffff"/></svg>';

// ---- rendering: existing nodes only get new attribute values ----

function put(ref, name, value) {
  if (!ref || ref.last[name] === value) return;
  ref.last[name] = value;
  ref.el.setAttribute(name, value);
}
const turn = (ref, degrees) => put(ref, 'transform', `rotate(${Math.round(degrees)})`);
const move = (ref, x, y) => put(ref, 'transform', `translate(${num(x)} ${num(y)})`);
const show = (ref, on) => put(ref, 'display', on ? 'inline' : 'none');

const MOVING = Object.freeze({ walk: 28, carry: 24, skate: 20 });

// 0 hangs down, -90 points ahead, -180 straight up.
function armAngle(a, now) {
  switch (a.pose) {
    // The simulated ball flies from the first moment of the pose: swing and follow through.
    case 'throw': return a.poseT > 300 ? -165 : a.poseT > 150 ? -105 : -40;
    case 'wave': return -160 + 24 * Math.sin(now / 130);
    case 'build': return -80 + 25 * Math.sin(now / 250);
    case 'walk': return -25 * Math.sin(a.phase);
    case 'skate': return -40 + 14 * Math.sin(a.phase);
    case 'carry': return -70;
    case 'sing': return -60;
    case 'cheer': return -155;
    case 'highFive': return -145;
    case 'clap': return -80 - 16 * Math.sin(now / 105);
    case 'laugh': return -118 + 14 * Math.sin(now / 75);
    case 'sled': return -60;
    case 'hit': return -130;
    case 'dodge': return -105;
    default: return -10;
  }
}

function leanAngle(a, now) {
  if (a.kind === 'penguin') return a.pose === 'walk' ? 7 * Math.sin(a.phase) : 0;
  if (a.pose === 'hit') return -12;
  if (a.pose === 'dodge') return -23;
  if (a.pose === 'laugh') return -4 + 4 * Math.sin(now / 75);
  if (a.pose === 'skate') return 7;
  if (a.pose === 'sled') return a.y < GROUND_Y ? 10 : 0;
  return 0;
}

function drawActor({ refs, shift }, a, world) {
  const now = world.elapsed + shift;
  const act = a.state === 'act' ? world.activities.find((c) => c.id === a.activityId) : null;
  const doing = act ? act.type : '';
  const size = a.kind === 'elf' ? 0.8 : 1;
  const jump = a.pose === 'cheer' ? 6 * Math.sin(Math.PI * clamp01(a.poseT / 1000)) : 0;
  put(refs.root, 'transform', `translate(${num(a.x)} ${num(slopeY(a.y) - jump)}) scale(${a.dir < 0 ? -size : size} ${size})`
    + ` rotate(${Math.round(leanAngle(a, now))})`);
  const swing = (MOVING[a.pose] || 0) * Math.sin(a.phase);
  const sitting = a.pose === 'sled';
  const clapping = a.pose === 'clap';
  const clap = clapping ? Math.sin(now / 105) : 0;
  turn(refs.legA, sitting ? -75 : a.kind === 'reindeer' && clapping ? -23 + 17 * clap : swing);
  turn(refs.legB, sitting ? -75 : -swing);
  turn(refs.legC, -swing);
  turn(refs.legD, swing);
  turn(refs.tail, 18 * Math.sin(now / 110));
  turn(refs.flipper, clapping ? -55 + 25 * clap : 0);
  show(refs.fetch, !!a.fetch);
  if (!refs.arm) return;
  const singing = a.pose === 'sing';
  turn(refs.arm, armAngle(a, now));
  show(refs.backArm, singing || clapping || a.pose === 'cheer');
  if (singing || clapping || a.pose === 'cheer') {
    turn(refs.backArm, singing ? -68 : clapping ? -99 + 16 * clap : -188);
  }
  show(refs.mouth, singing || a.pose === 'laugh');
  if (singing) put(refs.mouth, 'ry', num(1.05 + 0.25 * Math.sin(a.phase * 3)));
  show(refs.book, singing);
  show(refs.gift, a.carrying);
  show(refs.stick, doing === 'hockey');
  show(refs.bladeA, doing === 'hockey');
  show(refs.bladeB, doing === 'hockey');
  show(refs.sled, doing === 'sled');
  show(refs.rope, !sitting);
  move(refs.sled, sitting ? 0 : -20, 0);
}

function drawActivity({ refs, stages }, act) {
  move(refs.root, act.puck ? 0 : act.x, act.puck ? 0 : GROUND_Y);
  if (act.puck) move(refs.puck, act.puck.x, act.puck.y + 1);
  stages.forEach(([from, to], i) => {
    put(refs['grow' + i], 'transform', `scale(${num(clamp01((act.progress - from) / (to - from)))})`);
  });
}

const drawProp = ({ refs }, prop) => move(refs.root, prop.x, prop.y);

function actorView(a, count) {
  const spec = ACTOR_ART[a.kind](a.look, a.kind);
  spec[1]['data-actor'] = a.id;
  return { spec, shift: count * 170 };
}

function activityView(act) {
  const make = ACTIVITY_ART[act.type];
  if (!make) return null;
  const { stages, art } = make();
  return { spec: part('root', ...art), stages };
}

function propView(prop) {
  const spec = part('root', PROP_ART[prop.type]());
  if (prop.type === 'note') {
    spec[1].class = 'mc-snowplay-note';
    spec[1]['data-singer'] = prop.fromId;
  }
  return { spec };
}

// Adds a node for every new item, updates the known ones, removes those that went.
function sync(play, group, items, makeView, draw) {
  const ids = new Set();
  for (const item of items) {
    let view = group.views.get(item.id);
    if (!view) {
      view = makeView(item, group.views.size);
      if (!view) continue;
      view.refs = {};
      view.el = mount(play.doc, view.spec, view.refs);
      draw(view, item, play.world);
      group.el.appendChild(view.el);
      group.views.set(item.id, view);
    } else draw(view, item, play.world);
    ids.add(item.id);
  }
  for (const [id, view] of group.views) {
    if (ids.has(id)) continue;
    view.el.remove();
    group.views.delete(id);
  }
}

function render(play) {
  const { world, groups } = play;
  sync(play, groups.activities, world.activities, activityView, drawActivity);
  sync(play, groups.actors, world.actors, actorView, drawActor);
  sync(play, groups.props, world.props, propView, drawProp);
}

// ---- layers ----

const plays = new WeakMap(); // pane -> play
const clocks = new WeakMap(); // document -> its one clock

const paneWidth = (pane) => Number(pane.clientWidth) || 0;
const hasClass = (el, name) => !!(el && el.classList && el.classList.contains(name));

function makeBox(doc, className, html) {
  const el = doc.createElement('div');
  el.className = className;
  el.innerHTML = html;
  return el;
}

// The one SVG of a layer: scenery at the back, then activities, actors and props.
function buildScene(play) {
  const { doc, layer } = play;
  const box = doc.createElement('div');
  box.className = 'mc-snowplay-scene';
  play.svg = mount(doc, ['svg', { focusable: 'false', height: HEIGHT }], {});
  play.groups = {};
  for (const name of ['scenery', 'activities', 'actors', 'props']) {
    const el = mount(doc, ['g', { class: 'mc-snowplay-' + name }], {});
    play.groups[name] = { el, views: new Map() };
    play.svg.appendChild(el);
  }
  box.appendChild(play.svg);
  layer.appendChild(box);
}

function drawScenery(play) {
  const { doc, svg, world, groups } = play;
  svg.setAttribute('width', String(world.width));
  svg.setAttribute('viewBox', `0 0 ${world.width} ${HEIGHT}`);
  if (play.scenery) play.scenery.remove();
  play.scenery = mount(doc, sceneryArt(world), {});
  groups.scenery.el.appendChild(play.scenery);
}

// Fits the village to the pane width: the first width above 0 creates the world, a
// later one resizes it, and the scenery is drawn anew only then.
function fit(play, width) {
  if (!sceneCount(width)) return;
  if (!play.world) {
    play.world = create(width, `pane-${play.index}`);
    buildScene(play);
  } else if (play.world.width !== width) resize(play.world, width);
  else return;
  drawScenery(play);
  render(play);
}

// A terminal inside a pane has its layer hidden by the stylesheet.
function isCovered(pane) {
  if (pane.id !== 'terminal') return false;
  for (let el = pane.parentNode; el; el = el.parentNode) if (hasClass(el, 'pane')) return true;
  return false;
}

function drop(clock, play) {
  clock.plays.delete(play);
  if (plays.get(play.pane) === play) plays.delete(play.pane);
  if (play.resizes) play.resizes.unobserve(play.pane);
  play.layer.remove();
}

function tick(clock) {
  const { doc, still } = clock;
  if (doc.hidden || !hasClass(doc.documentElement, SNOW_CLASS)) return;
  const live = [];
  for (const play of clock.plays) {
    if (!play.layer.isConnected) drop(clock, play);
    else if (!(still && still.matches)) {
      const width = paneWidth(play.pane);
      if (width > 0 && !isCovered(play.pane)) live.push([play, width]);
    }
  }
  // All widths are read before the first write, so a tick forces no extra layout.
  for (const [play, width] of live) {
    fit(play, width);
    step(play.world, TICK_MS);
    render(play);
  }
}

// One timer per document, however many panes it has.
function clockOf(doc) {
  let clock = clocks.get(doc);
  if (!clock) {
    const view = doc.defaultView || globalThis;
    clock = { doc, plays: new Set(), still: view.matchMedia ? view.matchMedia(STILL_QUERY) : null };
    clocks.set(doc, clock);
    view.setInterval(() => tick(clock), TICK_MS);
  }
  return clock;
}

// Adds the one layer of a pane; a pane that already has it is left alone.
export function attachSnowPlay(pane, index = 0) {
  if (!pane || typeof pane.appendChild !== 'function') return null;
  const known = plays.get(pane);
  if (known && known.layer.parentNode === pane) return known.layer;
  const n = Math.abs(Math.trunc(Number(index) || 0));
  const doc = pane.ownerDocument;
  const clock = clockOf(doc);
  if (known) drop(clock, known);
  const layer = doc.createElement('div');
  layer.className = LAYER_CLASS;
  layer.setAttribute('aria-hidden', 'true');
  // 37 shares no factor with 240, so 240 panes in a row all get their own phase.
  layer.style.setProperty('--mc-play-delay', `-${((10 + ((n * 37) % 240)) / 10).toFixed(1)}s`);
  layer.appendChild(makeBox(doc, 'mc-snowplay-drift', DRIFT));
  // The seed of the pane's world comes from its index, so every pane differs.
  const play = { index: n, doc, pane, layer, world: null, svg: null, groups: null, scenery: null, resizes: null };
  plays.set(pane, play);
  clock.plays.add(play);
  fit(play, paneWidth(pane));
  pane.appendChild(layer);
  return layer;
}

function ensureStyle(doc) {
  if (!doc.head || (doc.getElementById && doc.getElementById(STYLE_ID))) return;
  const link = doc.createElement('link');
  link.id = STYLE_ID;
  link.rel = 'stylesheet';
  link.href = STYLE_HREF;
  doc.head.appendChild(link);
}

export function installSnowPlay(root) {
  if (!root || typeof root.querySelectorAll !== 'function') return false;
  if (root.__mcSnowPlay) return true;
  root.__mcSnowPlay = true;
  const doc = root.ownerDocument || root;
  const view = doc.defaultView || globalThis;
  ensureStyle(doc);

  // A hidden pane is 0px wide: it gets its village here once it is shown.
  const resizes = view.ResizeObserver ? new view.ResizeObserver((entries) => {
    for (const { target } of entries) {
      const play = plays.get(target);
      if (play) fit(play, paneWidth(target));
    }
  }) : null;

  // A pane that was removed and dropped by the clock gets a new layer when it returns.
  let next = 0;
  const seen = new WeakSet();
  const attach = (pane) => {
    if (seen.has(pane) && plays.has(pane)) return;
    seen.add(pane);
    attachSnowPlay(pane, next++);
    if (!resizes) return;
    plays.get(pane).resizes = resizes;
    resizes.observe(pane);
  };

  for (const pane of root.querySelectorAll('.pane')) attach(pane);
  const terminal = root.querySelector(TERMINAL_SELECTOR);
  if (terminal) attach(terminal);

  if (view.MutationObserver) {
    new view.MutationObserver((records) => {
      for (const record of records) {
        for (const node of record.addedNodes) {
          if (hasClass(node, 'pane') || node.id === 'terminal') attach(node);
          if (!node.firstElementChild) continue;
          for (const pane of node.querySelectorAll('.pane')) attach(pane);
          const inner = node.querySelector(TERMINAL_SELECTOR);
          if (inner) attach(inner);
        }
      }
    }).observe(root.body || root, { childList: true, subtree: true });
  }
  return true;
}

if (typeof document !== 'undefined' && typeof window !== 'undefined') installSnowPlay(document);
