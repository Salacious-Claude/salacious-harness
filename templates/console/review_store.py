"""Project-local review records and allowlisted assets; no transport dependencies."""

from contextlib import contextmanager
from datetime import datetime
import codecs
import fcntl
import hashlib
import json
import math
import os
import stat
from pathlib import Path
import tempfile
import threading
import uuid


_LOCKS = {}
_LOCKS_GUARD = threading.Lock()
MAX_RECORD_SIZE = 4 * 1024 * 1024
MAX_IMAGE_SIZE = 32 * 1024 * 1024
MAX_AUDIO_SIZE = 32 * 1024 * 1024
MAX_TEXT_SIZE = 4 * 1024 * 1024
EXTENSIONS = {
    'image': {'.png', '.jpg', '.jpeg'},
    'audio': {'.wav', '.ogg', '.mp3'},
    'text': {'.json', '.yaml', '.yml', '.txt', '.md'},
}


class ReviewStore:
    statuses = ('open', 'claimed', 'done')

    def __init__(self, project, config):
        self.root = Path(project).resolve()
        self.directory = self.root / '.tools/review/comments'
        self.approvals = self.root / '.tools/review/approvals'
        if not isinstance(config, dict) or (config.get('review') is not None
                                            and not isinstance(config['review'], dict)):
            raise ValueError('invalid review config')
        review = config.get('review') or {}
        roots = review.get('roots', [])
        if not isinstance(roots, (dict, list)):
            raise ValueError('invalid roots')
        self.roots = roots if isinstance(roots, dict) else ({'image': roots} if roots else {})
        for kind, patterns in self.roots.items():
            if kind not in EXTENSIONS or not isinstance(patterns, list):
                raise ValueError('invalid asset roots')
            for pattern in patterns:
                self._relative(pattern)
        self.reports = review.get('reports_json', [])
        if not isinstance(self.reports, list):
            raise ValueError('invalid reports')
        for report in self.reports:
            if not isinstance(report, dict):
                raise ValueError('invalid report')
            kind = report.get('kind', 'image')
            if not isinstance(kind, str) or kind not in EXTENSIONS:
                raise ValueError('invalid asset kind')
            if 'key' in report and not isinstance(report['key'], str):
                raise ValueError('invalid report key')
            self._relative(report.get('glob'))
            directories = report.get('allowed_dirs')
            if not isinstance(directories, list):
                raise ValueError('invalid allowed directories')
            for directory in directories:
                self._relative(directory)
        with _LOCKS_GUARD:
            self.lock = _LOCKS.setdefault(self.root, threading.Lock())
        self._hashes = {}

    @staticmethod
    def _relative(name):
        if not isinstance(name, str) or not name or Path(name).is_absolute() or '..' in Path(name).parts or '\x00' in name:
            raise ValueError('invalid project-relative path')
        return Path(name)

    def _safe(self, name, allowed=None):
        path = self.root / self._relative(name)
        try:
            resolved = path.resolve(strict=True)
        except (RuntimeError, OSError) as exc:
            raise ValueError('invalid resolved path') from exc
        if not resolved.is_relative_to(self.root):
            raise ValueError('path outside project')
        if allowed is not None and not any(resolved.is_relative_to(self.root / self._relative(d)) for d in allowed):
            raise ValueError('path outside allowed roots')
        return resolved

    @staticmethod
    def _anchor(pattern):
        parts = []
        for part in Path(pattern).parts:
            if any(c in part for c in '*?['):
                break
            parts.append(part)
        # An exact filename authorizes that file, not its siblings.
        return Path(*parts).as_posix() if parts else '.'

    def _sources(self):
        for kind, patterns in self.roots.items():
            for pattern in patterns:
                for path in self.root.glob(pattern):
                    yield path, pattern, [self._anchor(pattern)], kind
        for report in self.reports:
            for path in self.root.glob(report['glob']):
                try:
                    safe = self._safe(path.relative_to(self.root).as_posix(), [self._anchor(report['glob'])])
                    with self._opened(safe) as stream:
                        raw = stream.read(MAX_TEXT_SIZE + 1)
                    if len(raw) > MAX_TEXT_SIZE:
                        continue
                    data = json.loads(raw)
                    for name in self._strings(data.get(report.get('key', 'renders'), {})):
                        try:
                            relative = self._relative(name)
                        except ValueError:
                            continue
                        yield self.root / relative, report['glob'], report['allowed_dirs'], report.get('kind', 'image')
                except (OSError, ValueError, TypeError, AttributeError):
                    continue

    @classmethod
    def _strings(cls, value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, (dict, list)):
            for child in value.values() if isinstance(value, dict) else value:
                yield from cls._strings(child)

    @staticmethod
    def _cap(kind):
        return {'image': MAX_IMAGE_SIZE, 'audio': MAX_AUDIO_SIZE, 'text': MAX_TEXT_SIZE}[kind]

    def _asset_data(self, name, allowed, kind):
        path = self._safe(name, allowed)
        if path.suffix.lower() not in EXTENSIONS[kind]:
            raise ValueError('unsupported asset extension')
        cap = self._cap(kind)
        with self._opened(path) as stream:
            if os.fstat(stream.fileno()).st_size > cap:
                raise ValueError('asset exceeds size cap')
            data = stream.read(cap + 1)
        if len(data) > cap:
            raise ValueError('asset exceeds size cap')
        self._validate_signature(path, data, kind)
        return path, data

    def _validate_signature(self, path, data, kind):
        suffix = path.suffix.lower()
        if kind == 'image':
            mime = self._mime(data)
            expected = 'image/png' if suffix == '.png' else 'image/jpeg'
            if mime != expected:
                raise ValueError('image signature does not match extension')
        elif kind == 'audio':
            valid = {
                '.wav': data.startswith(b'RIFF') and data[8:12] == b'WAVE',
                '.ogg': data.startswith(b'OggS'),
                '.mp3': data.startswith(b'ID3') or (
                    len(data) >= 4 and data[0] == 0xff and data[1] & 0xe0 == 0xe0
                    and data[1] & 0x18 != 0x08 and data[1] & 0x06 == 0x02
                    and data[2] & 0xf0 not in (0, 0xf0) and data[2] & 0x0c != 0x0c),
            }[suffix]
            if not valid:
                raise ValueError('invalid audio signature')
        else:
            data.decode('utf-8', errors='strict')

    @contextmanager
    def _opened(self, path):
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('not a regular file')
            # Validate the opened inode, including parent-directory replacement races.
            proc_path = '/proc/self/fd/' + str(stream.fileno())
            if os.path.exists(proc_path):
                opened = Path(os.path.realpath(proc_path))
            else:
                opened = Path(os.path.realpath(path))
                if not os.path.samestat(os.fstat(stream.fileno()), os.stat(opened)):
                    raise ValueError('opened file changed')
            if not opened.is_relative_to(self.root) or opened != path:
                raise ValueError('path outside project')
            yield stream

    @staticmethod
    def _mime(data):
        if data.startswith(b'\x89PNG\r\n\x1a\n'):
            return 'image/png'
        if data.startswith(b'\xff\xd8\xff'):
            return 'image/jpeg'
        raise ValueError('not a PNG or JPEG file')

    def _asset_info(self, name, allowed, kind):
        path = self._safe(name, allowed)
        if path.suffix.lower() not in EXTENSIONS[kind]:
            raise ValueError('unsupported asset extension')
        with self._opened(path) as stream:
            info = os.fstat(stream.fileno())
            cap = self._cap(kind)
            if info.st_size > cap:
                raise ValueError('asset exceeds size cap')
            key = (info.st_size, info.st_mtime_ns, info.st_ino, info.st_ctime_ns)
            hit = self._hashes.get(path)
            if hit and hit[:-1] == key:
                return path, info, hit[-1]
            digest = hashlib.sha256()
            decoder = codecs.getincrementaldecoder('utf-8')() if kind == 'text' else None
            total = 0
            prefix = b''
            while chunk := stream.read(min(1024 * 1024, cap + 1 - total)):
                total += len(chunk)
                if total > cap:
                    raise ValueError('asset exceeds size cap')
                if not prefix:
                    prefix = chunk[:12]
                digest.update(chunk)
                if decoder is not None:
                    decoder.decode(chunk, final=False)
            if decoder is not None:
                decoder.decode(b'', final=True)
            else:
                self._validate_signature(path, prefix, kind)
            value = digest.hexdigest()
            self._hashes[path] = key + (value,)
            return path, info, value

    def digest(self, path):
        return self._asset_info(path.relative_to(self.root).as_posix(), None, 'image')[2]

    def assets(self):
        """Inventory only explicitly nominated assets, deduplicated by resolved path."""
        found = {}
        for path, _, allowed, kind in self._sources():
            try:
                safe, info, digest = self._asset_info(path.relative_to(self.root).as_posix(), allowed, kind)
                name = safe.relative_to(self.root).as_posix()
                found.setdefault(name, dict(path=name, kind=kind, size=info.st_size,
                                            sha256=digest))
            except (OSError, ValueError):
                continue
        self._hashes = {path: value for path, value in self._hashes.items()
                        if path.relative_to(self.root).as_posix() in found}
        return sorted(found.values(), key=lambda row: row['path'])

    def images(self):
        found = {}
        for path, source, allowed, kind in self._sources():
            if kind != 'image':
                continue
            try:
                name = path.relative_to(self.root).as_posix()
                safe, info, digest = self._asset_info(name, allowed, 'image')
                name = safe.relative_to(self.root).as_posix()
                found.setdefault(name, dict(path=name, source=source, mtime=info.st_mtime,
                                            size=info.st_size, sha256=digest))
            except (OSError, ValueError):
                continue
        return sorted(found.values(), key=lambda row: (row['source'], -row['mtime'], row['path']))

    def _selected_image(self, name):
        self._relative(name)
        for path, _, allowed, kind in self._sources():
            if kind != 'image':
                continue
            try:
                safe = self._safe(path.relative_to(self.root).as_posix(), allowed)
                if path.relative_to(self.root).as_posix() == name or safe.relative_to(self.root).as_posix() == name:
                    return safe, allowed
            except (ValueError, OSError):
                continue
        raise ValueError('image is not in review sources')

    def read_image(self, path):
        safe, allowed = self._selected_image(path)
        _, data = self._asset_data(safe.relative_to(self.root).as_posix(),
                                   allowed, 'image')
        return data, self._mime(data)

    def read_asset(self, path):
        self._canonical_asset(path)
        for source, _, allowed, kind in self._sources():
            if source.relative_to(self.root).as_posix() != path:
                continue
            if self._safe(path, allowed) != self.root / path:
                raise ValueError('redirected asset')
            safe, data = self._asset_data(path, allowed, kind)
            if kind == 'image':
                mime = self._mime(data)
            elif kind == 'audio':
                mime = {'.wav': 'audio/wav', '.ogg': 'audio/ogg',
                        '.mp3': 'audio/mpeg'}[safe.suffix.lower()]
            else:
                mime = {'.json': 'application/json', '.yaml': 'application/yaml',
                        '.yml': 'application/yaml'}.get(
                            safe.suffix.lower(), 'text/plain; charset=utf-8')
            return data, mime, kind
        raise ValueError('asset is not in review sources')

    def _check_directory(self, directory=None):
        directory = self.directory if directory is None else directory
        # Reject redirected storage, including symlinks to other project directories.
        try:
            resolved = directory.resolve()
        except RuntimeError as exc:
            raise ValueError('symlink loop') from exc
        if resolved != directory:
            raise ValueError('review directory is redirected')

    def comment_path(self, ident):
        if not isinstance(ident, str) or str(uuid.UUID(ident)) != ident:
            raise ValueError('invalid comment id')
        self._check_directory()
        path = self.directory / (ident + '.json')
        if path.is_symlink():
            raise ValueError('redirected comment record')
        return path

    @contextmanager
    def _writing(self):
        with self.lock:
            self._check_directory()
            self.directory.mkdir(parents=True, exist_ok=True)
            lock_path = self.directory / '.lock'
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'a') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(stream, fcntl.LOCK_UN)

    def _write(self, record, target=None):
        target = self.comment_path(record['id']) if target is None else target
        directory = target.parent
        self._check_directory(directory)
        directory.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=directory, prefix='.record-')
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(record, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, target)
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                try:
                    os.fsync(directory_fd)
                except OSError:
                    pass  # The record was already replaced successfully.
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def _load(self, path):
        if path.is_symlink():
            raise ValueError('redirected comment record')
        with self._opened(path) as stream:
            raw = stream.read(MAX_RECORD_SIZE + 1)
        if len(raw) > MAX_RECORD_SIZE:
            raise ValueError('record exceeds size cap')
        try:
            return self._checked_record(path, json.loads(raw))
        except (KeyError, TypeError, AttributeError, RecursionError) as exc:
            raise ValueError('invalid record') from exc

    def _checked_record(self, path, record):
        if not isinstance(record, dict) or record.get('version') not in (1, 2):
            raise ValueError('invalid record')
        if self.comment_path(record['id']) != path:
            raise ValueError('record id mismatch')
        self._relative(record['image'] if record['version'] == 1 else record['asset'])
        if record['status'] not in self.statuses or not isinstance(record['created_at'], str):
            raise ValueError('invalid record')
        if not isinstance(record['sha256'], str) or not isinstance(record['text'], str):
            raise ValueError('invalid record')
        if record['version'] == 1:
            self._coordinates(record)
        else:
            self._validate_anchor(record['kind'], record['anchor'])
        return record

    @staticmethod
    def _coordinates(data):
        for value in (data['x'], data['y']):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError('invalid coordinates')

    @classmethod
    def _validate_anchor(cls, kind, anchor):
        if not isinstance(anchor, dict):
            raise ValueError('invalid anchor')
        if kind == 'image' and set(anchor) == {'x', 'y'}:
            cls._coordinates(anchor)
        elif kind == 'audio' and set(anchor) == {'t'}:
            value = anchor['t']
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError('invalid audio anchor')
        elif kind == 'text' and set(anchor) in ({'line'}, {'line', 'end'}):
            line, end = anchor['line'], anchor.get('end', anchor['line'])
            if type(line) is not int or type(end) is not int or not 1 <= line <= end:
                raise ValueError('invalid text anchor')
            anchor = dict(line=line, end=end)
        else:
            raise ValueError('invalid anchor shape')
        return dict(anchor)

    def _canonical_asset(self, asset):
        path = self._relative(asset)
        if '\\' in asset or path.as_posix() != asset or asset == '.':
            raise ValueError('asset path is not canonical')
        return path

    @staticmethod
    def _normalized(record):
        if record['version'] == 1:
            return dict(record, asset=record['image'], kind='image',
                        anchor=dict(x=record['x'], y=record['y']))
        return dict(record, anchor=ReviewStore._validate_anchor(record['kind'], record['anchor']))

    def _selected_asset(self, asset):
        self._canonical_asset(asset)
        for row in self.assets():
            if row['path'] == asset:
                return row
        raise ValueError('asset is not in review sources')

    def save(self, record):
        if not isinstance(record, dict):
            raise ValueError('invalid comment record')
        required = {'id', 'text', 'asset', 'anchor'} if 'asset' in record else {'id', 'text', 'image', 'x', 'y'}
        if not required <= record.keys():
            raise ValueError('missing comment fields')
        asset = record['asset'] if 'asset' in record else record['image']
        self._canonical_asset(asset)
        with self._writing():
            target = self.comment_path(record['id'])
            row = self._selected_asset(asset)
            kind = row['kind']
            if record.get('kind', kind) != kind:
                raise ValueError('asset kind mismatch')
            anchor = record['anchor'] if 'asset' in record else {k: record[k] for k in ('x', 'y')}
            anchor = self._validate_anchor(kind, anchor)
            text = record['text']
            if not isinstance(text, str) or not text.strip() or len(text) > 10000:
                raise ValueError('invalid text')
            if record.get('sha256', row['sha256']) != row['sha256']:
                raise ValueError('asset changed; reload before commenting')
            if target.exists():
                return self._normalized(self._load(target))
            saved = dict(version=2, id=record['id'], asset=asset, kind=kind,
                         sha256=row['sha256'], anchor=anchor, text=text.strip(), status='open',
                         created_at=datetime.now().astimezone().isoformat())
            self._write(saved)
            return saved

    def set_status(self, ident, status):
        if status not in self.statuses:
            raise ValueError('invalid status')
        with self._writing():
            record = self._load(self.comment_path(ident))
            record['status'] = status
            self._write(record)
            return record

    def _comments(self, known, asset=None, *, strict=False):
        self._check_directory()
        result = []
        for path in self.directory.glob('*.json'):
            try:
                record = self._normalized(self._load(path))
                if asset is None or record['asset'] == asset:
                    result.append(dict(record, stale=known.get(record['asset']) != record['sha256']))
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
                if strict:
                    raise ValueError('unreadable comment record') from exc
                continue
        return sorted(result, key=lambda row: row['created_at'], reverse=True)

    def comments(self, asset=None, *, image=None):
        if image is not None:
            if asset is not None and asset != image:
                raise ValueError('conflicting asset filters')
            asset = image
        if asset is not None:
            self._canonical_asset(asset)
        with self.lock:
            return self._comments({row['path']: row['sha256'] for row in self.assets()}, asset)

    def _approval_path(self, asset):
        self._canonical_asset(asset)
        self._check_directory(self.approvals)
        path = self.approvals / (hashlib.sha256(asset.encode('utf-8')).hexdigest() + '.json')
        if path.is_symlink():
            raise ValueError('redirected approval record')
        return path

    def _approval(self, asset):
        path = self._approval_path(asset)
        try:
            with self._opened(path) as stream:
                raw = stream.read(MAX_RECORD_SIZE + 1)
            if len(raw) > MAX_RECORD_SIZE:
                raise ValueError('record exceeds size cap')
            record = json.loads(raw)
            if (not isinstance(record, dict) or type(record.get('version')) is not int
                    or record['version'] != 1 or record['asset'] != asset
                    or not isinstance(record['kind'], str)
                    or record['kind'] not in EXTENSIONS
                    or not isinstance(record['sha256'], str)
                    or not isinstance(record['approved_at'], str)):
                raise ValueError('invalid approval')
            return record
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return None

    def approve(self, asset, sha256):
        with self._writing():
            row = self._selected_asset(asset)
            if sha256 != row['sha256']:
                raise ValueError('asset changed; reload')
            if any(not c['stale'] and c['status'] in ('open', 'claimed')
                   for c in self._comments({asset: sha256}, asset, strict=True)):
                raise ValueError('asset has unresolved comments')
            record = dict(version=1, asset=asset, kind=row['kind'], sha256=sha256,
                          approved_at=datetime.now().astimezone().isoformat())
            self._write(record, self._approval_path(asset))
            return record

    def reopen(self, asset):
        with self._writing():
            path = self._approval_path(asset)
            try:
                path.unlink()
            except FileNotFoundError:
                return
            fd = os.open(self.approvals, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def queue(self):
        with self.lock:
            rows = self.assets()
            comments = self._comments({r['path']: r['sha256'] for r in rows})
            result = []
            for row in rows:
                approval = self._approval(row['path'])
                if approval is None or approval['sha256'] != row['sha256']:
                    count = sum(c['asset'] == row['path'] and not c['stale']
                                and c['status'] in ('open', 'claimed') for c in comments)
                    result.append(dict(row, open=count))
            return result

    def completed(self):
        with self.lock:
            rows = self.assets()
            comments = self._comments({r['path']: r['sha256'] for r in rows})
            result = []
            for row in rows:
                approval = self._approval(row['path'])
                if approval is not None and approval['sha256'] == row['sha256']:
                    count = sum(c['asset'] == row['path'] and not c['stale']
                                and c['status'] in ('open', 'claimed') for c in comments)
                    result.append(dict(row, open=count, approved_at=approval['approved_at']))
            return sorted(result, key=lambda row: row['approved_at'], reverse=True)
