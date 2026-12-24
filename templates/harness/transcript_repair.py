"""Repair blank transcript records and identify conversations awaiting a reply."""

import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time


def _blank(line):
    return not line.strip(b'\0 \t\n\r\v\f')


def _backup(source, backup_dir, name):
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = int(time.time())
    while True:
        backup = backup_dir / f'{name}.{timestamp}.bak'
        try:
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            timestamp += 1
        else:
            break

    try:
        with os.fdopen(fd, 'wb') as output:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        backup.unlink()
        raise
    return backup


def repair(path, backup_dir):
    """Back up and drop blank or NUL-only records, returning the number dropped."""
    path = Path(path)
    dropped = 0
    with path.open('rb') as source:
        original = os.fstat(source.fileno())
        for number, line in enumerate(source, 1):
            if _blank(line):
                dropped += 1
                continue
            try:
                json.loads(line)
            except (ValueError, RecursionError):
                print(f'{path}:{number}: keeping unparseable transcript line', file=sys.stderr)

        if not dropped:
            return 0
        source.seek(0)
        backup = _backup(source, Path(backup_dir), path.name)

    fd, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output, backup.open('rb') as saved:
            for line in saved:
                if not _blank(line):
                    output.write(line)
            os.fchmod(output.fileno(), stat.S_IMODE(original.st_mode))
            output.flush()
            os.fsync(output.fileno())
        current = path.stat()
        if (not os.path.samestat(original, current) or original.st_size != current.st_size
                or original.st_mtime_ns != current.st_mtime_ns):
            raise OSError(f'{path}: transcript changed during repair')
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return dropped


def needs_continue(path):
    """Return whether the last main turn is a compact summary or ends on a user entry.

    A local slash command (/clear, /exit, /model ...) is written as user entries too: a meta
    <local-command-caveat>, the <command-name> line and its <local-command-stdout>. The model never
    answers those, so they do not leave a turn pending: a session parked with /clear and then shut
    down cleanly had resumed with the crash prompt (owner 2026-12-06). A prompt command (a skill),
    which has no caveat before it, still counts."""
    pending = False
    after_caveat = False
    with open(path, 'rb') as source:
        for line in source:
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(entry, dict) or entry.get('isSidechain'):
                continue
            kind = entry.get('type')
            if kind not in ('user', 'assistant'):
                continue
            message = entry.get('message')
            content = message.get('content') if isinstance(message, dict) else None
            text = content.lstrip() if isinstance(content, str) else ''
            if kind == 'user' and not entry.get('isCompactSummary'):
                if text.startswith('<local-command-caveat>'):
                    after_caveat = True
                    continue
                if text.startswith('<local-command-') or (after_caveat and '<command-name>' in text):
                    continue
                if entry.get('isMeta'):
                    continue
            after_caveat = False
            pending = kind == 'user' or entry.get('isCompactSummary') is True
    return pending
