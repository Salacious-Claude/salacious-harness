// Row sources for the office view. Each one returns {snapshot, subscribe}:
// snapshot() gives the latest rows, subscribe(fn) pushes rows and returns an
// unsubscribe function.

function subscriberList() {
  const entries = new Set();
  return {
    // Entries are wrapped so that the same function can subscribe twice.
    add(fn) {
      const entry = { fn };
      entries.add(entry);
      return () => entries.delete(entry);
    },
    push(rows) {
      for (const entry of [...entries]) entry.fn(rows);
    },
    get size() {
      return entries.size;
    },
  };
}

export function sseSource(url, EventSourceCtor = globalThis.EventSource) {
  const subscribers = subscriberList();
  let rows = [];
  let stream = null;

  function onInventory(event) {
    let next;
    try {
      next = JSON.parse(event.data);
    } catch {
      return; // A broken event keeps the last good rows.
    }
    if (!Array.isArray(next)) return;
    rows = next;
    subscribers.push(rows);
  }

  return {
    snapshot: () => rows,
    subscribe(fn) {
      const remove = subscribers.add(fn);
      if (stream === null) {
        stream = new EventSourceCtor(url);
        stream.addEventListener('inventory', onInventory);
      }
      return () => {
        if (!remove() || subscribers.size > 0) return;
        stream.close();
        stream = null;
      };
    },
  };
}

// One script period; phases are [name, end in ms]. Desks start evenly spaced
// over the period, so exactly one of the eight is offline at any moment.
const DEMO_PERIOD_MS = 40000;
const DEMO_PHASES = Object.freeze([
  ['working', 12000],
  ['tool', 22000],
  ['waiting', 28000],
  ['idle', 35000],
  ['offline', DEMO_PERIOD_MS],
]);
const DEMO_SESSIONS = Object.freeze([
  ['atlas', 'claude-opus', 'Edit'],
  ['birch', 'claude-sonnet', 'Grep'],
  ['cobalt', 'gpt-codex', 'Bash'],
  ['delta', 'claude-opus', 'Read'],
  ['ember', 'claude-haiku', 'WebSearch'],
  ['fjord', 'gpt-codex', 'Write'],
  ['garnet', 'claude-sonnet', 'Task'],
  ['harbor', 'claude-opus', 'Bash'],
]);

function demoPhase(index, elapsedMs) {
  const start = (index * DEMO_PERIOD_MS) / DEMO_SESSIONS.length;
  const position = (start + elapsedMs) % DEMO_PERIOD_MS;
  return DEMO_PHASES.find(([, end]) => position < end)[0];
}

function demoRow(index, phase, time) {
  const [name, model, tool] = DEMO_SESSIONS[index];
  return {
    session: `$${index + 1}`,
    name,
    path: `/demo/${name}`,
    attention: phase === 'waiting' ? 'permission' : '',
    parked: false,
    archived: false,
    route_run: '',
    harness: true,
    status: {
      busy: phase === 'working' || phase === 'tool' ? 'busy' : 'idle',
      tool: phase === 'tool' ? tool : null,
      time,
      stale: phase === 'offline',
      model,
      tokens: 24000 + index * 19000,
      zone: 'OK',
      session_id: `demo-${index + 1}`,
    },
  };
}

// The script moves only when tick(now) is called with a time in ms.
// epochSeconds anchors status.time, so that ages read sensibly.
export function demoSource(epochSeconds = Math.floor(Date.now() / 1000)) {
  const subscribers = subscriberList();
  const phases = DEMO_SESSIONS.map((_, index) => demoPhase(index, 0));
  let rows = phases.map((phase, index) => demoRow(index, phase, epochSeconds));
  let startMs = null;

  return {
    snapshot: () => rows,
    subscribe(fn) {
      const remove = subscribers.add(fn);
      return () => {
        remove();
      };
    },
    tick(now) {
      if (startMs === null) startMs = now;
      const elapsedMs = Math.max(0, now - startMs);
      let changed = false;
      const next = rows.map((row, index) => {
        const phase = demoPhase(index, elapsedMs);
        if (phase === phases[index]) return row;
        phases[index] = phase;
        changed = true;
        return demoRow(index, phase, epochSeconds + Math.floor(elapsedMs / 1000));
      });
      if (!changed) return;
      rows = next;
      subscribers.push(rows);
    },
  };
}

export function hxSource(HX, doc) {
  return {
    snapshot: () => HX.sessions(),
    subscribe(fn) {
      const onFrame = (event) => {
        if (event.detail && event.detail.type === 'inventory') fn(HX.sessions());
      };
      doc.addEventListener('hx:frame', onFrame);
      return () => doc.removeEventListener('hx:frame', onFrame);
    },
  };
}
