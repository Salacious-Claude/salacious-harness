#!/usr/bin/env python3
"""Machine-wide ledger of disk space claimed by bulk copies and downloads.

Event-based only: every method runs once, under the ledger lock, when a caller reports an event
(session start, disk check, tool pre-flight, tool end, job start, job exit, ./hx disk)."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import time
import uuid

import gpu_lease
from gpu_lease import _atomic_write, _boot_id


GIB = 1024 ** 3
DEFAULTS = {
    'disk_warn_gib': 50,
    'disk_trip_gib': 20,
    'disk_bulk_min_gib': 1,
    'disk_claim_grace_s': 120,
}
PROC = Path('/proc')
ROOT = '/'


def disk_dir():
    """Machine-wide state dir (.lock, claims.json, cap.json, disk.log, optional config.json)."""
    env = os.environ
    if env.get('HARNESS_DISK_DIR'):
        return os.path.expanduser(env['HARNESS_DISK_DIR'])
    for key in ('HARNESS_STATE_DIR', 'HARNESS_CPU_DIR'):
        if env.get(key):
            return os.path.join(os.path.expanduser(env[key]), 'harness-disk')
    return os.path.expanduser('~/.claude/harness-disk')


def cmd_sha(text):
    """Stable short hash of a command text (cmd_sha and inner_sha of a claim)."""
    return hashlib.sha256(str(text).encode('utf-8', 'replace')).hexdigest()[:16]


def _cmdlines():
    """{pid: command line} of every readable process (one scan of /proc/*/cmdline)."""
    table = {}
    for path in PROC.glob('[0-9]*/cmdline'):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if raw:
            table[int(path.parent.name)] = raw.replace(b'\0', b' ').decode('utf-8', 'replace').strip()
    return table


def _read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class Ledger:
    def __init__(self, directory, config, statvfs=os.statvfs, process=gpu_lease._process,
                 cmdlines=_cmdlines, clock=time.time):
        self.directory = Path(directory)
        # Machine-wide config.json values win over the project's config.
        self.config = {**DEFAULTS, **(config or {}), **_read_json(self.directory / 'config.json')}
        self.statvfs = statvfs
        self.process = process
        self.cmdlines = cmdlines
        self.clock = clock
        self.boot_id = _boot_id()

    # ---- helpers -------------------------------------------------------------------------------

    def _gib(self, key):
        return int(float(self.config[key]) * GIB)

    def _log(self, event, claim, **extra):
        record = dict(t=self.clock(), event=event, id=claim.get('id'), drive=claim.get('drive'),
                      bytes=claim.get('bytes'), project=claim.get('project'), pid=claim.get('pid'), **extra)
        try:
            with (self.directory / 'disk.log').open('a', encoding='utf-8') as out:
                out.write(json.dumps(record) + '\n')
        except OSError:
            pass

    def _alive(self, pid, start_time=None):
        """The process record of a live pid (start_time must match when given), else None."""
        process = self.process(pid)
        if process is None or process.state in ('X', 'Z'):
            return None
        if start_time is not None and process.start_time != start_time:
            return None
        return process

    def _dead(self, claim, now):
        """Why a claim is no longer live (None = live)."""
        if claim.get('boot_id') != self.boot_id:
            return 'reboot'
        if claim.get('pid') is not None:
            return None if self._alive(claim['pid'], claim.get('start_time')) else 'process gone'
        if now - claim.get('created_at', 0) > self.config['disk_claim_grace_s']:
            return 'pending claim expired'
        return None

    def _bind(self, claims):
        """Bind each pending claim to a live process whose command line contains all of its needle.
        The /proc scan runs only when a pending claim with a needle exists."""
        pending = [c for c in claims
                   if c.get('pid') is None and c.get('needle') and c.get('boot_id') == self.boot_id]
        if not pending:
            return
        table = self.cmdlines()
        taken = {c['pid'] for c in claims if c.get('pid') is not None}
        for claim in pending:
            for pid in sorted(table):
                if pid in taken or not all(part in table[pid] for part in claim['needle']):
                    continue
                process = self._alive(pid)
                if process is None:
                    continue
                claim.update(pid=pid, start_time=process.start_time)
                taken.add(pid)
                self._log('bind', claim)
                break

    def _free(self, drive):
        stat = self.statvfs(drive)
        return stat.f_bavail * stat.f_frsize

    def _free_ext4(self):
        """Free bytes of / above the baseline reserve (cap.json baseline_blocks, else f_bavail)."""
        stat = self.statvfs(ROOT)
        baseline = _read_json(self.directory / 'cap.json').get('baseline_blocks')
        if isinstance(baseline, (int, float)) and not isinstance(baseline, bool):
            return int(stat.f_bfree - baseline) * stat.f_frsize
        return stat.f_bavail * stat.f_frsize

    @staticmethod
    def _sum(claims, drive=None, via=None):
        total = 0
        for claim in claims:
            if drive is not None and claim.get('drive') != drive:
                continue
            if via == 'wsl' and claim.get('via') != 'wsl':
                continue
            if via == 'ntfs' and claim.get('via') == 'wsl':
                continue
            total += claim.get('bytes') or 0
        return total

    # ---- locked state --------------------------------------------------------------------------

    @contextmanager
    def state(self):
        """Lock the ledger, bind pending claims, drop dead or expired ones (logged), yield
        {'claims': [...]}, and write claims.json atomically when it changed."""
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / 'claims.json'
        with (self.directory / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            previous = _read_json(path).get('claims')
            claims = [dict(c) for c in (previous or []) if isinstance(c, dict)]
            self._bind(claims)
            now = self.clock()
            live = []
            for claim in claims:
                reason = self._dead(claim, now)
                if reason:
                    self._log('drop', claim, reason=reason)
                else:
                    live.append(claim)
            state = {'claims': live}
            try:
                yield state
            finally:
                if state['claims'] != (previous or []):
                    _atomic_write(path, state)

    # ---- grant rule ----------------------------------------------------------------------------

    def _grant(self, state, record):
        """Apply the grant rule to record under the lock: append and return it, or return a refusal."""
        tool = record.get('tool_use_id')
        others = [c for c in state['claims'] if not (tool and c.get('tool_use_id') == tool)]
        drive, size = record['drive'], record['bytes']
        free = self._free(drive)
        claimed = self._sum(others, drive)
        warn = self._gib('disk_warn_gib')
        refusal = None
        if free - claimed - warn < size:
            refusal = dict(refused=True, reason='drive', drive=drive, via=record.get('via'), size=size,
                           free=free, claimed=claimed, warn=warn, free_after=free - claimed - size)
        elif record.get('via') == 'wsl':
            ext4_free = self._free_ext4()
            ext4_claimed = self._sum(others, via='wsl')
            trip = self._gib('disk_trip_gib')
            if ext4_free - ext4_claimed - trip < size:
                refusal = dict(refused=True, reason='ext4', drive=drive, via='wsl', size=size,
                               free=free, claimed=claimed, warn=warn, free_after=free - claimed - size,
                               ext4_free=ext4_free, ext4_claimed=ext4_claimed, trip=trip)
        if refusal and not record.get('forced'):
            self._log('refuse', record, free=free, claimed=claimed, warn=warn)
            return refusal
        state['claims'] = others + [record]
        self._log('claim', record, free=free, claimed=claimed, forced=bool(record.get('forced')))
        return record

    def _record(self, drive, size, project, cmd, via, sha, inner_sha, wrapped, forced, session_id,
                tool_use_id, pid, needle):
        text = cmd if isinstance(cmd, str) else shlex.join(str(part) for part in cmd)
        start_time = None
        if pid is not None:
            process = self._alive(pid)
            if process is None:
                raise RuntimeError(f'cannot read disk claim owner PID {pid}')
            start_time = process.start_time
        return dict(id=uuid.uuid4().hex, drive=str(drive), via=via, bytes=int(size), project=str(project),
                    cmd=text[:300], cmd_sha=sha or cmd_sha(text), inner_sha=inner_sha, wrapped=bool(wrapped),
                    forced=bool(forced), session_id=session_id, tool_use_id=tool_use_id,
                    created_at=self.clock(), boot_id=self.boot_id, pid=pid, start_time=start_time,
                    needle=[str(part) for part in (needle or []) if part])

    def claim(self, drive, size, project, cmd, via=None, cmd_sha=None, inner_sha=None, wrapped=False,
              forced=False, session_id=None, tool_use_id=None, pid=None, needle=None):
        """Claim size bytes on drive. Returns None when size is under disk_bulk_min_gib (passes with
        no claim), the claim record when granted, else a refusal dict (refused=True, free, claimed,
        warn, size, all in bytes). forced=True writes the claim even when the rule refuses."""
        if size < self._gib('disk_bulk_min_gib'):
            return None
        record = self._record(drive, size, project, cmd, via, cmd_sha, inner_sha, wrapped, forced,
                              session_id, tool_use_id, pid, needle)
        with self.state() as state:
            return self._grant(state, record)

    # ---- release -------------------------------------------------------------------------------

    def release(self, claim_id):
        """Drop the claim with this id. True when it was there."""
        with self.state() as state:
            gone = [c for c in state['claims'] if c.get('id') == claim_id]
            if gone:
                state['claims'] = [c for c in state['claims'] if c.get('id') != claim_id]
            for claim in gone:
                self._log('release', claim)
            return bool(gone)

    def release_tool(self, session_id, tool_use_id, cmd_sha, background):
        """PostToolUse: release the tool call's claims (tool_use_id, fallback session_id+cmd_sha)
        unless the call runs in the background or a bound live process remains. Returns the ids."""
        with self.state() as state:  # binds first, then reaps
            if background:
                return []
            claims = state['claims']
            match = [c for c in claims if tool_use_id and c.get('tool_use_id') == tool_use_id]
            if not match:
                match = [c for c in claims if session_id and cmd_sha
                         and c.get('session_id') == session_id and c.get('cmd_sha') == cmd_sha]
            gone = [c for c in match if c.get('pid') is None]
            ids = {c.get('id') for c in gone}
            if gone:
                state['claims'] = [c for c in claims if c.get('id') not in ids]
            for claim in gone:
                self._log('release', claim, reason='tool end')
            return sorted(ids)

    # ---- job wrapper ---------------------------------------------------------------------------

    def _takeover(self, state, project, pid, start_time, inner_sha=None, drive=None, size=None):
        for claim in state['claims']:
            if claim.get('pid') is not None or claim.get('project') != str(project):
                continue
            same_cmd = inner_sha is not None and claim.get('inner_sha') == inner_sha
            same_size = (drive is not None and size is not None and claim.get('drive') == drive
                         and claim.get('wrapped') is True
                         and abs((claim.get('bytes') or 0) - size) * 100 <= (claim.get('bytes') or 0))
            if same_cmd or same_size:
                claim.update(pid=pid, start_time=start_time)
                self._log('takeover', claim)
                return claim
        return None

    def job_start(self, project, argv, pid, assess):
        """./hx cpu run and ./hx gpu run job start. Takes over a pending claim of the same project
        (same inner_sha, else same drive, wrapped and bytes within 1 percent); if there is none,
        calls assess(argv) and claims for pid. assess returns None (not bulk) or a dict with drive,
        bytes and optional via, inner_sha, cmd_sha, forced. Returns the claim, None (no claim
        needed) or a refusal dict (refused=True)."""
        process = self._alive(pid)
        if process is None:
            raise RuntimeError(f'cannot read disk claim owner PID {pid}')
        argv = [str(part) for part in argv]
        text = shlex.join(argv)
        own_sha = cmd_sha(text)
        with self.state() as state:
            claim = self._takeover(state, project, pid, process.start_time, inner_sha=own_sha)
            if claim:
                return claim
        found = assess(argv)  # outside the lock: it may run du
        if not found or not found.get('drive'):
            return None
        size = int(found.get('bytes') or 0)
        inner = found.get('inner_sha') or own_sha
        with self.state() as state:
            claim = self._takeover(state, project, pid, process.start_time, inner_sha=inner,
                                   drive=str(found['drive']), size=size)
            if claim:
                return claim
            if size < self._gib('disk_bulk_min_gib'):
                return None
            record = self._record(found['drive'], size, project, text, found.get('via'),
                                  found.get('cmd_sha'), inner, True, found.get('forced', False),
                                  None, None, pid, None)
            return self._grant(state, record)

    # ---- queries -------------------------------------------------------------------------------

    def claimed(self, drive, via=None):
        """Bytes of live claims on drive. via='wsl': only WSL ext4 destinations; via='ntfs': only
        the others (destination on the Windows drive itself); via=None: all."""
        with self.state() as state:
            return self._sum(state['claims'], drive, via)

    def status(self):
        """{'dir', 'claims' (each with state 'bound' or 'pending' and age_s), 'drives': {drive:
        {'free', 'claimed'}}} after one reap."""
        with self.state() as state:
            claims = [dict(c) for c in state['claims']]
        now = self.clock()
        drives = {}
        for claim in claims:
            claim['state'] = 'pending' if claim.get('pid') is None else 'bound'
            claim['age_s'] = max(0, now - claim.get('created_at', now))
            entry = drives.setdefault(claim['drive'], {'free': None, 'claimed': 0})
            entry['claimed'] += claim.get('bytes') or 0
        for drive, entry in drives.items():
            try:
                entry['free'] = self._free(drive)
            except OSError:
                pass
        return {'dir': str(self.directory), 'claims': claims, 'drives': drives}
