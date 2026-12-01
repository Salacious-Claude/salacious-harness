#!/usr/bin/env python3
"""MemPalace writer lease: who holds it, and drawers that failed to save.

  mempalace_lease.py status     one line per palace lock: writer pid, state, session id, idle hours
  mempalace_lease.py pending    the SessionStart note about unsaved drawers (prints nothing when none)
  mempalace_lease.py selftest   parser checks, no live processes needed

MemPalace's MCP server takes a flock on ~/.mempalace/locks/mine_palace_<hash>.lock and keeps it for
the life of the process; every other server is read-only until that process exits. A server whose
Claude Code session was suspended (Ctrl+Z, state T) never exits, so its idle watchdog cannot free the
lock: this module names that case so the owner can end or resume the job.

Drawers that could not be written are kept in .claude/harness/state/mempalace_pending.json as a list
of {"wing", "room", "content"}; the session saves them with palace_exec action "checkpoint" once it is
the writer, then empties the file.
"""
import glob
import json
import os
import sys
import time

LOCK_GLOB = os.path.expanduser('~/.mempalace/locks/mine_palace_*.lock')
ROOT = os.environ.get('CLAUDE_PROJECT_DIR') or os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
PENDING = os.path.join(ROOT, '.claude', 'harness', 'state', 'mempalace_pending.json')
STATES = {'R': 'running', 'S': 'sleeping', 'D': 'disk wait', 'T': 'STOPPED', 't': 'STOPPED (traced)',
          'Z': 'zombie'}


def config_dir():
    return os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')


def flock_holders(locks_text, inodes):
    """{inode: pid} for FLOCK lines of /proc/locks whose inode is in `inodes`."""
    out = {}
    for line in locks_text.splitlines():
        f = line.split()
        if len(f) < 6 or 'FLOCK' not in f or '->' in f:   # '->' marks a process waiting for it
            continue
        i = f.index('FLOCK')
        try:
            pid, dev = int(f[i + 3]), f[i + 4]
            inode = int(dev.rsplit(':', 1)[1])
        except (IndexError, ValueError):
            continue
        if inode in inodes:
            out[inode] = pid
    return out


def proc_state(stat_text):
    """State letter and parent pid from /proc/<pid>/stat (the command may hold spaces or brackets)."""
    rest = stat_text[stat_text.rindex(')') + 2:].split()
    return rest[0], int(rest[1])


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ''


def session_of(claude_pid):
    """(session id, transcript path) of a Claude Code process, from its sessions/<pid>.json or argv."""
    sid, cwd = '', ''
    try:
        meta = json.loads(_read(os.path.join(config_dir(), 'sessions', '%d.json' % claude_pid)) or '{}')
        sid, cwd = meta.get('sessionId', ''), meta.get('cwd', '')
    except ValueError:
        pass
    if not sid:
        argv = _read('/proc/%d/cmdline' % claude_pid).split('\0')
        for flag in ('--resume', '-r', '--session-id'):
            if flag in argv and argv.index(flag) + 1 < len(argv):
                sid = argv[argv.index(flag) + 1]
                break
    if not sid:
        return '', ''
    slug = cwd.replace('/', '-').replace('.', '-') if cwd else '*'
    hits = glob.glob(os.path.join(config_dir(), 'projects', slug, sid + '.jsonl')) or glob.glob(
        os.path.join(config_dir(), 'projects', '*', sid + '.jsonl'))
    return sid, (hits[0] if hits else '')


def holders():
    """One dict per palace lock file: lock, pid (None when free), state, session, idle_h, tty hint."""
    locks = {}
    for path in glob.glob(LOCK_GLOB):
        try:
            locks[os.stat(path).st_ino] = path
        except OSError:
            pass
    if not locks:
        return []
    owners = flock_holders(_read('/proc/locks'), set(locks))
    out = []
    for inode, path in sorted(locks.items(), key=lambda kv: kv[1]):
        row = {'lock': os.path.basename(path), 'pid': owners.get(inode)}
        pid = row['pid']
        if pid:
            try:
                state, ppid = proc_state(_read('/proc/%d/stat' % pid))
            except (ValueError, IndexError):
                state, ppid = '?', 0
            row['state'] = STATES.get(state, state)
            row['stopped'] = state in ('T', 't')
            row['parent'] = ppid
            sid, transcript = session_of(ppid) if ppid else ('', '')
            row['session'] = sid
            row['idle_h'] = ((time.time() - os.path.getmtime(transcript)) / 3600) if transcript else None
            try:
                row['tty'] = os.readlink('/proc/%d/fd/0' % ppid) if ppid else ''
            except OSError:
                row['tty'] = ''
        out.append(row)
    return out


def describe(row):
    if not row['pid']:
        return 'MemPalace writer (%s): none, the next mutating call takes the lease' % row['lock']
    idle = '?' if row.get('idle_h') is None else '%.1f h' % row['idle_h']
    text = 'MemPalace writer (%s): pid %d, %s, session %s, idle %s' % (
        row['lock'], row['pid'], row['state'], row.get('session') or '?', idle)
    if row.get('stopped'):
        text += ('; its Claude Code session (pid %d, %s) is suspended, so the lease is never freed: '
                 'the owner runs fg in that terminal, or kill -CONT %d (the server alone wakes and its idle '
                 'watchdog exits it once idle past MEMPALACE_MCP_IDLE_HOURS), or kill -9 %d' % (
                     row['parent'], row.get('tty') or 'unknown tty', row['pid'], row['pid']))
    return text


def pending():
    try:
        items = json.loads(_read(PENDING) or '[]')
    except ValueError:
        return []
    return items if isinstance(items, list) else []


def pending_note(rows=None):
    items = pending()
    if not items:
        return ''
    rows = holders() if rows is None else rows
    blocked = [r for r in rows if r.get('pid') and r.get('stopped')]
    rel = os.path.relpath(PENDING, ROOT)
    note = ('MEMPALACE PENDING: %d drawer(s) in %s failed to save earlier. ' % (len(items), rel))
    if blocked:
        return note + ('A suspended session holds the writer lease (%s); leave them until the owner frees '
                       'it. ' % '; '.join(describe(r) for r in blocked)) + 'Do not rewrite them.'
    return note + ('Save them now with one palace_exec call, action "checkpoint", items = the file\'s '
                   'list unchanged; on success write [] to the file. If the call says another writer is '
                   'active, keep the file and say so in one line.')


def selftest():
    fails = 0

    def check(cond, what):
        nonlocal fails
        print(('PASS ' if cond else 'FAIL ') + what)
        fails += 0 if cond else 1
    locks = ('1: POSIX  ADVISORY  WRITE 99 08:30:111 0 EOF\n'
             '9: FLOCK  ADVISORY  WRITE 6033 08:30:356692 0 EOF\n'
             '10: FLOCK  ADVISORY  WRITE 77 00:3f:960 0 EOF\n'
             '11: -> FLOCK  ADVISORY  WRITE 88 08:30:356692 0 EOF\n')
    check(flock_holders(locks, {356692}).get(356692) == 6033, 'flock holder found by inode, waiters ignored')
    check(flock_holders(locks, {111}) == {}, 'POSIX locks ignored')
    check(proc_state('6033 (mempalace (x)) T 5850 5850 5804') == ('T', 5850), 'stat parse with ) in name')
    row = {'lock': 'mine_palace_x.lock', 'pid': 6033, 'state': 'STOPPED', 'stopped': True, 'parent': 5850,
           'session': 'abc', 'idle_h': 26.0, 'tty': '/dev/pts/6'}
    d = describe(row)
    check('suspended' in d and 'kill -CONT 6033' in d and 'session abc' in d, 'stopped holder names the fix')
    check('none' in describe({'lock': 'l', 'pid': None}), 'free lease described')
    global PENDING
    saved = PENDING
    try:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            PENDING = os.path.join(tmp, 'p.json')
            check(pending_note([]) == '', 'no note without pending drawers')
            with open(PENDING, 'w') as f:
                json.dump([{'wing': 'w', 'room': 'r', 'content': 'c'}], f)
            check('action "checkpoint"' in pending_note([]), 'note asks for the flush when writable')
            check('leave them' in pending_note([row]), 'note holds the flush while a stopped session holds it')
    finally:
        PENDING = saved
    print('mempalace_lease selftest: %s, %d failures' % ('PASS' if not fails else 'FAIL', fails))
    return 1 if fails else 0


def main(argv):
    cmd = argv[0] if argv else 'status'
    if cmd == 'status':
        for row in holders():
            print(describe(row))
        return 0
    if cmd == 'pending':
        note = pending_note()
        if note:
            print(note)
        return 0
    if cmd == 'selftest':
        return selftest()
    print(__doc__)
    return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
