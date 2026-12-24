"""Cooperative input ownership and serialized tmux text delivery."""

from collections import OrderedDict
from contextlib import contextmanager
import fcntl
import importlib.util
import json
import locale
import math
import os
import re
from itertools import islice
from pathlib import Path
import subprocess
import tempfile
import threading
import time


HARNESS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SESSION_API = None


def list_refs(items, query):
    """Normalize feed entries and match ids and summaries in feed order."""
    query = query.casefold()
    results = []
    for item in items:
        ident = str(item.get('id', ''))
        summary = str(item.get('summary') or item.get('title') or '')
        if query in ident.casefold() or query in summary.casefold():
            results.append(dict(id=ident, summary=summary, path=item.get('path') or ''))
            if len(results) == 50:
                break
    return results


def file_refs(paths, query, graph_names=None):
    """Search only the first 5000 supplied tracked paths; graph source paths rank matches."""
    if '..' in query or query.startswith('/') or '\x00' in query:
        return []
    names = set(graph_names or ())
    matches = [dict(id=path, summary=path, path=path)
               for path in islice(paths, 5000) if query.casefold() in path.casefold()]
    if names:
        matches.sort(key=lambda item: item['path'] not in names)
    return matches[:50]


def graph_names(project_dir):
    """Optional ranking hint; absent, oversized or malformed graphs are harmless."""
    try:
        with open(Path(project_dir) / 'graphify-out' / 'graph.json', 'rb') as stream:
            if os.fstat(stream.fileno()).st_size >= 20 * 1024 * 1024:
                return set()
            data = stream.read(20 * 1024 * 1024)
        graph = json.loads(data)
        return {node['source_file'] for node in graph['nodes']
                if isinstance(node, dict) and isinstance(node.get('source_file'), str)}
    except (OSError, ValueError, KeyError, TypeError, RecursionError, MemoryError):
        return set()


def bug_refs(inbox_dir, query):
    """Read open harness inbox tickets from an explicitly supplied directory."""
    items = []
    for path in sorted(Path(inbox_dir).glob('*.md')):
        try:
            text = path.read_text(encoding='utf-8')
        except (OSError, UnicodeError):
            continue
        status = re.search(r'^\s*status:\s*(.*?)\s*$', text, re.I | re.M)
        if status and status.group(1).lower().split()[:1] in (['fixed'], ['closed']):
            continue
        title = re.search(r'^# (.+)$', text, re.M)
        items.append(dict(id=path.stem, summary=title.group(1).strip() if title else path.stem,
                          path=str(path)))
    return list_refs(items, query)


def outside_activity(prev_activity, activity, last_console_write, now, state) -> bool:
    """An advancing pane with no recent console write belongs to an outside writer."""
    return (state in ('idle', 'question') and prev_activity is not None and activity > prev_activity
            and now - last_console_write >= 2.0)


class InputLease:
    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / 'input_lease.json'
        self._writer = threading.local()
        self.last_console_write = 0.0

    @contextmanager
    def writing(self, who: str, timeout: float = 10.0):
        """Hold the cooperative writer lock; ownership is checked separately."""
        if getattr(self._writer, 'active', False):
            yield
            return
        deadline = time.monotonic() + timeout
        with (self.state_dir / 'input_lease.lock').open('a') as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('input writer busy: ' + who) from None
                    time.sleep(min(0.01, remaining))
            self._writer.active = True
            try:
                yield
            finally:
                self._writer.active = False
                fcntl.flock(lock, fcntl.LOCK_UN)

    def get(self) -> dict:
        empty = dict(owner=None, session='', generation='', since=0.0)
        try:
            state = json.loads(self.path.read_text())
            if (not isinstance(state, dict)
                    or state.get('owner') not in (None, 'composer', 'terminal', 'helper', 'outside')
                    or not isinstance(state.get('session'), str)
                    or not isinstance(state.get('generation'), str)
                    or not isinstance(state.get('since'), (int, float))):
                return empty
            return {key: state[key] for key in empty}
        except (FileNotFoundError, ValueError, UnicodeError):
            return empty

    def _write(self, owner, session, generation):
        state = dict(owner=owner, session=session, generation=generation, since=time.time())
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', dir=self.state_dir,
                                             prefix='input_lease.', suffix='.tmp',
                                             delete=False) as temp:
                temp_path = Path(temp.name)
                json.dump(state, temp)
            temp_path.replace(self.path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        return state

    def take(self, owner, session, generation) -> dict:
        if owner not in (None, 'composer', 'terminal', 'helper', 'outside'):
            raise ValueError('invalid input owner')
        with self.writing('lease'):
            return self._write(owner, session, generation)

    def mark_outside(self, session) -> dict:
        with self.writing('outside'):
            state = self.get()
            generation = state['generation'] if state['session'] == session else ''
            return self._write('outside', session, generation)


class TmuxSendError(Exception):
    def __init__(self, cause, pasted):
        super().__init__(str(cause))
        self.pasted = pasted
        self.reason = 'permission' if isinstance(cause, PermissionError) else 'tmux'


def _session_api():
    global _SESSION_API
    if _SESSION_API is None:
        for directory in (os.path.join(HARNESS_DIR, 'harness'), HARNESS_DIR):
            path = os.path.join(directory, 'session_api.py')
            if os.path.isfile(path):
                spec = importlib.util.spec_from_file_location('_aug_input_session_api', path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                _SESSION_API = module
                break
        else:
            raise FileNotFoundError('session_api.py not found')
    return _SESSION_API


def _run_tmux(*args, input=None, run=None):
    result = _session_api().raw_bytes(*args, input=input, timeout=5, run=run)
    # Injected runners may signal failure by raising and return no exit status.
    returncode = getattr(result, 'returncode', None)
    if isinstance(returncode, int) and returncode:
        raise subprocess.CalledProcessError(returncode, getattr(result, 'args', args))


def send_text(pane: str, text: str, run=None) -> None:
    """Paste one message, then submit it. Caller must hold the writer lock."""
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = ''.join(c for c in text if c in '\n\t' or (ord(c) >= 32 and ord(c) != 127))
    pasted = False
    try:
        _run_tmux('load-buffer', '-b', 'hxaug', '-',
                  input=text.encode(locale.getpreferredencoding(False)), run=run)
        _run_tmux('paste-buffer', '-p', '-d', '-b', 'hxaug', '-t', pane, run=run)
        pasted = True
        time.sleep(0.15)
        _run_tmux('send-keys', '-t', pane, 'Enter', run=run)
    except (subprocess.CalledProcessError, OSError) as exc:
        raise TmuxSendError(exc, pasted) from exc


def interrupt(pane: str, run=None) -> None:
    _run_tmux('send-keys', '-t', pane, 'Escape', run=run)


class Sender:
    def __init__(self, lease, run=subprocess.run, after_write=None):
        self.lease = lease
        self.run = run
        self.after_write = after_write
        self._results = OrderedDict()
        self._lock = threading.Lock()

    def send(self, session, generation, pane, client_id, text, current_generation) -> dict:
        # Protect both deduplication and delivery from concurrent requests.
        # Hold this lock during the lease wait (up to 10 s) by design: single composer.
        with self._lock:
            if client_id in self._results:
                return dict(self._results[client_id])
            cache_failure = False
            try:
                with self.lease.writing('composer'):
                    state = self.lease.get()
                    if generation != current_generation or generation != state['generation']:
                        result = dict(ok=False, reason='generation')
                    elif state['owner'] != 'composer' or state['session'] != session:
                        result = dict(ok=False, reason='owner')
                    else:
                        self.lease.last_console_write = time.time()
                        try:
                            send_text(pane, text, run=self.run)
                        finally:
                            self.lease.last_console_write = time.time()
                            if self.after_write:
                                self.after_write(session, pane)
                        result = dict(ok=True, id=client_id)
            except TmuxSendError as exc:
                result = dict(ok=False, reason=exc.reason, pasted=exc.pasted)
                cache_failure = exc.pasted
            except TimeoutError:
                result = dict(ok=False, reason='busy')
            except PermissionError:
                result = dict(ok=False, reason='permission')
            if result['ok'] or cache_failure:
                self._results[client_id] = result
                if len(self._results) > 200:
                    self._results.popitem(last=False)
            return dict(result)


TAIL_BYTES = 256 * 1024
MAX_READ_BYTES = 4 * 1024 * 1024


class TranscriptCursor:
    """Read complete JSONL records, retaining an unfinished byte sequence."""
    def __init__(self, path):
        self.path = Path(path)
        self.offset = 0
        self.identity = None
        self.partial = b''

    def read(self):
        try:
            with self.path.open('rb') as stream:
                info = os.fstat(stream.fileno())
                identity = (info.st_dev, info.st_ino)
                if self.identity is not None and (identity != self.identity or info.st_size < self.offset):
                    self.identity, self.offset, self.partial = identity, 0, b''
                    return [{'kind': 'reset'}]
                first = self.identity is None
                self.identity = identity
                if first and info.st_size > TAIL_BYTES:
                    # A transcript can be hundreds of MB; read only its tail, never the whole file in the backend loop.
                    stream.seek(info.st_size - TAIL_BYTES)
                    stream.readline()
                else:
                    stream.seek(self.offset)
                data = self.partial + stream.read(MAX_READ_BYTES)
                self.offset = stream.tell()
        except FileNotFoundError:
            if self.identity is None:
                return []
            self.identity, self.offset, self.partial = None, 0, b''
            return [{'kind': 'reset'}]
        lines = data.split(b'\n')
        self.partial = lines.pop()
        events = []
        for line in lines:
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(record, dict):
                continue
            message = record.get('message') or {}
            if not isinstance(message, dict):
                continue
            role = record.get('type', message.get('role'))
            content = message.get('content', [])
            if isinstance(content, str):
                content = [dict(type='text', text=content)]
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                base = dict(uuid=record.get('uuid'), target=None, outcome=None)
                if block.get('type') == 'text' and role in ('user', 'assistant'):
                    events.append(dict(base, kind='user' if role == 'user' else 'text', text=block.get('text', '')))
                elif block.get('type') == 'tool_use':
                    args = block.get('input') or {}
                    target = (args.get('command') or args.get('file_path') or args.get('pattern') or '') if isinstance(args, dict) else ''
                    base['target'] = ' '.join(str(target).split())
                    events.append(dict(base, kind='tool', tool=block.get('name', '')))
                elif block.get('type') == 'tool_result':
                    base['target'] = block.get('tool_use_id')
                    base['outcome'] = 'error' if block.get('is_error') else 'success'
                    events.append(dict(base, kind='tool', tool=block.get('tool_use_id', '')))
        return events


def session_state(telemetry, attention, permissions, now):
    stamp = telemetry.get('time') if telemetry else None
    age = max(0., now - stamp) if isinstance(stamp, (int, float)) and math.isfinite(stamp) else float('inf')
    tool = (telemetry or {}).get('tool')
    mode = attention.get('attention', attention.get('state', ''))
    busy = (telemetry or {}).get('busy')
    if age > 15:
        state = 'unknown'
    elif permissions or mode == 'permission':
        state = 'permission'
    elif busy == 'compacting':
        state = 'compacting'
    elif busy in ('busy', 'working'):
        state = 'working'
    elif mode in ('waiting', 'question'):
        state = 'question'
    elif busy == 'idle':
        state = 'idle'
    else:
        state = 'unknown'
    return dict(state=state, tool=tool, age=age)


class AugmentedInput:
    """Process-local cursor history and delivery observations; never retries input."""
    def __init__(self, lease, sender, clock=time.monotonic):
        self.lease, self.sender, self.clock = lease, sender, clock
        self.sessions = {}
        self.lock = threading.RLock()

    def _poll(self, session, path):
        entry = self.sessions.get(session)
        if entry is None:
            entry = dict(path=path, cursor=TranscriptCursor(path) if path else None,
                         events=[], pending=OrderedDict())
            self.sessions[session] = entry
        if path != entry['path']:
            entry.update(path=path, cursor=TranscriptCursor(path) if path else None, events=[dict(kind='reset')])
        events = entry['cursor'].read() if entry['cursor'] else []
        if any(e['kind'] == 'reset' for e in events):
            entry['events'].clear()
        entry['events'].extend(events)
        del entry['events'][:-2000]
        now = self.clock()
        for pending in entry['pending'].values():
            if pending['status'] != 'pending':
                continue
            if any(e['kind'] == 'user' and e['text'].startswith(pending['prefix']) for e in events):
                pending['status'] = 'delivered'
            elif now - pending['at'] >= 20:
                pending['status'] = 'uncertain'
        return entry

    def send(self, session, generation, pane, client_id, text, current_generation, state, path):
        with self.lock:
            if state['state'] in ('unknown', 'working', 'compacting', 'permission'):
                return dict(ok=False, reason='permission' if state['state'] == 'permission' else 'busy')
            if not isinstance(text, str) or not text or not isinstance(client_id, str) or not client_id:
                raise ValueError('invalid augmented input')
            normalized = text.replace('\r\n', '\n').replace('\r', '\n')
            normalized = ''.join(c for c in normalized if c in '\n\t' or (ord(c) >= 32 and ord(c) != 127))
            if not normalized:
                return dict(ok=False, reason='empty')
            entry = self._poll(session, path)  # Past user records cannot acknowledge this send.
            result = self.sender.send(session, generation, pane, client_id, text, current_generation)
            if result['ok'] and client_id not in entry['pending']:
                entry['pending'][client_id] = dict(at=self.clock(), prefix=normalized[:80], status='pending')
                while len(entry['pending']) > 200:
                    entry['pending'].popitem(last=False)
            return result

    def stream(self, session, path, after_uuid=None):
        with self.lock:
            entry = self._poll(session, path)
            events = entry['events']
            if after_uuid is not None:
                indices = [i for i, e in enumerate(events) if e.get('uuid') == after_uuid]
                if indices:
                    events = events[indices[-1] + 1:]
                else:
                    events = [dict(kind='reset')] + events
            return dict(events=list(events), deliveries={k: v['status'] for k, v in entry['pending'].items()})
