// Pure composer text, queue and session storage helpers.
export function buildMessage({intent = 'ask', text = '', refs = [], chips = []} = {}) {
  const labels = {ask: 'Ask', task: 'Task', bug: 'Bug', rule: 'Standing rule'};
  const lines = [`Intent: ${labels[intent] || 'Ask'}`];
  if (intent === 'bug') {
    const [title, ...detail] = text.trim().split('\n');
    const quote = value => value.replace(/[\\"$`]/g, '\\$&');
    lines.push(`File this as a harness bug with ./hx harness-bug "${quote(title)}" --detail "${quote(detail.join('\n').trim())}".`);
  }
  if (intent === 'rule') lines.push('Write this owner instruction to docs/STANDING.md verbatim in this turn:');
  lines.push('', text);
  if (refs.length) lines.push('', 'References:', ...refs.map(ref => `- ${ref.id} ${ref.summary} (${ref.path})`));
  if (chips.length) lines.push('', 'Context:', ...chips.map(chip => `- ${chip.label}: ${chip.text}`));
  return lines.join('\n');
}

export function missingRefs(text, known) {
  const missing = new Set();
  for (const match of text.matchAll(/(?:^|\s)[#@](\S+)/g)) {
    const id = match[1].replace(/[.,;:!?\)\]]+$/g, '');
    if (id && !known.has(id)) missing.add(id);
  }
  return [...missing];
}

export function queueModel(initial = []) {
  const items = [...initial];
  let counter = Math.max(0, ...items.map(item => Number(item.id) || 0));
  return {
    items,
    add(msg) {
      const item = typeof msg === 'string' ? {text: msg} : {...msg};
      item.id = String(++counter);
      items.push(item);
      return item;
    },
    edit(id, text) {
      const item = items.find(item => item.id === id);
      if (item) item.text = text;
    },
    move(id, delta) {
      const index = items.findIndex(item => item.id === id);
      if (index < 0) return;
      const target = Math.max(0, Math.min(items.length - 1, index + delta));
      items.splice(target, 0, items.splice(index, 1)[0]);
    },
    cancel(id) {
      const index = items.findIndex(item => item.id === id);
      if (index >= 0) items.splice(index, 1);
    },
    next() { return items.shift() || null; }
  };
}

export function autoSendDue(state, autoSend, idleSince, now) {
  return Boolean(autoSend && state === 'idle' && now - idleSince >= 2000);
}

export function store(ls, session) {
  const prefix = `hx.compose.${session}.`;
  const storage = () => ls === undefined ? globalThis.localStorage : ls;
  const read = (key, fallback, valid) => {
    try {
      const value = JSON.parse(storage().getItem(prefix + key));
      return valid(value) ? value : fallback;
    } catch { return fallback; }
  };
  const write = (key, value) => {
    try { storage().setItem(prefix + key, JSON.stringify(value)); } catch { /* Storage is optional. */ }
  };
  const history = () => read('history', [], value => Array.isArray(value) && value.every(entry => typeof entry === 'string'));
  return {
    loadDraft: () => read('draft', '', value => typeof value === 'string'),
    saveDraft: text => write('draft', text),
    loadHistory: history,
    pushHistory(text) {
      if (!String(text).trim()) return;
      const entries = history();
      if (entries[entries.length - 1] !== text) entries.push(text);
      write('history', entries.slice(-100));
    },
    loadQueue: () => read('queue', [], Array.isArray).filter(item => item && typeof item.id === 'string' && typeof item.text === 'string'),
    saveQueue: items => write('queue', items)
  };
}
