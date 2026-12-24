#!/usr/bin/env python3
"""Machine-wide ticket store and append-only event log. Stdlib only.

Store layout under store_dir() (HX_TICKETS_DIR or ~/.claude/harness-tickets):
- counter           monotonic integer under fcntl.flock -> T-%04d
- events.jsonl      append-only JSON lines {v, ts, ticket, session, project, type, data}
- spool/            fallback records written when appending to events.jsonl fails
- tickets/T-NNNN.md rendered markdown views for non-bug tickets
"""
import datetime
import fcntl
import json
import os
import re
import time
import uuid

DEFAULT_STORE = os.path.join('~', '.claude', 'harness-tickets')

EVENT_TYPES = frozenset((
    'filed',
    'triaged',
    'status',
    'route_run',
    'route_decision',
    'fallback_ask',
    'owner_message',
    'decision',
    'commit',
    'fix_released',
    'closed',
))

TICKET_KINDS = frozenset(('bug', 'task', 'request', 'decision'))
TICKET_STATUSES = frozenset(('open', 'working', 'waiting', 'fixed', 'closed', 'wontfix'))

REDACTED = '[REDACTED]'

_SECRET_PATTERNS = (
    # PEM private key blocks (multiline)
    re.compile(
        r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----'
        r'.*?'
        r'-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----',
        re.DOTALL,
    ),
    # HTTP Bearer credentials
    re.compile(r'(?i)\bBearer[ \t]+[A-Za-z0-9._~+/=:-]{6,}'),
    # Anthropic key prefixes
    re.compile(r'\bsk-ant-[A-Za-z0-9_-]{8,}'),
    # OpenAI key prefixes (prefixed and classic sk-)
    re.compile(r'\bsk-(?:proj|svcacct|admin|live|test)-[A-Za-z0-9_-]{8,}'),
    re.compile(r'\bsk-[A-Za-z0-9_-]{16,}'),
    # Google key / token prefixes
    re.compile(r'\bAIza[0-9A-Za-z_-]{16,}'),
    re.compile(r'\bya29\.[A-Za-z0-9._-]{10,}'),
    # GitHub token prefixes
    re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{16,})'),
    # Slack token prefixes
    re.compile(r'\b(?:xox[bpars]|xapp)-[A-Za-z0-9-]{10,}'),
)

_SPOOL_SEQ = 0
_LAST_SPOOL_NS = 0


def store_dir():
    """Return HX_TICKETS_DIR if set, else ~/.claude/harness-tickets (created on demand)."""
    raw = os.environ.get('HX_TICKETS_DIR')
    path = os.path.expanduser(raw) if raw else os.path.expanduser(DEFAULT_STORE)
    os.makedirs(path, exist_ok=True)
    return path


def next_id():
    """Allocate the next monotonic machine-wide ticket id (T-%04d) under fcntl.flock."""
    counter_path = os.path.join(store_dir(), 'counter')
    fd = os.open(counter_path, os.O_RDWR | os.O_CREAT, 0o644)
    with os.fdopen(fd, 'r+', encoding='utf-8') as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.seek(0)
            raw = fh.read().strip()
            current = int(raw) if raw else 0
            nxt = current + 1
            fh.seek(0)
            fh.truncate(0)
            fh.write('%d\n' % nxt)
            fh.flush()
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return 'T-%04d' % nxt


def _dotenv_candidate_paths(dotenv_paths=None, project_dir=None):
    if dotenv_paths is not None:
        return [os.path.abspath(p) for p in dotenv_paths if p]
    candidates = []
    if project_dir:
        candidates.append(os.path.join(project_dir, '.env'))
    proj_env = os.environ.get('CLAUDE_PROJECT_DIR')
    if proj_env:
        candidates.append(os.path.join(proj_env, '.env'))
    try:
        candidates.append(os.path.join(os.getcwd(), '.env'))
    except OSError:
        pass
    seen = set()
    out = []
    for p in candidates:
        ap = os.path.abspath(p)
        if ap not in seen:
            seen.add(ap)
            out.append(ap)
    return out


def _read_dotenv_values(dotenv_paths=None, project_dir=None):
    values = []
    seen = set()
    for path in _dotenv_candidate_paths(dotenv_paths=dotenv_paths, project_dir=project_dir):
        try:
            if not os.path.isfile(path):
                continue
            with open(path, encoding='utf-8', errors='replace') as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line or line.startswith('#'):
                        continue
                    if line.startswith('export '):
                        line = line[7:].strip()
                    if '=' not in line:
                        continue
                    _, _, val = line.partition('=')
                    val = val.strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                        val = val[1:-1]
                    if len(val) >= 6 and val not in REDACTED and val not in seen:
                        seen.add(val)
                        values.append(val)
        except OSError:
            continue
    values.sort(key=len, reverse=True)
    return values


def _scrub_str(text, dotenv_values):
    out = text
    for pat in _SECRET_PATTERNS:
        out = pat.sub(REDACTED, out)
    for val in dotenv_values:
        if val in out:
            out = out.replace(val, REDACTED)
    return out


def _scrub_walk(obj, dotenv_values, active):
    if isinstance(obj, str):
        return _scrub_str(obj, dotenv_values)
    if isinstance(obj, dict):
        oid = id(obj)
        if oid in active:
            return '<cycle>'
        active.add(oid)
        try:
            return {
                _scrub_walk(k, dotenv_values, active): _scrub_walk(v, dotenv_values, active)
                for k, v in obj.items()
            }
        finally:
            active.discard(oid)
    if isinstance(obj, list):
        oid = id(obj)
        if oid in active:
            return '<cycle>'
        active.add(oid)
        try:
            return [_scrub_walk(x, dotenv_values, active) for x in obj]
        finally:
            active.discard(oid)
    if isinstance(obj, tuple):
        oid = id(obj)
        if oid in active:
            return '<cycle>'
        active.add(oid)
        try:
            return tuple(_scrub_walk(x, dotenv_values, active) for x in obj)
        finally:
            active.discard(oid)
    return obj


def scrub(obj, dotenv_paths=None, project_dir=None):
    """Recursively replace secrets in dicts, lists, tuples and strings with [REDACTED]."""
    dotenv_values = _read_dotenv_values(dotenv_paths=dotenv_paths, project_dir=project_dir)
    return _scrub_walk(obj, dotenv_values, set())


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def _safe_str(value):
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode('utf-8', errors='replace')
    try:
        return str(value)
    except Exception:  # noqa: BLE001
        return '<unserializable:%s>' % type(value).__name__


def _json_safe(obj, active):
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, (bytes, bytearray)):
        return bytes(obj).decode('utf-8', errors='replace')
    if isinstance(obj, dict):
        oid = id(obj)
        if oid in active:
            return '<cycle>'
        active.add(oid)
        try:
            return {
                _safe_str(k): _json_safe(v, active)
                for k, v in obj.items()
            }
        finally:
            active.discard(oid)
    if isinstance(obj, (list, tuple, set, frozenset)):
        oid = id(obj)
        if oid in active:
            return '<cycle>'
        active.add(oid)
        try:
            return [_json_safe(x, active) for x in obj]
        finally:
            active.discard(oid)
    return _safe_str(obj)


def _write_spool(spool_dir, line):
    global _SPOOL_SEQ, _LAST_SPOOL_NS
    os.makedirs(spool_dir, exist_ok=True)
    now_ns = time.time_ns()
    if now_ns < _LAST_SPOOL_NS:
        now_ns = _LAST_SPOOL_NS
    _LAST_SPOOL_NS = now_ns
    _SPOOL_SEQ += 1
    name = '%020d-%06d-%d-%s.json' % (now_ns, _SPOOL_SEQ, os.getpid(), uuid.uuid4().hex[:8])
    tmp_path = os.path.join(spool_dir, '.tmp-' + name)
    final_path = os.path.join(spool_dir, name)
    with open(tmp_path, 'w', encoding='utf-8') as fh:
        fh.write(line)
        fh.flush()
    os.replace(tmp_path, final_path)


def _append_and_drain(events_path, spool_dir, line):
    with open(events_path, 'a', encoding='utf-8') as fh:
        deadline = time.monotonic() + 0.3
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.01, remaining))
        try:
            drained_paths = []
            pending_lines = []
            if os.path.isdir(spool_dir):
                names = sorted(
                    n for n in os.listdir(spool_dir)
                    if n.endswith('.json') and not n.startswith('.tmp-')
                )
                for name in names:
                    spath = os.path.join(spool_dir, name)
                    if not os.path.isfile(spath):
                        continue
                    try:
                        with open(spath, encoding='utf-8') as sfh:
                            content = sfh.read()
                    except OSError:
                        continue
                    for sline in content.splitlines():
                        sline = sline.strip()
                        if sline:
                            pending_lines.append(sline + '\n')
                    drained_paths.append(spath)
            for pline in pending_lines:
                fh.write(pline)
            fh.write(line)
            fh.flush()
            for spath in drained_paths:
                try:
                    os.unlink(spath)
                except OSError:
                    pass
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def event(type, ticket=None, data=None, session=None, project=None):
    """Scrub and append one event JSON line to store_dir()/events.jsonl.

    Never raises and never calls the network or a model. Refuses unknown types
    (returns False, writes nothing). On append failure, spools to store_dir()/spool/
    and returns False; the next successful call drains the spool first in order.
    """
    try:
        if not isinstance(type, str) or type not in EVENT_TYPES:
            return False
        rec = {
            'v': 1,
            'ts': _now_iso(),
            'ticket': None if ticket is None else _json_safe(ticket, set()),
            'session': None if session is None else _json_safe(session, set()),
            'project': None if project is None else _json_safe(project, set()),
            'type': type,
            'data': None if data is None else _json_safe(data, set()),
        }
        rec = scrub(rec)
        line = json.dumps(rec, ensure_ascii=False) + '\n'
    except Exception:  # noqa: BLE001
        return False

    try:
        root = store_dir()
        events_path = os.path.join(root, 'events.jsonl')
        spool_dir = os.path.join(root, 'spool')
    except Exception:  # noqa: BLE001
        return False

    try:
        _append_and_drain(events_path, spool_dir, line)
        return True
    except Exception:  # noqa: BLE001
        try:
            _write_spool(spool_dir, line)
        except Exception:  # noqa: BLE001
            pass
        return False


def read_events():
    """Return parsed event dicts from store_dir()/events.jsonl in order."""
    path = os.path.join(store_dir(), 'events.jsonl')
    if not os.path.isfile(path):
        return []
    out = []
    try:
        with open(path, encoding='utf-8', errors='replace') as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return []
    return out


def _add_link(links, value):
    if value and value not in links:
        links.append(value)


def _fold_events():
    tickets = {}
    timelines = {}
    for ev in read_events():
        tid = ev.get('ticket')
        if not tid or not isinstance(tid, str):
            continue
        timelines.setdefault(tid, []).append(ev)
        etype = ev.get('type')
        data = ev.get('data') if isinstance(ev.get('data'), dict) else {}
        if tid not in tickets:
            tickets[tid] = {
                'id': tid,
                'kind': '',
                'title': '',
                'detail': '',
                'status': 'open',
                'waiting_on': None,
                'project': '',
                'created_at': ev.get('ts'),
                'updated_at': ev.get('ts'),
                'legacy_id': None,
                'links': [],
                'note': '',
                'fixed_in': '',
            }
        row = tickets[tid]
        row['updated_at'] = ev.get('ts')
        if ev.get('project') and not row['project']:
            row['project'] = ev['project']
        elif data.get('project') and not row['project']:
            row['project'] = data['project']
        if etype == 'filed':
            for key in ('kind', 'title', 'detail', 'status', 'legacy_id', 'note', 'fixed_in'):
                if key in data and data[key] is not None:
                    row[key] = data[key]
        elif etype == 'status':
            if data.get('status'):
                row['status'] = data['status']
            row['waiting_on'] = data.get('on') if row['status'] == 'waiting' else None
            if data.get('note') is not None:
                row['note'] = data['note']
        elif etype == 'closed':
            row['status'] = data.get('status') or 'closed'
            row['waiting_on'] = None
            if data.get('note') is not None:
                row['note'] = data['note']
            if data.get('fixed_in') is not None:
                row['fixed_in'] = data['fixed_in']
        elif etype == 'triaged':
            for key in ('kind', 'title', 'note'):
                if key in data and data[key] is not None:
                    row[key] = data[key]
        elif etype == 'fix_released':
            if data.get('version'):
                row['fixed_in'] = data['version']
                _add_link(row['links'], 'version:' + str(data['version']))
        elif etype == 'commit':
            if data.get('sha'):
                _add_link(row['links'], 'commit:' + str(data['sha']))
        elif etype == 'route_run':
            if data.get('run_id'):
                _add_link(row['links'], 'route:' + str(data['run_id']))
        for lnk in data.get('links') or ():
            _add_link(row['links'], lnk)
    return tickets, timelines


def list_tickets(filters=None):
    """Build ticket rows from the event log, filtered by optional dict."""
    tickets, _ = _fold_events()
    rows = list(tickets.values())
    if not filters:
        return rows
    out = []
    for row in rows:
        matched = True
        for key, want in filters.items():
            if want is None:
                continue
            if key in ('q', 'search'):
                needle = str(want).lower()
                hay = ' '.join(
                    str(row.get(f) or '')
                    for f in ('id', 'title', 'detail', 'project', 'legacy_id', 'note')
                ).lower()
                if needle not in hay:
                    matched = False
                    break
            else:
                got = row.get(key)
                if isinstance(want, (list, tuple, set, frozenset)):
                    if got not in want:
                        matched = False
                        break
                elif got != want:
                    matched = False
                    break
        if matched:
            out.append(row)
    return out


def show_ticket(id):
    """Return the ticket row dict with its ordered 'timeline' of events, or None."""
    tickets, timelines = _fold_events()
    row = tickets.get(id)
    if row is None:
        return None
    result = dict(row)
    result['timeline'] = list(timelines.get(id, []))
    return result


def render_ticket(ticket_id):
    """Render a non-bug ticket to store_dir()/tickets/T-NNNN.md. Returns path or None."""
    row = show_ticket(ticket_id)
    if row is None or row.get('kind') == 'bug':
        return None
    tdir = os.path.join(store_dir(), 'tickets')
    os.makedirs(tdir, exist_ok=True)
    links_val = ', '.join(str(x) for x in (row.get('links') or ()))
    lines = [
        '# ' + str(row.get('title') or ''),
        'id: ' + str(row['id']),
        'kind: ' + str(row.get('kind') or ''),
        'status: ' + str(row.get('status') or 'open'),
        'project: ' + str(row.get('project') or '') if row.get('project') else 'project:',
        'filed: ' + str(row.get('created_at') or '') if row.get('created_at') else 'filed:',
        'links: ' + links_val if links_val else 'links:',
    ]
    if row.get('waiting_on'):
        lines.append('waiting_on: ' + str(row['waiting_on']))
    if row.get('note'):
        lines.append('note: ' + str(row['note']))
    detail = str(row.get('detail') or '')
    content = '\n'.join(lines) + '\n\n' + detail
    if detail and not content.endswith('\n'):
        content += '\n'
    out_path = os.path.join(tdir, '%s.md' % row['id'])
    with open(out_path, 'w', encoding='utf-8') as fh:
        fh.write(content)
    return out_path


def new_ticket(kind, title, detail, project, session=None, links=None):
    """Allocate an id, emit a filed event, render non-bug tickets, and return the id."""
    if kind not in TICKET_KINDS:
        raise ValueError('invalid ticket kind: %r' % (kind,))
    tid = next_id()
    data = {
        'kind': kind,
        'title': title,
        'detail': detail,
        'status': 'open',
        'links': list(links) if links else [],
    }
    event('filed', ticket=tid, data=data, session=session, project=project)
    if kind != 'bug':
        render_ticket(tid)
    return tid


def set_status(id, status, on=None, note=None, session=None, project=None):
    """Update a ticket's status (open, working, waiting, fixed, closed, wontfix)."""
    if status not in TICKET_STATUSES:
        raise ValueError('invalid ticket status: %r' % (status,))
    existing = show_ticket(id)
    if project is None and existing is not None:
        project = existing.get('project') or None
    data = {'status': status}
    if on is not None:
        data['on'] = on
    if note is not None:
        data['note'] = note
    etype = 'closed' if status == 'closed' else 'status'
    ok = event(etype, ticket=id, data=data, session=session, project=project)
    if ok and existing is not None and existing.get('kind') and existing.get('kind') != 'bug':
        render_ticket(id)
    return ok


def import_inbox(inbox_dir):
    """Idempotently import legacy *.md files from inbox_dir in sorted filename order.

    Adds id, kind and links header lines while keeping pre-existing header fields
    byte-identical. Files that already have an id header are skipped.
    """
    if not os.path.isdir(inbox_dir):
        return []
    names = sorted(
        n for n in os.listdir(inbox_dir)
        if n.endswith('.md') and os.path.isfile(os.path.join(inbox_dir, n))
    )
    imported = []
    for fname in names:
        path = os.path.join(inbox_dir, fname)
        with open(path, 'rb') as fh:
            raw = fh.read()
        text = raw.decode('utf-8')
        head, sep, body = text.partition('\n\n')
        trailing_nl = False
        if not sep and text.endswith('\n'):
            head = text[:-1]
            trailing_nl = True
        header_lines = head.split('\n') if head else []
        existing = {}
        for ln in header_lines[1:]:
            key, colon, val = ln.partition(':')
            if colon and key.strip():
                existing[key.strip()] = val.strip()
        if 'id' in existing:
            continue
        tid = next_id()
        kind = existing.get('kind') or 'bug'
        added = ['id: ' + tid]
        if 'kind' not in existing:
            added.append('kind: ' + kind)
        if 'links' not in existing:
            added.append('links:')
        new_head = '\n'.join(header_lines + added)
        if sep:
            new_text = new_head + sep + body
        elif trailing_nl:
            new_text = new_head + '\n'
        else:
            new_text = new_head
        with open(path, 'wb') as fh:
            fh.write(new_text.encode('utf-8'))
        first = header_lines[0] if header_lines else ''
        title = first[2:].strip() if first.startswith('# ') else first.lstrip('#').strip()
        status = existing.get('status') or 'open'
        project = existing.get('project') or None
        filed_data = {
            'kind': kind,
            'title': title,
            'detail': body,
            'status': 'open',
            'legacy_id': fname,
            'links': [],
        }
        for meta_key in ('filed', 'version', 'root', 'pane', 'fixed_in', 'note'):
            if meta_key in existing:
                filed_data[meta_key] = existing[meta_key]
        event('filed', ticket=tid, data=filed_data, project=project)
        if status != 'open':
            closed_data = {'status': status, 'legacy_id': fname}
            if existing.get('note'):
                closed_data['note'] = existing['note']
            if existing.get('fixed_in'):
                closed_data['fixed_in'] = existing['fixed_in']
            event('closed', ticket=tid, data=closed_data, project=project)
        imported.append({'id': tid, 'legacy_id': fname, 'path': path, 'status': status})
    return imported


def get_current_ticket(path):
    """Read the current ticket id stored at path, or None when absent/empty."""
    try:
        with open(path, encoding='utf-8') as fh:
            val = fh.read().strip()
        return val or None
    except OSError:
        return None


def set_current_ticket(path, ticket_id):
    """Store ticket_id in path (or remove path when ticket_id is None/empty)."""
    if not ticket_id:
        try:
            os.unlink(path)
        except OSError:
            pass
        return None
    val = str(ticket_id).strip()
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write(val + '\n')
    return val
