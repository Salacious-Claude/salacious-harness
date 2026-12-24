#!/usr/bin/env python3
"""Tests for the manual provider switch (providers.py, 1.0.206) and its guard in codex_delegate.py."""
import json, os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILS = []


def run(script, args, path, state):
    env = dict(os.environ, HARNESS_PROVIDERS_FILE=path, HARNESS_CODEX_STATE=state,
               HARNESS_FREEZE_FILE=os.path.join(state, 'no-freeze.json'))
    return subprocess.run([sys.executable, os.path.join(HERE, script)] + args, env=env,
                          capture_output=True, text=True, timeout=60)


def check(name, cond, detail=''):
    if not cond:
        FAILS.append('%s %s' % (name, detail))


with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, 'sub', 'off.json')
    r = run('providers.py', ['status'], path, d)
    check('status all on', r.returncode == 0 and 'codex on, gemini on, gemini_free on, claude on' in r.stdout, r.stdout)
    for name in ('claude', 'Opus', 'fable'):
        r = run('providers.py', ['off', name], path, d)
        check('claude refused %s' % name, r.returncode == 2 and not os.path.exists(path), r.stdout)
    r = run('providers.py', ['off', 'nope'], path, d)
    check('unknown refused', r.returncode == 2 and not os.path.exists(path), r.stdout)
    r = run('providers.py', ['off', 'codex'], path, d)
    check('codex off', r.returncode == 0 and 'codex OFF since' in r.stdout and 'gemini on' in r.stdout, r.stdout)
    check('file keys', set(json.load(open(path))) == {'codex'}, open(path).read())
    for sub in (['add', '--mode', 'review', '--title', 't'], ['run', 'cx-000'], ['resume', 'cx-000']):
        r = run('codex_delegate.py', sub, path, d)
        check('codex %s refused' % sub[0], r.returncode == 4 and 'turned off' in r.stderr, '%s %s' % (r.returncode, r.stderr))
    r = run('codex_delegate.py', ['notice'], path, d)
    # The notice checks the CLI and its login before the switch, so with no Codex CLI found
    # (empty HOME, stripped PATH) it says "not available" instead. That is correct for that
    # machine; the switch itself is still checked below by providers.why('openai').
    if r.returncode == 0 and r.stdout.startswith('CODEX: not available'):
        print('note: Codex CLI not found or not logged in here; skipped the "CODEX: off" notice check')
    else:
        check('note says off', r.returncode == 0 and 'CODEX: off' in r.stdout, r.stdout + r.stderr)
    r = run('providers.py', ['off', 'gemini'], path, d)
    check('gemini off too', 'codex OFF' in r.stdout and 'gemini OFF' in r.stdout, r.stdout)
    sys.path.insert(0, HERE)
    os.environ['HARNESS_PROVIDERS_FILE'] = path
    import providers
    providers.FILE = path
    check('off_providers', providers.off_providers() == {'openai', 'gemini'}, providers.off_providers())
    check('why openai', 'provider on codex' in providers.why('openai'), providers.why('openai'))
    check('why anthropic empty', providers.why('anthropic') == '' and providers.why('gemini_free') == '')
    r = run('providers.py', ['on', 'codex'], path, d)
    check('codex on', 'codex on' in r.stdout and 'gemini OFF' in r.stdout, r.stdout)
    r = run('codex_delegate.py', ['run', 'cx-000'], path, d)
    check('codex on not refused by switch', r.returncode != 4 or 'turned off' not in r.stderr, r.stderr)
    with open(path, 'w') as f:
        f.write('{broken')
    check('broken file turns nothing off', providers.off_providers() == set())
    # owner 2026-12-03 ("Separate switch"): gemini off leaves the free lane on; gemini_free has its own switch
    with open(path, 'w') as f:
        json.dump({'gemini': {'since': 'x'}}, f)
    check('gemini off keeps free lane', providers.off_providers() == {'gemini'} and not providers.free_lane_off())
    r = run('providers.py', ['off', 'gemini_free'], path, d)
    check('free lane off', r.returncode == 0 and 'gemini_free OFF' in r.stdout, r.stdout)
    check('free lane off_providers', providers.off_providers() == {'gemini', 'gemini_free'} and providers.free_lane_off())
    check('why gemini_free', 'provider on gemini_free' in providers.why('gemini_free'), providers.why('gemini_free'))
    for cmd in (['digest', path, 'what is this'], ['explore', 'where is x']):
        r = subprocess.run([sys.executable, os.path.join(HERE, 'harness.py')] + cmd, capture_output=True, text=True,
                           timeout=60, env=dict(os.environ, HARNESS_PROVIDERS_FILE=path))
        check('%s refused when free lane off' % cmd[0], r.returncode == 2 and 'free lane is turned off' in r.stdout,
              r.stdout + r.stderr)
    r = run('providers.py', ['on', 'gemini_free'], path, d)
    check('free lane on', 'gemini_free on' in r.stdout and 'gemini OFF' in r.stdout, r.stdout)
    r = run('providers.py', ['bogus'], path, d)
    check('usage exit 2', r.returncode == 2, str(r.returncode))

# Project default (PUBLIC_RELEASE installs): config "labs" false turns a lab off for this project only.
with tempfile.TemporaryDirectory() as d:
    path, conf = os.path.join(d, 'off.json'), os.path.join(d, 'config.json')
    with open(conf, 'w') as f:
        json.dump({'project': 'p', 'labs': {'codex': False, 'gemini': True}}, f)
    providers.FILE, providers.CONFIG = path, conf
    # test_config_labs_off
    check('config labs off', providers.off_providers() == {'openai'}, providers.off_providers())
    check('why config off', providers.why('openai').startswith('project default (Claude only)'), providers.why('openai'))
    # test_provider_on_opts_in
    providers.set_off('codex', False)
    check('provider on opts in', 'openai' not in providers.off_providers(), providers.off_providers())
    check('labs written', json.load(open(conf))['labs'] == {'codex': True, 'gemini': True}, open(conf).read())
    check('config keys kept', json.load(open(conf))['project'] == 'p')
    with open(conf, 'w') as f:
        json.dump({'project': 'p'}, f)
    providers.set_off('codex', False)
    check('no labs key, none added', 'labs' not in json.load(open(conf)), open(conf).read())


# Proposer switch (docs/specs/2026-12-16-proposer-always-on-design.md Goal 7): machine-wide like codex, default on,
# never a model lane in off_providers(). Each test uses its own scratch state.
def _scratch(d):
    providers.FILE = os.path.join(d, 'off.json')
    providers.CONFIG = os.path.join(d, 'config.json')


def test_proposer_default_on():
    with tempfile.TemporaryDirectory() as d:
        _scratch(d)
        check('proposer default on', providers.proposer_enabled() is True, providers.state())


def test_proposer_off_on_round_trip():
    with tempfile.TemporaryDirectory() as d:
        _scratch(d)
        providers.set_off('proposer', True)
        check('proposer off', providers.proposer_enabled() is False, providers.state())
        providers.set_off('proposer', False)
        check('proposer on again', providers.proposer_enabled() is True, providers.state())


def test_off_providers_never_contains_proposer():
    with tempfile.TemporaryDirectory() as d:
        _scratch(d)
        providers.set_off('proposer', True)
        check('proposer off not in off_providers', 'proposer' not in providers.off_providers(),
              providers.off_providers())
        providers.set_off('codex', True)
        off = providers.off_providers()
        check('proposer+codex off', 'proposer' not in off and 'openai' in off, off)


test_proposer_default_on()
test_proposer_off_on_round_trip()
test_off_providers_never_contains_proposer()

if FAILS:
    print('FAIL\n' + '\n'.join(FAILS))
    sys.exit(1)
print('test_providers: all passed')
