"""Choose a project's main Claude transcript using local session state."""

from itertools import islice
import json
import os
import re
import stat
from typing import NamedTuple


class _Transcript(NamedTuple):
    sid: str
    config_dir: str
    path: str
    mtime_ns: int


def tmux_owns_project(want, name, pane_path, root):
    return (bool(want and name) and name.lower() == want.lower()
            or bool(pane_path) and os.path.realpath(pane_path) == os.path.realpath(root))


def mangle(root):
    return re.sub(r'[^A-Za-z0-9]', '-', os.path.abspath(root))


def _main_header(path):
    """False for a sidechain or a headless run: `claude -p` (console, judge, digest) writes
    transcripts into the same project folder with entrypoint 'sdk-cli' (line 4 or 5)."""
    try:
        with open(path, 'rb') as transcript:
            for line in islice(transcript, 20):
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                if entry.get('isSidechain') is True or str(entry.get('entrypoint') or '').startswith('sdk'):
                    return False
    except OSError:
        return False
    return True


def main_transcripts(root, config_dirs):
    """Yield the ID, config directory, path and mtime for each main transcript."""
    project = mangle(root)
    for directory in dict.fromkeys(os.fspath(d) for d in config_dirs if d):
        try:
            with os.scandir(os.path.join(directory, 'projects', project)) as entries:
                files = sorted(entries, key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in files:
            if not entry.name.endswith('.jsonl') or entry.name.startswith('agent-'):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and _main_header(entry.path):
                yield _Transcript(entry.name[:-len('.jsonl')], directory, entry.path, info.st_mtime_ns)


def _state_value(state_dir, name):
    try:
        with open(os.path.join(state_dir, name), encoding='utf-8') as saved:
            return saved.read().rstrip('\r\n')
    except (OSError, UnicodeError):
        return ''


def _confirmed_copy(state_dir, best, transcripts):
    """Use the session record to confirm which account owns a tied copy of this ID."""
    copies = [t for t in transcripts if t.sid == best.sid and t.mtime_ns == best.mtime_ns]
    if len(copies) > 1:
        try:
            with open(os.path.join(state_dir, 'sessions', best.sid + '.json'), encoding='utf-8') as saved:
                record = json.load(saved)
        except (OSError, ValueError):
            return best
        path = record.get('transcript') if isinstance(record, dict) else None
        if isinstance(path, str) and os.path.isabs(path):
            return next((t for t in copies if os.path.realpath(t.path) == os.path.realpath(path)), best)
    return best


def pick(state_dir, root, env, home):
    """Return the session ID, account directory and reason for the next start."""
    state_dir = env.get('HARNESS_STATE_DIR') or state_dir
    recorded = _state_value(state_dir, 'session')
    config_dirs = [_state_value(state_dir, 'session_config_dir'), env.get('CLAUDE_CONFIG_DIR')]
    try:
        with os.scandir(home) as entries:
            config_dirs.extend(sorted(entry.path for entry in entries
                                      if entry.name.startswith('.claude') and entry.is_dir()))
    except OSError:
        pass

    transcripts = list(main_transcripts(root, config_dirs))
    best = max(transcripts, key=lambda t: (t.mtime_ns, t.sid == recorded), default=None)
    if best is None:
        return dict(sid='', config_dir='', reason='no earlier conversation found: starting new')
    best = _confirmed_copy(state_dir, best, transcripts)
    reason = 'recorded session' if best.sid == recorded else 'newest main transcript'
    return dict(sid=best.sid, config_dir=best.config_dir, reason=reason)
