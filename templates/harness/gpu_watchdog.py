#!/usr/bin/env python3
"""GPU hang watchdog with injectable probes, clock, sleep, kill, and alert.

Stops only the process group it was given when one of three hang signs trips:
  (a) Windows shared GPU memory grew over the start baseline by more than
      gpu_spill_mib (512) on 2 consecutive samples while dedicated VRAM was at
      least FULL_FRACTION (95%) of the card's total at both (owner 2026-12-04);
      a spill on a card that is not full is logged as a warning, not a stop;
  (b) nvidia-smi latency exceeded gpu_smi_stall_s (10) or timed out on 2
      consecutive samples;
  (c) a watchdog tick gap exceeded gpu_tick_s (2) + gpu_drift_s (8).

Probes that return None (missing powershell.exe or nvidia-smi) are ignored and
never count as a hang. The Windows probes share one long-lived powershell.exe per
watch (PSProbe), never a new Windows process per tick. High VRAM or high GPU utilisation never stops a job.
"""
import math
import os
import queue
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time

EXIT_GPU_HANG = 86
SPILL_TIMEOUT_S = 8
# Owner 2026-12-04 (docs/STANDING.md, 'Spill stops only on a full card'): a spill stops the job only when
# dedicated VRAM is at least this fraction of the card's total at both spill samples.
FULL_FRACTION = 0.95

DEFAULTS = {
    'gpu_tick_s': 2,
    'gpu_drift_s': 8,
    'gpu_spill_mib': 512,
    'gpu_smi_stall_s': 10,
    'gpu_kill_grace_s': 5,
}


def gpu_dir(config=None):
    """Machine-wide GPU state/log directory outside any project or account config."""
    if isinstance(config, dict) and config.get('gpu_dir'):
        return os.path.expanduser(str(config['gpu_dir']))
    return os.path.expanduser(os.environ.get('HARNESS_GPU_DIR') or '~/.claude/harness-gpu')


def _cfg_num(cfg, key):
    val = cfg.get(key)
    if val is None:
        return float(DEFAULTS[key])
    return float(val)


def _cmd_text(cmd):
    if isinstance(cmd, (list, tuple)):
        return shlex.join(str(x) for x in cmd)
    return str(cmd or '').strip()


def _parse_mib_bytes(text):
    lines = [ln.strip() for ln in (text or '').splitlines() if ln.strip()]
    if not lines:
        return None
    try:
        val = float(lines[-1])
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return val / (1024.0 * 1024.0)


_SPILL_SCRIPT = (
    "[Convert]::ToString("
    "((Get-Counter '\\GPU Adapter Memory(*)\\Shared Usage').CounterSamples"
    " | Measure-Object -Property CookedValue -Sum).Sum, "
    "[Globalization.CultureInfo]::InvariantCulture)"
)

_PROC_SCRIPT = (
    "$d=@{};$s=@{};"
    "(Get-Counter '\\GPU Process Memory(*)\\Dedicated Usage','\\GPU Process Memory(*)\\Shared Usage')"
    ".CounterSamples | ForEach-Object { if ($_.InstanceName -match 'pid_(\\d+)_') {"
    " $p=[int]$matches[1]; if ($_.Path -like '*dedicated usage') { $d[$p]+=$_.CookedValue }"
    " else { $s[$p]+=$_.CookedValue } } };"
    "@($d.Keys)+@($s.Keys) | Sort-Object -Unique | Sort-Object { -($d[$_]+$s[$_]) } | Select-Object -First 4"
    " | ForEach-Object { $n=(Get-Process -Id $_ -ErrorAction SilentlyContinue).ProcessName;"
    " '{0} pid {1} ded {2:F0} sh {3:F0}' -f $n,$_,($d[$_]/1MB),($s[$_]/1MB) }"
)

_PS_END = '@@probe-end@@'
# One request per stdin line: P = top GPU processes, anything else = shared GPU memory. Every answer ends
# with the _PS_END line; EOF on stdin (the watchdog exited) ends the loop.
_PS_LOOP = (
    "$ErrorActionPreference='Stop';"
    "while ($true) { $l=[Console]::In.ReadLine(); if ($l -eq $null -or $l -eq 'q') { break };"
    " try { if ($l -eq 'P') { & { " + _PROC_SCRIPT + " } | ForEach-Object { [Console]::Out.WriteLine([string]$_) } }"
    " else { [Console]::Out.WriteLine((" + _SPILL_SCRIPT + ")) } } catch { };"
    " [Console]::Out.WriteLine('" + _PS_END + "'); [Console]::Out.Flush() }"
)


class PSProbe:
    """One long-lived powershell.exe that answers every probe of a watch.

    20261210-054520: a new powershell.exe (+ conhost) per 2 s tick, about 1800 short-lived Windows
    processes an hour, crashed MacType's MacTray, which injects into each new process. Now one process serves
    the whole job. A request that times out kills it; a new one starts no sooner than respawn_s later, and the
    probes answer None (ignored, never a hang sign) until then."""

    def __init__(self, argv=None, respawn_s=60.0, clock=time.monotonic):
        self.argv = argv
        self.respawn_s = respawn_s
        self.clock = clock
        self.proc = None
        self.lines = None
        self.retry_at = 0.0
        self.spawns = 0
        self._lock = threading.Lock()

    def _start(self):
        argv = self.argv
        if argv is None:
            ps = shutil.which('powershell.exe')
            if not ps:
                return False
            argv = [ps, '-NoProfile', '-NonInteractive', '-Command', _PS_LOOP]
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, bufsize=1)
        except OSError:
            self.retry_at = self.clock() + self.respawn_s
            return False
        lines = queue.Queue()

        def pump():
            for line in proc.stdout:
                lines.put(line.rstrip('\r\n'))
            lines.put(None)

        threading.Thread(target=pump, daemon=True).start()
        self.proc, self.lines = proc, lines
        self.spawns += 1
        return True

    def _drop(self):
        proc, self.proc, self.lines = self.proc, None, None
        if proc is None:
            return
        try:
            proc.kill()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def ask(self, request, timeout):
        """Lines of the answer to one request, or None (no powershell.exe, a timeout, a dead process)."""
        with self._lock:
            if self.proc is None or self.proc.poll() is not None:
                self._drop()
                if self.clock() < self.retry_at or not self._start():
                    return None
            try:
                self.proc.stdin.write(request + '\n')
                self.proc.stdin.flush()
            except (OSError, ValueError):
                self._drop()
                self.retry_at = self.clock() + self.respawn_s
                return None
            out, deadline = [], time.monotonic() + timeout
            while True:
                try:
                    line = self.lines.get(timeout=max(0.0, deadline - time.monotonic()))
                except queue.Empty:
                    line = None
                if line is None:
                    self._drop()
                    self.retry_at = self.clock() + self.respawn_s
                    return None
                if line == _PS_END:
                    return out
                out.append(line)

    def close(self):
        with self._lock:
            proc = self.proc
            if proc is not None and proc.poll() is None:
                try:
                    proc.stdin.write('q\n')
                    proc.stdin.flush()
                    proc.stdin.close()
                    proc.wait(timeout=3)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    pass
            self._drop()


_PS = PSProbe()


def default_spill_probe(timeout=SPILL_TIMEOUT_S):
    """Return Windows shared GPU memory usage in MiB via the watch's one powershell.exe, or None."""
    out = _PS.ask('S', timeout)
    if out is None:
        return None
    return _parse_mib_bytes('\n'.join(out))


def default_smi_probe(timeout=DEFAULTS['gpu_smi_stall_s']):
    """Return nvidia-smi response latency in seconds, inf on timeout, or None."""
    smi = shutil.which('nvidia-smi')
    if not smi:
        return None
    t0 = time.monotonic()
    try:
        res = subprocess.run(
            [smi, '--query-gpu=name', '--format=csv,noheader'],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return float('inf')
    except OSError:
        return None
    if res.returncode != 0:
        return None
    return time.monotonic() - t0


def _smi_vram(timeout):
    smi = shutil.which('nvidia-smi')
    if not smi:
        return None
    try:
        res = subprocess.run(
            [smi, '--query-gpu=memory.used,memory.total', '--format=csv,noheader,nounits'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    cards = []
    for line in res.stdout.splitlines():
        parts = [p.strip() for p in line.split(',')]
        if len(parts) == 2 and all(p.replace('.', '', 1).isdigit() for p in parts):
            cards.append((float(parts[0]), float(parts[1])))
    return cards or None


def _windows_gpu_procs(timeout):
    out = _PS.ask('P', timeout)
    if out is None:
        return None
    rows = [' '.join(ln.split()) for ln in out if ln.strip()]
    return '; '.join(rows) or None


def default_vram_probe(timeout=SPILL_TIMEOUT_S):
    """Return (used_mib, total_mib, text): dedicated VRAM of the fullest card (nvidia-smi --query-gpu)
    and a text with every card's used/total and the top Windows GPU processes by dedicated+shared MiB
    (WSL jobs show as the WSL VM process). used/total are None when nvidia-smi gives nothing.
    Called only on a spill sample, so it costs nothing while the job is under the limit."""
    cards = _smi_vram(timeout)
    if cards:
        used, total = max(cards, key=lambda c: c[0] / c[1] if c[1] else 0)
        text = 'dedicated ' + ', '.join(f'{u:.0f}/{t:.0f} MiB' for u, t in cards)
    else:
        used = total = None
        text = 'dedicated n/a'
    procs = _windows_gpu_procs(timeout)
    if procs:
        text += f'; top GPU processes (MiB): {procs}'
    return used, total, text


def _call_vram(vram_probe):
    """(full, text): full is True only when dedicated used is at least FULL_FRACTION of total."""
    if vram_probe is None:
        return False, 'vram n/a'
    try:
        used, total, text = vram_probe()
    except Exception:
        return False, 'vram n/a'
    full = (isinstance(used, (int, float)) and isinstance(total, (int, float)) and total > 0
            and used >= FULL_FRACTION * total)
    return full, ' '.join(str(text or 'vram n/a').split())


def default_kill(pgid, sig):
    """Send sig only to the given positive process group id."""
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 0:
        raise ValueError(f'refusing to signal invalid pgid: {pgid!r}')
    os.killpg(pgid, sig)


def format_alert(reason, cmd='', project=''):
    """Format an owner alert containing reason, cmd, project, and rerun command."""
    cmd_str = _cmd_text(cmd)
    proj_str = str(project).strip() if project else ''
    rerun = f'./hx gpu run -- {cmd_str}' if cmd_str else './hx gpu run -- <cmd>'
    parts = [f'GPU HANG: {reason}']
    if proj_str:
        parts.append(f'project: {proj_str}')
    if cmd_str:
        parts.append(f'cmd: {cmd_str}')
    parts.append(f'rerun: {rerun}')
    return ' | '.join(parts)


def default_alert(message, *, project=None, config=None):
    """Best-effort alert through spend_guard.send_alert."""
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import spend_guard
        spend_cfg = config.get('spend') if isinstance(config, dict) else None
        guard = spend_guard.Guard(root=project or None, config=spend_cfg)
        spend_guard.send_alert(guard, message)
    except Exception:
        pass


def append_log(reason, *, pgid, cmd='', project='', log_path=None, config=None):
    """Append one line describing a watchdog stop to <gpu dir>/watchdog.log."""
    path = log_path or os.path.join(gpu_dir(config), 'watchdog.log')
    ts = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    clean = lambda s: ' '.join(str(s or '').splitlines()).strip()
    line = (
        f'{ts} pgid={pgid} reason={clean(reason)}'
        f' project={clean(project) or "-"} cmd={clean(_cmd_text(cmd)) or "-"}\n'
    )
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, 'a', encoding='utf-8') as f:
            f.write(line)
    except OSError:
        pass


def _call_spill(spill_probe):
    if spill_probe is None:
        return None
    try:
        val = spill_probe()
    except (OSError, subprocess.TimeoutExpired):
        return None
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    val = float(val)
    return val if math.isfinite(val) else None


def _call_smi(smi_probe, stall_s):
    if smi_probe is None:
        return None
    try:
        val = default_smi_probe(timeout=stall_s) if smi_probe is default_smi_probe else smi_probe()
    except (TimeoutError, subprocess.TimeoutExpired):
        return float('inf')
    except OSError:
        return None
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    val = float(val)
    return None if math.isnan(val) else val


def _stop_group(pgid, *, grace_s, sleep, kill, stop_event=None):
    if kill is None:
        return
    try:
        kill(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    if grace_s > 0:
        if stop_event is not None and sleep is time.sleep:
            stop_event.wait(grace_s)
        else:
            sleep(grace_s)
    if stop_event is not None and stop_event.is_set():
        return
    try:
        kill(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _trigger_stop(pgid, reason, *, grace_s, sleep, kill, alert, cmd, project, config, log_path, stop_event):
    _stop_group(pgid, grace_s=grace_s, sleep=sleep, kill=kill, stop_event=stop_event)
    append_log(reason, pgid=pgid, cmd=cmd, project=project, log_path=log_path, config=config)
    if alert is not None:
        message = format_alert(reason, cmd=cmd, project=project)
        if alert is default_alert:
            default_alert(message, project=project, config=config)
        else:
            alert(message)
    return reason


def watch(pgid, **kwargs):
    """Watch pgid for GPU hang signs; stop only pgid and return reason, or '' on normal exit.
    The one powershell.exe of the default probes ends with the watch."""
    try:
        return _watch(pgid, **kwargs)
    finally:
        _PS.close()


def _watch(
    pgid,
    *,
    spill_probe=default_spill_probe,
    smi_probe=default_smi_probe,
    vram_probe=default_vram_probe,
    clock=time.monotonic,
    sleep=time.sleep,
    kill=default_kill,
    alert=default_alert,
    config=None,
    stop_event=None,
    cmd='',
    project='',
    log_path=None,
):
    """Watch pgid for GPU hang signs; stop only pgid and return reason, or '' on normal exit."""
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 0:
        raise ValueError(f'pgid must be a positive integer, got {pgid!r}')
    cfg = config if isinstance(config, dict) else {}
    tick_s = _cfg_num(cfg, 'gpu_tick_s')
    drift_s = _cfg_num(cfg, 'gpu_drift_s')
    spill_mib = _cfg_num(cfg, 'gpu_spill_mib')
    smi_stall_s = _cfg_num(cfg, 'gpu_smi_stall_s')
    grace_s = _cfg_num(cfg, 'gpu_kill_grace_s')
    cmd_val = cmd if cmd else cfg.get('cmd', '')
    proj_val = project if project else cfg.get('project', '')

    baseline = _call_spill(spill_probe)
    spill_streak = 0
    spill_warned = False
    smi_streak = 0

    while True:
        if stop_event is not None and stop_event.is_set():
            return ''
        t0 = clock()
        if stop_event is not None and sleep is time.sleep:
            exited = bool(stop_event.wait(tick_s))
        else:
            exited = bool(sleep(tick_s))
        if exited or (stop_event is not None and stop_event.is_set()):
            return ''

        gap = clock() - t0
        if gap > tick_s + drift_s:
            reason = f'timer drift {gap:.1f}s > {tick_s + drift_s:g}s'
            return _trigger_stop(
                pgid, reason, grace_s=grace_s, sleep=sleep, kill=kill,
                alert=alert, cmd=cmd_val, project=proj_val, config=cfg,
                log_path=log_path, stop_event=stop_event,
            )

        spill = _call_spill(spill_probe)
        if spill is None:
            spill_streak = 0
            spill_warned = False
        elif baseline is None:
            baseline = spill
            spill_streak = 0
        elif spill - baseline > spill_mib:
            spill_streak += 1
            if spill_streak == 1:
                spill_vram = []
            # DEMO 20261204-070553: record dedicated VRAM and per-process GPU memory at each spill
            # sample, so a full card can be told from shared memory counted for something else.
            full, text = _call_vram(vram_probe)
            spill_vram.append((full, f'{spill:.0f} MiB shared: {text}'))
            spill_vram = spill_vram[-2:]
            growth = spill - baseline
            samples = ' | '.join(f'sample {i + 1}: {v}' for i, (_, v) in enumerate(spill_vram))
            card_full = spill_streak >= 2 and all(f for f, _ in spill_vram)
            if spill_streak >= 2 and not card_full and not spill_warned:
                # Owner 2026-12-04: the card is not full, so the shared memory is not this job's
                # overflow; warn once per streak and let the job run on.
                spill_warned = True
                warn_reason = (
                    f'warning, not stopped: shared GPU memory +{growth:.0f} MiB over baseline '
                    f'({baseline:.0f} -> {spill:.0f} MiB) but dedicated VRAM is under '
                    f'{FULL_FRACTION:.0%} of the card; {samples}'
                )
                append_log(warn_reason, pgid=pgid, cmd=cmd_val, project=proj_val,
                           log_path=log_path, config=cfg)
                print(f'gpu watchdog: {warn_reason}', file=sys.stderr)
            if card_full:
                reason = (
                    f'shared GPU memory spill +{growth:.0f} MiB over baseline '
                    f'({baseline:.0f} -> {spill:.0f} MiB) with the card full '
                    f'(dedicated >= {FULL_FRACTION:.0%}) on 2 samples; {samples}'
                )
                return _trigger_stop(
                    pgid, reason, grace_s=grace_s, sleep=sleep, kill=kill,
                    alert=alert, cmd=cmd_val, project=proj_val, config=cfg,
                    log_path=log_path, stop_event=stop_event,
                )
        else:
            spill_streak = 0
            spill_warned = False

        smi = _call_smi(smi_probe, smi_stall_s)
        if smi is None:
            smi_streak = 0
        elif smi > smi_stall_s:
            smi_streak += 1
            if smi_streak >= 2:
                if math.isinf(smi):
                    reason = f'nvidia-smi timeout (>{smi_stall_s:g}s) on 2 samples'
                else:
                    reason = f'nvidia-smi stall ({smi:.1f}s > {smi_stall_s:g}s) on 2 samples'
                return _trigger_stop(
                    pgid, reason, grace_s=grace_s, sleep=sleep, kill=kill,
                    alert=alert, cmd=cmd_val, project=proj_val, config=cfg,
                    log_path=log_path, stop_event=stop_event,
                )
        else:
            smi_streak = 0
