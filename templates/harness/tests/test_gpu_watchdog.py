#!/usr/bin/env python3
"""Tests for gpu_watchdog. Run: python3 templates/harness/tests/test_gpu_watchdog.py"""
import os
import signal
import subprocess
import sys
import tempfile
from unittest import mock
import scratch_tmp  # noqa: F401,E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gpu_watchdog  # noqa: E402


def _clock_and_sleep(deltas=None, stop_after=None):
    now = [0.0]
    sleeps = []
    it = iter(deltas) if deltas is not None else None

    def sleep(dt):
        sleeps.append(dt)
        if stop_after is not None and len(sleeps) > stop_after:
            return True
        step = next(it) if it is not None else dt
        now[0] += step
        return False

    return now, sleeps, sleep


def test_spill_over_baseline_twice_stops_group():
    gdir = tempfile.mkdtemp()
    now, sleeps, sleep = _clock_and_sleep(stop_after=20)
    samples = iter([100.0, 612.0, 650.0, 200.0, 700.0, 750.0])
    vram = [(9000, 16376, 'dedicated 9000/16376 MiB'),
            (16100, 16376, 'dedicated 16100/16376 MiB; top GPU processes (MiB): vmmemWSL pid 9 ded 15000 sh 600'),
            (16200, 16376, 'dedicated 16200/16376 MiB'), (16300, 16376, 'dedicated 16300/16376 MiB')]
    kills, alerts = [], []

    reason = gpu_watchdog.watch(
        4242,
        spill_probe=lambda: next(samples),
        smi_probe=lambda: 0.05,
        vram_probe=lambda: vram.pop(0),
        clock=lambda: now[0],
        sleep=sleep,
        kill=lambda pg, sig: kills.append((pg, sig)),
        alert=alerts.append,
        config={'gpu_dir': gdir, 'cmd': 'python train.py', 'project': '/tmp/proj'},
    )

    assert 'spill' in reason.lower(), reason
    assert kills == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)], kills
    assert sleeps == [2.0, 2.0, 2.0, 2.0, 2.0, 5.0], sleeps
    assert len(alerts) == 1, alerts
    assert 'python train.py' in alerts[0], alerts[0]
    assert '/tmp/proj' in alerts[0], alerts[0]
    assert './hx gpu run -- python train.py' in alerts[0], alerts[0]
    log_path = os.path.join(gdir, 'watchdog.log')
    with open(log_path, encoding='utf-8') as f:
        lines = f.read().splitlines()
    assert len(lines) == 1 and 'pgid=4242' in lines[0] and 'spill' in lines[0].lower(), lines
    # DEMO 20261204-070553: dedicated VRAM and GPU processes at each over-limit spill sample
    # The 650 sample's streak was reset by 200, so only the 700 and 750 samples are reported.
    assert 'sample 1: 700 MiB shared: dedicated 16100/16376 MiB; top GPU processes (MiB): vmmemWSL pid 9' in reason, reason
    assert 'sample 2: 750 MiB shared: dedicated 16200/16376 MiB' in reason and '9000/' not in reason, reason
    assert 'dedicated 16200/16376 MiB' in lines[0] and 'dedicated 16200/16376 MiB' in alerts[0], (lines, alerts)

    assert 'with the card full' in reason, reason


def test_a_spill_on_a_card_that_is_not_full_warns_and_never_stops():
    """Owner 2026-12-04: shared memory rising while dedicated VRAM is under 95% is not this job's
    overflow (DEMO: stopped 3 times at about 6.3 GB of 16 GB); warn once, keep the job running."""
    gdir = tempfile.mkdtemp()
    now, sleeps, sleep = _clock_and_sleep(stop_after=8)
    samples = iter([100.0, 900.0, 950.0, 990.0, 1000.0, 1010.0, 1020.0, 1030.0, 1040.0])
    kills, alerts = [], []
    log_path = os.path.join(gdir, 'watchdog.log')
    reason = gpu_watchdog.watch(
        4242,
        spill_probe=lambda: next(samples),
        smi_probe=lambda: 0.05,
        vram_probe=lambda: (6328, 16376, 'dedicated 6328/16376 MiB'),
        clock=lambda: now[0],
        sleep=sleep,
        kill=lambda pg, sig: kills.append((pg, sig)),
        alert=alerts.append,
        config={'gpu_dir': gdir},
        log_path=log_path,
    )
    assert reason == '' and kills == [] and alerts == [], (reason, kills, alerts)
    with open(log_path, encoding='utf-8') as f:
        lines = f.read().splitlines()
    assert len(lines) == 1 and 'warning, not stopped' in lines[0], lines
    assert 'dedicated 6328/16376 MiB' in lines[0], lines


def test_smi_stall_twice_stops_group():
    gdir = tempfile.mkdtemp()
    now, sleeps, sleep = _clock_and_sleep(stop_after=20)
    smi_samples = iter([10.0, 11.5, 0.2, 10.5, 12.0])
    kills, alerts = [], []

    reason = gpu_watchdog.watch(
        5151,
        spill_probe=lambda: None,
        smi_probe=lambda: next(smi_samples),
        clock=lambda: now[0],
        sleep=sleep,
        kill=lambda pg, sig: kills.append((pg, sig)),
        alert=alerts.append,
        config={'gpu_dir': gdir},
    )

    assert 'nvidia-smi' in reason.lower() and 'stall' in reason.lower(), reason
    assert kills == [(5151, signal.SIGTERM), (5151, signal.SIGKILL)], kills
    assert sleeps == [2.0, 2.0, 2.0, 2.0, 2.0, 5.0], sleeps
    assert len(alerts) == 1, alerts

    now2, sleeps2, sleep2 = _clock_and_sleep(stop_after=20)
    kills2, alerts2 = [], []
    calls = [0]

    def timeout_probe():
        calls[0] += 1
        if calls[0] == 1:
            raise TimeoutError('smi hung')
        raise subprocess.TimeoutExpired(['nvidia-smi'], 10)

    reason2 = gpu_watchdog.watch(
        5152,
        spill_probe=lambda: None,
        smi_probe=timeout_probe,
        clock=lambda: now2[0],
        sleep=sleep2,
        kill=lambda pg, sig: kills2.append((pg, sig)),
        alert=alerts2.append,
        config={'gpu_dir': gdir},
    )

    assert 'timeout' in reason2.lower(), reason2
    assert kills2 == [(5152, signal.SIGTERM), (5152, signal.SIGKILL)], kills2
    assert sleeps2 == [2.0, 2.0, 5.0], sleeps2
    assert len(alerts2) == 1, alerts2


def test_timer_drift_stops_group():
    gdir = tempfile.mkdtemp()
    now, sleeps, sleep = _clock_and_sleep(deltas=[2.0, 10.0, 10.5, 5.0], stop_after=20)
    kills, alerts = [], []

    reason = gpu_watchdog.watch(
        6262,
        spill_probe=lambda: 50.0,
        smi_probe=lambda: 0.05,
        clock=lambda: now[0],
        sleep=sleep,
        kill=lambda pg, sig: kills.append((pg, sig)),
        alert=alerts.append,
        config={'gpu_dir': gdir},
    )

    assert 'drift' in reason.lower(), reason
    assert kills == [(6262, signal.SIGTERM), (6262, signal.SIGKILL)], kills
    assert sleeps == [2.0, 2.0, 2.0, 5.0], sleeps
    assert len(alerts) == 1, alerts


def test_high_vram_and_missing_probes_never_stop():
    gdir = tempfile.mkdtemp()
    now, sleeps, sleep = _clock_and_sleep(stop_after=4)
    samples = iter([15800.0, 16000.0, 16200.0, 16312.0, 16100.0])
    kills, alerts = [], []

    reason = gpu_watchdog.watch(
        7171,
        spill_probe=lambda: next(samples),
        smi_probe=lambda: 0.1,
        clock=lambda: now[0],
        sleep=sleep,
        kill=lambda pg, sig: kills.append((pg, sig)),
        alert=alerts.append,
        config={'gpu_dir': gdir},
    )

    assert reason == '', reason
    assert kills == [], kills
    assert alerts == [], alerts
    assert not os.path.exists(os.path.join(gdir, 'watchdog.log'))

    now2, _, sleep2 = _clock_and_sleep(stop_after=5)
    kills2, alerts2 = [], []
    reason2 = gpu_watchdog.watch(
        7172,
        spill_probe=lambda: None,
        smi_probe=lambda: None,
        clock=lambda: now2[0],
        sleep=sleep2,
        kill=lambda pg, sig: kills2.append((pg, sig)),
        alert=alerts2.append,
        config={'gpu_dir': gdir},
    )

    assert reason2 == '', reason2
    assert kills2 == [], kills2
    assert alerts2 == [], alerts2
    assert not os.path.exists(os.path.join(gdir, 'watchdog.log'))

    with mock.patch.object(gpu_watchdog.shutil, 'which', return_value=None), \
            mock.patch.object(gpu_watchdog, '_PS', gpu_watchdog.PSProbe()), \
            mock.patch.object(gpu_watchdog.subprocess, 'Popen', side_effect=AssertionError('must not run')), \
            mock.patch.object(gpu_watchdog.subprocess, 'run', side_effect=AssertionError('must not run')):
        assert gpu_watchdog.default_spill_probe() is None
        assert gpu_watchdog.default_smi_probe() is None


def test_stop_sends_term_then_kill_and_alerts_once():
    assert gpu_watchdog.EXIT_GPU_HANG == 86
    gdir = tempfile.mkdtemp()
    now = [100.0]
    events = []

    def fake_sleep(dt):
        events.append(('sleep', dt, now[0]))
        now[0] += 15.0 if dt == 2.0 else dt
        return False

    def fake_kill(pg, sig):
        events.append(('kill', pg, sig, now[0]))

    def fake_alert(msg):
        events.append(('alert', msg, now[0]))

    old_env = os.environ.get('HARNESS_GPU_DIR')
    os.environ['HARNESS_GPU_DIR'] = gdir
    try:
        reason = gpu_watchdog.watch(
            7373,
            spill_probe=lambda: None,
            smi_probe=lambda: None,
            clock=lambda: now[0],
            sleep=fake_sleep,
            kill=fake_kill,
            alert=fake_alert,
            config={
                'gpu_kill_grace_s': 5,
                'cmd': ['python3', 'train.py', '--epochs', '5'],
                'project': '/repo/demo',
            },
        )
    finally:
        if old_env is None:
            os.environ.pop('HARNESS_GPU_DIR', None)
        else:
            os.environ['HARNESS_GPU_DIR'] = old_env

    assert reason, reason
    assert events[0] == ('sleep', 2.0, 100.0), events
    assert events[1] == ('kill', 7373, signal.SIGTERM, 115.0), events
    assert events[2] == ('sleep', 5.0, 115.0), events
    assert events[3] == ('kill', 7373, signal.SIGKILL, 120.0), events
    assert len(events) == 5 and events[4][0] == 'alert' and events[4][2] == 120.0, events
    assert all(e[1] == 7373 for e in events if e[0] == 'kill'), events

    msg = events[4][1]
    assert reason in msg, msg
    assert 'python3 train.py --epochs 5' in msg, msg
    assert '/repo/demo' in msg, msg
    assert './hx gpu run -- python3 train.py --epochs 5' in msg, msg

    log_path = os.path.join(gdir, 'watchdog.log')
    with open(log_path, encoding='utf-8') as f:
        lines = f.read().splitlines()
    assert len(lines) == 1 and 'pgid=7373' in lines[0] and reason in lines[0], lines

    import spend_guard  # noqa: E402
    fake_guard = object()
    with mock.patch.object(spend_guard, 'Guard', return_value=fake_guard) as guard_cls, \
            mock.patch.object(spend_guard, 'send_alert') as send_alert:
        gpu_watchdog.default_alert(msg, project='/repo/demo')
    guard_cls.assert_called_once_with(root='/repo/demo', config=None)
    send_alert.assert_called_once_with(fake_guard, msg)


_FAKE_PS = r'''
import os, sys, time
end = sys.argv[1]
for line in sys.stdin:
    req = line.strip()
    if req == 'q':
        break
    if req == 'hang':
        time.sleep(30)
    if req == 'P':
        print('Godot pid 12 ded 900 sh 10'); print('vmmem pid 34 ded 50 sh 2')
    else:
        print(str(1024 * 1024 * 300)); print(os.getpid(), file=open(sys.argv[2], 'a'))
    print(end, flush=True)
'''


def test_windows_probes_share_one_long_lived_process():
    # 20261210-054520: a powershell.exe per 2 s tick crashed MacType's MacTray. Every probe of a
    # watch now goes to one process; a timeout kills it, and no new one starts before respawn_s has passed.
    d = tempfile.mkdtemp()
    script, pids = os.path.join(d, 'fake_ps.py'), os.path.join(d, 'pids')
    with open(script, 'w') as f:
        f.write(_FAKE_PS)
    now = [0.0]
    probe = gpu_watchdog.PSProbe(argv=[sys.executable, '-I', script, gpu_watchdog._PS_END, pids],
                                 respawn_s=60, clock=lambda: now[0])
    with mock.patch.object(gpu_watchdog, '_PS', probe):
        for _ in range(5):
            assert abs(gpu_watchdog.default_spill_probe() - 300.0) < 1e-6
        assert gpu_watchdog._windows_gpu_procs(5) == 'Godot pid 12 ded 900 sh 10; vmmem pid 34 ded 50 sh 2'
        with open(pids) as f:
            assert len(set(f.read().split())) == 1
        assert probe.spawns == 1, probe.spawns
        first = probe.proc
        assert probe.ask('hang', 0.3) is None
        assert first.poll() is not None and probe.proc is None
        now[0] = 30.0
        assert gpu_watchdog.default_spill_probe() is None and probe.spawns == 1
        now[0] = 61.0
        assert abs(gpu_watchdog.default_spill_probe() - 300.0) < 1e-6 and probe.spawns == 2
        live = probe.proc
        reason = gpu_watchdog.watch(1234, spill_probe=None, smi_probe=None, vram_probe=None,
                                    sleep=lambda dt: True, kill=lambda pg, sig: None, alert=lambda m: None)
        assert reason == '' and live.poll() is not None and probe.proc is None


def main():
    tests =[v for k, v in sorted(globals().items()) if k.startswith('test_') and callable(v)]
    for t in tests:
        t()
    print('gpu_watchdog: %d passed' % len(tests))


if __name__ == '__main__':
    main()
