#!/usr/bin/env python3
"""Tests for templates/harness/tickets.py (slice s1).
Run: python3 templates/harness/tests/test_tickets.py"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
HARNESS_DIR = os.path.dirname(TESTS_DIR)
REPO_ROOT = os.path.dirname(os.path.dirname(HARNESS_DIR))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)
if HARNESS_DIR not in sys.path:
    sys.path.insert(0, HARNESS_DIR)

import scratch_tmp  # noqa: F401,E402
import tickets  # noqa: E402


def _restore_env(key, prev):
    if prev is None:
        os.environ.pop(key, None)
    else:
        os.environ[key] = prev


def _find_real_inbox():
    direct = os.path.join(REPO_ROOT, 'docs', 'inbox')
    if os.path.isdir(direct):
        return direct
    git_entry = os.path.join(REPO_ROOT, '.git')
    if os.path.isfile(git_entry):
        try:
            with open(git_entry, encoding='utf-8') as fh:
                line = fh.read().strip()
            if line.startswith('gitdir:'):
                gitdir = line.split(':', 1)[1].strip()
                if not os.path.isabs(gitdir):
                    gitdir = os.path.normpath(os.path.join(REPO_ROOT, gitdir))
                common_git = os.path.dirname(os.path.dirname(gitdir))
                if os.path.basename(common_git) == '.git':
                    cand = os.path.join(os.path.dirname(common_git), 'docs', 'inbox')
                    if os.path.isdir(cand):
                        return cand
        except OSError:
            pass
    return direct


def test_id_never_reused_across_processes():
    prev_dir = os.environ.get('HX_TICKETS_DIR')
    store = tempfile.mkdtemp(prefix='tickets-id-')
    os.environ['HX_TICKETS_DIR'] = store
    try:
        workers = 6
        per_worker = 20
        code = (
            'import sys; sys.path.insert(0, %r); import tickets\n'
            'for _ in range(%d): print(tickets.next_id())\n'
        ) % (HARNESS_DIR, per_worker)
        env = dict(os.environ, HX_TICKETS_DIR=store)
        procs = [
            subprocess.Popen(
                [sys.executable, '-c', code],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(workers)
        ]
        all_ids = []
        for proc in procs:
            out, err = proc.communicate(timeout=30)
            assert proc.returncode == 0, 'worker failed: %s' % err
            ids = [ln.strip() for ln in out.splitlines() if ln.strip()]
            assert len(ids) == per_worker, ids
            nums = [int(i.split('-', 1)[1]) for i in ids]
            assert nums == sorted(nums) and len(set(nums)) == per_worker, ids
            all_ids.extend(ids)

        total = workers * per_worker
        assert len(all_ids) == total
        assert len(set(all_ids)) == total, 'duplicate ids allocated'
        for tid in all_ids:
            assert re.fullmatch(r'T-\d{4}', tid), tid
        expected = {'T-%04d' % n for n in range(1, total + 1)}
        assert set(all_ids) == expected
    finally:
        _restore_env('HX_TICKETS_DIR', prev_dir)


def test_scrubber_redacts_known_secrets():
    prev_dir = os.environ.get('HX_TICKETS_DIR')
    prev_proj = os.environ.get('CLAUDE_PROJECT_DIR')
    store = tempfile.mkdtemp(prefix='tickets-scrub-')
    proj = tempfile.mkdtemp(prefix='tickets-proj-')
    os.environ['HX_TICKETS_DIR'] = store
    os.environ['CLAUDE_PROJECT_DIR'] = proj
    try:
        dotenv_val = '_'.join(['custom', 'dotenv', 'tok', '987654321'])
        with open(os.path.join(proj, '.env'), 'w', encoding='utf-8') as fh:
            fh.write('MY_APP_SECRET=' + dotenv_val + '\n')

        anth = '-'.join(['s' + 'k', 'a' + 'nt', 'api03', 'FakeAnthKey1234567890abcd'])
        openai_proj = '-'.join(['s' + 'k', 'p' + 'roj', 'FakeOpenAiProj1234567890'])
        openai_raw = '-'.join(['s' + 'k', 'FakeOpenAiRaw123456789012'])
        google = ''.join(['A', 'I', 'z', 'a', 'FakeGoogleKey12345678901234567890'])
        github = ''.join(['g', 'h', 'p', '_', 'FakeGitHubTok1234567890abcdef12345678'])
        slack = '-'.join(['x' + 'oxb', '1111111111', '2222222222', 'FakeSlackTok1234'])
        bearer_tok = '.'.join(['hdr' + 'PartOne', 'pay' + 'LoadTwo', 'sig' + 'PartThree'])
        bearer = ' '.join(['B' + 'earer', bearer_tok])
        pem_head = '-----' + 'BEGIN ' + 'RSA ' + 'PRIVATE ' + 'KEY' + '-----'
        pem_tail = '-----' + 'END ' + 'RSA ' + 'PRIVATE ' + 'KEY' + '-----'
        pem_body = 'FAKE' + 'BASE64' + 'BODY' + '1234567890'
        pem = '\n'.join([pem_head, pem_body, pem_tail])

        nested = {
            'list': [anth, (openai_proj, openai_raw, google)],
            'map': {
                'gh': github,
                'sl': slack,
                'auth': 'Authorization: ' + bearer,
                'pem': 'before\n' + pem + '\nafter',
                'dotenv': 'value=' + dotenv_val,
            },
            'plain': 'ordinary text 123',
            'count': 7,
        }

        out = tickets.scrub(nested)
        assert isinstance(out['list'][1], tuple), type(out['list'][1])
        assert out['list'][0] == '[REDACTED]', out['list'][0]
        assert out['list'][1] == ('[REDACTED]', '[REDACTED]', '[REDACTED]'), out['list'][1]
        assert out['map']['gh'] == '[REDACTED]', out['map']['gh']
        assert out['map']['sl'] == '[REDACTED]', out['map']['sl']
        assert out['map']['auth'] == 'Authorization: [REDACTED]', out['map']['auth']
        assert out['map']['pem'] == 'before\n[REDACTED]\nafter', out['map']['pem']
        assert out['map']['dotenv'] == 'value=[REDACTED]', out['map']['dotenv']
        assert out['plain'] == 'ordinary text 123'
        assert out['count'] == 7

        dumped = json.dumps(out)
        for leak in (anth, openai_proj, openai_raw, google, github, slack,
                     bearer_tok, pem_body, dotenv_val):
            assert leak not in dumped, 'leaked secret fragment'

        assert tickets.event('owner_message', data=nested) is True
        evs = tickets.read_events()
        assert len(evs) == 1
        ev_dump = json.dumps(evs[0])
        for leak in (anth, openai_proj, openai_raw, google, github, slack,
                     bearer_tok, pem_body, dotenv_val):
            assert leak not in ev_dump, 'leaked secret into events.jsonl'
    finally:
        _restore_env('HX_TICKETS_DIR', prev_dir)
        _restore_env('CLAUDE_PROJECT_DIR', prev_proj)


def test_failed_append_spools_and_drains_in_order():
    prev_dir = os.environ.get('HX_TICKETS_DIR')
    store = tempfile.mkdtemp(prefix='tickets-spool-')
    os.environ['HX_TICKETS_DIR'] = store
    try:
        events_path = os.path.join(store, 'events.jsonl')
        spool_dir = os.path.join(store, 'spool')
        # A directory at events.jsonl causes open(events_path, 'a') to fail reliably.
        os.mkdir(events_path)

        for seq in (1, 2, 3):
            ok = tickets.event('owner_message', data={'seq': seq})
            assert ok is False, 'expected False while events.jsonl is blocked'

        assert os.path.isdir(spool_dir)
        spooled = [n for n in os.listdir(spool_dir) if n.endswith('.json')]
        assert len(spooled) == 3, spooled

        os.rmdir(events_path)
        ok = tickets.event('owner_message', data={'seq': 4})
        assert ok is True, 'expected True after unblocking events.jsonl'

        remaining = [n for n in os.listdir(spool_dir) if n.endswith('.json')]
        assert remaining == [], remaining

        evs = tickets.read_events()
        assert len(evs) == 4, evs
        assert [e['data']['seq'] for e in evs] == [1, 2, 3, 4], evs
        req_keys = {'v', 'ts', 'ticket', 'session', 'project', 'type', 'data'}
        for e in evs:
            assert req_keys.issubset(e.keys()), e.keys()
    finally:
        _restore_env('HX_TICKETS_DIR', prev_dir)


def test_import_inbox_is_idempotent_and_keeps_legacy_id():
    prev_dir = os.environ.get('HX_TICKETS_DIR')
    store = tempfile.mkdtemp(prefix='tickets-import-')
    os.environ['HX_TICKETS_DIR'] = store
    try:
        real_inbox = _find_real_inbox()
        assert os.path.isdir(real_inbox), 'missing real docs/inbox at %s' % real_inbox
        src_names = sorted(
            n for n in os.listdir(real_inbox)
            if n.endswith('.md') and os.path.isfile(os.path.join(real_inbox, n))
        )
        assert len(src_names) > 0, 'no *.md files in %s' % real_inbox

        tmp_inbox = tempfile.mkdtemp(prefix='tickets-inbox-copy-')
        orig_parts = {}
        for name in src_names:
            dst = os.path.join(tmp_inbox, name)
            shutil.copy2(os.path.join(real_inbox, name), dst)
            with open(dst, 'rb') as fh:
                raw = fh.read()
            head, sep, body = raw.partition(b'\n\n')
            # the live inbox may already be imported: drop the added headers
            head_lines = [ln for ln in head.split(b'\n')
                          if not ln.startswith((b'id: ', b'kind:', b'links:'))]
            with open(dst, 'wb') as fh:
                fh.write(b'\n'.join(head_lines) + sep + body)
            orig_parts[name] = (head_lines, sep, body)

        imported = tickets.import_inbox(tmp_inbox)
        assert len(imported) == len(src_names), (len(imported), len(src_names))

        seen_ids = []
        for idx, name in enumerate(src_names, 1):
            expected_id = 'T-%04d' % idx
            rec = imported[idx - 1]
            assert rec['id'] == expected_id, (rec, expected_id)
            assert rec['legacy_id'] == name, (rec, name)
            seen_ids.append(rec['id'])

            with open(os.path.join(tmp_inbox, name), 'rb') as fh:
                after_raw = fh.read()
            after_head, after_sep, after_body = after_raw.partition(b'\n\n')
            after_lines = after_head.split(b'\n')
            orig_lines, orig_sep, orig_body = orig_parts[name]

            assert after_lines[:len(orig_lines)] == orig_lines, 'pre-existing header changed: %s' % name
            assert after_sep == orig_sep and after_body == orig_body, 'body changed: %s' % name
            added = after_lines[len(orig_lines):]
            assert ('id: ' + expected_id).encode('utf-8') in added, added
            assert any(ln.startswith(b'kind:') for ln in after_lines[1:]), after_lines
            assert any(ln.startswith(b'links:') for ln in after_lines[1:]), after_lines

            row = tickets.show_ticket(expected_id)
            assert row is not None, expected_id
            assert row['legacy_id'] == name, row
            ev_types = [ev['type'] for ev in row['timeline']]
            assert ev_types[0] == 'filed', ev_types
            if rec['status'] != 'open':
                assert 'closed' in ev_types, (name, rec['status'], ev_types)

        assert len(set(seen_ids)) == len(src_names)

        snap_bytes = {}
        for name in src_names:
            with open(os.path.join(tmp_inbox, name), 'rb') as fh:
                snap_bytes[name] = fh.read()
        ev_count_1 = len(tickets.read_events())

        imported_again = tickets.import_inbox(tmp_inbox)
        assert imported_again == [], imported_again
        assert len(tickets.read_events()) == ev_count_1
        for name in src_names:
            with open(os.path.join(tmp_inbox, name), 'rb') as fh:
                now_bytes = fh.read()
            assert now_bytes == snap_bytes[name], 'second import altered %s' % name
    finally:
        _restore_env('HX_TICKETS_DIR', prev_dir)


def test_event_never_raises_and_refuses_unknown_type():
    prev_dir = os.environ.get('HX_TICKETS_DIR')
    store = tempfile.mkdtemp(prefix='tickets-hostile-')
    os.environ['HX_TICKETS_DIR'] = store
    try:
        for bad_type in ('bogus', '', None, 123, ['list'], {'dict': 1}):
            assert tickets.event(bad_type, data={'x': 1}) is False

        assert not os.path.exists(os.path.join(store, 'events.jsonl'))
        assert not os.path.exists(os.path.join(store, 'spool'))

        class Boom:
            def __str__(self):
                raise RuntimeError('boom str')

            def __repr__(self):
                raise RuntimeError('boom repr')

        cyc_list = []
        cyc_list.append(cyc_list)
        cyc_dict = {}
        cyc_dict['self'] = cyc_dict

        hostile = {
            'boom': Boom(),
            'cyc_list': cyc_list,
            'cyc_dict': cyc_dict,
            'raw_bytes': b'\xff\xfe\x00bad',
            'a_set': {1, 2},
            'obj': object(),
            99: 'non-str-key',
        }
        res = tickets.event(
            'owner_message',
            ticket=Boom(),
            data=hostile,
            session=Boom(),
            project=Boom(),
        )
        assert isinstance(res, bool)
        evs = tickets.read_events()
        assert len(evs) == 1
        assert evs[0]['type'] == 'owner_message'

        # Unwritable store_dir must never raise.
        blocker = os.path.join(store, 'not_a_dir')
        with open(blocker, 'w', encoding='utf-8') as fh:
            fh.write('x')
        os.environ['HX_TICKETS_DIR'] = os.path.join(blocker, 'sub')
        assert tickets.event('owner_message', data={'k': 'v'}) is False
    finally:
        _restore_env('HX_TICKETS_DIR', prev_dir)


TESTS = [
    test_id_never_reused_across_processes,
    test_scrubber_redacts_known_secrets,
    test_failed_append_spools_and_drains_in_order,
    test_import_inbox_is_idempotent_and_keeps_legacy_id,
    test_event_never_raises_and_refuses_unknown_type,
]


if __name__ == '__main__':
    failed = 0
    for fn in TESTS:
        try:
            fn()
            print('PASS', fn.__name__)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print('FAIL', fn.__name__, type(exc).__name__, exc)
    print('%d/%d passed' % (len(TESTS) - failed, len(TESTS)))
    sys.exit(1 if failed else 0)
