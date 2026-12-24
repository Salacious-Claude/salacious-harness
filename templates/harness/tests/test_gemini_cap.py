#!/usr/bin/env python3
"""Tests for the Gemini week line override (gemini_cap.json): provider_week, spend_guard, hx gemini-cap, auto-off.

Run: python3 templates/harness/tests/test_gemini_cap.py
"""
import contextlib
import datetime
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest import mock

HARNESS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(HARNESS), 'console'))
sys.path.insert(0, HARNESS)
import harness  # noqa: E402
import provider_week  # noqa: E402
import quota_autooff  # noqa: E402
import spend_guard  # noqa: E402
import week_notice  # noqa: E402

NOW = 1_800_000_000.0


@contextlib.contextmanager
def _quota_dir():
    """A fresh HARNESS_QUOTA_DIR; yields (its path, the path of gemini_cap.json in it)."""
    with tempfile.TemporaryDirectory(prefix='gemini-cap-') as tmp, \
            mock.patch.dict(os.environ, {'HARNESS_QUOTA_DIR': tmp}):
        yield Path(tmp), Path(tmp) / 'gemini_cap.json'


def _write_plan(path, used, mtime, resets='2026-12-08T00:00:00Z'):
    path.write_text('Gemini Models\tWeekly Limit Remaining\t%s%%\t%s\n' % (100 - used, resets), encoding='utf-8')
    os.utime(path, (mtime, mtime))


def _make_guard(root, plan, clock, usage=None):
    config = {'usage_cache': str(usage) if usage else None, 'gemini_plan_cache': str(plan),
              'alerts_dir': str(root / 'alerts'), 'week_percent': 90}
    return spend_guard.Guard(root, config=config, transcripts=root / 'transcripts', clock=clock)


def test_read_cap_and_gemini_line_defaults():
    with _quota_dir() as (_, cap):
        assert provider_week.read_cap(NOW) is None
        assert provider_week.gemini_line(90, NOW) == 90
        provider_week.clear_cap()   # an absent file is fine

        provider_week.write_cap(97, NOW + 60)
        assert json.loads(cap.read_text(encoding='utf-8')) == {'percent': 97, 'until': NOW + 60}
        assert os.listdir(cap.parent) == ['gemini_cap.json'], os.listdir(cap.parent)
        assert provider_week.read_cap(NOW) == {'percent': 97, 'until': NOW + 60}
        assert provider_week.gemini_line(90, NOW) == 97

        # until <= now is expired
        for now in (NOW + 60, NOW + 61):
            assert provider_week.read_cap(now) is None, now
            assert provider_week.gemini_line(90, now) == 90, now

        until = '"until": %d' % (NOW + 60)
        for text in ('', 'not json', '[]', '{}', '{"percent": 97}', '{%s}' % until,
                     '{"percent": true, %s}' % until, '{"percent": 97, "until": true}',
                     '{"percent": "97", %s}' % until, '{"percent": NaN, %s}' % until,
                     '{"percent": 97, "until": Infinity}', '{"percent": 97, "until": 1%s}' % ('0' * 400),
                     '{"percent": 101, %s}' % until, '{"percent": 0, %s}' % until):
            cap.write_text(text, encoding='utf-8')
            assert provider_week.read_cap(NOW) is None, text
            assert provider_week.gemini_line(90, NOW) == 90, text
            assert quota_autooff._gemini_cap(NOW) is None, text

        provider_week.clear_cap()
        assert not cap.exists()


def test_gemini_week_high_follows_cap():
    with _quota_dir(), tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        plan = root / 'plan.tsv'
        guard = _make_guard(root, plan, lambda: NOW)

        def readings():
            """The three places that compare the Gemini week: the method, the status field and the warning."""
            return (guard.gemini_week_high(), spend_guard.status(guard)['gemini_week']['high'],
                    bool(guard._gemini_quota({})))

        _write_plan(plan, 93, NOW - 10)
        assert readings() == (True, True, True), readings()         # no cap: week_percent 90
        provider_week.write_cap(97, NOW + 60)
        assert guard.gemini_week_high() is False
        assert readings() == (False, False, False), readings()
        _write_plan(plan, 98, NOW - 5)
        assert guard.gemini_week_high() is True
        assert readings() == (True, True, True), readings()

        # A missing or broken provider_week falls back to week_percent.
        with mock.patch.dict(sys.modules, {'provider_week': None}):
            assert guard.gemini_line() == 90
        with mock.patch.object(provider_week, 'gemini_line', side_effect=RuntimeError('boom')):
            assert guard.gemini_line() == 90
            assert guard.gemini_week_high() is True


def test_claude_week_check_unaffected():
    with _quota_dir(), tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        usage = root / 'usage.json'
        guard = _make_guard(root, root / 'plan.tsv', lambda: NOW, usage=usage)

        def claude(week):
            usage.write_text(json.dumps({'ts': NOW - 10, 'week_all_pct': week}), encoding='utf-8')
            warnings = guard._quota({'baseline': 0, 'quota': []})
            return guard.week_high(), any(spend_guard.WEEK_WARNING in w for w in warnings)

        for percent in (97, 50):    # an override above and one below week_percent 90
            provider_week.write_cap(percent, NOW + 60)
            assert guard.gemini_line() == percent
            assert claude(93) == (True, True), percent
            assert claude(85) == (False, False), percent


def test_cli_set_show_off_and_bad_pct():
    with _quota_dir() as (_, cap), tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        plan = root / 'plan.tsv'
        guard = _make_guard(root, plan, time.time)

        def run(*args):
            out = io.StringIO()
            with mock.patch.object(sys, 'argv', ['hx'] + list(args)), mock.patch.object(os, 'chdir'), \
                    mock.patch.object(spend_guard, '_guard', return_value=guard), \
                    mock.patch.object(spend_guard, 'waste_line', return_value='waste: 0'), \
                    mock.patch.object(week_notice, 'notice', return_value=None), \
                    contextlib.redirect_stdout(out):
                rc = harness.main()
            return rc, out.getvalue()

        def saved():
            return json.loads(cap.read_text(encoding='utf-8'))

        rc, out = run('gemini-cap')
        assert rc == 0 and out.splitlines() == [
            'gemini-cap: line 90%', 'override: none set', 'gemini/week=no reading'], out

        # A bad PCT or --until prints the usage line, exits 1 and writes nothing.
        for args in (('abc',), ('0',), ('101',), ('nan',), ('-5',), ('95%',), ('95', 'extra'), ('off', 'x'),
                     ('95', '--until'), ('95', '--until', 'tomorrow'), ('95', '--until', '2001-01-01 00:00')):
            rc, out = run('gemini-cap', *args)
            assert rc == 1 and out.startswith('usage: hx gemini-cap'), (args, rc, out)
            assert len(out.splitlines()) == 1, out
            assert not cap.exists(), args

        # No reading: the default expiry is now + 7 days.
        before = time.time()
        assert run('gemini-cap', '95')[0] == 0
        assert saved()['percent'] == 95
        assert before + 7 * 86400 <= saved()['until'] <= time.time() + 7 * 86400, saved()

        # A reading whose reset is past: now + 7 days too; a future reset is the expiry.
        _write_plan(plan, 93, time.time(), resets='2001-01-01T00:00:00Z')
        before = time.time()
        assert run('gemini-cap', '96')[0] == 0
        assert before + 7 * 86400 <= saved()['until'] <= time.time() + 7 * 86400, saved()
        reset = int(time.time()) + 3 * 86400
        iso = datetime.datetime.fromtimestamp(reset, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        _write_plan(plan, 93, time.time(), resets=iso)
        assert run('gemini-cap', '97')[0] == 0
        assert saved() == {'percent': 97, 'until': reset}, saved()

        # --until is local time.
        text = time.strftime('%Y-%m-%d %H:%M', time.localtime(time.time() + 2 * 86400))
        assert run('gemini-cap', '97.5', '--until', text)[0] == 0
        assert saved() == {'percent': 97.5, 'until': time.mktime(time.strptime(text, '%Y-%m-%d %H:%M'))}, saved()

        # A bad PCT leaves an existing override alone.
        kept = saved()
        assert run('gemini-cap', '101')[0] == 1
        assert saved() == kept

        rc, out = run('gemini-cap')
        assert rc == 0 and out.splitlines() == [
            'gemini-cap: line 97.5%', 'override: 97.5% until ' + text, 'gemini/week=93% (resets ' + iso + ')'], out
        rc, out = run('spend', 'status')
        assert rc == 0 and 'gemini/week=93% (line 97.5%)' in out.splitlines(), out

        assert run('gemini-cap', 'off')[0] == 0
        assert not cap.exists()
        assert run('gemini-cap', 'off')[0] == 0     # nothing to clear
        rc, out = run('spend', 'status')
        assert 'gemini/week=93% (line 90%); Neon writes paused' in out.splitlines(), out

        rc, out = run('help')
        assert rc == 0 and 'hx gemini-cap' in out, out


class _FakeProviders:
    """In-memory stand-in for providers.py: state() and set_off()."""

    def __init__(self):
        self.rows = {}

    def state(self):
        return dict(self.rows)

    def set_off(self, name, off, by=''):
        if off:
            self.rows[name] = {'since': '2027-01-15 08:00', 'by': by}
        else:
            self.rows.pop(name, None)


def test_autooff_respects_cap():
    def switched_off(pct, cap=None, key='geminiprowk'):
        """The providers that are off after two hard steps of one meter at pct."""
        with _quota_dir():
            if cap is not None:
                provider_week.write_cap(*cap)
            fake = _FakeProviders()
            meters = {key: {'state': 'hard', 'eta_s': 60, 'rate_per_h': 5.0, 'pct': pct, 'reset_at': NOW + 3600}}
            for i in range(2):
                quota_autooff.step({'as_of': NOW, 'meters': meters}, NOW + i * 60, fake)
            return sorted(fake.rows)

    active = (97, NOW + 3600)
    assert switched_off(93, active) == []
    assert switched_off(97, active) == ['gemini']       # not below the cap
    assert switched_off(93) == ['gemini']               # no cap
    assert switched_off(93, (97, NOW)) == ['gemini']    # expired
    assert switched_off(93, (101, NOW + 3600)) == ['gemini']    # invalid
    assert switched_off(93, active, key='codexwk') == ['codex']


if __name__ == '__main__':
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print('ok   %s' % name)
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('gemini_cap tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
