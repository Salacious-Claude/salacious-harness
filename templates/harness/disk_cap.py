#!/usr/bin/env python3
"""Kernel cap on WSL ext4 writes: raise the reserved blocks of / (tune2fs -r) so ordinary processes
cannot fill the vhdx past the room left on its Windows host drive. OFF by default; on only when the
machine-wide harness-disk/config.json has disk_cap true (written by `./hx disk cap on`).
Event-based only: every function runs once when called, with injected statvfs/run/clock."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import subprocess
import time

import disk_guard
import disk_ledger
from gpu_lease import _atomic_write


GIB = 1024 ** 3
ROOT = '/'
MOUNTINFO = '/proc/self/mountinfo'
TUNE2FS_TIMEOUT_S = 5
DEFAULTS = {
    'disk_warn_gib': 50,
    'disk_cap_step_gib': 2,
    'disk_cap_min_avail_gib': 5,
    'disk_cap_retry_s': 600,
}


def _read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _blocks(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _directory(directory=None):
    return Path(disk_ledger.disk_dir() if directory is None else directory)


@contextmanager
def _locked(directory):
    """The ledger lock (same .lock file as disk_ledger.Ledger.state)."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def root_device(mountinfo_text):
    """Source device of mount point '/' in /proc/self/mountinfo text, only when its fstype is ext4;
    otherwise None. The last '/' entry wins (it is the visible mount)."""
    found = None
    for row in str(mountinfo_text or '').splitlines():
        left, sep, right = row.partition(' - ')
        fields, tail = left.split(), right.split()
        if not sep or len(fields) < 5 or len(tail) < 2 or fields[4] != ROOT:
            continue
        found = tail[1] if tail[0] == 'ext4' else None
    return found


def compute(free_blocks, total_blocks, frsize, host_free, ntfs_claims, baseline, config=None):
    """Cap math in ext4 blocks of size frsize. host_free and ntfs_claims are bytes.
    allowed = host_free - disk_warn_gib - ntfs_claims; usable = max(allowed, disk_cap_min_avail_gib);
    target = clamp(free_blocks - usable + step, baseline, total_blocks / 2).
    'partial' is True when tune2fs's half-the-blocks limit cut the target."""
    cfg = {**DEFAULTS, **(config or {})}

    def gib(key):
        return int(float(cfg[key]) * GIB)

    step = gib('disk_cap_step_gib') // frsize
    allowed = (int(host_free) - gib('disk_warn_gib') - int(ntfs_claims)) // frsize
    usable = max(allowed, gib('disk_cap_min_avail_gib') // frsize)
    wanted = free_blocks - usable + step
    limit = total_blocks // 2
    target = max(baseline, min(wanted, limit))
    return dict(allowed=allowed, usable=usable, step=step, wanted=wanted, limit=limit,
                baseline=baseline, target=target, partial=wanted > limit and wanted > baseline)


def _tune2fs(run, blocks, device):
    """Run `sudo -n tune2fs -r <blocks> <dev>` (never prompts). Returns None, or the failure text."""
    argv = ['sudo', '-n', 'tune2fs', '-r', str(blocks), device]
    try:
        done = run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                   timeout=TUNE2FS_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return f'timeout after {TUNE2FS_TIMEOUT_S} s'
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        return f'{type(error).__name__}: {error}'.splitlines()[0]
    if done.returncode == 0:
        return None
    rows = [row.strip() for row in str(done.stderr or '').splitlines() if row.strip()]
    return rows[0] if rows else f'exit {done.returncode}'


def _device(mountinfo):
    if mountinfo is None:
        try:
            mountinfo = Path(MOUNTINFO).read_text(encoding='utf-8', errors='replace')
        except OSError:
            return None
    return root_device(mountinfo)


def _partial_text(numbers, frsize):
    def gib(blocks):
        return f'{blocks * frsize / GIB:.1f}'
    return (f"partial: reserve {numbers['target']} blocks ({gib(numbers['target'])} GiB) of wanted "
            f"{numbers['wanted']} ({gib(numbers['wanted'])} GiB); tune2fs limit is half the blocks "
            f"({numbers['limit']})")


def apply(ledger, config, host_free, statvfs=os.statvfs, run=subprocess.run, clock=time.time, *,
          host_mount=None, mountinfo=None):
    """Bring the reserve of / to the computed target. host_free is the free bytes of the vhdx host
    drive (None = no host mount known). Returns a status dict; 'status' is 'off',
    'unavailable: <reason>', 'applied', 'partial: ...' or 'failed: <first stderr line>'."""
    directory = Path(ledger.directory)
    machine = _read_json(directory / 'config.json')
    if machine.get('disk_cap') is not True:
        return dict(status='off', enabled=False)
    cfg = {**DEFAULTS, **(config or {}), **machine}
    device = _device(mountinfo)
    if device is None:
        return dict(status='unavailable: / is not an ext4 mount', enabled=True)
    if host_free is None:
        return dict(status='unavailable: no host mount known', enabled=True)
    path = directory / 'cap.json'
    with ledger.state() as state:
        cap = _read_json(path)
        new = dict(cap)
        host_mount = host_mount or cfg.get('disk_host_mount') or cap.get('host_mount')
        ntfs = sum(claim.get('bytes') or 0 for claim in state['claims']
                   if claim.get('via') != 'wsl' and (not host_mount or claim.get('drive') == host_mount))
        stat = statvfs(ROOT)
        current = stat.f_bfree - stat.f_bavail
        now = clock()
        baseline = _blocks(cap.get('baseline_blocks'))
        if baseline is None:
            baseline = current
            new.update(baseline_blocks=baseline, enabled_at=now)
        numbers = compute(stat.f_bfree, stat.f_blocks, stat.f_frsize, host_free, ntfs, baseline, cfg)
        target, failure, rewritten, reserved = numbers['target'], None, False, current
        if abs(target - current) >= numbers['step']:
            failure = cap.get('failure') if isinstance(cap.get('failure'), dict) else None
            last = failure.get('at') if failure else None
            if not (isinstance(last, (int, float)) and 0 <= now - last < float(cfg['disk_cap_retry_s'])):
                error = _tune2fs(run, target, device)
                failure = dict(at=now, error=error, blocks=target) if error else None
                if error is None:
                    rewritten, reserved = True, target
                    new['updated_at'] = now
        if failure:
            status = f"failed: {failure.get('error')}"
        elif numbers['partial']:
            status = _partial_text(numbers, stat.f_frsize)
        else:
            status = 'applied'
        new.update(device=device, frsize=stat.f_frsize, reserved_blocks=reserved, target_blocks=target,
                   failure=failure, status=status, applied=failure is None or reserved > baseline)
        if host_mount:
            new['host_mount'] = host_mount
        if new != cap:
            _atomic_write(path, new)
    return dict(status=status, enabled=True, device=device, baseline_blocks=baseline,
                current_blocks=current, reserved_blocks=reserved, target_blocks=target,
                allowed_blocks=numbers['allowed'], usable_blocks=numbers['usable'],
                partial=numbers['partial'], rewritten=rewritten, failure=failure,
                ntfs_claim_bytes=ntfs, host_mount=host_mount)


def set_enabled(on, directory=None, statvfs=os.statvfs, run=subprocess.run, clock=time.time):
    """Owner command `./hx disk cap on|off`. on: write disk_cap true to the machine-wide config.json
    (the next event applies the cap). off: write disk_cap false and restore the baseline reserve."""
    directory = _directory(directory)
    with _locked(directory):
        config_path, cap_path = directory / 'config.json', directory / 'cap.json'
        machine = _read_json(config_path)
        if machine.get('disk_cap') is not bool(on):
            _atomic_write(config_path, dict(machine, disk_cap=bool(on)))
        if on:
            return dict(status='on', enabled=True)
        cap = _read_json(cap_path)
        baseline, device = _blocks(cap.get('baseline_blocks')), cap.get('device')
        if baseline is None or not device:
            cap_path.unlink(missing_ok=True)
            return dict(status='off', enabled=False, restored=False)
        stat = statvfs(ROOT)
        error = None
        if stat.f_bfree - stat.f_bavail != baseline:
            error = _tune2fs(run, baseline, device)
        if error:
            failure = dict(at=clock(), error=error, blocks=baseline)
            status = f'failed: baseline reserve not restored: {error}'
            _atomic_write(cap_path, dict(cap, failure=failure, status=status))
            return dict(status=status, enabled=False, restored=False, failure=failure,
                        baseline_blocks=baseline, device=device)
        cap_path.unlink(missing_ok=True)
        return dict(status='off', enabled=False, restored=True, baseline_blocks=baseline, device=device)


def status(directory=None, clock=time.time):
    """Read-only view for ./hx status and ./hx disk: {'enabled', 'status', 'failure', 'retry_in_s',
    'baseline_blocks', 'reserved_blocks', 'target_blocks', 'device', 'applied'}. Runs no command."""
    directory = _directory(directory)
    machine = _read_json(directory / 'config.json')
    cap = _read_json(directory / 'cap.json')
    enabled = machine.get('disk_cap') is True
    failure = cap.get('failure') if isinstance(cap.get('failure'), dict) else None
    retry_in = None
    if failure and isinstance(failure.get('at'), (int, float)):
        retry_s = float(machine.get('disk_cap_retry_s', DEFAULTS['disk_cap_retry_s']))
        retry_in = max(0, retry_s - (clock() - failure['at']))
    text = cap.get('status') or ('on, not applied yet' if enabled else 'off')
    if not enabled and not failure:
        text = 'off'
    return dict(enabled=enabled, status=text, failure=failure, retry_in_s=retry_in,
                baseline_blocks=cap.get('baseline_blocks'), reserved_blocks=cap.get('reserved_blocks'),
                target_blocks=cap.get('target_blocks'), device=cap.get('device'),
                applied=bool(cap.get('applied')))


def on_event(kind, config, root, *, directory=None, ledger=None, host_mount=None, host_free=None,
             statvfs=os.statvfs, run=subprocess.run, clock=time.time, env=None, mountinfo=None):
    """One harness event (session start, disk check, pre/post tool, job start/exit, ./hx disk) for the
    project at root: reap claims, then apply the cap. Fail-safe: returns a status dict, never raises."""
    try:
        config = config or {}
        if config.get('disk_guard') is False:
            return dict(status='off', enabled=False, kind=kind, root=str(root))
        if ledger is None:
            ledger = disk_ledger.Ledger(_directory(directory), config, statvfs=statvfs, clock=clock)
        directory = Path(ledger.directory)
        if _read_json(directory / 'config.json').get('disk_cap') is not True:
            with ledger.state():
                pass
            return dict(status='off', enabled=False, kind=kind, root=str(root))
        if host_mount is None:
            cache = {'host_mount': _read_json(directory / 'cap.json').get('host_mount')}
            host_mount = disk_guard.resolve_host_mount(
                ledger.config, cache, os.environ if env is None else env, run)
        if host_free is None and host_mount:
            host = statvfs(host_mount)
            host_free = host.f_bavail * host.f_frsize
        result = apply(ledger, config, host_free, statvfs, run, clock,
                       host_mount=host_mount, mountinfo=mountinfo)
        return dict(result, kind=kind, root=str(root))
    except Exception as error:  # fail-safe: a disk event never breaks its caller
        return dict(status=f'error: {type(error).__name__}: {error}', enabled=None, kind=kind,
                    root=str(root))
