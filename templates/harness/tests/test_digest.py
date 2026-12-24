#!/usr/bin/env python3
"""Tests for digest subcommand in harness.py. Fake gemini CLI on PATH, no real key, no network.
Run: python3 templates/harness/tests/test_digest.py"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit
from unittest import mock

HARNESS = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, HARNESS)
import harness  # noqa: E402
import route  # noqa: E402

FAKE_KEY = 'FAKE-KEY-123'
EXPECTED_RULE = (
    "Answer in 15 lines or fewer. Cite line numbers as L<n>. "
    "Quote at most one short line per finding. Say 'not in the input' when the answer is not there."
)

FAKE_GEMINI_SCRIPT = """#!/usr/bin/env python3
import json
import os
import sys

rec = os.environ['FAKE_GEMINI_REC']
with open(rec + '.argv', 'w', encoding='utf-8') as f:
    json.dump(sys.argv[1:], f)
with open(rec + '.stdin', 'w', encoding='utf-8') as f:
    f.write(sys.stdin.read())
with open(rec + '.meta', 'w', encoding='utf-8') as f:
    json.dump({
        'cwd': os.getcwd(),
        'cwd_entries': os.listdir(os.getcwd()),
        'has_google_key': 'GOOGLE_API_KEY' in os.environ,
        'gemini_home': os.environ.get('GEMINI_CLI_HOME', ''),
        'gemini_api_key': os.environ.get('GEMINI_API_KEY', ''),
    }, f)

mode = os.environ.get('FAKE_GEMINI_MODE', 'ok')
if mode == 'quota':
    key = os.environ.get('GEMINI_API_KEY', '')
    sys.stderr.write('429 RESOURCE_EXHAUSTED: daily quota exceeded for key %s\\n' % key)
    sys.exit(1)
if mode == 'badjson':
    sys.stdout.write('not valid json\\n')
    sys.exit(0)
if mode == 'empty':
    sys.stdout.write(json.dumps({'response': ''}) + '\\n')
    sys.exit(0)
print(json.dumps({'response': 'L2: found error in handler'}))
"""


@contextlib.contextmanager
def _fake_env():
    base = tempfile.mkdtemp(prefix='test_digest_')
    try:
        proj = os.path.join(base, 'proj')
        state = os.path.join(base, 'state')
        bindir = os.path.join(base, 'bin')
        rec = os.path.join(base, 'rec')
        no_user_dot = os.path.join(base, 'no_user_dot_file')
        os.makedirs(proj)
        os.makedirs(state)
        os.makedirs(bindir)
        fake_gemini = os.path.join(bindir, 'gemini')
        with open(fake_gemini, 'w', encoding='utf-8') as f:
            f.write(FAKE_GEMINI_SCRIPT)
        os.chmod(fake_gemini, 0o755)
        yield (os.path.realpath(proj), os.path.realpath(state),
               os.path.realpath(bindir), rec, no_user_dot)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _run_digest(args, proj, state, bindir, rec, no_user_dot, *, cfg=None, key=FAKE_KEY,
                mode='ok', stdin_text=None, include_bin=True):
    out = io.StringIO()
    err = io.StringIO()
    path_val = (bindir + os.pathsep + os.environ.get('PATH', '')) if include_bin else ''
    env_patch = {
        'PATH': path_val,
        'HARNESS_STATE_DIR': state,
        'FAKE_GEMINI_REC': rec,
        'FAKE_GEMINI_MODE': mode,
        'GOOGLE_API_KEY': 'SHOULD-BE-REMOVED',
    }
    if not include_bin:   # no gemini anywhere: also hide the ~/.local/bin/gemini fallback
        env_patch['HOME'] = proj
    with mock.patch.object(harness, 'ROOT', proj), \
            mock.patch.object(harness, '_state_dir', return_value=state), \
            mock.patch.object(harness, 'USER_ENV', no_user_dot), \
            mock.patch.object(harness, 'config', return_value=(cfg if cfg is not None else {})), \
            mock.patch.dict(os.environ, env_patch, clear=False):
        if key is None:
            os.environ.pop('GEMINI_FREE_API_KEY', None)
        else:
            os.environ['GEMINI_FREE_API_KEY'] = key
        old_stdin = sys.stdin
        if stdin_text is not None:
            sys.stdin = io.StringIO(stdin_text)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = harness.cmd_digest(args)
        finally:
            sys.stdin = old_stdin
    return rc, out.getvalue(), err.getvalue()


def test_a_success_on_file():
    with _fake_env() as (proj, state, bindir, rec, no_user_dot):
        sample = os.path.join(proj, 'sample.txt')
        with open(sample, 'w', encoding='utf-8') as f:
            f.write('alpha\nerror in handler\nomega\n')
        rc, out, err = _run_digest([sample, 'where', 'is', 'the', 'error?'],
                                   proj, state, bindir, rec, no_user_dot)
        assert rc == 0, (rc, out, err)
        assert 'L2: found error in handler' in out, out
        assert FAKE_KEY not in out and FAKE_KEY not in err, (out, err)

        argv = json.load(open(rec + '.argv', encoding='utf-8'))
        stdin_rec = open(rec + '.stdin', encoding='utf-8').read()
        meta = json.load(open(rec + '.meta', encoding='utf-8'))

        assert '-m' in argv and argv[argv.index('-m') + 1] == 'gemini-3.5-flash-lite', argv
        assert '--approval-mode' in argv and argv[argv.index('--approval-mode') + 1] == 'plan', argv
        assert '-o' in argv and argv[argv.index('-o') + 1] == 'json', argv
        assert '-p' in argv and argv[argv.index('-p') + 1] == 'Answer the request given on standard input.', argv

        q_pos = stdin_rec.find('where is the error?')
        r_pos = stdin_rec.find(EXPECTED_RULE)
        l_pos = stdin_rec.find('1: alpha\n2: error in handler\n3: omega')
        assert q_pos >= 0 and r_pos > q_pos and l_pos > r_pos, stdin_rec

        assert meta['has_google_key'] is False, meta
        assert meta['gemini_api_key'] == FAKE_KEY, meta
        assert meta['cwd'] != proj and meta['cwd'].startswith(state), meta
        assert meta['cwd_entries'] == [], meta
        assert meta['gemini_home'] == os.path.join(state, 'gemini'), meta
        assert os.path.isfile(os.path.join(state, 'gemini', '.gemini', 'settings.json'))

        entries = json.load(open(os.path.join(state, 'gemini', 'usage.json'), encoding='utf-8'))
        assert len(entries) == 1 and entries[0][1] == 'gemini-3.5-flash-lite' and entries[0][2] is False, entries


def test_b_stdin_dash():
    with _fake_env() as (proj, state, bindir, rec, no_user_dot):
        rc, out, err = _run_digest(['-', 'what is on line two?'],
                                   proj, state, bindir, rec, no_user_dot,
                                   stdin_text='first line\nsecond line\n')
        assert rc == 0, (rc, out, err)
        assert 'L2: found error in handler' in out, out
        stdin_rec = open(rec + '.stdin', encoding='utf-8').read()
        assert 'what is on line two?' in stdin_rec, stdin_rec
        assert '1: first line\n2: second line' in stdin_rec, stdin_rec


def test_c_secret_text_refused():
    with _fake_env() as (proj, state, bindir, rec, no_user_dot):
        secret_body = 'normal line\napi_key = dummysecretvalue1234567890\n'
        assert route.has_secret_text(secret_body), 'fixture must trigger route.has_secret_text'
        notes = os.path.join(proj, 'notes.txt')
        with open(notes, 'w', encoding='utf-8') as f:
            f.write(secret_body)
        rc, out, err = _run_digest([notes, 'what is inside?'],
                                   proj, state, bindir, rec, no_user_dot)
        assert rc == 2, (rc, out, err)
        assert not os.path.exists(rec + '.argv'), 'fake gemini must not be called'
        line = out.strip()
        assert line.endswith('read it in parts with grep/tail'), line
        assert len(line.splitlines()) == 1, line


def test_d_dotenv_path_refused():
    with _fake_env() as (proj, state, bindir, rec, no_user_dot):
        dotenv_path = os.path.join(proj, '.env')
        with open(dotenv_path, 'w', encoding='utf-8') as f:
            f.write('PLAIN=hello\n')
        rc, out, err = _run_digest([dotenv_path, 'list vars'],
                                   proj, state, bindir, rec, no_user_dot)
        assert rc == 2, (rc, out, err)
        assert not os.path.exists(rec + '.argv'), 'fake gemini must not be called'
        assert out.strip().endswith('read it in parts with grep/tail'), out


def test_e_over_max_bytes_refused():
    with _fake_env() as (proj, state, bindir, rec, no_user_dot):
        large = os.path.join(proj, 'large.txt')
        with open(large, 'w', encoding='utf-8') as f:
            f.write('x' * 200 + '\n')
        rc, out, err = _run_digest([large, 'summarize'],
                                   proj, state, bindir, rec, no_user_dot,
                                   cfg={'gemini': {'digest_max_bytes': 100}})
        assert rc == 2, (rc, out, err)
        assert not os.path.exists(rec + '.argv'), 'fake gemini must not be called'
        assert out.strip().endswith('read it in parts with grep/tail'), out

    with _fake_env() as (proj, state, bindir, rec, no_user_dot):
        rc, out, err = _run_digest(['-', 'summarize'],
                                   proj, state, bindir, rec, no_user_dot,
                                   cfg={'gemini': {'digest_max_bytes': 50}},
                                   stdin_text='y' * 100 + '\n')
        assert rc == 2, (rc, out, err)
        assert not os.path.exists(rec + '.argv'), 'fake gemini must not be called'
        assert out.strip().endswith('read it in parts with grep/tail'), out


def test_f_quota_429_masks_key():
    with _fake_env() as (proj, state, bindir, rec, no_user_dot):
        sample = os.path.join(proj, 'sample.txt')
        with open(sample, 'w', encoding='utf-8') as f:
            f.write('hello\n')
        rc, out, err = _run_digest([sample, 'summarize'],
                                   proj, state, bindir, rec, no_user_dot,
                                   mode='quota')
        assert rc == 2, (rc, out, err)
        assert FAKE_KEY not in out and FAKE_KEY not in err, (out, err)
        assert '***' in out, out
        assert out.strip().endswith('read it in parts with grep/tail'), out
        entries = json.load(open(os.path.join(state, 'gemini', 'usage.json'), encoding='utf-8'))
        assert len(entries) == 1 and entries[0][1] == 'gemini-3.5-flash-lite' and entries[0][2] is True, entries


def test_g_missing_key_refused():
    with _fake_env() as (proj, state, bindir, rec, no_user_dot):
        sample = os.path.join(proj, 'sample.txt')
        with open(sample, 'w', encoding='utf-8') as f:
            f.write('hello\n')
        rc, out, err = _run_digest([sample, 'summarize'],
                                   proj, state, bindir, rec, no_user_dot,
                                   key=None)
        assert rc == 2, (rc, out, err)
        assert not os.path.exists(rec + '.argv'), 'fake gemini must not be called'
        assert out.strip().endswith('read it in parts with grep/tail'), out


def test_h_rpd_limit_reached():
    with _fake_env() as (proj, state, bindir, rec, no_user_dot):
        sample = os.path.join(proj, 'sample.txt')
        with open(sample, 'w', encoding='utf-8') as f:
            f.write('hello\n')
        usage_path = os.path.join(state, 'gemini', 'usage.json')
        route.gemini_log(usage_path, 'gemini-3.5-flash-lite', limited=False, requests=2)
        with mock.patch.dict(route.GEMINI_RPD, {'gemini-3.5-flash-lite': 2}):
            rc, out, err = _run_digest([sample, 'summarize'],
                                       proj, state, bindir, rec, no_user_dot)
        assert rc == 2, (rc, out, err)
        assert not os.path.exists(rec + '.argv'), 'fake gemini must not be called'
        assert out.strip().endswith('read it in parts with grep/tail'), out


def test_i_usage_exit_1():
    with _fake_env() as (proj, state, bindir, rec, no_user_dot):
        for bad in ([], ['onlypath'], ['onlypath', '   ']):
            rc, out, err = _run_digest(bad, proj, state, bindir, rec, no_user_dot)
            assert rc == 1, (bad, rc, out, err)
            assert 'usage: hx digest <file|-> "<question>"' in out, (bad, out)
            assert not os.path.exists(rec + '.argv'), 'fake gemini must not be called'


def test_j_missing_file_and_missing_cli():
    with _fake_env() as (proj, state, bindir, rec, no_user_dot):
        rc, out, err = _run_digest([os.path.join(proj, 'missing.txt'), 'q'],
                                   proj, state, bindir, rec, no_user_dot)
        assert rc == 2, (rc, out, err)
        assert not os.path.exists(rec + '.argv')
        assert out.strip().endswith('read it in parts with grep/tail'), out

    with _fake_env() as (proj, state, bindir, rec, no_user_dot):
        sample = os.path.join(proj, 'sample.txt')
        with open(sample, 'w', encoding='utf-8') as f:
            f.write('hello\n')
        rc, out, err = _run_digest([sample, 'q'],
                                   proj, state, bindir, rec, no_user_dot,
                                   include_bin=False)
        assert rc == 2, (rc, out, err)
        assert not os.path.exists(rec + '.argv')
        assert out.strip().endswith('read it in parts with grep/tail'), out


def test_k_bad_json_and_empty_response():
    for mode in ('badjson', 'empty'):
        with _fake_env() as (proj, state, bindir, rec, no_user_dot):
            sample = os.path.join(proj, 'sample.txt')
            with open(sample, 'w', encoding='utf-8') as f:
                f.write('hello\n')
            rc, out, err = _run_digest([sample, 'q'],
                                       proj, state, bindir, rec, no_user_dot,
                                       mode=mode)
            assert rc == 2, (mode, rc, out, err)
            assert out.strip().endswith('read it in parts with grep/tail'), (mode, out)
            entries = json.load(open(os.path.join(state, 'gemini', 'usage.json'), encoding='utf-8'))
            assert len(entries) == 1 and entries[0][2] is False, (mode, entries)


if __name__ == '__main__':
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(exc).__name__, exc))
    print('digest tests: %d passed, %d failed (ok)' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
