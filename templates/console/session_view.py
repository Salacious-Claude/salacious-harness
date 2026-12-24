"""Session view: a session transcript as view items, plus the header facts (stdlib only).

The console draws its own view of a Claude Code session from the transcript the session writes; Claude Code keeps
running in tmux. This module only parses: it imports nothing from the console backend.

  ViewCursor(path).read()   new view items since the last call (kinds owner, reply, tool), [RESET, ...] after a reset
  ViewStore(path)           at most MAX_ITEMS items of one session: since(after), image(ref)
  header_facts(...)         the ten header values, each None when its source is absent
"""
import json
import os
from pathlib import Path

TAIL_BYTES = 2 * 1024 * 1024        # first read: only the tail of a transcript
READ_BYTES = 8 * 1024 * 1024        # most bytes taken by one read() call
MAX_LINE_BYTES = 64 * 1024 * 1024   # a longer record is skipped, never buffered
TEXT_CAP = 16 * 1024                # a card's input, result and diff sides, each
MESSAGE_CAP = 256 * 1024            # an owner or reply text
IMAGE_CAP = 4 * 1024 * 1024         # decoded bytes of one image served by ViewStore.image()
MAX_ITEMS = 2000                    # items kept per session
SUMMARY_CHARS = 120

RESET = 'reset'                     # kind of the marker item a cursor returns first after a reset
DIFF_TOOLS = ('Edit', 'Write', 'MultiEdit')
FACT_KEYS = ('model', 'effort', 'context', 'five_hour', 'week', 'tokens', 'permission_mode', 'bg_shells',
             'park', 'wait')

_SUMMARY_KEYS = ('description', 'command', 'file_path', 'notebook_path', 'path', 'pattern', 'query', 'url',
                 'prompt', 'skill', 'subject')


def cut(text, cap=TEXT_CAP):
    """(text cut to at most `cap` UTF-8 bytes, whether it was cut)."""
    if not isinstance(text, str):
        text = '' if text is None else str(text)
    raw = text.encode('utf-8', 'replace')
    if len(raw) <= cap:
        return text, False
    return raw[:cap].decode('utf-8', 'ignore'), True


def _one_line(text):
    line = ' '.join(str(text).split())
    return line if len(line) <= SUMMARY_CHARS else line[:SUMMARY_CHARS - 1] + '\u2026'


def tool_summary(name, data):
    """One line that says what a tool call does, taken from its input."""
    if isinstance(data, dict):
        for key in _SUMMARY_KEYS:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return _one_line(value)
        for value in data.values():
            if isinstance(value, str) and value.strip():
                return _one_line(value)
    return _one_line(name or '')


def tool_diff(name, data):
    """({old, new, path[, hunks]} or None, truncated) for an Edit, Write or MultiEdit input."""
    if name not in DIFF_TOOLS or not isinstance(data, dict):
        return None, False
    if name == 'Write':
        pairs = [('', data.get('content'))]
    elif name == 'Edit':
        pairs = [(data.get('old_string'), data.get('new_string'))]
    else:
        edits = data.get('edits')
        pairs = [(e.get('old_string'), e.get('new_string')) for e in edits if isinstance(e, dict)] \
            if isinstance(edits, list) else []
    pairs = [(old if isinstance(old, str) else '', new if isinstance(new, str) else '') for old, new in pairs]
    old, cut_old = cut('\n'.join(p[0] for p in pairs))
    new, cut_new = cut('\n'.join(p[1] for p in pairs))
    path = data.get('file_path')
    diff = dict(old=old, new=new, path=path if isinstance(path, str) else None)
    truncated = cut_old or cut_new
    if name == 'MultiEdit':
        hunks, room = [], TEXT_CAP
        for a, b in pairs:
            a, cut_a = cut(a, max(room, 0))
            b, cut_b = cut(b, max(room, 0))
            room -= len(a.encode('utf-8')) + len(b.encode('utf-8'))
            truncated = truncated or cut_a or cut_b
            hunks.append(dict(old=a, new=b))
        diff['hunks'] = hunks
    return diff, truncated


def _input_text(name, data):
    if name in DIFF_TOOLS and isinstance(data, dict):
        data = {k: v for k, v in data.items() if k not in ('old_string', 'new_string', 'content', 'edits')}
    try:
        text = json.dumps(data, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        text = str(data)
    return cut(text)


def _image_blocks(content):
    return [b for b in content if isinstance(b, dict) and b.get('type') == 'image'] \
        if isinstance(content, list) else []


def _text_of(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ''
    return '\n'.join(b['text'] for b in content
                     if isinstance(b, dict) and b.get('type') == 'text' and isinstance(b.get('text'), str))


def _media_type(block):
    source = block.get('source')
    kind = source.get('media_type') if isinstance(source, dict) else None
    return kind if isinstance(kind, str) else None


class ViewCursor:
    """Read a transcript incrementally by byte offset and turn complete records into view items.

    read() returns the items that are new since the last call. A tool call is one item: it is returned when the
    tool_use is read (done False) and again, with the same id, when its tool_result arrives. After the file was
    replaced, shrank or disappeared, the first returned item is {'kind': 'reset'} and everything read before is void.
    Image bodies never enter an item: an item lists refs {id, index, media_type}; image() reads one body from disk.
    """

    def __init__(self, path):
        self.path = Path(path)
        self._forget_all()

    def _forget_all(self):
        self.offset = 0
        self.identity = None
        self.partial = b''
        self.skipping = False
        self.pending = {}       # tool_use_id -> the card still waiting for its result
        self.images = {}        # (item id, index) -> (line offset, line length, locator)
        self.facts = dict(model=None, effort=None, context=None, permission_mode=None)

    def forget(self, item_id):
        """Drop what is kept for an item that its holder no longer keeps."""
        for key in [k for k in self.images if k[0] == item_id]:
            del self.images[key]
        for tool, item in list(self.pending.items()):
            if item['id'] == item_id:
                del self.pending[tool]

    def read(self):
        out = []
        try:
            with self.path.open('rb') as stream:
                info = os.fstat(stream.fileno())
                identity = (info.st_dev, info.st_ino)
                if self.identity is not None and (identity != self.identity or info.st_size < self.offset):
                    self._forget_all()
                    out.append(dict(kind=RESET))
                if self.identity is None and info.st_size > TAIL_BYTES:
                    # A transcript can be hundreds of MB: the first read takes only its tail.
                    stream.seek(info.st_size - TAIL_BYTES)
                    stream.readline()
                    start = stream.tell()
                else:
                    start = self.offset
                    stream.seek(start)
                self.identity = identity
                chunk = stream.read(READ_BYTES)
                self.offset = start + len(chunk)
        except OSError:
            if self.identity is None:
                return out
            self._forget_all()
            return [dict(kind=RESET)]
        if self.skipping:
            end = chunk.find(b'\n')
            if end < 0:
                return out
            chunk, start, self.skipping = chunk[end + 1:], start + end + 1, False
        data = self.partial + chunk
        position = start - len(self.partial)
        lines = data.split(b'\n')
        self.partial = lines.pop()
        if len(self.partial) > MAX_LINE_BYTES:
            self.partial, self.skipping = b'', True
        emitted = {}
        for line in lines:
            if b'"user"' in line or b'"assistant"' in line:
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError, RecursionError):
                    record = None
                if isinstance(record, dict):
                    for item in self._record(record, position, len(line)):
                        # one entry per id and call: a card read and answered in one call is returned once
                        if item['id'] in emitted:
                            out[emitted[item['id']]] = item
                        else:
                            emitted[item['id']] = len(out)
                            out.append(item)
            position += len(line) + 1
        while len(self.pending) > MAX_ITEMS:
            self.forget(next(iter(self.pending.values()))['id'])
        return out

    # -- records ---------------------------------------------------------------------------------------------------
    def _record(self, record, position, length):
        kind = record.get('type')
        message = record.get('message')
        if kind not in ('user', 'assistant') or not isinstance(message, dict) or record.get('isSidechain'):
            return []
        uuid = record.get('uuid')
        if not isinstance(uuid, str) or not uuid:
            return []
        stamp = record.get('timestamp') if isinstance(record.get('timestamp'), str) else None
        where = (position, length)
        if kind == 'assistant':
            return self._assistant(record, message, uuid, stamp)
        return self._user(record, message, uuid, stamp, where)

    def _assistant(self, record, message, uuid, stamp):
        model = message.get('model')
        if isinstance(model, str) and model and not model.startswith('<'):
            self.facts['model'] = model
        if isinstance(record.get('effort'), str) and record['effort']:
            self.facts['effort'] = record['effort']
        usage = message.get('usage')
        if isinstance(usage, dict):
            parts = [usage.get(k) for k in ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')]
            if isinstance(parts[0], int) and not isinstance(parts[0], bool):
                self.facts['context'] = sum(p for p in parts if isinstance(p, int) and not isinstance(p, bool))
        items = []
        content = message.get('content')
        for index, block in enumerate(content if isinstance(content, list) else []):
            if not isinstance(block, dict):
                continue
            if block.get('type') == 'text' and isinstance(block.get('text'), str) and block['text'].strip():
                text, truncated = cut(block['text'], MESSAGE_CAP)
                items.append(dict(id='%s:%d' % (uuid, index), kind='reply', time=stamp, text=text,
                                  truncated=truncated))
            elif block.get('type') == 'tool_use' and isinstance(block.get('id'), str) and block['id']:
                name = block.get('name') if isinstance(block.get('name'), str) else ''
                data = block.get('input')
                text, cut_input = _input_text(name, data)
                diff, cut_diff = tool_diff(name, data)
                item = dict(id='tool:' + block['id'], kind='tool', time=stamp, tool_use_id=block['id'], name=name,
                            summary=tool_summary(name, data), input=text, result=None, is_error=False, done=False,
                            diff=diff, images=[], truncated=cut_input or cut_diff)
                self.pending[block['id']] = item
                items.append(dict(item))
        return items

    def _user(self, record, message, uuid, stamp, where):
        if isinstance(record.get('permissionMode'), str) and record['permissionMode']:
            self.facts['permission_mode'] = record['permissionMode']
        content = message.get('content')
        items = []
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get('type') != 'tool_result':
                continue
            tool = block.get('tool_use_id')
            card = self.pending.pop(tool, None) if isinstance(tool, str) else None
            if card is None:
                continue        # its tool_use lies before the tail that was read
            text, truncated = cut(_text_of(block.get('content')))
            refs = []
            for index, image in enumerate(_image_blocks(block.get('content'))):
                refs.append(dict(id=card['id'], index=index, media_type=_media_type(image)))
                self.images[(card['id'], index)] = where + (('result', tool),)
            items.append(dict(card, result=text, is_error=bool(block.get('is_error')), done=True, images=refs,
                              truncated=card['truncated'] or truncated))
        if record.get('isMeta') or record.get('isCompactSummary'):
            return items
        raw = _text_of(content)
        refs = []
        for index, image in enumerate(_image_blocks(content)):
            refs.append(dict(id=uuid, index=index, media_type=_media_type(image)))
            self.images[(uuid, index)] = where + (('message', None),)
        if raw.strip() or refs:
            text, truncated = cut(raw, MESSAGE_CAP)
            items.append(dict(id=uuid, kind='owner', time=stamp, text=text, images=refs, truncated=truncated))
        return items

    # -- images ----------------------------------------------------------------------------------------------------
    def image(self, item_id, index):
        """{media_type, data} of one image, read from the transcript; ValueError when unknown or over IMAGE_CAP."""
        try:
            position, length, (kind, tool) = self.images[(item_id, index)]
        except (KeyError, TypeError):
            raise ValueError('unknown image') from None
        if length > MAX_LINE_BYTES:
            raise ValueError('image too large')
        try:
            with self.path.open('rb') as stream:
                info = os.fstat(stream.fileno())
                if (info.st_dev, info.st_ino) != self.identity:
                    raise ValueError('unknown image')
                stream.seek(position)
                record = json.loads(stream.read(length))
            content = record['message']['content']
            if kind == 'result':
                content = next(b for b in content if isinstance(b, dict) and b.get('type') == 'tool_result'
                               and b.get('tool_use_id') == tool).get('content')
            source = _image_blocks(content)[index]['source']
            data, media_type = source['data'], source.get('media_type')
            if source.get('type') != 'base64' or not isinstance(data, str):
                raise ValueError('unknown image')
        except (OSError, UnicodeError, KeyError, IndexError, TypeError, StopIteration, RecursionError):
            raise ValueError('unknown image') from None
        except json.JSONDecodeError:
            raise ValueError('unknown image') from None
        if len(data) * 3 // 4 > IMAGE_CAP:
            raise ValueError('image too large')
        return dict(media_type=media_type if isinstance(media_type, str) else None, data=data)


class ViewStore:
    """The view items of one session, at most MAX_ITEMS (the oldest are dropped)."""

    def __init__(self, path, limit=MAX_ITEMS):
        self.cursor = ViewCursor(path)
        self.limit = limit
        self.items = []
        self.created = {}       # id -> revision at which the item was added
        self.changed = {}       # id -> revision of its last change
        self.revision = 0

    def refresh(self):
        for item in self.cursor.read():
            if item.get('kind') == RESET:
                self.items, self.created, self.changed = [], {}, {}
                continue
            self.revision += 1
            if item['id'] in self.created:
                for index in range(len(self.items) - 1, -1, -1):
                    if self.items[index]['id'] == item['id']:
                        self.items[index] = item
                        break
            else:
                self.items.append(item)
                self.created[item['id']] = self.revision
            self.changed[item['id']] = self.revision
        while len(self.items) > self.limit:
            old = self.items.pop(0)['id']
            self.created.pop(old, None)
            self.changed.pop(old, None)
            self.cursor.forget(old)

    def since(self, after=None):
        """{items, reset}: the items after the id `after`, and the earlier ones changed since `after` was added
        (a card that got its result; same id, replace it). An unknown id gives everything with reset True."""
        self.refresh()
        if after is None or after == '':
            return dict(items=list(self.items), reset=False)
        mark = self.created.get(after) if isinstance(after, str) else None
        if mark is None:
            return dict(items=list(self.items), reset=True)
        at = next(i for i, item in enumerate(self.items) if item['id'] == after)
        updated = [item for item in self.items[:at + 1] if self.changed[item['id']] > mark]
        return dict(items=updated + self.items[at + 1:], reset=False)

    def image(self, ref):
        """{media_type, data} for an image ref {id, index}; ValueError when unknown or over 4 MiB."""
        if not isinstance(ref, dict) or not isinstance(ref.get('id'), str) \
                or not isinstance(ref.get('index'), int) or isinstance(ref.get('index'), bool):
            raise ValueError('unknown image')
        if ref['id'] not in self.created:
            raise ValueError('unknown image')
        return self.cursor.image(ref['id'], ref['index'])

    def header_facts(self, row, telemetry, state, wait, cursor=None):
        return header_facts(row, telemetry, state, wait, self.cursor if cursor is None else cursor)


def _pick(keys, *sources):
    for source in sources:
        if isinstance(source, dict):
            for key in keys:
                value = source.get(key)
                if value is not None and value != '':
                    return value
    return None


def header_facts(row, telemetry, state, wait, cursor):
    """The ten header values, selected from their sources and never guessed: None when a source is absent.

    row: the console's session row; telemetry: its status record; state: the session state dict; wait: the wait kind
    of the live pane; cursor: the session's ViewCursor (model, effort, context and permission mode of the transcript
    stand in when the telemetry does not carry them).
    """
    seen = getattr(cursor, 'facts', None)
    return dict(
        model=_pick(('model',), telemetry, seen),
        effort=_pick(('effort',), telemetry, seen),
        context=_pick(('context', 'tokens'), telemetry) if _pick(('context', 'tokens'), telemetry) is not None
        else _pick(('context',), seen),
        five_hour=_pick(('five_hour',), telemetry, row),
        week=_pick(('week',), telemetry, row),
        tokens=_pick(('tokens',), row),
        permission_mode=_pick(('permission_mode', 'permissionMode'), telemetry, seen),
        bg_shells=_pick(('bg_shells',), telemetry, row, state),
        park=_pick(('park', 'parked'), row, telemetry, state),
        wait=wait if wait is not None and wait != '' else None,
    )
