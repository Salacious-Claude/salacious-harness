#!/usr/bin/env python3
"""Live feed of one agent role, for a tmux pane. Costs no model tokens: it only reads the
subagent transcripts Claude Code already writes.

  agent_watch.py <role>     follow every run of that agent type (explorer, tester, ...)
                            in this project, newest session included, until Ctrl+C
  agent_watch.py worker     follow the ./hx route run runs under .claude/harness/state/route/runs
                            (header, attempt files, report summary) and show the Claude 'worker'
                            subagent transcripts as the fallback
  agent_watch.py codex      follow the Codex delegation jobs (.claude/harness/state/codex/jobs/*/events.jsonl;
                            only those event files and task.md are read, never credentials)
"""
import glob
import json
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SLUG = re.sub(r'[^A-Za-z0-9]', '-', ROOT)
DIM, BOLD, CYAN, GREEN, YELLOW, RESET = '\033[2m', '\033[1m', '\033[36m', '\033[32m', '\033[33m', '\033[0m'


def codex_runs():
    """-> [(mtime, events path, 'job id: title')] for the Codex jobs, oldest first."""
    out = []
    for ev in glob.glob(os.path.join(ROOT, '.claude', 'harness', 'state', 'codex', 'jobs', '*', 'events.jsonl')):
        job = os.path.dirname(ev)
        title = ''
        try:
            with open(os.path.join(job, 'task.md'), errors='ignore') as f:
                title = next((l.strip().lstrip('# ') for l in f if l.strip()), '')
        except OSError:
            pass
        out.append((os.path.getctime(ev), ev, '%s %s' % (os.path.basename(job), short(title, 80))))
    return sorted(out)


def parse_codex(line):
    """One Codex events.jsonl line -> [(kind, payload)]. Shared by the tmux tab and the dashboard.
    kinds: command (str), output ([last lines], exit code), message (str), item ((type, path or text)),
    done (usage dict), error ((type, message))."""
    try:
        d = json.loads(line)
    except Exception:
        return []
    item = d.get('item') or {}
    kind = item.get('type')
    if d.get('type') == 'item.started' and kind == 'command_execution':
        return [('command', str(item.get('command', '')))]
    if d.get('type') == 'item.completed' and kind == 'command_execution':
        lines = [l for l in str(item.get('aggregated_output') or '').strip().split('\n') if l.strip()]
        return [('output', (lines[-3:], item.get('exit_code')))]
    if d.get('type') == 'item.completed' and kind == 'agent_message':
        return [('message', str(item.get('text', '')).strip())]
    if d.get('type') == 'item.completed' and kind:
        return [('item', (kind, str(item.get('path') or item.get('text') or '')))]
    if d.get('type') == 'turn.completed':
        return [('done', d.get('usage') or {})]
    if d.get('type') in ('error', 'turn.failed'):
        return [('error', (d.get('type'), str(d.get('message') or d.get('error') or '')))]
    return []


def render_codex(line):
    w = width() - 4
    for kind, p in parse_codex(line):
        if kind == 'command':
            print('%s  > %s%s' % (CYAN, short(p, w), RESET))
        elif kind == 'output':
            for l in p[0]:
                print('%s    %s%s' % (DIM, short(l, w), RESET))
            if p[1] not in (0, None):
                print('%s    exit %s%s' % (YELLOW, p[1], RESET))
        elif kind == 'message':
            for l in p.split('\n'):
                print('  ' + l)
        elif kind == 'item':
            print('%s  > %s %s%s' % (CYAN, p[0], short(p[1], w - 14), RESET))
        elif kind == 'done':
            print('%s  done: %s in, %s cached, %s out tokens%s' % (GREEN, p.get('input_tokens', '?'),
                  p.get('cached_input_tokens', '?'), p.get('output_tokens', '?'), RESET))
        elif kind == 'error':
            print('%s  %s: %s%s' % (YELLOW, p[0], short(p[1], w), RESET))
    sys.stdout.flush()


_META = {}   # meta path -> parsed meta (meta files do not change once written)


def runs(role):
    """-> [(mtime, transcript path, description)] for this role, oldest first."""
    if role == 'codex':
        return codex_runs()
    out = []
    for meta in glob.glob(os.path.expanduser('~/.claude*/projects/%s/*/subagents/*.meta.json' % SLUG)):
        m = _META.get(meta)
        if m is None:
            try:
                m = json.load(open(meta))
            except Exception:
                continue
            _META[meta] = m
        if m.get('agentType') != role:
            continue
        t = meta[:-len('.meta.json')] + '.jsonl'
        if os.path.exists(t):
            out.append((os.path.getmtime(meta), t, m.get('description', '')))
    return sorted(out)


def short(s, n):
    s = ' '.join(str(s).split())
    return s if len(s) <= n else s[:n - 1] + '…'


def width():
    try:
        return os.get_terminal_size().columns
    except Exception:
        return 80


def parse(line):
    """One Claude Code transcript line -> (record dict or None, [(kind, payload)]). Shared by the tmux
    tab and the dashboard. kinds: task (str), text (str), tool ((name, argument)),
    result (([last lines], is_error))."""
    try:
        d = json.loads(line)
    except Exception:
        return None, []
    if not isinstance(d, dict):
        return None, []
    msg = d.get('message') or {}
    content = msg.get('content') if isinstance(msg, dict) else None
    if d.get('type') == 'user' and isinstance(content, str):
        if content.lstrip().startswith('<system-reminder'):
            return d, []
        return d, [('task', content)]
    if not isinstance(content, list):
        return d, []
    out = []
    for c in content:
        if not isinstance(c, dict):
            continue
        if c.get('type') == 'text' and c.get('text', '').strip() and d.get('type') == 'assistant':
            out.append(('text', c['text'].strip()))
        elif c.get('type') == 'tool_use':
            inp = c.get('input') or {}
            arg = inp.get('command') or inp.get('file_path') or inp.get('pattern') or inp.get('prompt') or ''
            out.append(('tool', (c.get('name', '?'), str(arg))))
        elif c.get('type') == 'tool_result':
            body = c.get('content')
            if isinstance(body, list):
                body = ' '.join(x.get('text', '') for x in body if isinstance(x, dict))
            lines = [l for l in str(body or '').strip().split('\n') if l.strip()]
            out.append(('result', (lines[-3:], bool(c.get('is_error')))))
    return d, out


def format_lines(kinds, width):
    """Return the ANSI lines shared by the terminal and console."""
    w = width - 4
    lines = []
    for kind, p in kinds:
        if kind == 'task':
            lines.append('%s  task: %s%s' % (YELLOW, short(p, w * 3), RESET))
        elif kind == 'text':
            for l in p.split('\n'):
                if not l.startswith('<total_tokens>'):
                    lines.append('  ' + l)
        elif kind == 'tool':
            lines.append('%s  > %s %s%s' % (CYAN, p[0], short(p[1], w - 10), RESET))
        elif kind == 'result':
            for l in p[0]:
                lines.append('%s    %s%s' % (DIM, short(l, w), RESET))
    return lines


def render(line):
    for text in format_lines(parse(line)[1], width()):
        print(text)
    sys.stdout.flush()


def route_runs():
    """-> [(mtime, run dir, 'route run <id>')] for the ./hx route run directories, oldest first."""
    base = os.path.join(ROOT, '.claude', 'harness', 'state', 'route', 'runs')
    out = []
    try:
        for name in os.listdir(base):
            path = os.path.join(base, name)
            try:
                if os.path.isdir(path):
                    out.append((os.path.getmtime(path), path, 'route run %s' % name))
            except OSError:
                continue
    except OSError:
        return []
    return sorted(out, key=lambda r: (r[0], os.path.basename(r[1])))


def route_summary(report):
    """parsed report.json -> plain text lines: task, one line per slice, models, result. Never raises."""
    if not isinstance(report, dict):
        report = {}

    def field(d, key):
        v = d.get(key)
        return '?' if v is None else v

    request = report.get('request')
    first_line = ''
    if isinstance(request, str):
        first_line = next((l for l in request.splitlines() if l.strip()), '')
    lines = ['task: ' + short(first_line, 160)]
    slices = report.get('slices')
    if isinstance(slices, list):
        for s in slices:
            if isinstance(s, dict):
                lines.append('%s: worker %s, %s attempt(s), review %s, %s' % (
                    field(s, 'slice_id'), field(s, 'author'), field(s, 'attempts'),
                    field(s, 'review'), field(s, 'status')))
    inner = report.get('report')
    calls = inner.get('calls') if isinstance(inner, dict) else None
    if not isinstance(calls, list):
        calls = []
    models = ['%s %s' % (c['agent'], c['model']) for c in calls
              if isinstance(c, dict) and c.get('agent') and c.get('model')]
    lines.append('models: ' + ' · '.join(models))
    lines.append('result: %s%s' % (field(report, 'status'), ', applied' if report.get('applied') else ', not applied'))
    return lines


def route_header(label, stamp):
    return '== worker: ' + label + '  ' + stamp


def fallback_header(description, stamp):
    return '== worker fallback (Claude agent): ' + description + '  ' + stamp


def _print_header(text, stamp):
    """Same colours as the original header: bold green title, dim time stamp."""
    title = text[:-len(stamp) - 2]
    print('\n%s%s%s%s  %s%s' % (BOLD, GREEN, title, RESET, DIM, stamp) + RESET)


def _is_attempt(name):
    return name.endswith('.diff') or (name.endswith('.log') and '.test-' in name)


def _follow_route(path, printed):
    """Print new attempt files, then the report summary once. -> True when the run is finished."""
    try:
        names = sorted(n for n in os.listdir(path) if _is_attempt(n))
    except OSError:
        names = []
    for n in names:
        if n not in printed:
            printed.add(n)
            print('%s  attempt %s%s' % (DIM, n, RESET))
    try:
        with open(os.path.join(path, 'report.json'), errors='ignore') as f:
            report = json.load(f)
    except (OSError, ValueError):
        sys.stdout.flush()
        return False
    for i, l in enumerate(route_summary(report)):
        print('%s  %s%s' % (YELLOW, l, RESET) if i == 0 else '  ' + l)
    sys.stdout.flush()
    return True


def main():
    role = sys.argv[1] if len(sys.argv) > 1 else 'worker'
    print('%s%s %s %s— waiting for a run' % (BOLD, GREEN, role.upper(), RESET + DIM) + RESET)
    seen, current, fh = set(), None, None
    active = {}    # route run dir -> attempt files already printed
    first = True
    while True:
        found = [(m, t, d, False) for m, t, d in runs(role)]
        if role == 'worker':
            found = sorted(found + [(m, t, d, True) for m, t, d in route_runs()], key=lambda r: (r[0], r[1]))
        if first:
            # On start show only the most recent run; older ones are history.
            seen.update(t for _, t, _, _ in found[:-1])
            first = False
        for mtime, t, desc, is_route in found:
            if t in seen:
                continue
            seen.add(t)
            if is_route:
                _print_header(route_header(desc, time.strftime('%H:%M:%S', time.localtime(mtime))),
                              time.strftime('%H:%M:%S', time.localtime(mtime)))
                active[t] = set()
                continue
            if fh:
                fh.close()
            current, fh = t, open(t, errors='ignore')
            stamp = time.strftime('%H:%M:%S', time.localtime(os.path.getmtime(t)))
            if role == 'worker':
                _print_header(fallback_header(desc, stamp), stamp)
            else:
                print('\n%s%s== %s: %s%s  %s%s' % (BOLD, GREEN, role, desc, RESET, DIM, stamp) + RESET)
        for d in list(active):
            if _follow_route(d, active[d]):
                del active[d]
        if fh:
            while True:
                pos = fh.tell()
                line = fh.readline()
                if not line:
                    break
                if not line.endswith('\n'):
                    fh.seek(pos)       # partial line; wait for the rest
                    break
                (render_codex if role == 'codex' else render)(line)
        time.sleep(0.5)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
