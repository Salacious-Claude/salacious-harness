#!/usr/bin/env python3
"""Check the free space available for starting new harness work."""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


GIB = 1024 ** 3
DEFAULTS = {'disk_warn_gib': 50, 'disk_trip_gib': 20, 'disk_check_s': 60}
EXIT_DISK_TRIPPED = 4
_FIELDS = ('status', 'free_root', 'free_host', 'host_mount')
_HOST_TTL = 24 * 60 * 60
_BASE_PATH = (
    r"Get-ChildItem -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss' "
    "-ErrorAction Stop | Get-ItemProperty -ErrorAction Stop | "
    "Where-Object { $_.DistributionName -ceq $env:WSL_DISTRO_NAME } | "
    "Select-Object -First 1 -ExpandProperty BasePath"
)


def resolve_host_mount(config, cache, env, run):
    """Resolve the VHDX drive mount using the override, cache, or WSL registry."""
    if not env.get('WSL_DISTRO_NAME'):
        return None
    mount = config.get('disk_host_mount') or cache.get('host_mount')
    if mount:
        return mount
    ps_env = dict(env)
    ps_env['WSLENV'] = ':'.join(filter(None, (env.get('WSLENV'), 'WSL_DISTRO_NAME')))
    try:
        result = run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', _BASE_PATH],
                     capture_output=True, text=True, timeout=5, env=ps_env)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    if result.returncode != 0:
        return None
    drive = re.match(r'^(?:\\\\\?\\)?([a-zA-Z]):[\\/]', result.stdout.strip())
    return '/mnt/' + drive[1].lower() if drive else None


def _read(path):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(path, data):
    fd, tmp = tempfile.mkstemp(prefix='.disk_guard.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(data, out)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _free(path, statvfs):
    disk = statvfs(path)
    return disk.f_bavail * disk.f_frsize / GIB


def _recent(now, previous, interval):
    return isinstance(previous, (int, float)) and 0 <= now - previous < interval


def _host(config, cache, env, run, now):
    resolved = cache.get('host_resolved_at')
    if not env.get('WSL_DISTRO_NAME'):
        return None, None
    if config.get('disk_host_mount'):
        return resolve_host_mount(config, cache, env, run), now if resolved is None else resolved
    if _recent(now, resolved, _HOST_TTL):
        return cache.get('host_mount'), resolved
    return resolve_host_mount(config, {}, env, run), now


def _minimum(data):
    root, host = data['free_root'], data['free_host']
    # Live claims on the host drive are room already promised to a running copy.
    return root if host is None else min(root, host - (data.get('claimed') or 0) / GIB)


def _ledger_dir(env):
    """The machine-wide harness-disk dir (disk_ledger.disk_dir), read from an injected env too."""
    import disk_ledger
    if env is os.environ:
        return Path(disk_ledger.disk_dir())
    if env.get('HARNESS_DISK_DIR'):
        return Path(os.path.expanduser(env['HARNESS_DISK_DIR']))
    for key in ('HARNESS_STATE_DIR', 'HARNESS_CPU_DIR'):
        if env.get(key):
            return Path(os.path.expanduser(env[key])) / 'harness-disk'
    return Path(os.path.expanduser('~/.claude/harness-disk'))


def _free_root(ledger_dir, statvfs):
    """Free GiB of /. With an applied kernel cap f_bavail is only the allowed room, so the free
    space is f_bfree minus the baseline reserve from cap.json."""
    disk = statvfs('/')
    if ledger_dir is not None:
        try:
            import disk_cap
            cap = disk_cap.status(ledger_dir)
            baseline = cap.get('baseline_blocks')
            if cap.get('applied') and isinstance(baseline, int) and not isinstance(baseline, bool):
                return (disk.f_bfree - baseline) * disk.f_frsize / GIB
        except Exception:
            pass
    return disk.f_bavail * disk.f_frsize / GIB


def _claimed(ledger_dir, config, host_mount, statvfs, now):
    """Bytes of live claims on the host drive (0 without a ledger dir or on any failure)."""
    if ledger_dir is None or host_mount is None:
        return 0
    try:
        import disk_ledger
        ledger = disk_ledger.Ledger(ledger_dir, config, statvfs=statvfs, clock=lambda: now)
        return int(ledger.claimed(host_mount) or 0)
    except Exception:
        return 0


def _result(data, warn, trip):
    result = {key: data[key] for key in _FIELDS}
    result['claimed'] = data.get('claimed') or 0
    reason = ''
    if data['status'] == 'trip':
        reason = (f'free space below {trip:g} GiB' if _minimum(data) < trip
                  else f'waiting for free space to reach {warn:g} GiB')
    elif data['status'] == 'warn':
        reason = f'free space below {warn:g} GiB'
    return dict(result, reason=reason)


def _unavailable(reason):
    return dict(status='ok', free_root=None, free_host=None, host_mount=None, claimed=0, reason=reason)


def check(state_dir=None, config=None, now=None, statvfs=os.statvfs, run=subprocess.run, *,
          root=None, env=None):
    """Return the disk status and free space in GiB, reusing recent measurements."""
    env = os.environ if env is None else env
    root = Path(__file__).resolve().parents[2] if root is None else Path(root)
    harness = root / '.claude' / 'harness'
    if config is None:
        config = _read(harness / 'config.json')
    if config.get('disk_guard') is False:
        return _unavailable('disk guard disabled')
    warn = config.get('disk_warn_gib', DEFAULTS['disk_warn_gib'])
    trip = config.get('disk_trip_gib', DEFAULTS['disk_trip_gib'])
    interval = config.get('disk_check_s', DEFAULTS['disk_check_s'])
    state = Path(state_dir if state_dir is not None else env.get('HARNESS_STATE_DIR') or harness / 'state')
    state.mkdir(parents=True, exist_ok=True)
    path = state / 'disk_guard.json'
    # Lock the directory so concurrent callers agree on the trip transition without a second state file.
    directory = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        checked_at = time.time() if now is None else now() if callable(now) else now
        cache = _read(path)
        if _recent(checked_at, cache.get('checked_at'), interval) and all(key in cache for key in _FIELDS):
            return _result(cache, warn, trip)
        # Without a ledger dir nothing below reads a cap or a claim, and no event is sent.
        try:
            ledger_dir = _ledger_dir(env)
            ledger_dir = ledger_dir if ledger_dir.is_dir() else None
        except Exception:
            ledger_dir = None
        try:
            free_root = _free_root(ledger_dir, statvfs)
        except OSError:
            return _unavailable('could not check free space on /')
        host_mount, host_resolved_at = _host(config, cache, env, run, checked_at)
        try:
            free_host = _free(host_mount, statvfs) if host_mount is not None else None
        except OSError:
            free_host = None

        data = dict(checked_at=checked_at, free_root=free_root, free_host=free_host,
                    host_mount=host_mount, host_resolved_at=host_resolved_at)
        # Ledger lock inside the project lock is the allowed order (never the reverse).
        claimed = _claimed(ledger_dir, config, host_mount, statvfs, checked_at) if free_host is not None else 0
        if claimed:
            data['claimed'] = claimed
        free = _minimum(data)
        was_tripped = cache.get('status') == 'trip'
        is_tripped = free < trip or (was_tripped and free < warn)
        alert = is_tripped and not was_tripped
        data['status'] = 'trip' if is_tripped else 'warn' if free < warn else 'ok'
        # Claim the transition atomically before sending the best-effort alert.
        data.update(tripped_at=None, alerted_at=None)
        if alert:
            data.update(tripped_at=checked_at, alerted_at=checked_at)
        elif is_tripped:
            data.update(tripped_at=cache.get('tripped_at'), alerted_at=cache.get('alerted_at'))
        _save(path, data)
    finally:
        os.close(directory)

    result = _result(data, warn, trip)
    if alert:
        try:
            import spend_guard
            owner = spend_guard.Guard(root=root, config=config.get('spend', {}))
            spend_guard.send_alert(owner, line(result))
        except Exception:
            # A failed notification must leave the recorded trip in effect.
            pass
    if ledger_dir is not None:
        # Real measurement only, after the directory lock is released: reap claims, apply the cap.
        try:
            import disk_cap
            disk_cap.on_event('check', config, root, directory=ledger_dir, host_mount=host_mount,
                              host_free=None if free_host is None else int(free_host * GIB),
                              statvfs=statvfs, run=run, clock=lambda: checked_at, env=env)
        except Exception:
            # A failed disk event must leave the measured result intact.
            pass
    return result


def tripped(state_dir=None, config=None, **kwargs):
    """Return whether new work is refused by the current disk status."""
    return check(state_dir, config, **kwargs)['status'] == 'trip'


def line(result):
    """Format a status line for hooks, alerts, or a command refusal."""
    free = result['free_root']
    root = f'/ free {free:.1f} GiB' if free is not None else '/ free unknown'
    parts = [f"DISK {result['status'].upper()}: {root}"]
    if result['free_host'] is not None:
        parts.append(f"{result['host_mount']} free {result['free_host']:.1f} GiB")
        if result.get('claimed'):
            parts.append(f"claimed {result['claimed'] / GIB:.1f} GiB")
    if result['reason']:
        parts.append(result['reason'])
    return ', '.join(parts)


def guard(what, state_dir=None, config=None, **kwargs):
    """Refuse new work with a nonzero exit while the disk check is tripped."""
    result = check(state_dir, config, **kwargs)
    if result['status'] == 'trip':
        sys.stderr.write(f'harness disk guard: {what} refused. {line(result)}\n')
        raise SystemExit(EXIT_DISK_TRIPPED)
