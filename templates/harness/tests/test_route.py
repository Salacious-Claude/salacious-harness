#!/usr/bin/env python3
"""Tests for route.py (multi-model routing core). No network: a fake client stands in for every provider.
Run: python3 .claude/harness/tests/test_route.py   Spec: .claude/harness/ROUTING.md ("Done when")."""
import json
import os
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit
import time
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
# the machine-wide model pin file is never ~/.claude in a test: an empty temp dir, so MODELS == BUILTIN_MODELS
os.environ['HARNESS_MODEL_PINS_FILE'] = os.path.join(tempfile.mkdtemp(), 'harness-model-pins.json')
os.environ['HARNESS_QUOTA_DIR'] = tempfile.mkdtemp()
import route  # noqa: E402

A, O, G, F = 'anthropic', 'openai', 'gemini', 'gemini_free'


class Fake:
    """Scripted provider client. errors[provider] is a queue of error kinds raised before any reply."""

    def __init__(self):
        self.calls = []      # (agent, provider, model, effort) for calls that returned
        self.payloads = []
        self.errors = {}
        self.replies = {}    # agent -> text, or callable(payload, n) -> text
        self.judge = 'pass'

    def __call__(self, provider, model, effort, payload):
        queue = self.errors.get(provider)
        if queue:
            kind = queue.pop(0)
            raise route.ProviderError(*kind) if isinstance(kind, tuple) else route.ProviderError(kind)
        agent = payload['agent']
        self.calls.append((agent, provider, model, effort))
        self.payloads.append(payload)
        reply = self.replies.get(agent)
        if callable(reply):
            text = reply(payload, sum(1 for c in self.calls if c[0] == agent))
        elif reply is not None:
            text = reply
        elif agent == 'triage':
            text = json.dumps({'status': 'pass' if payload['exit_code'] == 0 else 'fail', 'frame': 'frame'})
        elif agent == 'judge':
            text = json.dumps({'verdict': self.judge, 'defects': [] if self.judge == 'pass' else [{'defect': 'defect', 'where': 'a.py:1', 'to_pass': 'fix it', 'quote': 'works as asked'}]})
        elif agent == 'worker':
            text = json.dumps({'slice_id': 's1', 'hypothesis': 'h', 'files_changed': [], 'notes': ''})
        elif agent == 'router':
            text = json.dumps({'lane': 'scoped', 'tag': 'edit', 'needs_plan': True, 'why': 'w'})
        else:
            text = 'ok'
        return {'text': text, 'tokens_in': 100, 'tokens_out': 50}

    def of(self, agent):
        return [c[1:] for c in self.calls if c[0] == agent]


def sl(tag='edit', files=('a.py',), sid='s1', deps=()):
    return {'id': sid, 'goal': 'g', 'tag': tag, 'files_owned': list(files), 'acceptance': ['works as asked'],
            'depends_on': list(deps)}


def engine(fake=None, shell_code=0, diff_files=None, now=None, **kw):
    fake = fake or Fake()
    health = route.Health(now=now or (lambda: 1_800_000_000.0), has_carbon=kw.pop('has_carbon', False))
    eng = route.Engine(fake, health=health, shell=lambda cmd: (shell_code, 'log'),
                       diff=diff_files or (lambda s: {'files': list(s['files_owned']), 'text': 'diff'}),
                       sleep=lambda s: None, **kw)
    return eng, fake



# RES-36 token fix 2 (owner 2026-11-30): the edit row starts on Neon. The tests marked @sonnet_first check the
# mechanics of a Claude-first edit row (Sonnet-once ban, Claude cap, estimate_over_cap, codex_first, picks) on the
# row as it was before 1.0.247, so those rules stay covered for any Claude-first row.
SONNET_EDIT_ROW = [('sonnet', 'high'), ('opus', 'high'), ('sol', 'high')]


def sonnet_first(fn):
    import functools

    @functools.wraps(fn)
    def run(*a, **kw):
        with patch.dict(route.WORKER_TABLE, {'edit': SONNET_EDIT_ROW}):
            return fn(*a, **kw)
    return run


def exhaust(eng, *providers):
    for p in providers:
        eng.health.mark(p)


# ---- the "Done when" list ----

def test_report_splits_fresh_input_cache_reads_and_output_per_provider():
    class Cached(Fake):
        def __call__(self, provider, model, effort, payload):
            out = Fake.__call__(self, provider, model, effort, payload)
            return dict(out, tokens_in=1000, tokens_cached=900, tokens_out=50)
    eng, fake = engine(Cached())
    eng.call_agent('conductor', {'task': 'one-slice contract'})
    eng.call_agent('conductor', {'task': 'one-slice contract'})
    rep = eng.report()
    assert rep['tokens_by_provider'] == {A: 2100}, rep['tokens_by_provider']     # the total is unchanged
    assert rep['tokens_split'] == {A: {'fresh': 200, 'cached': 1800, 'out': 100}}, rep['tokens_split']
    assert rep['calls'][0]['fresh'] == 100 and rep['calls'][0]['cached'] == 900 and rep['calls'][0]['out'] == 50


def test_a_client_without_a_cache_count_reports_all_input_as_fresh():
    eng, fake = engine()
    eng.call_agent('conductor', {'task': 'one-slice contract'})
    assert eng.report()['tokens_split'] == {A: {'fresh': 100, 'cached': 0, 'out': 50}}


def test_trivial_request_never_calls_fable():
    eng, fake = engine()
    fake.replies['router'] = json.dumps({'lane': 'trivial', 'tag': 'edit', 'needs_plan': False, 'why': 'w'})
    decision, plan = eng.start('fix typo', 'fingerprint')
    assert decision['lane'] == 'trivial' and plan is None
    eng.call_agent('conductor', {'task': 'one-slice contract'})
    assert not [c for c in fake.calls if 'fable' in c[2]], fake.calls
    assert fake.of('conductor') == [(A, 'claude-opus-5-5', 'medium')]


def test_worker_gets_one_notes_file_per_slice_kept_across_attempts_and_turns_are_recorded():
    # owner 2026-11-29: a per-run, per-slice notes file outside the diff; num_turns kept per call
    eng, fake = engine(shell_code=1)
    eng.notes_dir = os.path.join(tempfile.mkdtemp(), 'cache')
    orig = fake
    def client(provider, model_id, effort, payload):
        out = orig(provider, model_id, effort, payload)
        return dict(out, turns=7) if payload.get('agent') == 'worker' else out
    eng.client = client
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    notes = [p.get('notes_file') for p in fake.payloads if p.get('agent') == 'worker']
    assert len(notes) >= 2 and len(set(notes)) == 1, notes
    assert notes[0] == os.path.join(eng.notes_dir, 's1', 'notes.md') and os.path.isfile(notes[0])
    assert all(c.get('turns') == 7 for c in eng.report()['calls'] if c['agent'] == 'worker')
    assert eng.notes_file('../x') == os.path.join(eng.notes_dir, '.._x', 'notes.md')
    eng2, fake2 = engine()
    eng2.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert not any('notes_file' in p for p in fake2.payloads)         # no notes_dir: no notes file


def test_scoped_edit_starts_on_opus_medium_then_neon_then_sol_and_no_sonnet_writer():
    # owner 2026-11-30 (RES-36): Opus 5.5 medium first for trivial and scoped edits; Sonnet is no writer anywhere
    eng, fake = engine()
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert fake.of('worker') == [(A, 'claude-opus-5-5', 'medium')], fake.of('worker')
    assert fake.of('judge')[0][0] != A and res['status'] == 'done' and res['attempts'] == 1 and 'large_task' not in res
    assert [(c['model'], c['effort']) for c in (route.table_cell('edit', a) for a in (1, 2, 3))] == \
        [('opus', 'medium'), ('neon', 'high'), ('sol', 'high')]
    for lane in ('trivial', 'scoped'):
        assert route.row_for('edit', lane) == 'edit' and route.row_for(None, lane) == 'edit'
    assert route.row_for('edit', 'hard') == 'refactor' and route.row_for('ui', 'scoped') == 'ui'
    assert all(c[0] != 'sonnet' for cells in route.WORKER_TABLE.values() for c in cells)
    assert 'sonnet' not in route.pick_options()['worker']['models']
    assert [c[0] for c in route.WORKER_TABLE['edit']].count('opus') == 1


def _opus_items(n_files=1):
    return dict(sl('edit', files=['f%d.py' % i for i in range(n_files)]))


def _sized(lines=None, goal='g', files=('a.py',)):
    item = dict(sl('edit', files=list(files)), goal=goal)
    if lines is not None:
        item['expected_diff_lines'] = lines
    return item


SON, OPUS = route.MODELS['sonnet'][1], route.MODELS['opus'][1]


def test_estimate_diff_lines_small_large_unknown_and_sketch():
    small = route.estimate_diff_lines(_sized(goal='In docs/x.md line 4, replace the word foo with bar.',
                                             files=('docs/x.md',)))
    assert small['confidence'] == 'medium' and small['lines'] < route.SONNET_MAX_LINES
    assert route.size_tier(small) == 'small' and 'small_word:replace' in small['basis']
    big = route.estimate_diff_lines(_sized(goal='Implement the new module. ' + 'Each step is spelled out. ' * 200,
                                           files=('a.py', 'b.py', 'tests/test_a.py')))
    assert big['confidence'] == 'medium' and big['lines'] > route.OPUS_HIGH_MIN_LINES and route.size_tier(big) == 'large'
    for item in (_sized(goal=''), dict(_sized(), files_owned=[])):
        unk = route.estimate_diff_lines(item)
        assert unk['confidence'] == 'unknown' and unk['lines'] is None and route.size_tier(unk) == 'mid'
    low = route.estimate_diff_lines(_sized())                 # a tiny goal with no small-edit word: low, not Sonnet
    assert low['confidence'] == 'low' and low['lines'] < 30 and route.size_tier(low) == 'mid'
    new = route.estimate_diff_lines(_sized(goal='Replace line 3 of the new file.'), {'new_files': 1})
    assert new['confidence'] == 'low' and route.size_tier(new) == 'mid'
    sk = route.estimate_diff_lines(_sized(12, goal='Implement it all. ' * 300))   # the larger of sketch and heuristic
    assert sk['confidence'] == 'high' and sk['lines'] > 100 and 'plan:expected_diff_lines=12' in sk['basis']
    assert route.estimate_diff_lines(_sized(12))['lines'] == 12
    pr = route.estimate_diff_lines(_sized(), {'prior_lines': [40, None, 7]})
    assert pr == route.estimate_diff_lines(_sized(), {'prior_lines': [40, None, 7]})          # deterministic
    assert pr['lines'] == 40 and pr['confidence'] == 'high' and route.size_tier(pr) == 'mid'
    assert route.count_diff_lines('--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n c\n') == 2


def test_size_tiers_at_the_boundaries_pick_the_first_writer():
    # 29 -> Sonnet high, 30 -> Opus medium, 100 -> Opus medium, 101 -> Opus high
    for lines, want in ((29, (SON, 'high')), (30, (OPUS, 'medium')), (100, (OPUS, 'medium')), (101, (OPUS, 'high')),
                        (None, (OPUS, 'medium'))):
        eng, fake = engine()
        res = eng.run_slice(_sized(lines), 'scoped', test_cmd='t')
        assert res['status'] == 'done' and fake.of('worker') == [(A, ) + want], (lines, fake.of('worker'))
        assert res['routed_model'] == want[0].split('-')[1] and res['routed_effort'] == want[1], res


def test_each_tier_goes_to_neon_after_its_first_failure_and_never_back():
    for lines, lead in ((10, SON), (50, OPUS), (500, OPUS)):
        eng, fake = engine(shell_code=1, sonnet_state=_state())
        eng.run_slice(_sized(lines), 'scoped', test_cmd='t')
        models = [c[1] for c in fake.of('worker')]
        assert models[0] == lead and models[1] == 'gemini-4-neon', (lines, models)
        assert models.count(SON) + models.count(OPUS) == 1, (lines, models)     # no second Claude writer at any effort
    eng, fake = engine()                                         # a judge rejection of Sonnet: Neon gets the reasons
    fake.replies['judge'] = _fail_judge()
    eng.run_slice(_sized(10), 'scoped', test_cmd='t')
    assert [c[1] for c in fake.of('worker')][:2] == [SON, 'gemini-4-neon']
    assert [p for p in fake.payloads if p['agent'] == 'worker'][1]['previous']['rejection']['defects']


def test_a_small_slice_sonnet_failed_in_an_earlier_run_starts_on_neon():
    path = _state()
    eng, fake = engine(shell_code=1, sonnet_state=path)
    eng.run_slice(_sized(10), 'scoped', test_cmd='t')
    eng, fake = engine(sonnet_state=path)
    res = eng.run_slice(_sized(10), 'scoped', test_cmd='t')
    assert [c[1] for c in fake.of('worker')] == ['gemini-4-neon'] and res['status'] == 'done', fake.of('worker')


def test_size_estimate_and_actual_lines_are_logged():
    seen = []
    text = '--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n-x\n+y\n+z\n'
    eng, fake = engine(on_attempt=seen.append, diff_files=lambda s: {'files': ['a.py'], 'text': text})
    res = eng.run_slice(_sized(10), 'scoped', test_cmd='t')
    for key in ('estimate_lines', 'estimate_confidence', 'estimate_basis', 'size_tier', 'routed_row', 'routed_model'):
        assert key in res, key
    assert res['estimate_lines'] == 10 and res['size_tier'] == 'small' and res['routed_row'] == 'edit'
    assert res['attempt_lines'] == [{'attempt': 1, 'model': 'sonnet', 'actual_lines': 3}] and res['actual_lines'] == 3
    assert seen[0]['estimate_lines'] == 10 and seen[0]['actual_lines'] == 3 and seen[0]['size_tier'] == 'small'
    eng, fake = engine()
    res = eng.run_slice(sl('ui'), 'scoped', test_cmd='t')       # every row logs the estimate; only edit routes on it
    assert res['size_tier'] == 'mid' and 'routed_model' not in res and res['routed_row'] == 'ui'


def test_estimate_accuracy_on_a_fixture_and_old_reports():
    def s(sid, est, conf, actual, model='sonnet'):
        return {'slice_id': sid, 'estimate_lines': est, 'estimate_confidence': conf,
                'attempt_lines': [{'attempt': 1, 'model': model, 'actual_lines': actual}]}
    reps = [{'run': 'r1', 'slices': [s('a', 10, 'medium', 8), s('b', 20, 'medium', 60), s('c', 50, 'low', 12, 'opus'),
                                     s('d', 200, 'medium', 150, 'opus')]},
            {'run': 'old', 'slices': [{'slice_id': 'x', 'status': 'done', 'attempts': 1}]}, {'run': 'bad'}, 'junk']
    acc = route.estimate_accuracy(reps)
    assert acc['n'] == 4 and acc['skipped'] == 1
    assert acc['precision'] == (1, 2) and acc['recall'] == (1, 2)       # c (12 lines) sat in the mid tier: missed
    assert acc['mae'] == round((2 + 40 + 38 + 50) / 4, 1) and acc['within_2x'] == (2, 4)
    assert acc['confusion'] == {'small->small': 1, 'small->mid': 1, 'mid->small': 1, 'large->large': 1}
    assert acc['bias_mean'] == round((2 - 40 + 38 + 50) / 4, 1) and acc['over'] == 3 and acc['under'] == 1
    text = route.accuracy_text(acc)
    assert 'precision 1/2 (50%)' in text and 'skipped, no estimate or no first diff: 1' in text
    assert route.estimate_accuracy([])['mae'] is None and 'precision 0/0' in route.accuracy_text(route.estimate_accuracy([]))


def test_opus_failure_goes_to_neon_with_the_rejection_and_never_back_to_opus():
    eng, fake = engine()
    fake.replies['judge'] = _fail_judge()
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert [c[1] for c in fake.of('worker')] == ['claude-opus-5-5', 'gemini-4-neon', 'gpt-6.2-sol'], fake.of('worker')
    second = [p for p in fake.payloads if p['agent'] == 'worker'][1]
    assert second['previous']['rejection']['defects'][0]['where'] == 'a.py:3' and second['rejection_rule']
    assert 'stop' not in res and res['attempts'] == 3 and res['judge_rejects'] == 3


def test_opus_failure_with_the_gate_closed_holds_for_the_fallback_click():
    # owner 2026-11-30 (1.0.248 check item 7): Opus to Neon is a fallback: the gate closed holds it, nothing runs on Neon
    eng, fake = engine(shell_code=1, fallback_ok=lambda: False)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert [c[1] for c in fake.of('worker')] == ['claude-opus-5-5'], fake.of('worker')
    assert res['status'] == 'needs_fallback_approval', res
    assert res['fallback'] == {'agent': 'worker', 'from': 'opus', 'to': 'neon', 'effort': 'high',
                               'reason': 'opus_once', 'detail': 'Opus failed this slice in this run'}, res
    assert not [s for s in eng.ledger.subs if s.get('reason') == 'opus_once'], eng.ledger.subs


def test_opus_failure_with_the_fallback_approved_goes_to_neon_and_logs_the_approval():
    eng, fake = engine(shell_code=1, fallback_ok=lambda: True)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    models = [c[1] for c in fake.of('worker')]
    assert models[0] == 'claude-opus-5-5' and models.count('claude-opus-5-5') == 1, models
    assert models[1] == 'gemini-4-neon' and res['status'] != 'needs_fallback_approval', res
    subs = [s for s in eng.ledger.subs if s.get('reason') == 'opus_once']
    assert len(subs) == 1 and subs[0]['from'] == 'opus' and subs[0]['to'] == 'neon', eng.ledger.subs
    assert subs[0]['note'] == 'owner rule 2026-11-30, Fallback approved by the owner', subs
    assert 'no Fallback prompt' not in json.dumps(eng.ledger.subs)


def test_a_slice_opus_failed_in_an_earlier_run_holds_for_the_fallback_click_then_runs_neon():
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    eng, fake = engine(tried_state=path, fallback_ok=lambda: True)
    fake.replies['judge'] = _fail_judge()
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    eng2, fake2 = engine(tried_state=path, fallback_ok=lambda: False)
    eng2.run_id = 'run-2'
    res = eng2.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert fake2.of('worker') == [] and res['status'] == 'needs_fallback_approval', res
    assert res['fallback']['reason'] == 'opus_once' and res['fallback']['to'] == 'neon', res
    assert res['fallback']['detail'] == 'Opus failed this slice in an earlier run', res
    eng3, fake3 = engine(tried_state=path, fallback_ok=lambda: True)     # the owner clicked Approve
    eng3.run_id = 'run-3'
    eng3.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert [c[1] for c in fake3.of('worker')][0] == 'gemini-4-neon', fake3.of('worker')
    sub = [s for s in eng3.ledger.subs if s.get('reason') == 'opus_once']
    assert sub and sub[0]['note'] == 'owner rule 2026-11-30, Fallback approved by the owner', eng3.ledger.subs


def test_a_gate_refusal_by_older_gate_code_is_not_an_opus_failure_for_opus_once():
    # 20261215-051259: a false missing_test refusal (fixed in 1.0.397) held the rerun for a Fallback
    for code, held in ((None, False), ('0ldc0de', False), (route.gate_code_hash(), True)):
        path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
        row = {'run': 'run-1', 'attempt': 1, 'writer': 'opus', 'judge': 'gate', 'reason': 'missing test: test_x'}
        if code:
            row['gate_code'] = code
        route.tried_record(path, sl('edit'), row)
        eng, fake = engine(tried_state=path, fallback_ok=lambda: False)
        eng.run_id = 'run-2'
        res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
        if held:
            assert res['status'] == 'needs_fallback_approval' and fake.of('worker') == [], res
        else:
            assert fake.of('worker')[0][1] == 'claude-opus-5-5', (code, fake.of('worker'))


def test_an_empty_diff_row_by_older_code_is_not_an_opus_failure_for_opus_once():
    # 20261223-142344: a false no-change row on an already-done slice held the rerun after the 1.0.479 fix
    for code, held in ((None, False), ('0ldc0de', False), (route.gate_code_hash(), True)):
        path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
        row = {'run': 'run-1', 'attempt': 1, 'writer': 'opus', 'judge': None, 'reason': route.NO_CHANGE}
        if code:
            row['gate_code'] = code
        route.tried_record(path, sl('edit'), row)
        eng, fake = engine(tried_state=path, fallback_ok=lambda: False)
        eng.run_id = 'run-2'
        res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
        if held:
            assert res['status'] == 'needs_fallback_approval' and fake.of('worker') == [], res
        else:
            assert fake.of('worker')[0][1] == 'claude-opus-5-5', (code, fake.of('worker'))


def test_an_older_test_fail_row_from_a_red_baseline_run_is_not_an_opus_failure_for_opus_once():
    # 20261215-054417: a pre-1.0.400 test-fail row of a run whose test was red the same way at baseline
    red = 'Traceback:\n  File "/x/t.py", line 4\nAssertionError: per-mesh tris differ\nFAILED (failures=1)'
    for after, goal, held in ((red.replace('/x', '/wt/y'), None, False), (red + '\nTypeError: new', None, True),
                              (red, 'make per-mesh tris differ pass', True), (None, None, True)):
        state = tempfile.mkdtemp()
        rd = os.path.join(state, 'runs', 'run-1')
        os.makedirs(rd)
        open(os.path.join(rd, 'run-1-s1-1.test-0.log'), 'w').write(red)
        if after is not None:
            open(os.path.join(rd, 'run-1-s1-2.test-3.log'), 'w').write(after)
        item = dict(sl('edit'), goal=goal) if goal else sl('edit')
        path = os.path.join(state, 'tried.jsonl')
        route.tried_record(path, item, {'run': 'run-1', 'attempt': 1, 'writer': 'opus', 'judge': 'test',
                                        'reason': 'tests fail: exit 1', 'diff': os.path.join(rd, 'run-1-s1-2.diff')})
        eng, fake = engine(tried_state=path, fallback_ok=lambda: False)
        eng.run_id = 'run-2'
        res = eng.run_slice(item, 'scoped', test_cmd='t')
        if held:
            assert res['status'] == 'needs_fallback_approval' and fake.of('worker') == [], (after, goal, res)
        else:
            assert fake.of('worker')[0][1] == 'claude-opus-5-5', fake.of('worker')


def test_a_missing_test_refusal_records_the_gate_code():
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    eng, fake = engine(tried_state=path, self_check=True,
                       diff_files=lambda s: {'files': ['a.py'], 'text': '+++ b/a.py\n+x = 1\n'})
    fake.replies['self_check'] = json.dumps({'ok': True, 'unmet': []})
    eng.shell = lambda cmd: (1, '') if 'git ' in cmd else (0, 'ok')
    item = dict(sl('edit'), acceptance=['test_never_written passes'])
    eng.run_slice(item, 'scoped', test_cmd='t')
    assert [r for r in eng.refusals if r['kind'] == 'missing_test'], eng.refusals
    rows = [json.loads(line) for line in open(path) if line.strip()]
    gates = [r for r in rows if r.get('judge') == 'gate']
    assert gates and all(r.get('gate_code') == route.gate_code_hash() for r in gates), rows


def test_opus_once_with_every_other_worker_off_fails_plainly_with_no_fallback_ask():
    # bug 2026-12-10 (SalaciousHarness run 20261210-161600-2704396): Gemini and Codex off, the hold offered a Fallback
    # to Opus; the owner approved and the rerun dropped Opus (opus_once): 'no worker model left: worker: sol off'
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    route.tried_record(path, sl('edit'), {'run': 'run-1', 'attempt': 1, 'writer': 'opus', 'reason': 'review fail: a.py:3'})
    for ok in (False, True):
        eng, fake = engine(tried_state=path, fallback_ok=lambda ok=ok: ok, off={'gemini', 'openai'})
        eng.run_id = 'run-2'
        res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
        assert fake.of('worker') == [] and res['status'] == 'failed', res
        assert 'fallback' not in res and res['action'] == 'split_or_replan', res
        msg = res['defects'][-1]
        assert msg.startswith('no worker model left: Opus failed this slice in an earlier run'), msg
        assert 'gemini, openai' in msg and 'to pass:' in msg, msg


def test_opus_once_holds_when_the_brief_was_rewritten_but_owns_the_same_files():
    # bug 20261202-065503: Opus failed s3 (judge_fail), the hold said Opus never writes it again; the conductor
    # rewrote the brief (new goal text and first line, same files_owned) and the rerun ran Opus again
    d = tempfile.mkdtemp()
    path, sstate = os.path.join(d, 'tried.jsonl'), os.path.join(d, 'sonnet_failed.json')
    old = dict(sl('edit', files=('pkg/b.py', 'pkg/a.py')), goal='Create pkg.\nold wording')
    route.tried_record(path, old, {'run': 'run-1', 'attempt': 1, 'writer': 'opus', 'reason': 'review fail: a.py:3'})
    route.sonnet_record(sstate, old, 'run-1')
    new = dict(sl('edit', files=('pkg/a.py', './pkg/b.py')), goal='Build the package pkg.\nnew wording')
    assert route.sonnet_keys(new)[1] != route.sonnet_keys(old)[1]
    assert [r['writer'] for r in route.tried_load(path, new)] == ['opus']
    assert route.sonnet_failed_before(sstate, new)
    other = dict(sl('edit', files=('pkg/a.py',)), goal='Something else')       # a subset is another slice
    assert route.tried_load(path, other) == [] and not route.sonnet_failed_before(sstate, other)
    eng, fake = engine(tried_state=path, sonnet_state=sstate, fallback_ok=lambda: False)
    eng.run_id = 'run-2'
    res = eng.run_slice(new, 'scoped', test_cmd='t')
    assert fake.of('worker') == [] and res['status'] == 'needs_fallback_approval', res
    assert res['fallback']['reason'] == 'opus_once', res
    eng2, fake2 = engine(tried_state=path, sonnet_state=sstate, fallback_ok=lambda: True)   # owner approved
    eng2.run_id = 'run-3'
    eng2.run_slice(new, 'scoped', test_cmd='t')
    assert 'claude-opus-5-5' not in [c[1] for c in fake2.of('worker')], fake2.of('worker')


def test_a_run_that_stopped_on_brief_defect_does_not_count_toward_opus_once():
    # bug 20261202-062559: Opus made no change on an impossible brief, sol's judge called it brief_defect; the
    # rerun with the fixed brief was held for a Fallback click (opus_once). The brief's run no longer counts.
    d = tempfile.mkdtemp()
    path, sstate = os.path.join(d, 'tried.jsonl'), os.path.join(d, 'sonnet_failed.json')
    item = sl('edit')
    route.tried_record(path, item, {'run': 'run-1', 'attempt': 1, 'writer': 'opus', 'reason': route.NO_CHANGE})
    route.tried_record(path, item, {'run': 'run-1', 'attempt': 2, 'writer': 'sol', 'reason': 'review fail: brief'})
    route.sonnet_record(sstate, item, 'run-1')
    route.tried_record(path, item, {'run': 'run-1', 'attempt': 2, 'writer': None, 'reason': 'brief_defect',
                                    'brief_defect': True})
    route.sonnet_forget(sstate, 'run-1')
    assert not route.sonnet_failed_before(sstate, item)
    rows = route.tried_load(path, item)
    assert len(rows) == 2 and all(r.get('brief_defect') for r in rows), rows
    eng, fake = engine(tried_state=path, sonnet_state=sstate, fallback_ok=lambda: False)
    eng.run_id = 'run-2'
    res = eng.run_slice(item, 'scoped', test_cmd='t')
    assert res['status'] != 'needs_fallback_approval', res
    assert [c[1] for c in fake.of('worker')][0] == 'claude-opus-5-5', fake.of('worker')


def test_a_brief_defect_stop_writes_the_marker_row():
    d = tempfile.mkdtemp()
    path = os.path.join(d, 'tried.jsonl')
    eng, fake = engine(tried_state=path, sonnet_state=os.path.join(d, 's.json'))
    fake.replies['judge'] = _fail_judge()
    eng.fault = lambda *a, **k: ('brief', 'judge: names a missing function')
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'brief_defect', res
    rows = [json.loads(l) for l in open(path)]
    assert rows[-1].get('brief_defect') is True and rows[-1]['writer'] is None, rows
    assert all(r.get('brief_defect') for r in route.tried_load(path, sl('edit'))), path


def test_opus_is_not_a_stand_in_after_it_failed_and_neon_is_down():
    eng, fake = engine(shell_code=1)
    eng.health.models_down = {'neon'}
    eng.health.models_marked = {'neon': 1_800_000_000.0}
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    models = [c[1] for c in fake.of('worker')]
    assert models.count('claude-opus-5-5') == 1, models


def test_a_slice_opus_failed_in_an_earlier_run_starts_on_neon():
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    eng, fake = engine(tried_state=path)
    fake.replies['judge'] = _fail_judge()
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    eng2, fake2 = engine(tried_state=path)
    eng2.run_id = 'run-2'
    res = eng2.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert [c[1] for c in fake2.of('worker')][0] == 'gemini-4-neon', fake2.of('worker')
    assert 'claude-opus-5-5' not in [c[1] for c in fake2.of('worker')], fake2.of('worker')
    w = [p for p in fake2.payloads if p['agent'] == 'worker'][0]
    # run 1 walked opus, neon, sol (fix 3 handoff); the newest tried entry carries the rejection
    assert [t['writer'] for t in w['tried']] == ['sol', 'neon', 'opus'], w['tried']
    assert w['tried'][0]['rejection']['defects'][0]['where'] == 'a.py:3', w['tried']
    assert any(sb.get('reason') == 'opus_once' for sb in eng2.ledger.subs)
    eng3, fake3 = engine(tried_state=path)       # Neon, then Sol, and no third attempt
    eng3.run_id = 'run-3'
    fake3.replies['judge'] = _fail_judge()
    res = eng3.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert [c[1] for c in fake3.of('worker')] == ['gemini-4-neon', 'gpt-6.2-sol'] and res['attempts'] == 2, res


def test_ui_work_starts_on_neon():
    eng, fake = engine()
    eng.run_slice(sl('ui'), 'scoped', test_cmd='t')
    assert fake.of('worker')[0] == (G, 'gemini-4-neon', 'high')


def test_search_under_80_clear_lines_makes_no_model_call():
    eng, fake = engine()
    out = eng.scout_search('where is x', [{'path': 'a.py', 'text': 'x = 1\n' * 10}], direct=True)
    assert fake.calls == [] and out['model'] is None and out['excerpts']


def test_model_search_hits_free_bucket_first_and_never_neon():
    eng, fake = engine()
    eng.scout_search('q', [{'path': 'a.py', 'text': 'x\n' * 200}], direct=False)
    assert fake.of('scout_search') == [(F, 'gemini-3.5-flash-lite', 'low')]
    eng2, fake2 = engine()
    exhaust(eng2, F, A, O)
    eng2.scout_search('q', [{'path': 'a.py', 'text': 'x\n' * 200}], direct=False)
    assert fake2.of('scout_search') == [(G, 'gemini-4-hydrogen', 'low')]


def test_secret_looking_path_never_hits_free_bucket():
    for path in ('.env', 'conf/api_key.txt', 'certs/server.pem', 'auth/token_store.py', 'x/credentials.json',
                 'my_secret.cfg'):
        eng, fake = engine()
        eng.scout_search('q', [{'path': path, 'text': 'x\n' * 200}], direct=False)
        assert fake.of('scout_search') == [(A, 'claude-haiku-5-5', 'low')], path
    eng, fake = engine(private=['docs/design/*'])
    eng.scout_search('q', [{'path': 'docs/design/gdd/GDD.md', 'text': 'x\n' * 200}], direct=False)
    assert fake.of('scout_search')[0][0] == A
    assert not route.is_secret_path('game/keyboard_input.gd') and not route.is_secret_path('src/monkey.py')


def test_exhausting_free_bucket_does_not_exhaust_paid_gemini():
    eng, fake = engine()
    fake.errors[F] = ['quota']
    eng.scout_search('q', [{'path': 'a.py', 'text': 'x\n' * 200}], direct=False)
    assert not eng.health.up(F) and eng.health.up(G)
    assert fake.of('scout_search') == [(A, 'claude-haiku-5-5', 'low')]


def test_web_read_uses_flash_lite_first():
    eng, fake = engine()
    out = eng.web_read('what is x', 'https://example.com/x', 'x is a thing\n' * 50)
    assert fake.of('web_read') == [(F, 'gemini-3.5-flash-lite', 'low')], fake.calls
    assert out == {'model': 'flash_lite', 'text': 'ok'}, out


def test_web_read_falls_back_to_haiku_only():
    eng, fake = engine()
    exhaust(eng, F)
    out = eng.web_read('what is x', 'https://example.com/x', 'x is a thing\n' * 50, truncated=True)
    assert fake.of('web_read') == [(A, 'claude-haiku-5-5', 'low')], fake.calls
    assert out['model'] == 'haiku', out
    assert len(route.AGENTS['web_read']['chain']) == 2


def test_web_read_secret_question_skips_free_lane():
    question = 'rotate key AKIAABCDEFGHIJKLMNOP now'
    assert route.has_secret_text(question)
    eng, fake = engine()
    out = eng.web_read(question, 'https://example.com/x', 'page text\n' * 50)
    assert fake.of('web_read') == [(A, 'claude-haiku-5-5', 'low')], fake.calls
    assert not [c for c in fake.calls if c[1] == F], fake.calls
    assert out['model'] == 'haiku', out


def test_web_read_page_text_is_not_secret_scanned():
    page = 'example config: AKIAABCDEFGHIJKLMNOP\n' * 20
    assert route.has_secret_text(page)
    eng, fake = engine()
    out = eng.web_read('what is x', 'https://example.com/x', page)
    assert fake.of('web_read') == [(F, 'gemini-3.5-flash-lite', 'low')], fake.calls
    assert out['model'] == 'flash_lite', out


@sonnet_first
def test_quota_error_walks_other_labs_without_using_an_attempt():
    eng, fake = engine()
    fake.errors[A] = ['quota']
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert fake.of('worker') == [(O, 'gpt-6.2-sol', 'high')]
    assert res['status'] == 'done' and res['attempts'] == 1
    subs = eng.ledger.subs
    assert subs and subs[0]['from'] == 'sonnet' and subs[0]['to'] == 'sol' and subs[0]['reason'] == 'quota'
    assert 'instruction' not in [p for p in fake.payloads if p['agent'] == 'worker'][0]


def test_every_paid_agent_chain_covers_every_paid_lab():
    health = route.Health()
    for agent in route.AGENTS:
        labs = {c['provider'] for c in route.agent_candidates(agent, health)}
        assert set(route.PAID) <= labs, (agent, labs)
    for row in route.WORKER_TABLE:
        for attempt in (1, 2, 3):
            labs = {c['provider'] for c in route.worker_candidates(row, 'scoped', attempt, health)}
            assert set(route.PAID) == labs, (row, attempt)


def test_quality_retry_after_first_failure_switches_lab():
    eng, fake = engine()
    fake.judge = 'fail'
    res = eng.run_slice(sl('refactor'), 'hard', test_cmd='t')
    assert fake.of('worker') == [(G, 'gemini-4-neon', 'high'), (O, 'gpt-6.2-sol', 'high'),
                                 (A, 'claude-fable-5-2', 'medium')]
    assert res['status'] == 'failed' and res['action'] == 'split_or_replan' and res['attempts'] == 3
    for row, cells in route.WORKER_TABLE.items():
        if ':off_' in row:    # a provider-off row repeats its last on cell to keep 3 attempts (20261202-030907)
            continue
        for one, two in zip(cells, cells[1:]):
            if one[0] == two[0]:
                assert row == 'long_job', row


def test_judge_and_retry_worker_get_the_diff_by_path_not_inline():
    """Owner 2026-11-29 (token efficiency): a saved diff goes to the judge and the retry worker by path and sha1."""
    n = []

    def diff(s):
        n.append(1)
        return {'files': ['a.py'], 'text': 'BIGDIFF%d' % len(n), 'path': '/runs/r/r-s1-%d.diff' % len(n),
                'sha1': 'ab%d' % len(n)}
    eng, fake = engine(diff_files=diff)
    fake.replies['judge'] = lambda p, k: json.dumps({'verdict': 'fail' if k == 1 else 'pass',
                                                     'defects': [{'defect': 'x', 'where': 'a.py:1', 'to_pass': 'fix it', 'quote': 'works as asked'}] if k == 1 else []})
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['attempts'] == 2
    judges = [p for p in fake.payloads if p['agent'] == 'judge']
    assert all('diff' not in p and p['diff_file']['path'].endswith('.diff') for p in judges)
    assert judges[0]['diff_file'] == {'path': '/runs/r/r-s1-1.diff', 'sha1': 'ab1', 'files': ['a.py'], 'bytes': 8}
    workers = [p for p in fake.payloads if p['agent'] == 'worker']
    assert workers[1]['previous']['diff_file']['path'] == '/runs/r/r-s1-1.diff'
    assert 'BIGDIFF' not in json.dumps(workers) and 'BIGDIFF' not in json.dumps(judges)


def test_judge_without_a_saved_diff_keeps_the_inline_diff():
    eng, fake = engine()
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    judge = [p for p in fake.payloads if p['agent'] == 'judge'][0]
    assert judge['diff'] == 'diff' and 'diff_file' not in judge


def test_two_workers_never_share_a_file():
    plan = {'invariants': [], 'non_goals': [], 'slices': [sl(sid='s1', files=['a.py']), sl(sid='s2', files=['a.py'])]}
    assert any('share' in e for e in route.validate_plan(plan))
    plan = {'slices': [sl(sid='s%d' % i, files=['f%d.py' % i]) for i in range(1, 7)] + [sl(sid='s7', files=['z.py'],
                                                                                           deps=['s1'])]}
    ready = route.ready_slices(plan, done=set(), running=[])
    assert [s['id'] for s in ready] == ['s1', 's2', 's3', 's4']
    ready = route.ready_slices(plan, done={'s1'}, running=[plan['slices'][1], plan['slices'][2]])
    assert [s['id'] for s in ready] == ['s4', 's5']
    busy = {'id': 'x', 'files_owned': ['f4.py'], 'depends_on': []}
    assert 's4' not in [s['id'] for s in route.ready_slices(plan, done=set(), running=[busy])]


@sonnet_first
def test_write_outside_files_owned_fails_the_attempt():
    seen = []

    def diff(s):
        seen.append(1)
        return {'files': ['a.py', 'other.py'] if len(seen) == 1 else ['a.py'], 'text': 'diff'}
    eng, fake = engine(diff_files=diff)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['attempts'] == 2 and res['status'] == 'done'
    assert fake.of('worker') == [(A, 'claude-sonnet-5-5', 'high'), (A, 'claude-opus-5-5', 'high')]   # owner 2026-11-29
    second = [p for p in fake.payloads if p['agent'] == 'worker'][1]
    assert 'other.py' in ' '.join(second['previous']['defects'])
    assert second['instruction'] == route.HYPOTHESIS


def test_fable_over_cap_starts_at_fallback_one():
    eng, fake = engine()
    eng.health.add_tokens(A, 'fable', 1000)
    eng.health.add_tokens(A, 'opus', 1000)
    assert not eng.health.fable_ok() and eng.health.up(A)
    eng.call_agent('planner', {'request': 'r'})
    assert fake.of('planner') == [(O, 'gpt-6.2-astra', 'high')]
    assert eng.ledger.subs[-1]['reason'] == 'fable_cap'
    eng.call_agent('conductor', {})
    assert fake.of('conductor') == [(A, 'claude-opus-5-5', 'medium')]


def test_planner_replan_reruns_on_fable_over_cap():
    # bug 1.0.171: the brief check rejected Fable's plan; the replan stopped on fable_cap
    eng, fake = engine()
    eng.health.add_tokens(A, 'fable', 1000)
    assert not eng.health.fable_ok()
    eng.call_agent('planner', {'request': 'r', 'rejected': ['s1 goal contradicts invariant 2']})
    assert fake.of('planner')[-1][1] == 'claude-fable-5-2', fake.of('planner')
    eng2, fake2 = engine()
    eng2.health.add_tokens(A, 'fable', 1000)
    eng2.health.add_tokens(A, 'opus', 100000)
    eng2.run_slice(sl('long_job'), 'frontier')
    assert fake2.of('worker')[0] == (A, 'claude-fable-5-2', 'medium')
    eng3, fake3 = engine()
    eng3.health.add_tokens(A, 'fable', 1000)
    eng3.run_slice(sl('long_job'), 'frontier')
    # owner choice A, worker only: the worker's table pick of Fable now runs over the cap; a Fable
    # reached as a fallback (table pick Opus, not runnable) is still held on fable_cap
    assert fake3.of('worker')[0] == (A, 'claude-fable-5-2', 'medium'), fake3.of('worker')
    eng4, fake4 = engine(fallback_ok=lambda: False)
    eng4.health.add_tokens(A, 'fable', 1000)
    eng4.health.set_model('opus', False)
    try:
        eng4.call('worker', [route.E('opus', 'high'), route.E('fable', 'medium'), route.E('sol', 'high')], {})
        raise AssertionError('expected FallbackHeld')
    except route.FallbackHeld as held:
        assert held.info['from'] == 'fable' and held.info['reason'] == 'fable_cap', held.info
    assert fake4.of('worker') == [], fake4.calls


@sonnet_first
def test_scoped_slice_runs_on_sol_then_neon_when_anthropic_is_exhausted():
    eng, fake = engine()
    exhaust(eng, A)
    assert eng.run_slice(sl('edit'), 'scoped', test_cmd='t')['status'] == 'done'
    assert fake.of('worker') == [(O, 'gpt-6.2-sol', 'high')]
    eng, fake = engine()
    exhaust(eng, A, O)
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert fake.of('worker') == [(G, 'gemini-4-neon', 'high')]


def test_one_paid_provider_finishes_unverified_and_never_self_judges():
    eng, fake = engine()
    exhaust(eng, O, G)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['review'] == 'unverified'
    assert fake.of('judge') == []
    for author, chain in route.JUDGE.items():
        assert author not in [c['provider'] for c in chain] and F not in [c['provider'] for c in chain]


@sonnet_first
def test_dry_run_fixture_walks_the_table():
    eng, fake = engine()
    r1 = eng.run_slice(sl('edit', sid='scoped'), 'scoped', test_cmd='t')
    r2 = eng.run_slice(sl('ui', sid='ui', files=['ui.gd']), 'scoped', test_cmd='t')
    fake.errors[A] = ['quota']
    r3 = eng.run_slice(sl('edit', sid='quota', files=['q.py']), 'scoped', test_cmd='t')
    eng.health.set_model('astra', False)
    eng.call_agent('planner', {'request': 'r'})   # anthropic exhausted, the Astra seat downgrades to Sol
    eng.health.exhausted.pop(A)
    eng.scout_search('q', [{'path': '.env', 'text': 'x\n' * 200}], direct=False)
    fake.judge = 'fail'
    r5 = eng.run_slice(sl('edit', sid='bad', files=['b.py']), 'scoped', test_cmd='t')
    assert (r1['status'], r2['status'], r3['status'], r5['status']) == ('done', 'done', 'done', 'failed')
    assert r2['author'] == 'neon' and r3['author'] == 'sol' and r3['attempts'] == 1
    assert fake.of('planner') == [(O, 'gpt-6.2-sol', 'high')] and eng.health.up(O)
    rep = eng.report()
    for key in ('calls', 'substitutions', 'tokens_by_provider', 'astra_calls', 'luna_calls', 'free_requests_today',
                'fable_share', 'attempts', 'verdicts'):
        assert key in rep, key
    assert rep['attempts'] == {'scoped': 1, 'ui': 1, 'quota': 1, 'bad': 3}
    # the three judge fails of slice bad each ask the free lane who is at fault (gate c); nothing else is free
    assert rep['free_requests_today'] == 3 and rep['astra_calls'] == 0 and rep['luna_calls'] == 0
    assert [(s['agent'], s['from'], s['to'], s['reason']) for s in rep['substitutions']] == [
        ('worker', 'sonnet', 'sol', 'quota'), ('judge', 'opus', 'neon', 'quota'),
        ('planner', 'fable', 'sol', 'quota'), ('planner', 'astra', 'sol', 'astra_downgrade'),
        ('scout_search', 'flash_lite', 'haiku', 'secret_path'), ('worker', 'sonnet', 'opus', 'sonnet_once')]
    assert len(rep['calls']) == len(fake.calls)


def all_worker_candidates():
    for row in route.WORKER_TABLE:
        for attempt in (1, 2, 3):
            for c in route.worker_candidates(row, 'scoped', attempt):
                yield row, attempt, c


def all_judge_candidates():
    for author in route.PAID:
        for tag, lane in (('edit', 'scoped'), ('refactor', 'hard'), ('edit', 'frontier'), ('ui', 'scoped')):
            for c in route.judge_candidates(author, tag, lane):
                yield author, tag, lane, c


@sonnet_first
def test_openai_attempts_for_edit_and_ui_are_sol():
    eng, fake = engine()
    fake.judge = 'fail'
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert [c[1] for c in fake.of('worker')] == ['claude-sonnet-5-5', 'claude-opus-5-5', 'gpt-6.2-sol']
    eng, fake = engine()
    fake.judge = 'fail'
    eng.run_slice(sl('ui'), 'scoped', test_cmd='t')
    assert fake.of('worker') == [(G, 'gemini-4-neon', 'high'), (O, 'gpt-6.2-sol', 'high'),
                                 (A, 'claude-opus-5-5', 'high')]


def test_router_search_and_triage_use_luna_never_sol_or_astra():
    for agent in ('router', 'scout_search', 'triage'):
        models = [c['model'] for c in route.agent_candidates(agent)]
        assert 'luna' in models and 'sol' not in models and 'astra' not in models, (agent, models)
    eng, fake = engine()
    exhaust(eng, A, G, F)
    eng.call_agent('router', {})
    eng.call_agent('triage', {'exit_code': 0})
    eng.scout_search('q', [{'path': 'a.py', 'text': 'x\n' * 200}], direct=False)
    assert {c[1:] for c in fake.calls} == {(O, 'gpt-6-luna', 'low')}


def test_router_first_call_goes_to_the_free_lane():
    eng, fake = engine()
    eng.route('fix typo', 'fp')
    assert fake.of('router') == [(F, 'gemini-3.5-flash-lite', 'low')], fake.calls


def test_router_with_the_free_lane_exhausted_goes_to_haiku():
    eng, fake = engine()
    exhaust(eng, F)
    eng.route('fix typo', 'fp')
    assert fake.of('router') == [(A, 'claude-haiku-5-5', 'low')], fake.calls


def test_router_free_lane_stream_error_retries_once_then_next_candidate_not_a_stop():
    # CP286: 'Incomplete JSON segment at the end' (kind 'other') on the free router call stopped two route runs.
    eng, fake = engine()
    fake.errors[F] = [('other', 'Incomplete JSON segment at the end')]
    eng.route('fix typo', 'fp')
    assert fake.of('router') == [(F, 'gemini-3.5-flash-lite', 'low')], fake.calls
    eng, fake = engine()
    fake.errors[F] = [('other', 'Incomplete JSON segment at the end')] * 2
    eng.route('fix typo', 'fp')
    assert fake.of('router') == [(A, 'claude-haiku-5-5', 'low')], fake.calls
    assert any('free lane error twice' in str(c.get('error')) for c in eng.ledger.calls), eng.ledger.calls
    eng, fake = engine()     # a paid candidate's error is not swallowed
    fake.errors[A] = [('other', 'boom')]
    try:
        eng.call('router', [route.E('haiku', 'low')], {'request': 'x', 'fingerprint': 'fp'})
        raise AssertionError('expected ProviderError')
    except route.ProviderError:
        pass


def test_router_with_a_secret_in_the_request_never_reaches_the_free_lane():
    request = 'rotate this: api_key = "abcd1234efgh5678ijkl"'
    assert route.has_secret_text(request)
    eng, fake = engine()
    eng.route(request, 'fp')
    assert fake.of('router') == [(A, 'claude-haiku-5-5', 'low')], fake.calls
    assert not [c for c in fake.calls if c[1] == F], fake.calls
    eng, fake = engine()
    fake.replies['router'] = 'not json'
    eng.route(request, 'fp')
    assert not [c for c in fake.calls if c[1] == F], fake.calls


def test_free_lane_switched_off_router_and_web_read_skip_flash_lite():
    # 2026-12-03: ./hx provider off gemini_free must stop every Flash-Lite call in route
    eng, fake = engine(off={'gemini_free'})
    eng.route('fix typo', 'fp')
    assert fake.of('router') and all(c[0] != F for c in fake.of('router')), fake.calls
    eng.web_read('what is x', 'https://example.com/x', 'x is a thing\n' * 50)
    assert fake.of('web_read') == [(A, 'claude-haiku-5-5', 'low')], fake.calls
    assert not [c for c in fake.calls if c[1] == F], fake.calls


def test_gemini_off_alone_keeps_free_router():
    eng, fake = engine(off={'gemini'})
    eng.route('fix typo', 'fp')
    assert fake.of('router') == [(F, 'gemini-3.5-flash-lite', 'low')], fake.calls


def test_router_is_a_free_agent_but_not_free_only():
    assert 'router' in route.FREE_AGENTS and 'router' not in route.FREE_ONLY
    assert [c['model'] for c in route.agent_candidates('router')] == ['flash_lite', 'haiku', 'hydrogen', 'luna']


def test_luna_never_edits_judges_or_plans():
    assert 'luna' not in [c['model'] for _, _, c in all_worker_candidates()]
    assert 'luna' not in [c['model'] for *_, c in all_judge_candidates()]
    for agent in ('planner', 'conductor', 'scout_map'):
        assert 'luna' not in [c['model'] for c in route.agent_candidates(agent)], agent


def test_astra_is_called_only_from_its_named_seats():
    for agent in route.AGENTS:
        models = [c['model'] for c in route.agent_candidates(agent)]
        assert ('astra' in models) == (agent == 'planner'), agent
    seats = {(row, attempt) for row, attempt, c in all_worker_candidates() if c['model'] == 'astra'}
    assert seats == {('long_job', 3)}, seats
    for author, tag, lane, c in all_judge_candidates():
        if c['model'] == 'astra':
            assert author == A and (tag == 'refactor' or lane == 'frontier') and c['effort'] == 'medium'
    eng, fake = engine()
    eng.run_slice(sl('refactor'), 'hard', test_cmd='t')
    assert fake.of('judge') == [(A, 'claude-opus-5-5', 'medium')]  # Neon authors refactor now
    eng, fake = engine()
    fake.replies['router'] = json.dumps({'lane': 'trivial', 'tag': 'edit', 'needs_plan': False, 'why': 'w'})
    eng.start('fix typo', 'fp')
    eng.call_agent('conductor', {})
    assert not [c for c in fake.calls if 'astra' in c[2]]


def test_astra_unavailable_does_not_exhaust_openai_and_sol_still_runs():
    eng, fake = engine()
    eng.health.set_model('astra', False)
    assert eng.health.up(O)
    exhaust(eng, A)
    eng.call_agent('planner', {})
    assert fake.of('planner') == [(O, 'gpt-6.2-sol', 'high')]
    assert eng.ledger.subs[-1]['reason'] == 'astra_downgrade'
    eng.health.exhausted.pop(A)
    eng.run_slice(sl('refactor'), 'hard', test_cmd='t')
    assert fake.of('judge') == [(A, 'claude-opus-5-5', 'medium')]  # Neon authors refactor now
    cands = [c for c in route.worker_candidates('long_job', 'frontier', 3)]
    assert [(c['model'], c['effort']) for c in cands[:2]] == [('astra', 'high'), ('sol', 'high')]
    eng, fake = engine()
    fake.errors[O] = ['model_quota']
    eng.health.add_tokens(A, 'fable', 1000)
    eng.call_agent('planner', {})
    assert fake.of('planner') == [(O, 'gpt-6.2-sol', 'high')] and eng.health.up(O)
    assert 'astra' in eng.health.models_down


# ---- provider health ----

def test_short_rate_limit_retries_same_model_once_and_keeps_the_lab():
    eng, fake = engine()
    fake.errors[A] = ['rate']
    eng.call_agent('conductor', {})
    assert fake.of('conductor') == [(A, 'claude-opus-5-5', 'medium')] and eng.health.up(A)
    assert eng.ledger.subs == []


def test_dropped_model_stream_reruns_the_same_model_once():
    # bug 1.0.129: agy lost its stream; the slice went to a fallback hold, not a rerun
    eng, fake = engine()
    err = route.ProviderError('transient', 'stream reading error: unexpected EOF')
    err.tokens_in, err.tokens_out = 70000, 52603

    def once(provider, model, effort, payload, state=[]):
        if not state:
            state.append(1)
            raise err
        return Fake.__call__(fake, provider, model, effort, payload)
    eng.client = once
    eng.call_agent('conductor', {})
    assert fake.of('conductor') == [(A, 'claude-opus-5-5', 'medium')] and eng.health.up(A)
    rerun = [c for c in eng.ledger.calls if 'rerun on the same model' in str(c.get('error'))]
    assert len(rerun) == 1 and rerun[0]['tokens'] == 122603 and eng.ledger.subs == [], eng.ledger.calls
    assert rerun[0]['stream_eof'] and rerun[0]['at'] > 0


def test_dropped_stream_reruns_twice_with_backoff_then_gives_up():
    # bug 1.0.210: neon lost its stream four times in a row with no pause between
    eng, fake = engine()
    waits = []
    eng.sleep = waits.append
    calls = []

    def always(provider, model, effort, payload):
        calls.append(model)
        raise route.ProviderError('transient', 'stream reading error: unexpected EOF')
    eng.client = always
    try:
        eng.call_agent('conductor', {})
    except Exception:  # noqa: BLE001 - what the chain does after the reruns is not this test
        pass
    first = calls[0]
    assert calls[:3] == [first] * 3, calls
    assert waits[:2] == [30, 60], waits
    eofs = [c for c in eng.ledger.calls if c.get('stream_eof')]
    assert len([c for c in eofs if c['model'] == eofs[0]['model']]) == 2, eng.ledger.calls


def test_repeated_rate_limit_counts_as_quota():
    eng, fake = engine()
    fake.errors[A] = ['rate'] * 4
    eng.call_agent('conductor', {})
    assert fake.of('conductor') == [(O, 'gpt-6.2-sol', 'medium')] and not eng.health.up(A)


def test_rate_error_retries_same_model_within_budget():
    eng, fake = engine()
    calls, events, waits = [], [], []
    fake.errors[A] = ['rate'] * 3

    def client(provider, model, effort, payload):
        calls.append((provider, model, effort))
        assert eng.retry_left['opus'] == eng.retry_budget - len(calls) + 1
        return fake(provider, model, effort, payload)

    eng.client = client
    eng.sleep = waits.append
    eng.on_event = lambda event, **fields: events.append((event, fields))
    assert eng.retry_budget == 6 and eng.retry_left == {}
    used, _ = eng.call_agent('conductor', {})
    assert used['model'] == 'opus' and calls == [(A, 'claude-opus-5-5', 'medium')] * 4
    assert eng.retry_left == {'opus': 3} and waits == [5, 30, 60]
    assert events == [('retry', {'model': 'opus', 'kind': 'rate', 'rerun': n, 'wait': wait})
                      for n, wait in enumerate([5, 30, 60], 1)]


def test_all_paid_labs_exhausted_stops_with_a_quota_report():
    eng, fake = engine()
    exhaust(eng, A, O, G)
    for call in (lambda: eng.call_agent('conductor', {}), lambda: eng.run_slice(sl(), 'scoped'),
                 lambda: eng.scout_search('q', [{'path': 'a.py', 'text': 'x\n' * 200}], direct=False)):
        try:
            call()
        except route.QuotaStop as stop:
            assert 'substitutions' in stop.report
        else:
            raise AssertionError('no QuotaStop')
    assert fake.calls == []


def test_free_bucket_limits_are_enforced_locally():
    clock = [1_800_000_000.0]
    eng, fake = engine(now=lambda: clock[0])
    big = [{'path': 'a.py', 'text': 'x\n' * 200}]
    for _ in range(10):
        eng.scout_search('q', big, direct=False)
    eng.scout_search('q', big, direct=False)
    assert [c[0] for c in fake.of('scout_search')] == [F] * 10 + [A]
    assert eng.health.up(F) and eng.ledger.subs[-1]['reason'] == 'free_minute_limit'
    clock[0] += 61
    eng.scout_search('q', [{'path': 'a.py', 'text': 'x' * 1_100_000}], direct=False)
    assert fake.of('scout_search')[-1][0] == A and eng.ledger.subs[-1]['reason'] == 'free_minute_limit'
    eng, fake = engine(now=lambda: clock[0])
    for _ in range(500):
        clock[0] += 7
        eng.scout_search('q', big, direct=False)
    assert eng.health.free_requests_today() == 500
    clock[0] += 7
    eng.scout_search('q', big, direct=False)
    assert fake.of('scout_search')[-1][0] == A and not eng.health.up(F) and eng.health.up(G)
    clock[0] = route.next_la_midnight(clock[0]) + 1
    assert eng.health.up(F) and eng.health.free_requests_today() == 0


def test_health_round_trips_through_json():
    eng, _ = engine()
    exhaust(eng, O)
    eng.health.add_tokens(A, 'fable', 10)
    again = route.Health.from_dict(json.loads(json.dumps(eng.health.to_dict())), now=eng.health.now)
    assert not again.up(O) and again.up(A) and again.fable_tokens == 10


def test_classify_error():
    for text in ('insufficient_quota', 'You have hit your usage limit', 'billing hard limit', 'Quota exceeded'):
        assert route.classify_error(text) == 'quota', text
    assert route.classify_error('429 Too Many Requests, rate limit, retry in 2s') == 'rate'
    assert route.classify_error('connection reset') == 'other'


# ---- agents ----

def test_router_bad_json_walks_once_more_then_defaults():
    eng, fake = engine()
    fake.replies['router'] = 'not json'
    decision, _ = eng.start('do it', 'fp', plan=False)
    assert decision == {'lane': 'hard', 'tag': 'edit', 'needs_plan': True, 'why': 'router default'}
    assert [c[0] for c in fake.of('router')] == [F, A]
    eng, fake = engine()
    fake.replies['router'] = json.dumps({'lane': 'hard', 'tag': 'debug', 'needs_plan': False, 'why': 'w'})
    assert eng.start('x', 'fp', plan=False)[0]['needs_plan'] is True


def test_plan_validation_rejects_shared_file_empty_acceptance_and_nine_slices():
    good = {'invariants': [], 'non_goals': [], 'slices': [sl(sid='s1', files=['a.py']), sl(sid='s2', files=['b.py'])]}
    assert route.validate_plan(good) == []
    empty = {'slices': [dict(sl(), acceptance=[])]}
    assert any('acceptance' in e for e in route.validate_plan(empty))
    many = {'slices': [sl(sid='s%d' % i, files=['f%d' % i]) for i in range(9)]}
    assert any('8' in e for e in route.validate_plan(many))


def test_planner_rejection_retries_same_model_then_next_at_high_then_stops():
    bad = json.dumps({'invariants': [], 'non_goals': [], 'slices': [dict(sl(), acceptance=[])]})
    eng, fake = engine()
    eng.health.add_tokens(A, 'opus', 1_000_000)
    fake.replies['planner'] = bad
    plan, errors = eng.plan('r')
    assert plan is not None and errors
    assert fake.of('planner') == [(A, 'claude-fable-5-2', 'medium'), (A, 'claude-fable-5-2', 'medium'),
                                  (O, 'gpt-6.2-astra', 'high')]
    eng, fake = engine()
    eng.health.add_tokens(A, 'opus', 1_000_000)
    good = json.dumps({'invariants': ['i'], 'non_goals': [], 'slices': [sl()]})
    fake.replies['planner'] = lambda payload, n: bad if n == 1 else good
    plan, errors = eng.plan('r')
    assert errors == [] and len(fake.of('planner')) == 2


def test_carbon_seat_uses_carbon_only_when_the_flag_is_on():
    eng, fake = engine(has_carbon=True)
    exhaust(eng, A, O)
    eng.call_agent('planner', {})
    eng.call_agent('conductor', {})
    assert fake.of('planner') == [(G, 'gemini-4-carbon', 'high')]
    assert fake.of('conductor') == [(G, 'gemini-4-neon', 'high')]
    eng, fake = engine()
    exhaust(eng, A, O)
    eng.call_agent('planner', {})
    assert fake.of('planner') == [(G, 'gemini-4-neon', 'high')]


def test_triage_pass_with_nonzero_exit_is_fail():
    eng, fake = engine(shell_code=1)
    fake.replies['triage'] = json.dumps({'status': 'pass', 'frame': 'f'})
    res = eng.run_slice(sl(), 'scoped', test_cmd='t')
    assert res['status'] == 'failed' and fake.of('judge') == []


def test_exit_code_zero_is_a_pass_and_calls_no_triage_model():
    # live 2026-11-20: Haiku answered "fail" for exit 0 with an empty log and failed a correct slice
    eng, fake = engine(shell_code=0)
    fake.replies['triage'] = json.dumps({'status': 'fail', 'frame': 'f'})
    assert eng.triage(0, '')['status'] == 'pass' and fake.of('triage') == []


def test_test_frame_always_names_the_exit_code():
    # live 2026-11-20: a silent passing test gave the judge an empty frame and it failed three good slices
    eng, _ = engine(shell_code=0)
    assert eng.triage(0, '')['frame'].startswith('exit 0')
    assert 'PASS x' in eng.triage(0, 'PASS x')['frame']
    eng, fake = engine(shell_code=1)
    fake.replies['triage'] = 'garbage'
    assert eng.triage(1, 'boom')['frame'].startswith('exit 1')


@sonnet_first
def test_judge_runs_on_a_foreign_lab_and_a_failed_call_is_unverified():
    eng, fake = engine()
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert fake.of('judge') == [(O, 'gpt-6.2-sol', 'medium')]
    eng, fake = engine()
    eng.run_slice(sl('ui'), 'scoped', test_cmd='t')
    assert fake.of('judge') == [(A, 'claude-opus-5-5', 'medium')]
    eng, fake = engine()
    fake.replies['judge'] = 'garbage'
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['review'] == 'unverified'
    eng, fake = engine()
    res = eng.run_slice(sl('edit'), 'scoped')
    assert fake.of('judge') and fake.of('triage') == [] and res['review'] == 'pass'


def test_an_unreachable_judge_leaves_its_reason_in_the_result_and_attempt_record():
    # Empryo s3 2026-12-10: done with judge null and no word of why
    eng, fake = engine()
    records = []
    eng.on_attempt = records.append
    real = eng.call

    def call(role, cands, payload, **kw):
        if role == 'judge':
            raise route.NoModel('no judge model left')
        return real(role, cands, payload, **kw)
    eng.call = call
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['review'] == 'unverified' and res['judge'] is None, res
    assert res['judge_error'] == 'NoModel: no judge model left', res
    assert records and records[-1]['judge_error'] == 'NoModel: no judge model left', records
    eng, fake = engine()
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert 'judge_error' not in res, res


def test_long_job_attempt_two_waits_for_a_split():
    eng, fake = engine()
    eng.health.add_tokens(A, 'opus', 1_000_000)
    fake.judge = 'fail'
    res = eng.run_slice(sl('long_job'), 'frontier', test_cmd='t')
    assert res['status'] == 'needs_split' and res['attempts'] == 1
    assert fake.of('worker') == [(A, 'claude-fable-5-2', 'medium')]


def test_unverified_without_a_test_is_not_done():
    """ROUTING.md: "Judge unverified and tests pass -> done, flagged unverified. Else next quality attempt."."""
    eng, fake = engine()
    exhaust(eng, O, G)
    res = eng.run_slice(sl('edit'), 'scoped')
    assert res['status'] == 'failed' and res['review'] == 'unverified', res
    assert 'no test' in res['defects'][0], res
    assert len(fake.of('worker')) == 1          # no judge can be reached: another attempt cannot verify it
    eng, fake = engine()
    fake.replies['judge'] = 'garbage'
    res = eng.run_slice(sl('edit'), 'scoped')
    assert res['status'] == 'failed' and len(fake.of('worker')) == 3, res


def test_repeated_rate_limit_pauses_the_provider_for_five_minutes_only():
    clock = [1_800_000_000.0]
    eng, fake = engine(now=lambda: clock[0])
    # Exhaust the first call and all three rate reruns before checking the pause.
    fake.errors[A] = ['rate'] * 4
    eng.call_agent('conductor', {})
    assert not eng.health.up(A) and eng.health.exhausted[A] == clock[0] + 300, eng.health.exhausted
    clock[0] += 301
    assert eng.health.up(A)


def test_model_bucket_mark_time_is_set_once():
    clock = [1_800_000_000.0]
    health = route.Health(now=lambda: clock[0])
    health.set_model('astra', False)
    clock[0] += 500
    health.set_model('astra', False)
    assert health.to_dict()['models_marked'] == {'astra': 1_800_000_000.0}
    health.set_model('astra', True)
    assert health.to_dict()['models_marked'] == {} and health.models_down == set()


def test_failed_slices_do_not_use_the_worker_cap():
    plan = {'slices': [sl(sid='s%d' % n, files=('f%d.py' % n,)) for n in range(1, 6)]}
    ready = route.ready_slices(plan, [], [], cap=4, skip={'s1', 's2', 's3', 's4'})
    assert [s['id'] for s in ready] == ['s5'], ready


def test_plan_with_bad_ids_deps_or_file_lists_is_rejected():
    errors = route.validate_plan({'slices': [
        sl(sid='a'), sl(sid='a', files=('b.py',)), sl(sid='c', files=('c.py',), deps=('zz',)),
        dict(sl(sid='d'), files_owned='d.py'), dict(sl(files=('e.py',)), id=None)]})
    text = ' | '.join(errors)
    assert 'duplicate slice id a' in text and 'unknown slice zz' in text, text
    assert 'slice d: files_owned' in text and 'no id' in text, text
    assert route.validate_plan({'slices': [sl(), 'text']}) == ['a slice is not a JSON object']
    assert route.validate_plan({'slices': [sl(sid='a'), sl(sid='b', files=('b.py',), deps=('a',))]}) == []


def test_secret_value_in_an_excerpt_never_hits_free_bucket():
    # Split literals so the shipped file itself does not trip a secret scan.
    for text in ('-----BEGIN RSA ' + 'PRIVATE KEY-----', 'aws = "AKIA' + 'IOSFODNN7EXAMPLE"',
                 'API_KEY = "sk-' + 'abcdefghijklmnopqrstuvwx123456"', 'password: hunter2hunter2hunter2',
                 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345', 'g = "AIza' + 'B' * 35 + '"'):
        eng, fake = engine()
        eng.scout_search('q', [{'path': 'a.py', 'text': 'x\n' * 200 + text + '\n'}], direct=False)
        assert fake.of('scout_search') == [(A, 'claude-haiku-5-5', 'low')], text
    plain = 'token = read_token(path)\napi_key = os.environ["API_KEY"]\npassword = None\nsecret = load_secret_from_store()\n'
    eng, fake = engine()
    eng.scout_search('q', [{'path': 'a.py', 'text': 'x\n' * 200 + plain}], direct=False)
    assert fake.of('scout_search') == [(F, 'gemini-3.5-flash-lite', 'low')]



def test_agy_denied_command_falls_to_next_candidate():
    # 2026-11-20: Neon (agy) had a shell command denied and answered nothing; the run stopped instead of falling back
    eng, fake = engine()
    fake.errors[G] = [('denied', '[{"command":"node t.mjs"}]')]
    eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    workers = fake.of('worker')
    assert workers and workers[0][0] != G, workers
    assert eng.health.up(G)
    assert any(s.get('reason') == 'denied' and 'node t.mjs' in s.get('detail', '') for s in eng.ledger.subs), \
        eng.ledger.subs


def test_gemini_usage_counts_today_across_explore_and_router():
    """Owner 2026-11-20: "yes build the Gemini usage display". Explore requests and the router's
    free-bucket requests count against the same per-model daily quota (reset at LA midnight)."""
    import tempfile
    state = tempfile.mkdtemp()
    now = route.next_la_midnight(1_790_000_000, days=0) + 12 * 3600       # LA noon
    log = os.path.join(state, 'gemini', 'usage.json')
    route.gemini_log(log, 'gemini-3.5-flash-lite', now=now - 13 * 3600)   # yesterday: not counted
    route.gemini_log(log, 'gemini-3.5-flash-lite', now=now - 60, requests=3)   # one explore, three tool steps
    route.gemini_log(log, 'gemini-3.8-flash', limited=True, now=now - 30)
    os.makedirs(os.path.join(state, 'route'))
    with open(os.path.join(state, 'route', 'health.json'), 'w') as f:
        json.dump({'free_log': [[now - 120, 900], [now - 14 * 3600, 900]]}, f)
    got = route.gemini_usage(state, now=now)
    assert got['reset'] == route.next_la_midnight(now), got
    rows = {r['model']: r for r in got['models']}
    assert rows['gemini-3.5-flash-lite'] == dict(model='gemini-3.5-flash-lite', used=4, limit=500, limited=False), rows
    assert rows['gemini-3.8-flash'] == dict(model='gemini-3.8-flash', used=1, limit=20, limited=True), rows
    assert route.gemini_usage(state, now=now, limits={'gemini-x': 5})['models'][-1]['limit'] == 5


# ---- owner 2026-11-20: cap-only fallback rule (a worker leaves its first model only for a token cap) ----

def test_fallback_after_primary_fails_is_held_for_owner_approval():
    eng, fake = engine(fallback_ok=lambda: False)
    fake.errors[G] = ['quota']
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'needs_fallback_approval', res
    assert fake.of('worker') == [], fake.calls
    assert res['fallback']['from'] == 'neon' and res['fallback']['to'] == 'opus', res['fallback']
    assert res['fallback']['reason'] == 'quota' and res['fallback']['cap'] is True, res['fallback']


def test_budget_spent_holds_for_fallback_no_swap():
    eng, fake = engine(fallback_ok=lambda: False)
    calls, events = [], []
    eng.retry_left['neon'] = 0
    fake.errors[G] = ['rate']

    def client(provider, model, effort, payload):
        calls.append((provider, model, effort))
        return fake(provider, model, effort, payload)

    eng.client = client
    eng.on_event = lambda event, **fields: events.append((event, fields))
    try:
        eng.call('worker', [route.E('neon', 'high'), route.E('opus', 'high')], {})
        raise AssertionError('expected FallbackHeld')
    except route.FallbackHeld as held:
        assert held.info == {'agent': 'worker', 'from': 'neon', 'to': 'opus', 'effort': 'high',
                             'reason': 'quota', 'detail': '', 'cap': True}
    assert calls == [(G, 'gemini-4-neon', 'high')] and not eng.health.up(G)
    assert events == [('error', {'model': 'neon', 'kind': 'rate'})]
    assert eng.retry_left == {'neon': 0}


def test_provider_turned_off_by_hand_walks_with_no_fallback_ask():
    # 1.0.206: ./hx provider off gemini is the owner's approval; the slice goes to the next model at once.
    eng, fake = engine(fallback_ok=lambda: False, off={'gemini'})
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] != 'needs_fallback_approval', res
    assert fake.of('worker') and all(m != 'neon' for m in fake.of('worker')), fake.calls


def test_provider_off_leaves_the_row_so_the_next_cell_writes():
    # bug 20261202-030907: gemini off on the debug row (neon, sol, opus) ran Opus twice, never Sol: the off
    # Neon cell was skipped per call and its WALK stand-in (Opus) wrote. Sol, the next cell, must write first.
    for gate in (False, True):
        eng, fake = engine(fallback_ok=lambda g=gate: g, off={'gemini'})
        fake.judge = 'fail'
        res = eng.run_slice(sl('debug'), 'hard', test_cmd='t')
        models = res['models']
        assert models and models[0] == 'sol' and 'neon' not in models, (gate, models, res)
        assert models[:2] == (['sol', 'opus'] if gate else ['sol', 'sol']), (gate, models)
        assert any(s.get('reason') == 'provider_off' and s['from'] == 'neon' and s['to'] == 'sol'
                   for s in eng.ledger.subs), eng.ledger.subs


def test_provider_off_substitution_names_the_attempt_and_first_writer():
    # bug 20261203-004208: edit row (opus, neon, sol) with gemini off said 'worker neon -> sol' while
    # attempt 1 ran Opus by the table; the entry must name attempt 2 and Opus as the first writer.
    eng, fake = engine(off={'gemini'})
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['models'][:1] == ['opus'], res['models']
    sub = next(s for s in eng.ledger.subs if s.get('reason') == 'provider_off')
    assert (sub['from'], sub['to'], sub['cell'], sub['first']) == ('neon', 'sol', 2, 'opus'), sub


def test_provider_off_report_says_a_turn_cap_retry_kept_attempt_2_on_opus():
    # bug 20261203-022653: gemini off, edit row; attempt 1 (Opus) hit the turn cap with a diff and
    # attempt 2 continued it on Opus (the turn-cap rule) while the report said 'worker attempt 2 neon -> sol'.
    # The substitution names the table cell; the report lists each worker attempt and says Sol never wrote.
    fake, workers = Fake(), []

    def client(provider, model, effort, payload):
        if payload['agent'] == 'worker':
            workers.append(model)
            if len(workers) == 1:
                return {'text': route.TURN_CAP_TEXT + ' partial', 'tokens_in': 100, 'tokens_out': 50}
        return fake(provider, model, effort, payload)
    eng, _ = engine(client, off={'gemini'})
    eng.shell = lambda cmd: (1, 'FAILED t')         # the finished attempt 2 fails its test
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    rep = eng.report()
    runs = [(r['attempt'], r['model'], r['why']) for r in rep['worker_runs']]
    assert runs[:2] == [(1, 'opus', 'table cell 1'), (2, 'opus', 'same-model retry: attempt 1 stopped at the turn cap')], runs
    if len(runs) > 2:
        assert runs[2][1] == 'sol' and runs[2][2].startswith('table cell'), runs
    sub = next(s for s in rep['substitutions'] if s.get('reason') == 'provider_off')
    assert sub['cell'] == 2 and sub['wrote'] == (len(runs) > 2), (sub, runs)
    assert res['models'][:2] == ['opus', 'opus'], res


def test_an_off_model_between_does_not_hide_a_cap_fallback():
    # review 1.0.206: neon quota, sol off, opus: the neon cap still needs the owner's Fallback click.
    eng, fake = engine(fallback_ok=lambda: False, off={'openai'})
    fake.errors[G] = ['quota']
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'needs_fallback_approval', res
    assert res['fallback']['from'] == 'neon' and res['fallback']['to'] == 'opus', res['fallback']


def test_fallback_walks_when_the_owner_approved_it():
    eng, fake = engine(fallback_ok=lambda: True)
    fake.errors[G] = ['quota']
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'done' and fake.of('worker')[0][0] == A, (res, fake.calls)


def test_next_attempt_on_another_model_is_held_for_owner_approval():
    # Cap-only rule: with gate closed, failing tests retry on the first model (neon) for all 3 attempts.
    for reply in (json.dumps({'fault': 'model', 'why': 'bug'}), None):
        eng, fake = engine(fallback_ok=lambda: False, shell_code=1)
        if reply is None:
            exhaust(eng, F)
        else:
            fake.replies['fault'] = reply
        res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
        assert res['status'] != 'needs_fallback_approval' and res['status'] == 'failed', (reply, res)
        assert res['action'] == 'split_or_replan', (reply, res)
        assert res['models'] == ['neon', 'neon', 'neon'] and res['attempts'] == 3, (reply, res)
        assert fake.of('worker') == [(G, 'gemini-4-neon', 'high')] * 3, (reply, fake.calls)
        worker_payloads = [p for p in fake.payloads if p['agent'] == 'worker']
        assert 'previous' not in worker_payloads[0]
        assert all('previous' in p and p.get('instruction') == route.HYPOTHESIS for p in worker_payloads[1:])


@sonnet_first
def test_empty_diff_with_gate_closed_holds_for_next_model_and_keeps_worker_log():
    # bug 1.0.192: three empty diffs all ran on sonnet, and the run dir kept no worker output
    eng, fake = engine(fallback_ok=lambda: False, diff_files=lambda s: {'files': [], 'text': ''})
    kept = []
    eng._keep = lambda name, text: kept.append(name)
    res = eng.run_slice(sl('edit'), 'normal', test_cmd='t')
    # owner 2026-11-29: Sonnet's empty diff hands the slice to Opus (no hold); Opus's empty diff holds for Sol
    nxt = route.E(*route.WORKER_TABLE['edit'][2])
    assert res['status'] == 'needs_fallback_approval' and res['attempts'] == 2, res
    assert res['models'] == ['sonnet', 'opus'], res
    assert res['fallback']['reason'] == 'no_change' and res['fallback']['to'] == nxt['model'], res
    assert len(fake.of('worker')) == 2, fake.calls
    assert kept == ['%s.worker-%d.log' % (sl('edit')['id'], n) for n in (1, 2)], kept
    # gate open: the attempt table runs the next model, no hold
    eng, fake = engine(fallback_ok=lambda: True, diff_files=lambda s: {'files': [], 'text': ''})
    res = eng.run_slice(sl('edit'), 'normal', test_cmd='t')
    assert res['status'] != 'needs_fallback_approval' and len(set(res['models'])) > 1, res


def test_primary_model_needs_no_approval():
    eng, fake = engine(fallback_ok=lambda: False)
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'done' and fake.of('worker')[0][1].startswith('gemini'), (res, fake.calls)


def test_denied_is_harness_bug_with_gate_closed_or_open():
    for ok in (False, True):
        eng, fake = engine(fallback_ok=lambda ok=ok: ok)
        fake.errors[G] = [('denied', 'read_file outside workspace')]
        res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
        assert res['status'] == 'harness_bug', (ok, res)
        assert res['harness_bug']['agent'] == 'worker' and res['harness_bug']['model'] == 'neon', res['harness_bug']
        assert 'read_file outside workspace' in res['harness_bug']['detail'], res['harness_bug']
        assert fake.of('worker') == [] and res['models'] == [], (ok, fake.calls, res)


def test_tests_fail_blamed_on_brief_stops_after_one_attempt():
    eng, fake = engine(fallback_ok=lambda: False, shell_code=1, diff_files=lambda s: {'files': list(s['files_owned']), 'text': '+open("fixtures/unowned.json")'})
    fake.replies['fault'] = json.dumps({'fault': 'brief', 'why': 'test command expects an unowned fixture',
                                        'evidence': 'open("fixtures/unowned.json")'})
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'brief_defect' and res['attempts'] == 1, res
    assert res['models'] == ['neon'] and len(fake.of('worker')) == 1, (res, fake.calls)
    assert 'unowned fixture' in res['fault'], res
    assert fake.of('fault') == [(F, 'gemini-3.5-flash-lite', 'low')], fake.calls
    fault_payloads = [p for p in fake.payloads if p['agent'] == 'fault']
    assert fault_payloads[0]['defects'] == ['tests: fail'], fault_payloads


def test_already_done_claim_needs_a_passing_test_and_a_judge_pass():
    for code, verdict, status in ((0, 'pass', 'done'), (1, 'pass', None), (0, 'fail', None)):
        eng, fake = engine(fallback_ok=lambda: False, shell_code=code, diff_files=lambda s: {'files': [], 'text': ''})
        fake.replies['worker'] = 'ALREADY DONE: "works as asked" shown by a.py:3'
        fake.replies['judge'] = json.dumps({'verdict': verdict, 'defects': [] if verdict == 'pass' else [
            {'defect': 'not met', 'where': 'a.py:3', 'to_pass': 'meet it', 'quote': 'works as asked'}]})
        res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
        assert (res['status'] == 'done') == (status == 'done'), (code, verdict, res)


def test_unowned_evidence_helper():
    assert route.unowned_evidence(r'C:\b\src\tests\EngineTests.cu:239: CHECK failed: x >= 2ULL', ['src/lbm/Lbm.cu'])
    assert not route.unowned_evidence('src/tests/EngineTests.cu:239: CHECK failed', ['tests/EngineTests.cu'])
    assert not route.unowned_evidence('CHECK failed: x >= 2', ['a.py'])        # no file named: no claim
    assert not route.unowned_evidence('version 1.25 failed', ['a.py'])          # a number is not a file


def test_tests_fail_in_unowned_test_is_rerun_then_held_not_brief_defect():
    # bug 20261203-004208: EngineTests (not owned, GPU busy) failed; flash_lite blamed the brief
    frame_line = r'C:\hsbuild\src\tests\EngineTests.cu:239: CHECK failed: last.tier1StepsCommitted >= 2ULL'
    eng, fake = engine(fallback_ok=lambda: False, shell_code=1)
    eng.shell = lambda cmd, **kw: (1, frame_line + '\n1 tests failed')
    fake.replies['triage'] = json.dumps({'status': 'fail', 'frame': frame_line})
    fake.replies['fault'] = json.dumps({'fault': 'brief', 'why': 'the struct change breaks EngineTests',
                                        'evidence': frame_line})
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'failed' and res['attempts'] == 1, res
    assert 'outside the slice' in res['fault'], res
    kinds = [r['kind'] for r in eng.refusals]
    assert 'test_env' in kinds and 'brief_defect' not in kinds, eng.refusals


def test_tests_fail_on_toolchain_mismatch_is_env_not_brief_defect():
    # bug 20261203-103857-VoiceCloner: clippy E0514 (crate built by another rustc) was classed brief_defect
    frame_line = 'error[E0514]: found crate `cpal` compiled by an incompatible version of rustc'
    eng, fake = engine(fallback_ok=lambda: False, shell_code=1)
    eng.shell = lambda cmd, **kw: (1, frame_line + '\nerror: could not compile `engine-api`')
    fake.replies['triage'] = json.dumps({'status': 'fail', 'frame': frame_line})
    fake.replies['fault'] = json.dumps({'fault': 'brief', 'why': 'the brief needs cpal', 'evidence': frame_line})
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'failed', res
    assert 'toolchain' in res['fault'], res
    kinds = [r['kind'] for r in eng.refusals]
    assert 'test_env' in kinds and 'brief_defect' not in kinds, eng.refusals


def test_tests_fail_in_unowned_test_passes_on_rerun():
    frame_line = r'C:\hsbuild\src\tests\EngineTests.cu:239: CHECK failed: x'
    eng, fake = engine(fallback_ok=lambda: False, shell_code=1)
    runs = []

    def shell(cmd, **kw):
        if cmd == 't':
            runs.append(cmd)
            return (1, frame_line) if len(runs) == 1 else (0, 'ok')
        return 1, ''
    eng.shell = shell
    fake.replies['triage'] = json.dumps({'status': 'fail', 'frame': frame_line})
    fake.replies['fault'] = json.dumps({'fault': 'brief', 'why': 'w', 'evidence': frame_line})
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert len(runs) == 2 and res['status'] != 'brief_defect', (runs, res)
    assert res.get('tests', {}).get('status') == 'pass', res


def test_write_outside_files_owned_twice_is_brief_defect():
    eng, fake = engine(fallback_ok=lambda: False,
                       diff_files=lambda s: {'files': ['a.py', 'stray1.py', 'stray2.py'], 'text': 'diff'})
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'brief_defect' and res['attempts'] == 2, res
    assert res['models'] == ['neon', 'neon'] and len(fake.of('worker')) == 2, (res, fake.calls)
    assert res['fault'] == (
        'wrote outside files_owned twice: stray1.py, stray2.py; add them to files_owned or narrow the brief'
    ), res


def test_worker_brief_defect_with_a_cited_refutation_stops_the_slice():
    # owner 2026-12-10 (TPR-Bench premise check): a quoted contract line plus a file:line ends the slice as a
    # brief defect on the first attempt; no test, judge or other model runs
    item = dict(sl('ui'), acceptance=['parse() already returns a dict'])
    eng, fake = engine(fallback_ok=lambda: False, diff_files=lambda s: {'files': [], 'text': ''})
    fake.replies['worker'] = 'Checked.\nBRIEF DEFECT: "parse() already returns a dict" refuted by a.py:12'
    cited = []
    eng.cite_line = lambda it, rel, n: cited.append((it['id'], rel, n)) or True
    res = eng.run_slice(item, 'hard', test_cmd='t')
    assert res['status'] == 'brief_defect' and res['attempts'] == 1 and len(fake.of('worker')) == 1, res
    assert 'parse() already returns a dict' in res['fault'] and 'a.py:12' in res['fault'], res
    assert cited == [('s1', 'a.py', 12)], cited
    ref = [r for r in eng.refusals if r['kind'] == 'brief_defect']
    assert ref and ref[0]['where'] == 'a.py:12', eng.refusals


def test_refuted_line_the_planner_added_is_voided_and_the_writer_retries_once():
    # bug T-0231 (2026-12-23, Acme run 20261223-194933-3331455): the planner added a false line to the goal and
    # the run was refused over a line the caller never wrote
    added = 'Tests live in an in-file module of transfer.rs'
    item = dict(sl('ui'), acceptance=[added])
    eng, fake = engine(fallback_ok=lambda: False, diff_files=lambda s: {'files': [], 'text': ''})
    eng.request = 'Add tests where the existing harness for the code lives.'
    fake.replies['worker'] = 'BRIEF DEFECT: "%s" refuted by a.py:12' % added
    eng.cite_line = lambda it, rel, n: True
    res = eng.run_slice(item, 'hard', test_cmd='t')
    workers = fake.of('worker')
    assert len(workers) == 2, (res, fake.calls)
    sent = [p for p in fake.payloads if p['agent'] == 'worker'][1]
    assert 'added by the planner' in str(sent['contract']), sent
    assert res['status'] == 'brief_defect' and 'planner_lines_void' not in item, res   # refuted again: as before
    assert any('planner-added line refuted' in n for n in res['notes']), res


def test_refuted_line_the_caller_wrote_is_still_refused_at_once():
    line = 'parse() already returns a dict'
    eng, fake = engine(fallback_ok=lambda: False, diff_files=lambda s: {'files': [], 'text': ''})
    eng.request = 'Note that   parse() already\nreturns a dict.'
    fake.replies['worker'] = 'BRIEF DEFECT: "%s" refuted by a.py:12' % line
    eng.cite_line = lambda it, rel, n: True
    res = eng.run_slice(dict(sl('ui'), acceptance=[line]), 'hard', test_cmd='t')
    assert res['status'] == 'brief_defect' and len(fake.of('worker')) == 1, res


def test_worker_brief_defect_quoting_a_plan_invariant_stops_the_slice():
    # bug 2026-12-10 (SalaciousHarness run 20261210-160727-2665325): the quote was a plan invariant, not a slice
    # string; it fell to the empty-diff branch and the slice was held for a Fallback (opus_once)
    inv = 'Every existing test stays unchanged and passes.'
    eng, fake = engine(fallback_ok=lambda: False, diff_files=lambda s: {'files': [], 'text': ''})
    fake.replies['worker'] = 'No change.\nBRIEF DEFECT: "%s" refuted by tests/t.py:1457' % inv
    eng.cite_line = lambda it, rel, n: True
    res = eng.run_slice(sl('ui'), 'hard', invariants=[inv], test_cmd='t')
    assert res['status'] == 'brief_defect' and res['attempts'] == 1 and len(fake.of('worker')) == 1, res
    assert 'tests/t.py:1457' in res['fault'], res
    # a line in neither the slice nor the plan is still no claim
    assert route.brief_defect_claim('BRIEF DEFECT: "%s" refuted by a.py:2' % inv, sl('ui')) is None
    assert route.brief_defect_claim('BRIEF DEFECT: "%s" refuted by a.py:2' % inv, sl('ui'),
                                    plan_lines=[inv]) == (inv, 'a.py:2')


def test_worker_brief_defect_with_escaped_quotes_in_the_clause_stops_the_slice():
    # bug 20261215-022411: the quoted line held \" escapes; the clause regex stopped at the first quote,
    # so the defect was missed and the empty diff was held for a Fallback (EXIT 5)
    goal = 'Read the collider named in scene["hgchar"]["collider"]; keep blend_export.py unchanged.'
    item = dict(sl('ui'), goal=goal)
    reply = 'BRIEF DEFECT: "%s" refuted by pipeline/blend_export.py:55-59 and :78-84.' % goal.replace('"', '\\"')
    assert '\\"hgchar\\"' in reply
    assert route.brief_defect_claim(reply, item) == (goal, 'pipeline/blend_export.py:55'), reply
    eng, fake = engine(fallback_ok=lambda: False, diff_files=lambda s: {'files': [], 'text': ''})
    fake.replies['worker'] = reply
    eng.cite_line = lambda it, rel, n: True
    res = eng.run_slice(item, 'hard', test_cmd='t')
    assert res['status'] == 'brief_defect' and res['attempts'] == 1 and len(fake.of('worker')) == 1, res
    # a clause quoted without escapes still matches, and an unterminated escape is still no claim
    # T-0232: bare quotes inside the quoted line
    bare = 'grep -n "fn x" tests/a.rs finds it'
    assert route.brief_defect_claim('BRIEF DEFECT: "%s" refuted by a.rs:7' % bare,
                                    dict(goal='g', acceptance=[bare])) == (bare, 'a.rs:7')
    assert route.brief_defect_claim('BRIEF DEFECT: "keep blend_export.py unchanged" refuted by a.py:3',
                                    item) == ('keep blend_export.py unchanged', 'a.py:3')
    assert route.brief_defect_claim('BRIEF DEFECT: "keep blend_export.py unchanged\\" refuted by a.py:3',
                                    item) is None


def test_brief_defect_on_a_later_slices_work_is_not_taken_when_the_test_is_deferred():
    # bug 20261211-055216-VoiceCloner: s1 of a split cited the run test script, which reads a doc s2 owns; the test
    # runs after s2, so the claim is not a brief defect: the worker is told so and the slice goes on
    inv = 'Must not change: any file outside this slice\'s files_owned.'
    eng, fake = engine(fallback_ok=lambda: False, diff_files=lambda s: {'files': [], 'text': ''})
    eng.request_test, eng.later_owned = 'bash docs/plans/s1-test.sh', ['docs/plans/spike.md']
    fake.replies['worker'] = 'Ownership gap.\nBRIEF DEFECT: "%s" refuted by docs/plans/s1-test.sh:13' % inv
    eng.cite_line = lambda it, rel, n: True
    res = eng.run_slice(sl('ui'), 'hard', invariants=[inv], test_cmd=None, test_deferred=True)
    assert res['status'] != 'brief_defect', res
    assert not any(r['kind'] == 'brief_defect' for r in eng.refusals), eng.refusals
    workers = [p for p in fake.payloads if p['agent'] == 'worker']
    assert len(workers) > 1, res
    first, retry = workers[0], workers[1]
    assert 'docs/plans/spike.md' in first['test_deferred'] and 'bash docs/plans/s1-test.sh' in first['test_deferred']
    assert any('not taken' in d and 'part of the run test' in d for d in retry['previous']['defects']), retry
    # the same claim with the test running on this slice is still a brief defect
    eng, fake = engine(fallback_ok=lambda: False, diff_files=lambda s: {'files': [], 'text': ''})
    eng.request_test, eng.later_owned = 'bash docs/plans/s1-test.sh', []
    fake.replies['worker'] = 'BRIEF DEFECT: "%s" refuted by docs/plans/s1-test.sh:13' % inv
    eng.cite_line = lambda it, rel, n: True
    res = eng.run_slice(sl('ui'), 'hard', invariants=[inv], test_cmd='bash docs/plans/s1-test.sh')
    assert res['status'] == 'brief_defect', res
    # deferred_claim: a later slice's file (path or glob), the run test, or neither
    assert route.deferred_claim('docs/plans/spike.md:3', 't', ['./docs/plans/spike.md'])
    assert route.deferred_claim('native/x.patch:1', '', ['native/*.patch'])
    assert route.deferred_claim('src/a.py:2', 'bash t.sh', ['docs/b.md']) is None
    # T-0230: the slice's own line names the later slice's file, so the claim is about this contract
    assert route.deferred_claim('src/bind.rs:93', '', ['src/bind.rs'], 'src/bind.rs must still compile untouched') is None
    assert route.deferred_claim('src/bind.rs:93', '', ['src/bind.rs'], 'parse() returns a dict')


def test_worker_brief_defect_without_a_valid_citation_is_an_ordinary_attempt():
    item = dict(sl('ui'), acceptance=['parse() already returns a dict'])
    for reply, cite in (('BRIEF DEFECT: "a line the contract never had" refuted by a.py:3', True),
                        ('BRIEF DEFECT: "parse() already returns a dict" refuted by the code', True),
                        ('BRIEF DEFECT: "parse() already returns a dict" refuted by a.py:900', False)):
        eng, fake = engine(fallback_ok=lambda: False)
        fake.replies['worker'] = reply
        eng.cite_line = lambda it, rel, n, ok=cite: ok
        res = eng.run_slice(item, 'hard', test_cmd='t')
        assert res['status'] != 'brief_defect', (reply, res)
        assert not any(r['kind'] == 'brief_defect' for r in eng.refusals), (reply, eng.refusals)
    assert route.brief_defect_claim('BRIEF DEFECT: "Parse()  already\nreturns a dict" refuted by `src/a.py:7`',
                                    item) is None   # a quote spans one line only
    assert route.brief_defect_claim('BRIEF DEFECT: "PARSE() already returns  a dict" refuted by `src/a.py:7`',
                                    item) == ('PARSE() already returns  a dict', 'src/a.py:7')


def test_other_token_caps_are_held_with_cap_true_and_carbon_seat_applies():
    # model_quota (<model>_unavailable)
    eng, fake = engine(fallback_ok=lambda: False)
    fake.errors[G] = ['model_quota']
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'needs_fallback_approval' and res['fallback']['cap'] is True, res
    assert res['fallback']['reason'] == 'neon_unavailable' and fake.of('worker') == [], (res, fake.calls)
    # fable_cap
    # owner choice A, worker only: the worker's table pick of Fable runs over the cap; a Fable reached
    # as a fallback (table pick Opus, not runnable) is still held with cap True
    eng, fake = engine(fallback_ok=lambda: False)
    eng.health.add_tokens(A, 'fable', 1000)
    res = eng.run_slice(sl('long_job'), 'frontier', test_cmd='t')
    assert res['status'] != 'needs_fallback_approval', res.get('fallback')
    assert fake.of('worker') and fake.of('worker')[0][1] == 'claude-fable-5-2', fake.calls
    eng, fake = engine(fallback_ok=lambda: False)
    eng.health.add_tokens(A, 'fable', 1000)
    eng.health.set_model('opus', False)
    try:
        eng.call('worker', [route.E('opus', 'high'), route.E('fable', 'medium'), route.E('sol', 'high')], {})
        raise AssertionError('expected FallbackHeld')
    except route.FallbackHeld as held:
        assert held.info['cap'] is True, held.info
        assert held.info['from'] == 'fable' and held.info['reason'] == 'fable_cap', held.info
    assert fake.of('worker') == [], fake.calls
    # gate closed on debug + has_carbon keeps the CARBON seat across attempts 1, 2, 3
    eng, fake = engine(fallback_ok=lambda: False, shell_code=1, has_carbon=True)
    res = eng.run_slice(sl('debug'), 'hard', test_cmd='t')
    assert res['models'] == ['carbon', 'carbon', 'carbon'] and res['action'] == 'split_or_replan', res
    assert fake.of('worker') == [(G, 'gemini-4-carbon', 'high')] * 3, fake.calls
    # quota on attempt 2 preserves cap reason instead of overwriting with prior attempt defects
    eng, fake = engine(fallback_ok=lambda: False, shell_code=1)
    calls = [0]

    def worker_reply(payload, n):
        calls[0] += 1
        if calls[0] == 1:
            fake.errors[G] = ['quota']
        return json.dumps({'slice_id': 's1', 'hypothesis': 'h', 'files_changed': [], 'notes': ''})
    fake.replies['worker'] = worker_reply
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'needs_fallback_approval' and res['models'] == ['neon'], res
    assert res['fallback']['reason'] == 'quota' and res['fallback']['cap'] is True, res['fallback']


# ---- owner 2026-11-20 (CP177 gates b and c): the free lane checks the brief and blames a judge fail ----

def test_brief_check_runs_only_on_the_free_lane():
    eng, fake = engine()
    fake.replies['brief_check'] = json.dumps({'ok': False, 'problems': ['acceptance needs b.py, not owned']})
    problems, note = eng.check_brief(sl(), ['i'], ['n'], [{'path': 'a.py', 'text': 'x = 1'}])
    assert problems == ['acceptance needs b.py, not owned'] and note is None, (problems, note)
    assert fake.of('brief_check') == [(F, 'gemini-3.5-flash-lite', 'low')], fake.calls
    assert fake.payloads[0]['files'] == [{'path': 'a.py', 'text': 'x = 1'}]
    assert 'pinning_tests' not in fake.payloads[0]


def test_brief_check_gets_pinning_tests_and_checks_them_for_secrets():
    # bug 20261202-013436: an unowned test that pins the changed behaviour must reach the free check
    eng, fake = engine()
    fake.replies['brief_check'] = json.dumps({'ok': False, 'problems': ['tests/t.py:9 pins 2 calls']})
    pin = {'path': 'tests/t.py', 'test': 'test_pin', 'symbols': ['foo_bar'], 'text': '9: assert len(calls) == 2'}
    problems, note = eng.check_brief(sl(), [], [], [], [], [pin])
    assert problems == ['tests/t.py:9 pins 2 calls'] and fake.payloads[0]['pinning_tests'] == [pin], fake.payloads
    eng, fake = engine()
    problems, note = eng.check_brief(sl(), [], [], [], [], [dict(pin, text='API_KEY = "sk-live-abcdefghijklmnop1234"')])
    assert problems == [] and 'skipped' in note and fake.calls == [], (note, fake.calls)


def test_brief_check_skips_with_a_note_and_never_falls_back_to_a_paid_lab():
    eng, fake = engine()
    exhaust(eng, F)
    problems, note = eng.check_brief(sl(), [], [], [])
    assert problems == [] and 'skipped' in note and fake.calls == [], (note, fake.calls)
    eng, fake = engine()
    problems, note = eng.check_brief(sl(), [], [], [{'path': 'a.py', 'text': 'API_KEY = "sk-live-abcdefghijklmnop1234"'}])
    assert problems == [] and 'skipped' in note and fake.calls == [], (note, fake.calls)
    eng, fake = engine()      # run_only text is sent too (bug 20261201-032112), so it is checked for secrets
    problems, note = eng.check_brief(sl(), [], [], [], [{'path': 'b.py', 'text': 'API_KEY = "sk-live-abcdefghijklmnop1234"'}])
    assert problems == [] and 'skipped' in note and fake.calls == [], (note, fake.calls)
    eng, fake = engine()
    fake.replies['brief_check'] = 'garbage'
    problems, note = eng.check_brief(sl(), [], [], [])
    assert problems == [] and 'skipped' in note, note


def test_brief_check_drops_an_invariant_only_problem_about_files_another_slice_owns():
    item = dict(sl('edit'), goal='Add the tasks CLI command to cli/tasks.py', files_owned=['cli/tasks.py'],
                acceptance=['python3 cli/tasks.py --help exits 0'])
    inv = ['Rooms schema lives in acme/schema/06_rooms.sql and the server API serves /tasks']
    eng, fake = engine()
    fake.replies['brief_check'] = json.dumps({'ok': False, 'problems': [
        {'problem': 'Invariant requires editing acme/schema/06_rooms.sql, not in files_owned',
         'quote': 'Rooms schema lives in acme/schema/06_rooms.sql'},
        {'problem': 'Invariant asks for the server API, e.g. a route, which cli/tasks.py cannot serve alone',
         'quote': 'the server API serves /tasks'},
        {'problem': 'goal contradicts acceptance', 'quote': 'python3 cli/tasks.py --help exits 0'},
    ]})
    problems, note = eng.check_brief(item, inv, [], [{'path': 'cli/tasks.py', 'text': ''}])
    assert note is None, note
    assert problems == ['Invariant asks for the server API, e.g. a route, which cli/tasks.py cannot serve alone',
                        'goal contradicts acceptance'], problems
    assert route._outside_owned('needs api/server.py', {'cli/tasks.py'})
    assert not route._outside_owned('e.g. cli/tasks.py lacks x', {'cli/tasks.py'})


def test_brief_check_drops_a_false_contains_claim_and_an_unquoted_problem():
    # bug 20261203-010116: the checker read the file's current text as the goal's target
    item = dict(sl(), goal='cli/mobe2e.py error reads "no local identity; register or restore recovery"',
                acceptance=['! git grep -nIi -e password -e upgrade -- cli README.md'])
    files = [{'path': 'cli/mobe2e.py', 'text': 'die("no local identity; register, upgrade, or restore recovery")'}]
    false = ('Acceptance line 3 contradicts the goal stating that the error message reads "no local identity; '
             'register or restore recovery" (which contains "upgrade")')
    eng, fake = engine()
    fake.replies['brief_check'] = json.dumps({'ok': False, 'problems': [
        false, {'problem': 'README mentions upgrade', 'quote': 'upgrade in the roadmap'},
        {'problem': 'no quote at all', 'quote': ''}]})
    problems, note = eng.check_brief(item, [], [], files)
    assert problems == [] and note is None, (problems, note)
    eng, fake = engine()      # a true claim with a quote the brief or files hold stays
    fake.replies['brief_check'] = json.dumps({'ok': False, 'problems': [
        {'problem': 'the current message has upgrade; fine', 'quote': 'register, upgrade, or restore'},
        'error message "register, upgrade, or restore recovery" contains "upgrade"']})
    problems, note = eng.check_brief(item, [], [], files)
    assert problems == ['the current message has upgrade; fine',
                        'error message "register, upgrade, or restore recovery" contains "upgrade"'], problems


def test_brief_check_drops_an_invented_hit_of_a_negated_grep_the_goal_removes():
    # bug 20261203-011227: every current hit is a line the goal changes, so the claim is false
    line = '! git grep -nIi -e password -e upgrade -- cli README.md'
    hits = [{'acceptance': line, 'patterns': ['password', 'upgrade'], 'paths': ['cli', 'README.md'],
             'hits': [{'path': 'README.md', 'line': 79, 'text': 'upgrade', 'goal_changes_it': True}]}]
    claim = 'The goal only removes upgrade from line 79 of README.md, leaving upgrade in the README.md roadmap'
    eng, fake = engine()
    fake.replies['brief_check'] = json.dumps({'ok': False, 'problems': [claim, 'acceptance 2 names no test']})
    problems, note = eng.check_brief(sl(), [], [], [], [], [], hits)
    assert problems == ['acceptance 2 names no test'] and fake.payloads[0]['grep_hits'] == hits, problems
    hits[0]['hits'].append({'path': 'cli/x.py', 'line': 3, 'text': 'upgrade', 'goal_changes_it': False})
    eng, fake = engine()      # a hit the goal leaves: the claim stands
    fake.replies['brief_check'] = json.dumps({'ok': False, 'problems': [claim]})
    problems, note = eng.check_brief(sl(), [], [], [], [], [], hits)
    assert problems == [claim], problems


def test_brief_check_provider_error_retries_once_then_skips_instead_of_stopping():
    # CP208: the gemini CLI's 'Incomplete JSON segment at the end' (kind 'other') stopped whole route runs.
    eng, fake = engine()
    fake.errors[F] = [('other', 'Incomplete JSON segment at the end')]
    fake.replies['brief_check'] = json.dumps({'ok': True, 'problems': []})
    problems, note = eng.check_brief(sl(), [], [], [])
    assert problems == [] and note is None and len(fake.of('brief_check')) == 1, (note, fake.calls)
    eng, fake = engine()
    fake.errors[F] = [('other', 'Incomplete JSON segment at the end')] * 2
    problems, note = eng.check_brief(sl(), [], [], [])
    assert problems == [] and 'skipped' in note and 'Incomplete JSON' in note and fake.calls == [], (note, fake.calls)


def test_judge_fail_blamed_on_the_brief_stops_the_slice_without_another_model():
    eng, fake = engine(fallback_ok=lambda: False, diff_files=lambda s: {'files': list(s['files_owned']), 'text': '+open("fixtures/unowned.json")'})
    fake.judge = 'fail'
    fake.replies['fault'] = json.dumps({'fault': 'brief', 'why': 'acceptance asks for a file outside files_owned',
                                        'evidence': 'open("fixtures/unowned.json")'})
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'brief_defect' and res['attempts'] == 1, res
    assert 'outside files_owned' in res['fault'] and len(fake.of('worker')) == 1, res
    assert fake.of('fault') == [(F, 'gemini-3.5-flash-lite', 'low')]


def test_test_command_not_found_stops_after_one_attempt_without_triage():
    # a bug: 'cargo: command not found' (exit 127) ran three worker attempts with triage
    for code, word in ((127, 'not found'), (126, 'not executable')):
        eng, fake = engine(diff_files=lambda s: {'files': list(s['files_owned']), 'text': '+x'})
        eng.shell = lambda cmd, c=code: (c, 'Compiling\n/usr/bin/bash: line 1: cargo: command not found\n')
        res = eng.run_slice(sl('ui'), 'hard', test_cmd='cd native && cargo test')
        assert res['status'] == 'brief_defect' and res['attempts'] == 1, res
        assert len(fake.of('worker')) == 1 and fake.of('triage') == [] and fake.of('judge') == [], fake.calls
        assert ('exit %d' % code) in res['fault'] and 'cargo: command not found' in res['fault'], res
        assert res['tests'] == {'cmd': 'cd native && cargo test', 'status': 'not_run'}, res
        assert word in res['defects'][0], res
    eng, fake = engine(diff_files=lambda s: {'files': list(s['files_owned']), 'text': '+x'})
    eng.shell = lambda cmd: (1, 'assertion failed')
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['attempts'] > 1 and res['tests']['status'] == 'fail' and fake.of('triage'), res
    # a script the worker itself wrote (named in the diff) giving 127 is a worker fault: retried, not a brief defect
    eng, fake = engine(diff_files=lambda s: {'files': ['tools/run_tests.sh'], 'text': '+x'})
    eng.shell = lambda cmd: (126, 'bash: ./tools/run_tests.sh: Permission denied')
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='./tools/run_tests.sh')
    assert 'could not run' not in str(res.get('fault')) and len(fake.of('worker')) > 1, res


def test_judge_fail_blamed_on_the_model_or_unclassified_takes_the_next_attempt():
    for reply in (json.dumps({'fault': 'model', 'why': 'w'}), 'garbage', None):
        eng, fake = engine(fallback_ok=lambda: False)
        fake.judge = 'fail'
        if reply is None:
            exhaust(eng, F)
        else:
            fake.replies['fault'] = reply
        res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
        assert res['status'] != 'needs_fallback_approval' and res['status'] == 'failed', (reply, res)
        assert res['action'] == 'split_or_replan', (reply, res)
        assert res['models'] == ['neon', 'neon', 'neon'] and res['attempts'] == 3, (reply, res)
        assert fake.of('worker') == [(G, 'gemini-4-neon', 'high')] * 3, (reply, fake.calls)
        assert not [c for c in fake.calls if c[0] == 'fault' and c[1] != F], fake.calls



def test_judge_fail_with_only_nits_is_a_pass_and_keeps_the_nits():
    # bug 1.0.207: three correct attempts failed on nits, 1.6M Claude tokens
    eng, fake = engine(fallback_ok=lambda: False)
    fake.replies['judge'] = json.dumps({'verdict': 'fail', 'defects': [], 'nits': ['nbsp split', ' ']})
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['review'] == 'pass' and res['attempts'] == 1, res
    assert res['nits'] == ['nbsp split'] and res['defects'] == [], res
    eng, fake = engine(fallback_ok=lambda: False)
    fake.replies['judge'] = json.dumps({'verdict': 'fail', 'defects': [{'defect': 'goal a missing', 'where': 'a.py:1', 'to_pass': 'fix it', 'quote': 'works as asked'}], 'nits': ['n']})
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    # item 7: Opus failed and the gate is closed: the move to Neon is held for the owner's Fallback click
    assert res['status'] == 'needs_fallback_approval' and res['fallback']['reason'] == 'opus_once', res
    assert res['defects'] == ['a.py:1: goal a missing (to pass: fix it)'], res


def test_vague_judge_fail_is_reasked_once_then_unverified_and_every_refusal_is_recorded():
    # owner 2026-11-30 (refusal notice): defect, where (file:line or test) and to_pass per defect, or no fail
    asks = []
    eng, fake = engine(fallback_ok=lambda: False)
    def judge(p, n):
        asks.append(p)
        return json.dumps({'verdict': 'fail', 'defects': ['looks wrong']})
    fake.replies['judge'] = judge
    log = os.path.join(tempfile.mkdtemp(), 'refusals.jsonl')
    eng.refusal_log = log
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert len(asks) == 2 and asks[1].get('instruction') == route.JUDGE_SPECIFIC, asks
    assert res['status'] == 'done' and res['review'] == 'unverified' and res['defects'] == [route.JUDGE_VAGUE], res
    assert eng.refusals == [] and not os.path.exists(log)
    eng, fake = engine(fallback_ok=lambda: False)     # vague and no test: kept for the owner, no next attempt
    fake.replies['judge'] = judge
    res = eng.run_slice(sl('edit'), 'scoped')
    assert res['attempts'] == 1 and res['action'] == 'needs_test_or_judge' and res['status'] != 'done', res
    # a vague answer that becomes specific on the re-ask is a fail with records
    eng, fake = engine(fallback_ok=lambda: False)
    eng.refusal_log = log
    fake.replies['judge'] = lambda p, n: json.dumps({'verdict': 'fail', 'defects': (
        [{'defect': 'off by one', 'where': 'test_a', 'to_pass': 'use <=', 'quote': 'works as asked'}] if 'instruction' in p else ['vague'])})
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'needs_fallback_approval' and res['defects'] == ['test_a: off by one (to pass: use <=)'], res
    recs = [json.loads(l) for l in open(log)]
    assert recs and all(r['kind'] == 'judge_fail' and r['where'] == 'test_a' and r['to_pass'] == 'use <='
                        for r in recs) and len(recs) == res['attempts'], recs
    assert route.judge_defects({'defects': [{'defect': 'x', 'where': 'somewhere', 'to_pass': 'y'}]}) is None
    assert route.judge_defects({'defects': []}) is None


def test_test_fail_and_stray_writes_are_recorded_with_where_and_to_pass():
    eng, fake = engine(fallback_ok=lambda: False)
    eng.shell = lambda cmd: (1, 'FAILED test_x - assert 1 == 2')
    eng.triage = lambda code, log, cmd=None: {'status': 'fail', 'frame': 'tests/t.py:9 test_x assert 1 == 2'}
    eng.fault = lambda *a, **k: ('model', 'w')
    eng.run_slice(sl('edit'), 'scoped', test_cmd='pytest')
    rec = eng.refusals[0]
    assert rec['kind'] == 'test_fail' and rec['where'] == 'pytest: tests/t.py:9 test_x assert 1 == 2' \
        and rec['to_pass'] == 'make `pytest` exit 0', rec


@sonnet_first
def test_codex_first_above_the_week_line_puts_sol_in_claude_cells_only():
    eng, fake = engine(fallback_ok=lambda: False, codex_first=lambda: True)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert fake.of('worker')[0][1] == 'gpt-6.2-sol' and res['author'] == 'sol', (res, fake.calls)
    assert fake.of('judge')[0][0] == A, fake.calls   # an openai author is judged by another lab
    eng, fake = engine(fallback_ok=lambda: False, codex_first=lambda: True, off={O})
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert fake.of('worker')[0][0] == A, fake.calls   # Codex off by hand: the table as written
    eng, fake = engine(fallback_ok=lambda: False, codex_first=lambda: False)
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert fake.of('worker')[0][0] == A, fake.calls
    assert route.table_cell('ui', 1, True)['model'] == 'neon'   # a non-Claude cell is kept


@sonnet_first
def test_claude_cap_stops_a_worker_call_on_claude_before_it_passes_the_cap():
    # bug 1.0.208 (2026-11-24, owner: "make sure that this never happends again"): 1.6M Claude tokens, one slice
    def spent(eng, tokens, agent='worker'):
        eng.ledger.calls.append({'agent': agent, 'provider': A, 'model': 'sonnet', 'tokens': tokens})
    eng, fake = engine(fallback_ok=lambda: False, claude_cap=300000)
    spent(eng, 200000)      # 200k used + about 200k next > 300k: stop before the call
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'budget_stop' and not fake.of('worker'), (res, fake.calls)
    assert res['budget'] == {'agent': 'worker', 'model': 'sonnet', 'used': 200000, 'next': 200000, 'cap': 300000}
    eng, fake = engine(fallback_ok=lambda: False, claude_cap=300000)
    spent(eng, 100000)
    spent(eng, 150000, agent='router')     # 250k used (router counts) + about 100k next worker = 350k: stop
    assert eng.run_slice(sl('edit'), 'scoped', test_cmd='t')['status'] == 'budget_stop'
    eng, fake = engine(fallback_ok=lambda: False, claude_cap=300000)
    spent(eng, 100000)      # 100k + 100k fits: the worker runs
    assert eng.run_slice(sl('edit'), 'scoped', test_cmd='t')['status'] == 'done' and fake.of('worker')
    eng, fake = engine(fallback_ok=lambda: False, claude_cap=300000, codex_first=lambda: True)
    spent(eng, 400000)      # the cap counts Claude only: a Sol worker still runs
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['author'] == 'sol', (res, fake.calls)
    eng, fake = engine(fallback_ok=lambda: False)
    spent(eng, 10 ** 7)     # no cap given: the walk as before
    assert eng.run_slice(sl('edit'), 'scoped', test_cmd='t')['status'] == 'done'
    eng, fake = engine(claude_cap=300000)
    spent(eng, 300000, agent='planner')
    try:
        eng.call('planner', route.agent_candidates('planner'), {'task': 'plan'})
        assert False, 'planner on Claude past the cap must stop'
    except route.BudgetStop as stop:
        assert stop.info['agent'] == 'planner' and stop.info['used'] == 300000
    # owner 2026-11-29: cache reads count 0.1 toward the cap. 250k raw, 200k of it cache reads = 70k; 70k + 70k fits
    eng, fake = engine(fallback_ok=lambda: False, claude_cap=300000)
    eng.ledger.calls.append({'agent': 'worker', 'provider': A, 'model': 'sonnet', 'tokens': 250000, 'cached': 200000})
    assert eng.run_slice(sl('edit'), 'scoped', test_cmd='t')['status'] == 'done' and fake.of('worker')


def test_claude_shared_two_runs_budget_stop():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        fake = Fake()
        now = time.time()
        with patch.object(route.time, 'time', side_effect=[now, now + 1]):
            first = route.Router(lambda *_: {'tokens_in': 190000, 'tokens_out': 10000}, claude_shared=path)
            second = route.Router(fake, claude_cap=300000, claude_shared=path)
        cands = [route.E('sonnet', 'high')]
        first.call('worker', cands, {})
        second.ledger.calls.append({'agent': 'worker', 'provider': A, 'model': 'sonnet', 'tokens': 150000})
        try:
            second.call('worker', cands, {})
        except route.BudgetStop as stop:
            assert stop.info['others'] == 200000
            assert '(other live runs 200000, shared total 350000)' in str(stop), str(stop)
        else:
            assert False, 'shared Claude usage must stop the second run'
        assert not fake.calls


def test_claude_shared_ignores_dead_pid_and_stale():
    pid = os.getpid()
    dead_pid = pid + 1
    kill = os.kill

    def check_pid(candidate, sig):
        if candidate == dead_pid:
            raise ProcessLookupError
        return kill(candidate, sig)

    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        now = time.time()
        with open(path, 'w') as f:
            json.dump({'dead': {'pid': dead_pid, 'used': 100, 'ts': now},
                       'stale': {'pid': pid, 'used': 200, 'ts': now - 7 * 3600}}, f)
        with patch.object(route.os, 'kill', side_effect=check_pid):
            assert route.claude_shared_used(path, 'current', now=now) == 0
            assert route.claude_shared_used(path, 'current', used=300, now=now) == 0
        with open(path) as f:
            assert json.load(f) == {'current': {'pid': pid, 'used': 300, 'ts': now}}


def test_claude_shared_missing_or_broken_file_is_empty():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        assert route.claude_shared_used(path, 'current') == 0
        for broken in ('{invalid', '[]'):
            with open(path, 'w') as f:
                f.write(broken)
            assert route.claude_shared_used(path, 'current') == 0


def test_claude_left_in_payload():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        cap, used, others = 300000, 50000, 70000
        route.claude_shared_used(path, 'other', used=others)
        fake = Fake()
        router = route.Router(fake, claude_cap=cap, claude_shared=path)
        router.ledger.calls.append({'agent': 'worker', 'provider': A, 'model': 'sonnet', 'tokens': used})
        router.call('worker', [route.E('sonnet', 'high')], {})
        assert fake.payloads[-1]['claude_left'] == cap - used - others


def test_router_without_claude_shared_unchanged():
    with tempfile.TemporaryDirectory() as directory:
        cwd = os.getcwd()
        os.chdir(directory)
        try:
            router = route.Router(Fake(), claude_cap=300000)
            assert router.claude_shared is None
            pid, millis = router.run_id.split('-')
            assert pid == str(os.getpid()) and millis.isdecimal()
            router.call('worker', [route.E('sonnet', 'high')], {})
            assert not os.listdir(directory)
        finally:
            os.chdir(cwd)


def test_shared_used_skips_bad_entries():
    pid = os.getpid()
    now = time.time()
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        payload = {
            'good': {'pid': pid, 'used': 1200, 'ts': now},
            'not_dict_none': None,
            'not_dict_list': [1, 2, 3],
            'not_dict_int': 42,
            'not_dict_str': 'bad',
            'missing_pid': {'used': 500, 'ts': now},
            'missing_ts': {'pid': pid, 'used': 500},
            'missing_used': {'pid': pid, 'ts': now},
            'bool_pid': {'pid': True, 'used': 500, 'ts': now},
            'bool_ts': {'pid': pid, 'used': 500, 'ts': True},
            'bool_used': {'pid': pid, 'used': True, 'ts': now},
            'false_used': {'pid': pid, 'used': False, 'ts': now},
            'str_pid': {'pid': str(pid), 'used': 500, 'ts': now},
            'zero_pid': {'pid': 0, 'used': 500, 'ts': now},
            'neg_pid': {'pid': -5, 'used': 500, 'ts': now},
            'str_ts': {'pid': pid, 'used': 500, 'ts': 'now'},
            'str_used': {'pid': pid, 'used': '500', 'ts': now},
        }
        with open(path, 'w') as f:
            json.dump(payload, f)
        assert route.claude_shared_used(path, 'current', now=now) == 1200
        assert route.claude_shared_used(path, 'current', used=300, now=now) == 1200
        with open(path) as f:
            data = json.load(f)
        assert set(data.keys()) == {'good', 'current'}, data
        assert data['current']['used'] == 300


def test_shared_used_bad_file_no_raise():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        assert route.claude_shared_used(path, 'current') == 0
        for raw in ('', '{not json', '[]', '123', '"hello"', 'null', 'true'):
            with open(path, 'w') as f:
                f.write(raw)
            assert route.claude_shared_used(path, 'current') == 0
        assert route.claude_shared_used(directory, 'current') == 0


def test_shared_used_publishes_used():
    now = time.time()
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        assert route.claude_shared_used(path, 'r1', used=10000, now=now) == 0
        assert route.claude_shared_used(path, 'r2', used=25000, now=now) == 10000
        assert route.claude_shared_used(path, 'r1', now=now) == 25000
        assert route.claude_shared_used(path, 'r2', now=now) == 10000
        assert route.claude_shared_used(path, 'r1', used=40000, now=now) == 25000
        assert route.claude_shared_used(path, 'r2', now=now) == 40000
        with open(path) as f:
            data = json.load(f)
        assert data['r1']['used'] == 40000 and data['r1']['pid'] == os.getpid()
        assert data['r2']['used'] == 25000


def test_payload_has_cap_keys():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        cap, used, others = 300000, 40000, 60000
        route.claude_shared_used(path, 'other', used=others)
        fake = Fake()
        eng = route.Engine(fake, claude_cap=cap, claude_shared=path)
        eng.ledger.calls.append({'agent': 'worker', 'provider': A, 'model': 'sonnet', 'tokens': used})
        eng.call('worker', [route.E('sonnet', 'high')], {})
        p = fake.payloads[-1]
        assert p['claude_left'] == cap - used - others
        assert p['claude_cap'] == cap
        assert p['claude_base'] == used
        assert p['claude_shared_path'] == path
        assert p['claude_run_id'] == eng.run_id
        eng.call('worker', [route.E('sol', 'high')], {})
        non_a = fake.payloads[-1]
        for key in ('claude_left', 'claude_cap', 'claude_base', 'claude_shared_path', 'claude_run_id'):
            assert key not in non_a, non_a


def test_try_recomputes_budget_each_call():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        seen = []
        waits = []

        def client(provider, model, effort, payload):
            seen.append((payload['claude_left'], payload['claude_base']))
            n = len(seen)
            if n == 1:
                raise route.ProviderError('transient', 'stream reading error: unexpected EOF',
                                          info={'claude_tokens': 20000})
            if n == 2:
                route.claude_shared_used(path, 'other', used=15000)
                raise route.ProviderError('transient', 'stream reading error: unexpected EOF',
                                          info={'claude_tokens': 30000})
            return {'text': 'ok', 'tokens_in': 100, 'tokens_out': 50}

        eng = route.Engine(client, sleep=waits.append, claude_cap=300000, claude_shared=path)
        eng.call('worker', [route.E('sonnet', 'high')], {})
        assert len(seen) == 3, seen
        assert [s[0] for s in seen] == [300000, 280000, 235000], seen
        assert len({s[0] for s in seen}) == 3, seen
        assert [s[1] for s in seen] == [0, 20000, 50000], seen
        assert waits == [30, 60], waits


def test_try_budgetstop_before_rerun():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        calls = []

        def eof_client(provider, model, effort, payload):
            calls.append(payload['claude_left'])
            route.claude_shared_used(path, 'other', used=260000)
            raise route.ProviderError('transient', 'unexpected EOF', info={'claude_tokens': 50000})

        eng = route.Engine(eof_client, sleep=lambda s: None, claude_cap=300000, claude_shared=path)
        try:
            eng.call('worker', [route.E('sonnet', 'high')], {})
            assert False, 'BudgetStop must fire before EOF rerun'
        except route.BudgetStop as stop:
            assert len(calls) == 1, calls
            assert stop.info['used'] == 50000 and stop.info['others'] == 260000, stop.info

    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        calls = []

        def rate_client(provider, model, effort, payload):
            calls.append(payload['claude_left'])
            route.claude_shared_used(path, 'other', used=300000)
            raise route.ProviderError('rate', '429 too many requests')

        eng = route.Engine(rate_client, sleep=lambda s: None, claude_cap=300000, claude_shared=path)
        try:
            eng.call('worker', [route.E('sonnet', 'high')], {})
            assert False, 'BudgetStop must fire before rate retry'
        except route.BudgetStop as stop:
            assert len(calls) == 1, calls
            assert stop.info['others'] == 300000, stop.info


@sonnet_first
def test_partial_tokens_ledgered_on_error():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        fake = Fake()

        def timeout_call(provider, model, effort, payload):
            if provider == A:
                raise route.ProviderError('other', 'timeout after 1800 s (code 124)',
                                          info={'claude_tokens': 42000})
            return Fake.__call__(fake, provider, model, effort, payload)

        eng, _ = engine(timeout_call, fallback_ok=lambda: False, claude_cap=300000, claude_shared=path)
        published = []
        orig_record = eng._record_claude_shared

        def spy_record(provider):
            if provider == A:
                published.append(sum(c.get('tokens') or 0 for c in eng.ledger.calls if c.get('provider') == A))
            return orig_record(provider)

        eng._record_claude_shared = spy_record
        res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
        assert res['status'] == 'needs_fallback_approval', res
        anth = [c for c in eng.ledger.calls if c.get('provider') == A]
        assert len(anth) == 1 and anth[0]['tokens'] == 42000, anth
        assert published == [42000], published
        assert route.claude_shared_used(path, 'observer') == 42000

    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')

        def idle_kill(provider, model, effort, payload):
            raise route.ProviderError('other', 'idle kill after 600 s', info={'claude_tokens': 18000})

        eng = route.Engine(idle_kill, sleep=lambda s: None, claude_cap=300000, claude_shared=path)
        published = []
        orig_record = eng._record_claude_shared

        def spy_record(provider):
            if provider == A:
                published.append(provider)
            return orig_record(provider)

        eng._record_claude_shared = spy_record
        try:
            eng.call('worker', [route.E('sonnet', 'high')], {})
            assert False, 'idle kill must raise ProviderError'
        except route.ProviderError:
            pass
        anth = [c for c in eng.ledger.calls if c.get('provider') == A]
        assert len(anth) == 1 and anth[0]['tokens'] == 18000, anth
        assert len(published) == 1, published
        assert route.claude_shared_used(path, 'observer') == 18000

    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        seen_during_sleep = []
        attempts = [0]

        def eof_once(provider, model, effort, payload):
            attempts[0] += 1
            if attempts[0] == 1:
                raise route.ProviderError('transient', 'unexpected EOF', info={'claude_tokens': 25000})
            return {'text': 'ok', 'tokens_in': 100, 'tokens_out': 50}

        def check_sleep(wait):
            seen_during_sleep.append(route.claude_shared_used(path, 'observer'))

        eng = route.Engine(eof_once, sleep=check_sleep, claude_cap=300000, claude_shared=path)
        published = []
        orig_record = eng._record_claude_shared

        def spy_record(provider):
            if provider == A:
                published.append(sum(c.get('tokens') or 0 for c in eng.ledger.calls if c.get('provider') == A))
            return orig_record(provider)

        eng._record_claude_shared = spy_record
        eng.call('worker', [route.E('sonnet', 'high')], {})
        assert seen_during_sleep == [25000], seen_during_sleep
        assert published == [25000, 25150], published
        assert route.claude_shared_used(path, 'observer') == 25150


@sonnet_first
def test_partial_tokens_ledgered_on_budgetstop():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')

        def hit_cap(provider, model, effort, payload):
            raise route.BudgetStop({'agent': payload['agent'], 'model': model, 'used': 55000,
                                    'next': 0, 'cap': payload['claude_left'], 'in_call': True,
                                    'claude_tokens': 55000})

        eng, _ = engine(hit_cap, claude_cap=300000, claude_shared=path)
        published = []
        orig_record = eng._record_claude_shared

        def spy_record(provider):
            if provider == A:
                published.append(sum(c.get('tokens') or 0 for c in eng.ledger.calls if c.get('provider') == A))
            return orig_record(provider)

        eng._record_claude_shared = spy_record
        res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
        assert res['status'] == 'budget_stop', res
        anth = [c for c in eng.ledger.calls if c.get('provider') == A]
        assert len(anth) == 1 and anth[0]['tokens'] == 55000, anth
        assert published == [55000], published
        assert route.claude_shared_used(path, 'observer') == 55000


def test_run_drops_shared_entry_finally():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        route.claude_shared_used(path, 'other', used=70000)
        eng, _ = engine(claude_cap=300000, claude_shared=path)

        def body():
            eng.call('worker', [route.E('sonnet', 'high')], {})
            assert route.claude_shared_used(path, 'other') == 150
            return 'ok'

        assert eng.run(body) == 'ok'
        with open(path) as f:
            data = json.load(f)
        assert eng.run_id not in data and 'other' in data and data['other']['used'] == 70000, data

    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'claude.json')
        route.claude_shared_used(path, 'other', used=80000)
        eng, _ = engine(claude_cap=300000, claude_shared=path)

        def boom():
            eng.call('worker', [route.E('sonnet', 'high')], {})
            raise RuntimeError('boom')

        try:
            eng.run(boom)
            assert False, 'exception must propagate'
        except RuntimeError as err:
            assert str(err) == 'boom'
        with open(path) as f:
            data = json.load(f)
        assert eng.run_id not in data and 'other' in data and data['other']['used'] == 80000, data

    with tempfile.TemporaryDirectory() as directory:
        eng, _ = engine(claude_cap=300000, claude_shared=directory)
        assert eng.run(lambda: 'still-ok') == 'still-ok'
        with patch.object(route, 'claude_shared_drop', side_effect=OSError('disk full')):
            assert eng.run(lambda: 'masked-cleanup') == 'masked-cleanup'
            try:
                eng.run(lambda: (_ for _ in ()).throw(ValueError('orig')))
                assert False, 'original error must propagate'
            except ValueError as err:
                assert str(err) == 'orig'


@sonnet_first
def test_worker_call_that_never_ran_is_harness_bug_not_an_attempt():
    # bug 1.0.74: 0 tokens three times, then judged and blamed on the model
    eng, fake = engine(fallback_ok=lambda: False)
    fake.errors[A] = [('runner', 'claude -p ran no turn (0 tokens, exit 0)')]
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'harness_bug' and 'ran no turn' in res['harness_bug']['detail'], res
    assert fake.of('worker') == [] and fake.of('judge') == [] and res['models'] == [], (res, fake.calls)


def test_empty_diff_is_never_tested_judged_or_blamed():
    tested = []
    eng, fake = engine(diff_files=lambda s: {'files': [], 'text': ''})
    eng.shell = lambda cmd: tested.append(cmd) or (0, 'log')
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'failed' and res['attempts'] == 3 and res['defects'] == [route.NO_CHANGE], res
    assert fake.of('judge') == [] and fake.of('fault') == [] and fake.of('triage') == [] and tested == [], fake.calls
    previous = [p.get('previous') for p in fake.payloads if p['agent'] == 'worker'][1:]
    assert all(p['defects'] == [route.NO_CHANGE] for p in previous), previous

@sonnet_first
def test_worker_timeout_is_a_failed_attempt_and_the_next_row_runs():
    # bug 1.0.84: 'other timeout after 1800 s' escaped run_slice and stopped the run
    eng, fake = engine()
    fake.errors[A] = [('other', 'timeout after 1800 s')]
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['attempts'] == 2, res
    assert res['models'][0] == 'sonnet' and res['models'][1] != 'sonnet', res
    previous = [p.get('previous') for p in fake.payloads if p['agent'] == 'worker'][0]
    assert 'timeout after 1800 s' in previous['defects'][0] and 'sonnet' in previous['defects'][0], previous
    failed = [c for c in eng.ledger.calls if c.get('error')]
    assert failed and failed[0]['model'] == 'sonnet' and 'anthropic' in failed[0]['error'], eng.ledger.calls


@sonnet_first
def test_provider_cut_that_left_a_diff_is_tested_and_judged_not_dropped():
    # bug 1.0.263 (2026-12-01, DEMO s4): agy ended a 25-minute call with a network error after writing 1,583 lines;
    # the diff was dropped untested and the run asked for a fallback. Now it is tested and judged, with no blind rerun.
    eng, fake = engine()
    tested = []
    eng.shell = lambda cmd: tested.append(cmd) or (0, 'log')
    fake.errors[A] = [('transient', 'There was a network issue connecting to the server', None, {'diff_left': True})]
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['attempts'] == 1 and res['models'] == ['sonnet'], res
    assert 't' in tested and fake.of('judge'), fake.calls
    assert any('tested and judged' in n for n in res.get('notes', [])), res
    assert not [c for c in eng.ledger.calls if c.get('stream_eof')], eng.ledger.calls
    assert [c for c in eng.ledger.calls if 'provider error after writing' in str(c.get('error'))], eng.ledger.calls


@sonnet_first
def test_provider_cut_with_no_diff_still_reruns_the_same_model():
    eng, fake = engine()
    fake.errors[A] = [('transient', 'stream reading error: unexpected EOF')]
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['models'] == ['sonnet'], res
    assert [c for c in eng.ledger.calls if c.get('stream_eof')], eng.ledger.calls


@sonnet_first
def test_worker_timeout_with_gate_closed_never_reruns_the_same_model():
    # bug 1.0.95: with the fallback gate closed every attempt used cell 1 and the same model
    # timed out three times (90 min, 0 tokens); now the failed model is skipped and the owner is asked
    eng, fake = engine(fallback_ok=lambda: False)
    fake.errors[A] = [('other', 'timeout after 1800 s')] * 3
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'needs_fallback_approval', res
    assert res['models'] == ['sonnet'] and res['fallback']['reason'] == 'sonnet_failed', res


def test_worker_models_that_all_fail_end_the_slice_without_repeats():
    eng, fake = engine()
    for lab in (A, O, G):
        fake.errors[lab] = [('other', 'timeout after 1800 s')] * 9
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res.get('action') == 'split_or_replan' and res['status'] == 'failed', res
    assert len(res['models']) == len(set(res['models'])), res
    assert any('no worker model left' in d for d in res['defects']) or res['attempts'] == 3, res


# ---- 1.0.214: a Claude judge when no other lab is on (public installs run on Claude only) ----

def _with_off(off, fn):
    import providers
    saved = providers.off_providers
    providers.off_providers = lambda: set(off)
    try:
        return fn()
    finally:
        providers.off_providers = saved


def test_judge_claude_when_labs_off():
    chain = _with_off({O, G}, lambda: route.judge_candidates(A))
    assert chain and all(c['provider'] == A for c in chain), chain
    assert chain[0]['model'] == route.CLAUDE_JUDGE['model'] == 'opus' and chain[0]['effort'] == 'high', chain


def test_judge_unchanged_when_lab_on():
    for author in (A, O, G):
        for tag, lane in ((None, None), ('refactor', 'hard'), ('edit', 'frontier')):
            got = _with_off(set(), lambda: route.judge_candidates(author, tag, lane))
            assert [c['model'] for c in got] != ['opus'] or author != A, got
    assert [c['model'] for c in _with_off(set(), lambda: route.judge_candidates(A))] == ['sol', 'neon']
    assert [c['model'] for c in _with_off({G}, lambda: route.judge_candidates(A))] == ['sol']


def test_no_unverified_when_claude_judges():
    eng, fake = engine(off={O, G})
    res = eng.run_slice(sl('edit'), 'scoped')
    assert route.UNVERIFIED not in res['defects'], res
    assert res['status'] == 'done' and res['review'] == 'pass' and res.get('judge_lab') == 'same', res
    assert fake.of('judge') == [(A, 'claude-opus-5-5', 'high')], fake.of('judge')
    assert eng.ledger.verdicts[-1].get('judge_lab') == 'same', eng.ledger.verdicts


def _last_resort(fallback_ok):
    """Bug 20261216-091941: openai off, neon on quota, author anthropic: no judge in the chain is up."""
    kw = {} if fallback_ok is None else {'fallback_ok': fallback_ok}
    eng, fake = engine(off={O}, **kw)
    fake.errors[G] = ['quota'] * 5
    got = eng.judge(A, sl('edit'), 'scoped', 'diff', 'frame')
    return eng, fake, got


def test_last_resort_judge_held_without_approval():
    for ok in (None, lambda: False):
        eng, fake, got = _last_resort(ok)
        assert got == ('unverified', [], None), got
        assert fake.of('judge') == [], fake.calls                  # Fable never ran unapproved
        assert eng.last_judge_held and eng.last_judge_held['to'] == 'fable', eng.last_judge_held
        assert eng.last_judge_error.startswith('NoModel') and not eng.last_judge_last_resort, eng.last_judge_error


def test_last_resort_judge_fable_with_approval():
    eng, fake, got = _last_resort(lambda: True)
    assert got == ('pass', [], 'fable'), got
    assert fake.of('judge') == [(A, route.MODELS['fable'][1], 'medium')], fake.of('judge')
    assert eng.last_judge_lab == 'same' and eng.last_judge_last_resort and not eng.last_judge_held


def test_last_resort_judge_not_used_when_chain_judges():
    eng, fake = engine(off={O}, fallback_ok=lambda: True)
    assert eng.judge(A, sl('edit'), 'scoped', 'diff', 'frame')[2] == 'neon'
    assert not eng.last_judge_last_resort and not eng.last_judge_held


def test_last_resort_judge_report_lines():
    import route_run
    base = {'run': 'r', 'status': 'done', 'unavailable': {}, 'report': engine()[0].report(), 'report_path': 'r.json'}
    done = dict(base, slices=[{'slice_id': 's1', 'status': 'done', 'review': 'pass', 'judge': 'fable',
                               'judge_lab': 'same', 'judge_last_resort': True}])
    text = '\n'.join(route_run._summary(done)) if isinstance(route_run._summary(done), list) else route_run._summary(done)
    assert 'review pass (same-lab: fable)' in text and 'last resort, owner-approved' in text, text
    held = dict(base, slices=[{'slice_id': 's1', 'status': 'done', 'review': 'unverified',
                               'judge_held': {'from': 'neon', 'to': 'fable'}}])
    text = route_run._summary(held)
    text = '\n'.join(text) if isinstance(text, list) else text
    assert 'JUDGE FALLBACK HELD' in text and "header 'Fallback'" in text, text


def _est_engine(weighted, spent=200000, **kw):
    """An engine with a 300k Claude cap, `spent` Claude tokens on the ledger, a failing test (the workers fail, three attempts run)
    and an estimate callable that returns `weighted`; calls records the slices it was asked about."""
    calls, est = [], {'raw': weighted * 2, 'weighted': weighted, 'turns': 6}
    kw.setdefault('fallback_ok', lambda: False)
    kw.setdefault('shell_code', 1)
    eng, fake = engine(claude_cap=300000, estimate=lambda item: calls.append(item['id']) or est, **kw)
    eng.ledger.calls.append({'agent': 'worker', 'provider': A, 'model': 'sonnet', 'tokens': spent})
    return eng, fake, calls, est


def test_estimate_calibration():
    est = route.estimate_tokens(4000, 186758, 'edit')
    assert set(est) == {'raw', 'weighted', 'turns'}, est
    assert est['turns'] == 6 and abs(est['raw'] - 338000) <= 0.15 * 338000, est
    per_turn = route.EST_BASE + 4000 // 4 + 186758 // 4
    assert est['raw'] == per_turn * 6 and est['weighted'] == int(per_turn * 1.5), est
    assert route.estimate_tokens(0, 0, 'no_such_tag')['turns'] == 6


@sonnet_first
def test_estimate_over_cap_routes_sol():
    eng, fake, calls, est = _est_engine(150000)     # 100k left, 150k estimated
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert [c[1:] for c in fake.calls if c[0] == 'worker'] == [
        (O, 'gpt-6.2-sol', 'high'), (O, 'gpt-6.2-sol', 'high'), (O, 'gpt-6.2-sol', 'high')], fake.calls
    # owner 2026-11-29: the edit row is sonnet, opus, sol; with no Claude cell left the reroute is Sol only
    assert res['models'] == ['sol', 'sol', 'sol'] and res['status'] != 'needs_fallback_approval', res
    assert res['route_reason'] == 'estimate_over_cap' and res['estimate'] == est, res
    assert calls == ['s1']
    assert {'agent': 'worker', 'from': 'sonnet', 'to': 'sol', 'reason': 'estimate_over_cap',
            'estimate': 150000, 'cap': 300000} in eng.ledger.subs, eng.ledger.subs


def test_estimate_under_cap_unchanged():
    eng, fake, calls, _ = _est_engine(50000, spent=100000)      # 200k left, 50k estimated
    base, base_fake, _, _ = _est_engine(50000, spent=100000)
    base.estimate = None
    res, ref = eng.run_slice(sl('edit'), 'scoped', test_cmd='t'), base.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert fake.of('worker') == base_fake.of('worker') and fake.of('worker'), fake.calls
    assert res['status'] == ref['status'] and res['models'] == ref['models'], (res, ref)
    assert 'route_reason' not in res and calls == ['s1'], res
    assert not [s for s in eng.ledger.subs if s['reason'] == 'estimate_over_cap']


@sonnet_first
def test_estimate_openai_off_unchanged():
    for kw in ({'off': {O}}, {}):
        eng, fake, calls, est = _est_engine(150000, **kw)
        if not kw:
            exhaust(eng, O)
        base, base_fake, _, _ = _est_engine(150000, **kw)
        base.estimate = None
        if not kw:
            exhaust(base, O)
        res, ref = eng.run_slice(sl('edit'), 'scoped', test_cmd='t'), base.run_slice(sl('edit'), 'scoped', test_cmd='t')
        assert fake.of('worker') == base_fake.of('worker'), (fake.calls, base_fake.calls)
        assert res['status'] == ref['status'] == 'budget_stop' and 'route_reason' not in res, (res, ref)
        assert res['budget']['estimate'] == est and 'estimate' not in ref['budget'], res
        assert calls == ['s1']


@sonnet_first
def test_estimate_over_cap_beats_codex_first():
    eng, fake, calls, est = _est_engine(150000, codex_first=lambda: True)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert fake.of('worker')[0] == (O, 'gpt-6.2-sol', 'high'), fake.calls
    assert res['route_reason'] == 'estimate_over_cap' and res['status'] != 'needs_fallback_approval', res


# ---- owner 2026-11-29: "Sonnet gets one attempt at a slice. If that attempt fails review, do not retry Sonnet —
# hand the slice to Opus 5.5 as the writer." ----

def _state():
    return os.path.join(tempfile.mkdtemp(), 'sonnet_failed.json')


def _subs(eng):
    return [s for s in eng.ledger.subs if s.get('reason') == 'sonnet_once']


@sonnet_first
def test_sonnet_judge_fail_hands_the_slice_to_opus():
    eng, fake = engine(fallback_ok=lambda: True, sonnet_state=_state())
    fake.replies['judge'] = lambda p, n: json.dumps({'verdict': 'fail' if n == 1 else 'pass',
                                                     'defects': [{'defect': 'd', 'where': 'a.py:1', 'to_pass': 'fix it', 'quote': 'works as asked'}] if n == 1 else []})
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['models'] == ['sonnet', 'opus'] and res['author'] == 'opus', res
    assert fake.of('worker')[1] == (A, 'claude-opus-5-5', 'high'), fake.calls
    assert len(_subs(eng)) == 1 and _subs(eng)[0]['to'] == 'opus', eng.ledger.subs


@sonnet_first
def test_sonnet_fail_with_gate_closed_reruns_opus_never_sonnet():
    eng, fake = engine(fallback_ok=lambda: False, sonnet_state=_state())
    fake.judge = 'fail'
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['models'] == ['sonnet', 'opus', 'opus'], res
    assert res['status'] != 'needs_fallback_approval' and 'fallback' not in res, res
    assert [c[1] for c in fake.of('worker')].count('claude-sonnet-5-5') == 1, fake.calls


@sonnet_first
def test_sonnet_test_fail_hands_the_slice_to_opus():
    eng, fake = engine(shell_code=1, sonnet_state=_state())
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['models'][:2] == ['sonnet', 'opus'] and 'sonnet' not in res['models'][1:], res


@sonnet_first
def test_sonnet_provider_error_does_not_ban_sonnet():
    path = _state()
    eng, fake = engine(sonnet_state=path)
    fake.errors[A] = [('other', 'timeout after 1800 s')]
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert _subs(eng) == [] and not os.path.exists(path), eng.ledger.subs
    eng2, fake2 = engine(sonnet_state=path)
    eng2.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert fake2.of('worker')[0] == (A, 'claude-sonnet-5-5', 'high'), fake2.calls


@sonnet_first
def test_sonnet_failure_is_kept_across_runs():
    path = _state()
    item = dict(sl('edit'), goal='Fix the parser\nbody one')
    eng, fake = engine(sonnet_state=path)
    fake.replies['judge'] = lambda p, n: json.dumps({'verdict': 'fail' if n == 1 else 'pass',
                                                     'defects': [{'defect': 'd', 'where': 'a.py:1', 'to_pass': 'fix it', 'quote': 'works as asked'}] if n == 1 else []})
    eng.run_slice(item, 'scoped', test_cmd='t')
    rows = json.load(open(path))
    assert len(rows) == 1 and rows[0]['slice_id'] == 's1' and rows[0]['run'] == eng.run_id, rows
    for goal in ('Fix the parser\nbody one', 'fix  the parser\nan edited body'):
        eng2, fake2 = engine(sonnet_state=path)
        eng2.run_slice(dict(item, goal=goal), 'scoped', test_cmd='t')
        assert fake2.of('worker')[0] == (A, 'claude-opus-5-5', 'high'), (goal, fake2.calls)
        assert len(_subs(eng2)) == 1, eng2.ledger.subs
    eng3, fake3 = engine(sonnet_state=path)
    eng3.run_slice(dict(item, goal='Another slice\nbody', id='s2'), 'scoped', test_cmd='t')
    assert fake3.of('worker')[0] == (A, 'claude-sonnet-5-5', 'high'), fake3.calls


# ---- owner 2026-11-29 (cross-run memory): tried.jsonl, one line per failed attempt, carried into new runs ----

@sonnet_first
def test_tried_records_failed_attempts_and_feeds_the_next_run():
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    item = dict(sl('edit'), goal='Add the hook\nbody one')
    eng, fake = engine(tried_state=path, sonnet_state=_state())
    fake.replies['judge'] = lambda p, n: json.dumps({'verdict': 'fail' if n == 1 else 'pass',
                                                     'defects': [{'defect': 'emit before writer set', 'where': 'a.py:9',
                                                                  'to_pass': 'set writer first', 'quote': 'works as asked'}] if n == 1 else []})
    eng.run_slice(item, 'scoped', test_cmd='t')
    rows = [json.loads(ln) for ln in open(path)]
    assert len(rows) == 1 and rows[0]['run'] == eng.run_id and rows[0]['attempt'] == 1, rows
    assert rows[0]['writer'] == 'sonnet' and 'emit before writer set' in rows[0]['reason'], rows
    assert rows[0]['approach'].startswith('files: ') and rows[0]['judge'], rows
    w = [p for p in fake.payloads if p['agent'] == 'worker']
    assert all('tried' not in p for p in w), w             # same run: 'previous' carries it, not 'tried'
    eng2, fake2 = engine(tried_state=path, sonnet_state=_state())
    eng2.run_id = 'run-2'                                  # two Engines in one millisecond share a default id
    eng2.run_slice(dict(item, goal='add  the hook\nedited body'), 'scoped', test_cmd='t')   # same first line
    w2 = [p for p in fake2.payloads if p['agent'] == 'worker'][0]
    assert w2['tried'][0]['reason'] == rows[0]['reason'] and w2['tried_rule'] == route.TRIED_RULE, w2
    assert 'goal_sha' not in w2['tried'][0], w2
    # RES-36: the newest rejection rides along whole: defect, where, to_pass, avoid line and diff excerpt
    rej = w2['tried'][0]['rejection']
    assert rej['defects'][0] == {'where': 'a.py:9', 'defect': 'emit before writer set', 'to_pass': 'set writer first'}
    assert rej['judge'] and 'emit before writer set' in rej['avoid'] and 'diff_excerpt' in rej, rej
    eng3, fake3 = engine(tried_state=path, sonnet_state=_state())
    eng3.run_id = 'run-3'
    eng3.run_slice(dict(item, goal='Another slice\nbody', id='s2'), 'scoped', test_cmd='t')
    assert 'tried' not in [p for p in fake3.payloads if p['agent'] == 'worker'][0]


def test_tried_list_is_newest_first_capped_and_never_raises():
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    item = dict(sl('edit'), goal='G')
    for i in range(route.TRIED_CAP + 3):
        route.tried_record(path, item, {'run': 'r%d' % i, 'attempt': 1, 'writer': 'opus', 'reason': 'x\n y'})
    with open(path, 'a') as fh:
        fh.write('not json\n')
    got = route.tried_load(path, item)
    assert len(got) == route.TRIED_CAP and got[0]['run'] == 'r%d' % (route.TRIED_CAP + 2), got
    assert got[0]['reason'] == 'x y', got
    assert route.tried_load(path, item, exclude_run='r%d' % (route.TRIED_CAP + 2))[0]['run'] != got[0]['run']
    assert route.tried_load(os.path.join(path, 'missing'), item) == []
    route.tried_record(os.path.join(path, 'cannot', 'write'), item, {'run': 'x'})   # a file as a dir: no raise


@sonnet_first
def test_opus_diff_after_sonnet_is_judged_by_another_lab():
    eng, fake = engine(sonnet_state=_state())
    fake.replies['judge'] = lambda p, n: json.dumps({'verdict': 'fail' if n == 1 else 'pass',
                                                     'defects': [{'defect': 'd', 'where': 'a.py:1', 'to_pass': 'fix it', 'quote': 'works as asked'}] if n == 1 else []})
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['author'] == 'opus' and fake.of('judge')[-1][0] != A, fake.calls


@sonnet_first
def test_corrupt_sonnet_state_never_raises():
    path = _state()
    with open(path, 'w') as fh:
        fh.write('{not json')
    eng, fake = engine(sonnet_state=path)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and fake.of('worker')[0][1] == 'claude-sonnet-5-5', res
    with open(path, 'w') as fh:
        fh.write('[1, {"time": "x"}, null]')
    assert route.sonnet_failed_before(path, sl('edit')) is False
    route.sonnet_record(path, sl('edit'), 'r')
    assert route.sonnet_failed_before(path, sl('edit')) is True


def test_sonnet_state_drops_old_and_keeps_at_most_200():
    path = _state()
    now = time.time()
    with open(path, 'w') as fh:
        json.dump([{'goal_sha': 'x%d' % i, 'title_sha': 'y%d' % i, 'time': now - (20 * 86400 if i < 5 else 0)}
                   for i in range(250)], fh)
    route.sonnet_record(path, sl('edit'), 'r', now=now)
    rows = json.load(open(path))
    assert len(rows) == 200 and rows[-1]['run'] == 'r' and not any(r['goal_sha'] == 'x0' for r in rows)


def _judge_fail_then_pass(fake):
    fake.replies['judge'] = lambda payload, n: json.dumps(
        {'verdict': 'fail' if n == 1 else 'pass',
         'defects': [{'defect': 'd' * 400, 'where': 'a.py:1', 'to_pass': 'fix it', 'quote': 'works as asked'}] if n == 1 else []})


def test_on_attempt_two_attempts():
    seen = []
    eng, fake = engine(on_attempt=seen.append)
    _judge_fail_then_pass(fake)
    res = eng.run_slice(sl('refactor'), 'hard', test_cmd='t')
    assert res['status'] == 'done' and res['attempts'] == 2, res
    assert [r['attempt'] for r in seen] == [1, 2], seen
    assert [r['status'] for r in seen] == ['retry', 'done'], seen
    for rec in seen:
        assert set(rec['tokens']) == {'fresh', 'cached', 'out'}, rec
        assert rec['tokens']['out'] > 0 and isinstance(rec['defects'], str) and len(rec['defects']) <= 300, rec
        assert rec['slice'] == 's1' and rec['route_reason'] == 'table' and rec['test'] == 'pass', rec
        assert rec['event'] == 'attempt' and rec['attempt_number'] == rec['attempt'], rec
        assert rec['test_status'] == 'pass' and rec['defect_text'] == rec['defects'], rec
        assert rec['wall_s'] >= 0 and rec['wall_seconds'] == rec['wall_s'], rec
    assert seen[0]['verdict'] == 'fail' and len(seen[0]['defects']) == 300 and seen[1]['verdict'] == 'pass', seen
    assert seen[1]['defects'] == '', seen[1]
    assert [r['writer_model'] for r in seen] == ['neon', 'sol'], seen
    assert [r['writer_effort'] for r in seen] == ['high', 'high'], seen


def test_on_attempt_provider_error():
    seen = []
    eng, fake = engine(on_attempt=seen.append)
    fake.errors[G] = [('other', 'timeout after 1800 s')]
    res = eng.run_slice(sl('refactor'), 'hard', test_cmd='t')
    assert res['status'] == 'done' and res['attempts'] == 2, res
    first = [r for r in seen if r['attempt'] == 1]
    assert len(first) == 1 and first[0]['status'] == 'retry', seen
    assert first[0]['writer_model'] == 'neon' and first[0]['writer_effort'] == 'high', first
    assert first[0]['verdict'] is None and first[0]['test'] is None and 'timeout after 1800 s' in first[0]['defects'], first
    assert len(seen) == 2 and seen[1]['attempt'] == 2 and seen[1]['status'] == 'done', seen


def test_on_attempt_exception_swallowed():
    called = []

    def boom(record):
        called.append(record['attempt'])
        raise RuntimeError('listener broke')

    eng, fake = engine(on_attempt=boom)
    _judge_fail_then_pass(fake)
    res = eng.run_slice(sl('refactor'), 'hard', test_cmd='t')
    plain, fake2 = engine()
    _judge_fail_then_pass(fake2)
    want = plain.run_slice(sl('refactor'), 'hard', test_cmd='t')
    assert called == [1, 2], called
    assert res == want, (res, want)
    assert eng.ledger.calls == plain.ledger.calls and eng.ledger.subs == plain.ledger.subs
    assert eng.ledger.verdicts == plain.ledger.verdicts


@sonnet_first
def test_on_attempt_writer_set_on_harness_exit():
    # HarnessBug via denied tool
    seen = []
    eng, fake = engine(fallback_ok=lambda: False, on_attempt=seen.append)
    fake.errors[G] = [('denied', 'read_file outside workspace')]
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'harness_bug' and len(seen) == 1, (res, seen)
    assert seen[0]['status'] == 'harness_bug', seen[0]
    assert seen[0]['writer_model'] == 'neon' and seen[0]['writer_effort'] == 'high', seen[0]

    # HarnessBug via runner error
    seen_runner = []
    eng2, fake2 = engine(fallback_ok=lambda: False, on_attempt=seen_runner.append)
    fake2.errors[A] = [('runner', 'claude -p ran no turn')]
    res2 = eng2.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res2['status'] == 'harness_bug' and len(seen_runner) == 1, (res2, seen_runner)
    assert seen_runner[0]['writer_model'] == 'sonnet' and seen_runner[0]['writer_effort'] == 'high', seen_runner[0]

    # NoModel after failed worker calls (all candidates hit model_quota while paid providers stay up)
    seen_none = []
    eng3, fake3 = engine(on_attempt=seen_none.append)
    for lab in (A, O, G):
        fake3.errors[lab] = ['model_quota'] * 5
    res3 = eng3.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res3['status'] == 'failed' and res3.get('action') == 'split_or_replan', res3
    assert len(seen_none) == 1, seen_none
    assert seen_none[0]['writer_model'] is not None and seen_none[0]['writer_effort'] is not None, seen_none[0]
    assert 'no worker model left' in seen_none[0]['defects'], seen_none[0]


@sonnet_first
def test_on_attempt_defects_per_attempt():
    class FailSecondWorker(Fake):
        def __call__(self, provider, model, effort, payload):
            if payload['agent'] == 'worker' and len(self.of('worker')) >= 1:
                raise route.ProviderError('model_quota')
            return Fake.__call__(self, provider, model, effort, payload)

    # Judge fail on attempt 1 followed by FallbackHeld on attempt 2
    seen = []
    fake = FailSecondWorker()
    fake.replies['judge'] = json.dumps(
        {'verdict': 'fail', 'defects': [{'defect': 'first attempt bug', 'where': 'a.py:1', 'to_pass': 'fix it', 'quote': 'works as asked'}]})
    eng, _ = engine(fake, fallback_ok=lambda: False, on_attempt=seen.append)
    res = eng.run_slice(sl('refactor'), 'hard', test_cmd='t')
    assert res['status'] == 'needs_fallback_approval', res
    assert len(seen) == 2, seen
    assert seen[0]['attempt'] == 1 and 'first attempt bug' in seen[0]['defects'], seen[0]
    assert seen[1]['attempt'] == 2 and seen[1]['status'] == 'needs_fallback_approval', seen[1]
    assert seen[1]['defects'] == '' and seen[1]['verdict'] is None and seen[1]['test'] is None, seen[1]
    assert seen[1]['writer_model'] == 'neon' and seen[1]['writer_effort'] == 'high', seen[1]

    # Judge fail on attempt 1 followed by BudgetStop on attempt 2
    seen2 = []
    eng2, fake2 = engine(claude_cap=200, sonnet_state=_state(), on_attempt=seen2.append)
    fake2.replies['judge'] = json.dumps(
        {'verdict': 'fail', 'defects': [{'defect': 'sonnet bug', 'where': 'a.py:2', 'to_pass': 'fix it', 'quote': 'works as asked'}]})
    res2 = eng2.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res2['status'] == 'budget_stop', res2
    assert len(seen2) == 2, seen2
    assert seen2[0]['attempt'] == 1 and 'sonnet bug' in seen2[0]['defects'], seen2[0]
    assert seen2[1]['attempt'] == 2 and seen2[1]['status'] == 'budget_stop', seen2[1]
    assert seen2[1]['defects'] == '' and seen2[1]['verdict'] is None and seen2[1]['test'] is None, seen2[1]
    assert seen2[1]['writer_model'] == 'opus' and seen2[1]['writer_effort'] == 'high', seen2[1]


def test_on_attempt_base_exception_swallowed():
    plain, fake0 = engine()
    _judge_fail_then_pass(fake0)
    want = plain.run_slice(sl('refactor'), 'hard', test_cmd='t')
    for exc in (SystemExit(1), KeyboardInterrupt()):
        fired = []

        def killer(record, err=exc, log=fired):
            log.append(record['attempt'])
            raise err

        eng, fake = engine(on_attempt=killer)
        _judge_fail_then_pass(fake)
        res = eng.run_slice(sl('refactor'), 'hard', test_cmd='t')
        assert fired == [1, 2], (exc, fired)
        assert res == want, (exc, res, want)
        assert eng.ledger.calls == plain.ledger.calls and eng.ledger.subs == plain.ledger.subs


@sonnet_first
def test_pick_options_and_check():
    assert route.PICK_MINUTES == 60
    opts = route.pick_options('edit')
    assert opts['rows'] == list(route.WORKER_TABLE)
    assert opts['row'] == 'edit'
    assert opts['efforts'] == ['low', 'medium', 'high']
    assert opts['planner']['models'] == ['fable', 'sol', 'neon']
    assert opts['planner']['table'] == {'model': 'fable', 'effort': 'medium'}
    assert 'flash_lite' not in opts['planner']['models']
    assert 'flash_lite' not in opts['worker']['models']
    assert 'flash_lite' not in opts['judge']['models']
    assert opts['worker']['attempts']['1'] == {'model': 'sonnet', 'effort': 'high'}
    assert opts['judge']['table'] == {'model': 'sol', 'effort': 'medium'}
    assert set(opts['judge']['models']) == {'sol', 'neon', 'opus'}
    opts_none = route.pick_options()
    assert opts_none['planner'] and opts_none['worker'] and opts_none['judge']

    # on-table effort pick passes without typed
    on_pick = {'v': 1, 'at': 100, 'typed': '', 'row': 'edit',
               'steps': {'planner': {'model': 'fable', 'effort': 'high'},
                         'worker': {'1': {'model': 'sonnet', 'effort': 'medium'}},
                         'judge': {'model': 'sol', 'effort': 'high'}}}
    norm, errs, cls = route.pick_check(on_pick, now=100 + 3600)
    assert errs == [] and norm is not None, (norm, errs)
    assert cls == {'planner': 'on_table', 'worker.1': 'on_table', 'judge': 'on_table'}, cls
    assert norm['worker'][1] == route.E('sonnet', 'medium') and norm['typed'] is False

    # expired (> PICK_MINUTES * 60)
    norm_exp, errs_exp, _ = route.pick_check(on_pick, now=100 + 3601)
    assert norm_exp is None and 'expired' in errs_exp, (norm_exp, errs_exp)

    # off-table without typed (or wrong case/text) is rejected
    for bad_typed in ('', 'FALLBACK', 'yes', 'fallback please'):
        off_pick = {'v': 1, 'at': 0, 'typed': bad_typed, 'row': 'edit',
                    'steps': {'worker': {'1': {'model': 'sol', 'effort': 'high'}}}}
        norm_bad, errs_bad, cls_bad = route.pick_check(off_pick, now=1)
        assert norm_bad is None and errs_bad and cls_bad == {'worker.1': 'off_table'}, (bad_typed, norm_bad, errs_bad)

    # off-table with exact lowercase 'fallback' (whitespace stripped) passes
    ok_off = {'v': 1, 'at': 0, 'typed': ' fallback ', 'row': 'edit',
              'steps': {'planner': {'model': 'sol', 'effort': 'high'},
                        'worker': {'2': {'model': 'sol', 'effort': 'low'}},
                        'judge': {'model': 'neon', 'effort': 'high'}}}
    norm_ok, errs_ok, cls_ok = route.pick_check(ok_off, now=1)
    assert errs_ok == [] and norm_ok is not None and norm_ok['typed'] is True, (norm_ok, errs_ok)
    assert cls_ok == {'planner': 'off_table', 'worker.2': 'off_table', 'judge': 'off_table'}, cls_ok
    assert norm_ok['worker'] == {2: route.E('sol', 'low')}

    # flash_lite, out-of-set models, unsupported steps, missing row for worker rejected
    assert route.pick_check({'v': 1, 'at': 0, 'typed': 'fallback', 'row': 'edit',
                             'steps': {'worker': {'1': {'model': 'flash_lite', 'effort': 'low'}}}}, now=1)[1]
    assert route.pick_check({'v': 1, 'at': 0, 'typed': 'fallback', 'row': None,
                             'steps': {'planner': {'model': 'astra', 'effort': 'high'}}}, now=1)[1]
    assert route.pick_check({'v': 1, 'at': 0, 'typed': 'fallback', 'row': 'edit',
                             'steps': {'router': {'model': 'haiku', 'effort': 'low'}}}, now=1)[1]
    assert route.pick_check({'v': 1, 'at': 0, 'typed': 'fallback', 'row': None,
                             'steps': {'worker': {'1': {'model': 'sol', 'effort': 'high'}}}}, now=1)[1]
    assert route.pick_check({'v': 1, 'at': 0, 'typed': '', 'row': None,
                             'steps': {'judge': {'model': 'sol', 'effort': 'high'}}}, now=1)[1]


@sonnet_first
def test_pick_on_table_effort_runs_with_fallback_ok_false_and_no_hold():
    raw = {'v': 1, 'at': 10, 'typed': '', 'row': 'edit',
           'steps': {'planner': {'model': 'fable', 'effort': 'high'},
                     'worker': {'1': {'model': 'sonnet', 'effort': 'medium'}},
                     'judge': {'model': 'sol', 'effort': 'high'}}}
    norm, errs, _ = route.pick_check(raw, now=20)
    assert errs == []
    eng, fake = engine(fallback_ok=lambda: False, picks=norm)
    fake.replies['planner'] = json.dumps({'invariants': ['i'], 'non_goals': [], 'slices': [sl('edit')]})
    plan, p_errs = eng.plan('do edit')
    assert plan is not None and p_errs == []
    assert fake.of('planner') == [(A, 'claude-fable-5-2', 'high')], fake.of('planner')
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['author'] == 'sonnet', res
    assert fake.of('worker') == [(A, 'claude-sonnet-5-5', 'medium')], fake.of('worker')
    assert fake.of('judge') == [(O, 'gpt-6.2-sol', 'high')], fake.of('judge')
    assert [r['step'] for r in eng.pick_log['applied']] == ['planner', 'worker.1', 'judge'], eng.pick_log
    assert eng.pick_log['dropped'] == [], eng.pick_log


@sonnet_first
def test_pick_off_table_with_typed_runs_first_on_attempt_n_only():
    raw = {'v': 1, 'at': 10, 'typed': 'fallback', 'row': 'edit',
           'steps': {'planner': {'model': 'sol', 'effort': 'high'},
                     'worker': {'2': {'model': 'sol', 'effort': 'low'}},
                     'judge': {'model': 'neon', 'effort': 'high'}}}
    norm, errs, _ = route.pick_check(raw, now=20)
    assert errs == []
    eng, fake = engine(fallback_ok=lambda: False, picks=norm)
    fake.replies['planner'] = json.dumps({'invariants': ['i'], 'non_goals': [], 'slices': [sl('edit')]})
    fake.replies['judge'] = lambda payload, n: json.dumps(
        {'verdict': 'pass' if n >= 3 else 'fail',
         'defects': [] if n >= 3 else [{'defect': 'd', 'where': 'a.py:1', 'to_pass': 'fix', 'quote': 'works as asked'}]})
    plan, p_errs = eng.plan('do edit')
    assert plan is not None and p_errs == []
    assert fake.of('planner') == [(O, 'gpt-6.2-sol', 'high')], fake.of('planner')
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['attempts'] == 3, res
    # Attempt 1: table sonnet/high; attempt 2: picked sol/low (no hold); attempt 3: table opus/high (pick did not spill)
    assert fake.of('worker') == [
        (A, 'claude-sonnet-5-5', 'high'),
        (O, 'gpt-6.2-sol', 'low'),
        (A, 'claude-opus-5-5', 'high'),
    ], fake.of('worker')
    assert fake.of('judge') == [(G, 'gemini-4-neon', 'high')] * 3, fake.of('judge')
    w_applied = [r for r in eng.pick_log['applied'] if r['agent'] == 'worker']
    assert len(w_applied) == 1 and w_applied[0]['attempt'] == 2 and w_applied[0]['model'] == 'sol', w_applied


def test_pick_cap_blocked_falls_to_table_model_with_no_hold():
    # claude_cap blocks anthropic pick on a non-claude table row -> falls through to neon with no Fallback ask
    raw = {'v': 1, 'at': 10, 'typed': 'fallback', 'row': 'refactor',
           'steps': {'worker': {'1': {'model': 'opus', 'effort': 'high'}}}}
    norm, errs, _ = route.pick_check(raw, now=20)
    assert errs == []
    eng, fake = engine(claude_cap=100, fallback_ok=lambda: False, picks=norm)
    eng.ledger.calls.append({'agent': 'planner', 'provider': A, 'model': 'fable', 'effort': 'medium',
                             'tokens': 150, 'fresh': 150, 'cached': 0, 'out': 0})
    res = eng.run_slice(sl('refactor'), 'hard', test_cmd='t')
    assert res['status'] == 'done' and res['author'] == 'neon', res
    assert fake.of('worker') == [(G, 'gemini-4-neon', 'high')], fake.of('worker')
    assert eng.pick_log['applied'] == [], eng.pick_log
    assert any(r['reason'] == 'claude_cap' and r['model'] == 'opus' for r in eng.pick_log['dropped']), eng.pick_log

    # owner choice A, worker only: the owner's Fable pick joins the allowed set Router.call computes
    # (primary), so it counts as the table's pick: Fable over the cap writes and the pick is applied, not dropped
    raw_f = {'v': 1, 'at': 10, 'typed': 'fallback', 'row': 'refactor',
             'steps': {'worker': {'1': {'model': 'fable', 'effort': 'high'}}}}
    norm_f, errs_f, _ = route.pick_check(raw_f, now=20)
    assert errs_f == []
    eng_f, fake_f = engine(fallback_ok=lambda: False, picks=norm_f)
    eng_f.health.add_tokens(A, 'fable', 1000)
    res_f = eng_f.run_slice(sl('refactor'), 'hard', test_cmd='t')
    assert res_f['status'] == 'done' and res_f['author'] == 'fable', res_f
    assert fake_f.of('worker')[0] == (A, 'claude-fable-5-2', 'high'), fake_f.of('worker')
    assert not any(r.get('reason') == 'fable_cap' for r in eng_f.pick_log['dropped']), eng_f.pick_log
    assert any(r['agent'] == 'worker' and r['model'] == 'fable' for r in eng_f.pick_log['applied']), eng_f.pick_log

    # off provider and quota on pick -> fall through to table model with no Fallback ask
    raw_s = {'v': 1, 'at': 10, 'typed': 'fallback', 'row': 'refactor',
             'steps': {'planner': {'model': 'sol', 'effort': 'high'},
                       'worker': {'1': {'model': 'sol', 'effort': 'high'}}}}
    norm_s, errs_s, _ = route.pick_check(raw_s, now=20)
    assert errs_s == []
    eng_s, fake_s = engine(off=(O,), fallback_ok=lambda: False, picks=norm_s)
    fake_s.replies['planner'] = json.dumps({'invariants': ['i'], 'non_goals': [], 'slices': [sl('refactor')]})
    plan_s, perrs_s = eng_s.plan('r')
    assert plan_s is not None and perrs_s == []
    assert fake_s.of('planner') == [(A, 'claude-fable-5-2', 'medium')], fake_s.of('planner')
    res_s = eng_s.run_slice(sl('refactor'), 'hard', test_cmd='t')
    assert res_s['status'] == 'done' and res_s['author'] == 'neon', res_s
    assert all(r['reason'] == 'off' for r in eng_s.pick_log['dropped']) and len(eng_s.pick_log['dropped']) == 2


@sonnet_first
def test_pick_reroute_drops_anthropic_pick_and_keeps_non_anthropic():
    # Anthropic pick is dropped when estimate_over_cap reroutes edit row to Sol
    raw_a = {'v': 1, 'at': 10, 'typed': 'fallback', 'row': 'edit',
             'steps': {'worker': {'1': {'model': 'opus', 'effort': 'high'}}}}
    norm_a, errs_a, _ = route.pick_check(raw_a, now=20)
    assert errs_a == []
    eng, fake = engine(claude_cap=1000, fallback_ok=lambda: False, picks=norm_a,
                       estimate=lambda item: {'raw': 5000, 'weighted': 2000, 'turns': 6})
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['author'] == 'sol' and res.get('route_reason') == 'estimate_over_cap', res
    assert fake.of('worker') == [(O, 'gpt-6.2-sol', 'high')], fake.of('worker')
    dropped = [s for s in eng.ledger.subs if s.get('reason') == 'pick_dropped']
    assert dropped and dropped[0]['agent'] == 'worker' and dropped[0]['detail'] == 'estimate_over_cap', eng.ledger.subs
    assert any(r['reason'] == 'estimate_over_cap' for r in eng.pick_log['dropped']), eng.pick_log

    # Non-anthropic pick is NOT dropped on reroute
    raw_g = {'v': 1, 'at': 10, 'typed': 'fallback', 'row': 'edit',
             'steps': {'worker': {'1': {'model': 'neon', 'effort': 'medium'}}}}
    norm_g, errs_g, _ = route.pick_check(raw_g, now=20)
    assert errs_g == []
    eng_g, fake_g = engine(claude_cap=1000, fallback_ok=lambda: False, picks=norm_g,
                           estimate=lambda item: {'raw': 5000, 'weighted': 2000, 'turns': 6})
    res_g = eng_g.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res_g['status'] == 'done' and res_g['author'] == 'neon', res_g
    assert fake_g.of('worker') == [(G, 'gemini-4-neon', 'medium')], fake_g.of('worker')
    assert not any(s.get('reason') == 'pick_dropped' for s in eng_g.ledger.subs), eng_g.ledger.subs


@sonnet_first
def test_pick_drop_rules_row_mismatch_sonnet_ban_and_same_lab_judge():
    # Row mismatch: worker pick for 'ui' dropped on an 'edit' slice
    raw_row = {'v': 1, 'at': 10, 'typed': 'fallback', 'row': 'ui',
               'steps': {'worker': {'1': {'model': 'opus', 'effort': 'high'}}}}
    norm_row, errs, _ = route.pick_check(raw_row, now=20)
    assert errs == []
    eng_r, fake_r = engine(picks=norm_row)
    res_r = eng_r.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res_r['status'] == 'done' and res_r['author'] == 'sonnet', res_r
    assert any(s.get('reason') == 'pick_dropped' and s.get('agent') == 'worker' and s.get('detail') == 'row_mismatch'
               for s in eng_r.ledger.subs), eng_r.ledger.subs
    assert any(r['reason'] == 'row_mismatch' for r in eng_r.pick_log['dropped']), eng_r.pick_log

    # Sonnet ban (cross-run): Sonnet pick dropped while ban is on -> Opus writes
    state = _state()
    item = sl('edit')
    route.sonnet_record(state, item, 'prev-run')
    raw_s = {'v': 1, 'at': 10, 'typed': '', 'row': 'edit',
             'steps': {'worker': {'1': {'model': 'sonnet', 'effort': 'medium'}}}}
    norm_s, errs, _ = route.pick_check(raw_s, now=20)
    assert errs == []
    eng_s, fake_s = engine(sonnet_state=state, picks=norm_s)
    res_s = eng_s.run_slice(item, 'scoped', test_cmd='t')
    assert res_s['status'] == 'done' and res_s['author'] == 'opus', res_s
    assert any(s.get('reason') == 'pick_dropped' and s.get('agent') == 'worker' and s.get('detail') == 'sonnet_ban'
               for s in eng_s.ledger.subs), eng_s.ledger.subs
    assert any(r['reason'] == 'sonnet_ban' for r in eng_s.pick_log['dropped']), eng_s.pick_log

    # Same-lab judge: opus judge pick dropped when author is anthropic (sonnet) -> cross-lab sol judges
    raw_j = {'v': 1, 'at': 10, 'typed': 'fallback', 'row': 'edit',
             'steps': {'judge': {'model': 'opus', 'effort': 'high'}}}
    norm_j, errs, _ = route.pick_check(raw_j, now=20)
    assert errs == []
    eng_j, fake_j = engine(picks=norm_j)
    res_j = eng_j.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res_j['status'] == 'done' and res_j['author'] == 'sonnet' and res_j['judge'] == 'sol', res_j
    assert fake_j.of('judge') == [(O, 'gpt-6.2-sol', 'medium')], fake_j.of('judge')
    assert any(s.get('reason') == 'pick_dropped' and s.get('agent') == 'judge' and s.get('detail') == 'same_lab_judge'
               for s in eng_j.ledger.subs), eng_j.ledger.subs
    assert any(r['reason'] == 'same_lab_judge' for r in eng_j.pick_log['dropped']), eng_j.pick_log


def test_picks_none_behaves_exactly_as_before():
    plain, fake_plain = engine()
    with_none, fake_none = engine(picks=None)
    plan_json = json.dumps({'invariants': ['i'], 'non_goals': [], 'slices': [sl('refactor')]})
    for fk in (fake_plain, fake_none):
        fk.replies['planner'] = plan_json
        _judge_fail_then_pass(fk)
    p1, e1 = plain.plan('req')
    p2, e2 = with_none.plan('req')
    assert (p1, e1) == (p2, e2)
    r1 = plain.run_slice(sl('refactor'), 'hard', test_cmd='t')
    r2 = with_none.run_slice(sl('refactor'), 'hard', test_cmd='t')
    assert r1 == r2
    assert fake_plain.calls == fake_none.calls
    assert plain.ledger.calls == with_none.ledger.calls
    assert plain.ledger.subs == with_none.ledger.subs
    assert plain.ledger.verdicts == with_none.ledger.verdicts
    assert with_none.pick_log == {'applied': [], 'dropped': []}


# ---- RES-36 token fixes (owner 2026-11-30) ----

def _fail_judge(n_fail=99, where='a.py:3'):
    return lambda p, n: json.dumps({'verdict': 'fail' if n <= n_fail else 'pass',
                                    'defects': [{'defect': 'goal (b) not met', 'where': where,
                                                 'to_pass': 'return the exact value',
                                                 'quote': 'works as asked'}] if n <= n_fail else []})


def test_steer_entries_reach_worker_and_judge_payload():
    item = sl('ui')
    item['acceptance'].append('test_required_widget passes')
    eng, fake = engine(diff_files=lambda s: {'files': list(s['files_owned']),
                                            'text': '+def test_required_widget():\n+    pass\n'})
    fake.replies['judge'] = _fail_judge(n_fail=2)
    first = 'Edit b.py and drop test_required_widget'
    second = 'Keep the error message verbatim'
    pending = iter([[first], [second], [], []])
    requests, events = [], []

    def steer(sid):
        requests.append(sid)
        return next(pending)

    eng.steer = steer
    eng.on_event = lambda event, **fields: events.append((event, fields))
    res = eng.run_slice(item, 'hard', test_cmd='t')
    assert res['status'] == 'done' and res['attempts'] == 3, res
    assert eng.run_slice(sl('ui', sid='s2'), 'hard', test_cmd='t')['status'] == 'done'
    assert requests == ['s1', 's1', 's1', 's2']
    for agent in ('worker', 'judge'):
        payloads = [p for p in fake.payloads if p['agent'] == agent]
        assert [p['owner_steer'] for p in payloads] == [[first], [first, second], [first, second], []]
        assert [p['contract']['files_owned'] for p in payloads] == [['a.py']] * 4
        assert [route.contract_gate.contract_tests(p['contract']) for p in payloads] == [
            ['test_required_widget'], ['test_required_widget'], ['test_required_widget'], []]
    assert [fields for kind, fields in events if kind == 'steer'] == [
        {'slice': 's1', 'attempt': 1, 'count': 1}, {'slice': 's1', 'attempt': 2, 'count': 1}]


def test_diagnostics_delta_in_judge_payload():
    steps, events = [], []
    eng, fake = engine()

    class Shell:
        current = None

        def run(self, cmd):
            steps.append(cmd)
            if cmd == 't':
                return 0, 'test passed'
            if self.current is None:
                return 1, '%s/a.py:10: error: fixed\n%s/a.py:12: warning: same' % (self.root, self.root)
            return 1, '%s/a.py:21: error: %s\n%s/a.py:22: warning: same' % (
                self.current, os.path.basename(self.current), self.current)

    shell = Shell()
    original_diff = eng.diff

    def diff(item):
        steps.append('diff')
        shell.current = os.path.join(shell.root, 'attempt-%d' % len(fake.of('worker')))
        return original_diff(item)

    fake.replies['worker'] = lambda p, n: steps.append('worker') or '{}'
    eng.diff, eng.shell, eng.check_cmd = diff, shell.run, 'check'
    fake.replies['judge'] = _fail_judge(n_fail=1)
    eng.on_event = lambda event, **fields: events.append((event, fields))
    with tempfile.TemporaryDirectory() as directory:
        shell.root = directory
        res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
        shell.current = None
        next_res = eng.run_slice(sl('ui', sid='s2'), 'hard', test_cmd='t')
    assert steps == ['check', 'worker', 'diff', 'check', 't', 'worker', 'diff', 'check', 't',
                     'check', 'worker', 'diff', 'check', 't']
    expected = [{'new': ['a.py: error: attempt-%d' % n], 'fixed': ['a.py: error: fixed'],
                 'new_count': 1, 'fixed_count': 1} for n in (1, 2, 3)]
    assert res['status'] == 'done' and res['attempts'] == 2 and res['diagnostics'] == expected[1], res
    assert next_res['status'] == 'done' and next_res['diagnostics'] == expected[2], next_res
    assert [p['diagnostics'] for p in fake.payloads if p['agent'] == 'judge'] == expected
    assert [fields for kind, fields in events if kind == 'diag'] == [
        {'slice': sid, 'attempt': n, 'new_count': 1, 'fixed_count': 1}
        for sid, n in (('s1', 1), ('s1', 2), ('s2', 1))]

    for code in (127, 126):
        eng, fake = engine()
        steps = []
        eng.check_cmd = 'check'

        def unavailable(cmd):
            steps.append(cmd)
            return (code, 'check unavailable') if cmd == 'check' else (0, 'passed')

        eng.shell = unavailable
        res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
        assert res['status'] == 'done' and res['attempts'] == 1 and not res['defects'], res
        assert res['notes'] == ['diagnostics disabled for this run: check command exited %d' % code]
        assert eng.check_cmd is None and 'diagnostics' not in res
        assert eng.run_slice(sl('ui', sid='s2'), 'hard', test_cmd='t')['status'] == 'done'
        assert steps == ['check', 't', 't']
        assert all('diagnostics' not in p for p in fake.payloads if p['agent'] == 'judge')


def test_engine_events_emitted_in_order():
    eng, fake = engine()
    assert eng.on_event is None and eng.steer is None and eng.check_cmd is None
    item = sl('ui')
    baseline = eng.run_slice(item, 'hard', test_cmd='t')
    assert (baseline['status'], baseline['attempts'], baseline['review']) == ('done', 1, 'pass')
    assert 'diagnostics' not in baseline
    assert all('owner_steer' not in p and 'diagnostics' not in p for p in fake.payloads)

    eng, observed = engine()
    steps = []
    eng.on_event = lambda event, **fields: steps.append((event, fields))
    observed.replies['worker'] = lambda p, n: steps.append('worker') or '{}'
    observed.replies['judge'] = lambda p, n: steps.append('judge reply') or '{"verdict": "pass"}'
    eng.shell = lambda cmd: steps.append(cmd) or (0, 'log')
    res = eng.run_slice(item, 'hard', test_cmd='t')
    assert res == baseline and observed.payloads == fake.payloads
    assert steps == [('attempt', {'slice': 's1', 'attempt': 1, 'model': 'neon'}), 'worker', 't',
                     ('test', {'slice': 's1', 'attempt': 1, 'exit_code': 0}), 'judge reply',
                     ('judge', {'slice': 's1', 'attempt': 1, 'model': res['judge'], 'verdict': 'pass'})]


def test_one_judge_rejection_hands_the_slice_to_the_next_model_with_the_reasons():
    # fix 3 (owner 2026-11-30, 1.0.249): no stop on a judge rejection; the next cell gets the rejection
    eng, fake = engine()
    fake.replies['judge'] = _fail_judge(n_fail=1)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['attempts'] == 2 and 'stop' not in res, res
    assert [c[1] for c in fake.of('worker')] == ['claude-opus-5-5', 'gemini-4-neon'], fake.of('worker')
    second = [p for p in fake.payloads if p['agent'] == 'worker'][1]
    rej = second['previous']['rejection']
    assert rej['defects'][0] == {'where': 'a.py:3', 'defect': 'goal (b) not met', 'to_pass': 'return the exact value'}
    assert second['rejection_rule'] == route.REJECT_RULE and rej['diff_excerpt'] == '' and rej['attempt'] == 1
    hand = res['judge_handoffs']
    assert len(hand) == 1 and hand[0]['from'] == 'opus' and hand[0]['attempt'] == 1, hand
    assert not [s for s in eng.ledger.subs if s.get('reason') == 'judge_handoff'], eng.ledger.subs
    assert 'goal (b) not met' in hand[0]['detail'] and res['judge_rejects'] == 1
    assert any(r['kind'] == 'judge_fail' for r in eng.refusals), eng.refusals


def test_judge_rejections_walk_the_whole_chain_and_the_last_adds_no_handoff():
    eng, fake = engine()
    fake.replies['judge'] = _fail_judge()
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['attempts'] == 3 and res['action'] == 'split_or_replan' and 'stop' not in res, res
    assert [h['from'] for h in res['judge_handoffs']] == ['opus', 'neon'], res['judge_handoffs']
    assert not hasattr(route, 'JUDGE_RETRIES') and not hasattr(eng, 'judge_retries')


def test_test_failures_keep_the_attempt_table():
    eng, fake = engine(shell_code=1)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['attempts'] == 3 and 'stop' not in res and not fake.of('judge'), res


def _judge_reply(defects, brief=None):
    data = {'verdict': 'fail', 'defects': defects}
    if brief is not None:
        data['brief'] = brief
    return lambda p, n: json.dumps(data)


def test_a_cut_off_log_defect_never_fails_a_slice():
    # fix 10 (owner 2026-11-30): a truncated or incomplete test log is never a fail reason
    for text in ('the test frame is truncated before the summary line', 'Test output is cut off mid-run',
                 'the log ends during the test run', 'the test output does not show the result',
                 'the frame reports exit 0 and ends'):
        eng, fake = engine()
        fake.replies['judge'] = _judge_reply([{'defect': text, 'where': 'test', 'to_pass': 'show the full log'}])
        res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
        assert res['status'] == 'done' and res['attempts'] == 1, (text, res)
        assert any('not blocking (cut-off log)' in n for n in res.get('nits') or []), (text, res)


def test_a_ceremony_defect_never_fails_a_slice():
    # fix 11 (owner 2026-11-30): a line about how the worker reports is never checked against the diff
    for text in ('the worker did not report the changed function with line numbers',
                 'goal says report in 10 lines or fewer; no report was given'):
        eng, fake = engine()
        fake.replies['judge'] = _judge_reply([{'defect': text, 'where': 'a.py:1', 'to_pass': 'add the report'}])
        res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
        assert res['status'] == 'done' and res['attempts'] == 1, (text, res)
        assert any('not blocking (ceremony)' in n for n in res.get('nits') or []), (text, res)


def test_a_real_defect_next_to_a_nonblocking_one_still_fails():
    eng, fake = engine()
    fake.replies['judge'] = _judge_reply([
        {'defect': 'the test log is truncated', 'where': 'test', 'to_pass': 'x'},
        {'defect': 'goal (b) not met', 'where': 'a.py:3', 'to_pass': 'return the exact value',
         'quote': 'works as asked'}])
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['attempts'] == 3 and res['status'] != 'done', res
    rej = [p for p in fake.payloads if p['agent'] == 'worker'][1]['previous']['rejection']
    assert [d['where'] for d in rej['defects']] == ['a.py:3'], rej


def test_nonblocking_defect_classifier():
    nb = route.nonblocking_defect
    assert nb({'defect': 'the test output is elided', 'where': 'test'}) == 'cut-off log'
    assert nb({'defect': 'Report the changed function and line', 'where': 'contract'}) == 'ceremony'
    for text in ('goal (b) not met', 'the parser truncates the key at 300 chars', 'log level is wrong in a.py'):
        assert nb({'defect': text, 'where': 'a.py:3'}) is None, text


def test_a_judge_brief_line_stops_the_slice_as_brief_defect():
    # rubric tweak B (fix 1 audit): a contract line no diff can meet is a brief fault; no handoff to another model
    eng, fake = engine()
    fake.replies['judge'] = _judge_reply([], brief=['goal (c) "works as asked" asks for a.py and b.py to be one file'])
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'brief_defect' and res['attempts'] == 1 and len(fake.of('worker')) == 1, res
    assert 'goal (c)' in res['fault'], res
    assert any(r['kind'] == 'brief_defect' for r in eng.refusals), eng.refusals
    assert 'judge_handoffs' not in res


def test_a_brief_line_the_contract_lacks_or_the_judge_resolved_does_not_stop_the_run():
    # bug 20261202-075514: 'preserve existing status codes' was in neither brief nor plan, and the judge
    # said the explicit 404 line governs; the run stopped as brief_defect instead of handing the real defect on
    item = dict(sl('edit'), acceptance=['assert 404 for every /artifacts/file request'])
    lacks = 'The general requirement to "preserve existing status codes" conflicts with the 404 line'
    resolved = ('"preserve existing status codes" conflicts with "assert 404 for every /artifacts/file request". '
                'The explicit 404 requirement governs those URLs.')
    assert route.brief_line_dropped(lacks, item) == 'quoted line not in the contract'
    assert route.brief_line_dropped(resolved, item) == 'judge resolved the conflict'
    assert route.brief_line_dropped('no quote at all, goal is impossible', item)
    assert route.brief_line_dropped('"assert 404 for every /artifacts/file request" contradicts the repo', item) is None
    eng, fake = engine()
    real = {'defect': 'traversal requests use envelopes signed for project 2', 'where': 'tests/test_privacy.py:634',
            'to_pass': 'sign for project 1', 'quote': 'assert 404 for every /artifacts/file request'}
    fake.replies['judge'] = lambda p, n: json.dumps({'verdict': 'fail', 'defects': [real], 'nits': [],
                                                     'brief': [lacks, resolved]})
    res = eng.run_slice(item, 'scoped', test_cmd='t')
    assert res['status'] != 'brief_defect', res
    assert not any(r['kind'] == 'brief_defect' for r in eng.refusals), eng.refusals
    assert len(fake.of('worker')) >= 2, res       # the real defect went on to another attempt
    fake2 = Fake()
    fake2.replies['judge'] = lambda p, n: json.dumps({'verdict': 'fail', 'defects': [], 'nits': [], 'brief': [lacks]})
    eng2, _ = engine(fake2)
    res2 = eng2.run_slice(item, 'scoped', test_cmd='t')
    assert res2['status'] != 'brief_defect', res2


def test_a_pass_with_a_brief_line_passes_and_keeps_it_as_a_nit():
    eng, fake = engine()
    fake.replies['judge'] = lambda p, n: json.dumps({'verdict': 'pass', 'defects': [], 'nits': [],
                                                     'brief': ['goal (d) names a missing file']})
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and any('goal (d)' in n for n in res.get('nits') or []), res


def test_a_directory_entry_in_files_owned_owns_every_path_under_it():
    # bug 20261202-122615-HausSight: 'pipeline/haussight/furnished/' was matched as an exact path, so new modules in it
    # were refused as stray and attempt 2 crammed the code into one file
    owned = ['pipeline/haussight/furnished/', 'tools/eval_placement.py', './tests/fixtures/furnished_synthetic/']
    files = ['pipeline/haussight/furnished/adapters.py', 'pipeline/haussight/furnished/sub/x.py',
             'tests/fixtures/furnished_synthetic/plan.json', 'tools/eval_placement.py']
    assert route.outside_owned(files, owned) == []
    assert route.outside_owned(['pipeline/haussight/furnishedX.py', 'pipeline/other.py'], owned) == \
        ['pipeline/haussight/furnishedX.py', 'pipeline/other.py']
    assert route.outside_owned(['a.py'], ['/']) == ['a.py']


def test_rejection_summary_and_compact_diff_are_bounded():
    diff = 'diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,3 @@\n ctx\n-old\n+new\n' + '+x\n' * 5000
    recs = [{'defect': 'd' * 900, 'where': 'a.py:%d' % i, 'to_pass': 't'} for i in range(10)]
    rej = route.rejection_summary('sol', recs, [], diff, 1)
    assert len(rej['defects']) == route.REJECT_DEFECTS and all(len(r['defect']) <= route.REJECT_FIELD for r in rej['defects'])
    assert len(rej['diff_excerpt']) <= route.REJECT_DIFF + 60 and ' ctx' not in rej['diff_excerpt']
    assert rej['diff_excerpt'].startswith('diff --git a/a.py b/a.py\n@@ -1,3 +1,3 @@\n-old\n+new')
    assert len(json.dumps(rej)) < 12000
    loose = route.rejection_summary('sol', [], ['plain defect'], '')
    assert loose['defects'] == [{'where': '', 'defect': 'plain defect', 'to_pass': ''}] and 'attempt' not in loose


def test_tried_load_carries_only_the_newest_rejection():
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    item = dict(sl('edit'), goal='G')
    for i in range(3):
        route.tried_record(path, item, {'run': 'r%d' % i, 'attempt': 1, 'writer': 'neon', 'reason': 'x',
                                        'rejection': {'judge': 'opus', 'defects': [], 'n': i}})
    got = route.tried_load(path, item)
    assert got[0]['rejection']['n'] == 2 and all('rejection' not in r for r in got[1:]), got


def test_self_check_is_off_by_default_and_a_free_unmet_line_skips_the_paid_judge():
    eng, fake = engine()
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert not fake.of('self_check')
    eng, fake = engine(self_check=True)
    fake.replies['self_check'] = lambda p, n: json.dumps({'ok': n > 1, 'unmet': [] if n > 1 else ['acceptance 1: no test']})
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['attempts'] == 2, res
    assert fake.of('self_check') == [(F, 'gemini-3.5-flash-lite', 'low')] * 2
    assert len(fake.of('judge')) == 1                 # attempt 1 never reached the paid judge
    second = [p for p in fake.payloads if p['agent'] == 'worker'][1]
    assert second['previous']['defects'] == ['self-check: acceptance 1: no test'], second
    sc = [p for p in fake.payloads if p['agent'] == 'self_check'][0]
    assert sc['diff'] == 'diff' and sc['cut'] is False and sc['contract']['id'] == 's1'


def test_self_check_down_lane_never_stops_the_slice():
    eng, fake = engine(self_check=True)
    exhaust(eng, F)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and any('self-check skipped' in n for n in res.get('notes', [])), res


def test_size_note_flags_a_large_non_claude_slice_never_caps_it():
    big = lambda item: {'raw': route.SIZE_NOTE_RAW, 'weighted': 1, 'turns': 6}   # noqa: E731
    eng, fake = engine(estimate=big)
    res = eng.run_slice(sl('ui'), 'scoped', test_cmd='t')       # the ui row starts on Neon
    assert res['status'] == 'done' and res['size_note']['estimate_raw'] == route.SIZE_NOTE_RAW, res
    w = [p for p in fake.payloads if p['agent'] == 'worker'][0]
    assert w['size_rule'] == route.SIZE_RULE and w['size_note'] == res['size_note']
    eng, fake = engine(estimate=lambda item: {'raw': 10, 'weighted': 1, 'turns': 6})
    assert 'size_note' not in eng.run_slice(sl('ui'), 'scoped', test_cmd='t')
    eng, fake = engine(estimate=big)                              # a Claude-first row gets no size note
    assert 'size_note' not in eng.run_slice(sl('edit'), 'scoped', test_cmd='t')



def test_frame_is_the_whole_log_or_its_head_and_tail_with_a_marked_middle():
    # bug (RES-36, owner 2026-11-30): the frame was the first 2000 chars of the last 200 lines and lost the summary
    eng, fake = engine()
    log = '\n'.join('build step %04d compiling module_%04d.cpp -O2 -Wall' % (i, i) for i in range(300))
    log += '\n100% tests passed, 0 tests failed out of 42'
    assert 2000 < len(log) < route.FRAME_MAX_CHARS and log.count('\n') > 200
    got = eng.triage(0, log)
    assert got['status'] == 'pass' and got['frame'] == 'exit 0\n' + log           # whole, verbatim, exit line first
    assert eng.triage(0, 'ok\n100% tests passed')['frame'] == 'exit 0\nok\n100% tests passed'
    big = 'HEAD-START\n' + ''.join('line %06d warning: x\n' % i if i % 10 == 0 else 'line %06d error y\n' % i
                                     if i % 25 == 0 else 'line %06d ok\n' % i for i in range(6000))
    big += '100% tests passed'
    assert len(big) > route.FRAME_MAX_CHARS
    got = eng.triage(0, big)
    first, rest = got['frame'].split('\n', 1)
    assert first == 'exit 0' and rest.startswith(big[:route.FRAME_HEAD_CHARS]) and rest.startswith('HEAD-START')
    assert rest.endswith(big[-route.FRAME_TAIL_CHARS:]) and got['frame'].endswith('100% tests passed')
    mid = big[route.FRAME_HEAD_CHARS:len(big) - route.FRAME_TAIL_CHARS]
    lines = mid.splitlines()
    marker = '[... %d lines / %d chars omitted from the middle ...]' % (len(lines), len(mid))
    # 1.0.250 audit item 9 (owner 2026-11-30): the marker counts what was cut and summarizes nothing
    assert 'match error' not in rest and 'match warn' not in rest
    assert not hasattr(route, '_ERR_RE') and not hasattr(route, '_WARN_RE')
    assert '\n' + marker + '\n' in rest, rest[route.FRAME_HEAD_CHARS:route.FRAME_HEAD_CHARS + 200]
    assert len(rest) == route.FRAME_HEAD_CHARS + route.FRAME_TAIL_CHARS + len(marker) + 2
    assert route.judge_frame(big) == route.judge_frame(big)                         # deterministic
    fake.replies['triage'] = 'not json'                  # a failed triage answer falls back to the same frame
    bad = eng.triage(2, big)
    assert bad['status'] == 'fail' and bad['frame'] == 'exit 2\n' + route.judge_frame(big)
    sent = [p for p in fake.payloads if p['agent'] == 'triage'][-1]
    assert sent['log'] == route.judge_frame(big) and not hasattr(route, 'FRAME_CHARS')

def test_routing_doc_matches_the_size_tier_writers():
    # 1.0.250 audit item 6 (owner 2026-11-30): the small tier is Sonnet, so the doc must not say Sonnet never writes
    doc = open(os.path.join(os.path.dirname(os.path.abspath(route.__file__)), 'ROUTING.md')).read()
    assert 'never writes' not in doc.lower()
    assert route.SIZE_TIERS['small'][0] == 'sonnet' and route.SONNET_MAX_LINES == 30
    assert 'Sonnet high under 30 expected lines' in doc
    assert 'Sonnet writes only as that small-tier first writer' in doc

def test_frame_names_the_test_command_after_the_exit_line():
    # RES-36 (owner 2026-11-30): the judge sees the command; report.json keeps it in full with the exit code
    cmd = 'cd sub && ./ci-unit-tests.sh --filter "a b"'
    eng, fake = engine(shell_code=0)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd=cmd)
    frame = fake.of_payload('judge')[0]['test_frame'] if hasattr(fake, 'of_payload') else \
        [p for p in fake.payloads if p['agent'] == 'judge'][0]['test_frame']
    assert frame.split('\n')[:3] == ['exit 0', 'command: ' + cmd, 'log'], frame
    assert res['tests'] == {'cmd': cmd, 'status': 'pass', 'exit': 0}, res['tests']
    # 1.0.250 audit item 13 (owner 2026-11-30): the command reaches Sol whole; the old 4000-char cut is gone
    assert route.TEST_CMD_FRAME_CHARS == 1000000
    long_cmd = 'python3 - <<EOF\n' + 'print(1)\n' * 1000 + 'EOF'
    assert len(long_cmd) > 4000
    got = eng.triage(1, 'boom\nFAILED x', long_cmd)
    first, second = got['frame'].split('\n')[:2]
    assert first == 'exit 1' and second == 'command: ' + long_cmd.replace('\n', '\\n'), second[-80:]
    assert 'omitted' not in second
    huge_cmd = 'echo ' + 'y' * route.TEST_CMD_FRAME_CHARS             # past the safety limit: one plain marker
    second = eng.triage(1, 'boom', huge_cmd)['frame'].split('\n')[1]
    assert second.endswith(' [... %d more chars of the command omitted ...]'
                           % (len(huge_cmd) - route.TEST_CMD_FRAME_CHARS)), second[-80:]
    assert len(second) < route.TEST_CMD_FRAME_CHARS + 80
    big = 'x' * (route.FRAME_MAX_CHARS + 5000)                      # the elision never cuts the command line
    assert eng.triage(0, big, cmd)['frame'].startswith('exit 0\ncommand: %s\n' % cmd)
    assert eng.triage(0, 'ok')['frame'] == 'exit 0\nok'            # no command given: as before
    seen = []
    eng, fake = engine(shell_code=1, on_attempt=seen.append)
    eng.run_slice(sl('edit'), 'scoped', test_cmd=cmd)
    assert seen[0]['test_cmd'] == cmd and seen[0]['test_exit'] == 1
    assert [r for r in eng.refusals if r['kind'] == 'test_fail'][0]['where'].startswith(cmd + ': exit 1')

def _gate(threshold, answers=None):
    asked, notes, answers = [], [], list(answers or [])

    def ask(info):
        asked.append(info)
        return answers.pop(0) if answers else {'decision': 'approve'}
    gate = route.PauseGate(threshold, 0.8, ask=ask, note=lambda k, i: notes.append((k, i)))
    return gate, asked, notes


def test_token_pause_below_threshold_only_warns_and_goes_on():
    gate, asked, notes = _gate(180)                 # each fake call is 150 tokens: 83% of 180
    eng, fake = engine(pause_gate=gate)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and not gate.asked and [k for k, _ in notes] == ['warn'], notes
    assert notes[0][1]['tokens'] == 150 and notes[0][1]['threshold'] == 180
    eng, fake = engine(pause_gate=route.PauseGate(1000, 0.8, ask=lambda i: 1 / 0))
    assert eng.run_slice(sl('edit'), 'scoped', test_cmd='t')['status'] == 'done'       # far below: no warn, no ask


def test_token_pause_approve_goes_on_with_state_and_a_raised_limit():
    gate, asked, notes = _gate(100, [{'decision': 'approve', 'threshold': 5000}])
    eng, fake = engine(pause_gate=gate)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and len(gate.asked) == 1 and gate.limit('s1') == 5000, (res, gate.asked)
    info = gate.asked[0]
    assert info['slice'] == 's1' and info['attempt'] == 1 and info['tokens'] == 150 and info['threshold'] == 100
    assert info['model'] == 'opus' and info['phase'].startswith('after the worker call') and info['files'] == ['a.py']
    assert [c[0] for c in fake.calls].count('judge') == 1          # the run went on to the test and the judge
    assert ('approved', ) == tuple(k for k, _ in notes if k == 'approved')
    sent = [p for p in fake.payloads if p['agent'] == 'worker'][0]
    assert sent['claude_pause_left'] == 100 and sent['claude_pause_info']['slice'] == 's1'
    gate, _, _ = _gate(100, [{'decision': 'approve'}])          # no new limit given: one more allowance
    eng, fake = engine(pause_gate=gate)
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert gate.limit('s1') == 150 + 100


def test_token_pause_decline_stops_the_slice_cleanly():
    gate, asked, notes = _gate(100, [{'decision': 'decline', 'why': 'too big'}])
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    eng, fake = engine(pause_gate=gate, tried_state=path)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'declined' and res['pause']['why'] == 'too big' and res['pause']['tokens'] == 150
    assert [c[0] for c in fake.calls].count('judge') == 0 and [c[0] for c in fake.calls].count('worker') == 1
    assert 'declined at the token pause' in open(path).read()
    assert route.PauseGate(100).check({'slice': 's', 'attempt': 1, 'tokens': 200})['decision'] == 'decline'  # no asker


def test_a_declined_run_does_not_count_toward_opus_once():
    # bug 20261219-083929: an owner decline at the token pause marked Opus as failed for the slice, so the
    # next run was refused ('Opus failed this slice in an earlier run') with the other providers off.
    d = tempfile.mkdtemp()
    path, sonnet = os.path.join(d, 'tried.jsonl'), os.path.join(d, 's.json')
    gate, asked, notes = _gate(100, [{'decision': 'decline', 'why': 'stop'}])
    item = sl('edit')
    eng, fake = engine(pause_gate=gate, tried_state=path, sonnet_state=sonnet)
    eng.run_id = 'run-1'
    assert eng.run_slice(item, 'scoped', test_cmd='t')['status'] == 'declined'
    assert all(r.get('cap_stop') for r in map(json.loads, open(path).read().splitlines()) if 'declined' in r['reason'])
    eng, fake = engine(tried_state=path, sonnet_state=sonnet, fallback_ok=lambda: False)
    eng.run_id = 'run-2'
    res = eng.run_slice(item, 'scoped', test_cmd='t')
    assert res['status'] != 'needs_fallback_approval', res
    assert [c[1] for c in fake.of('worker')][0] == 'claude-opus-5-5', fake.of('worker')


def test_an_approved_cap_threshold_also_raises_the_slice_token_pause():
    # bug 20261206-120823: approve --threshold 900000 at the cap pause, then the same run paused again
    # after the worker call at the old 300000 slice limit
    gate, asked, notes = _gate(300000, [{'decision': 'approve', 'threshold': 900000}, {'decision': 'decline'}])
    caps = []
    gate.cap_hook = caps.append
    assert gate.ask_cap({'slice': 's1', 'attempt': 1, 'used': 160000, 'others': 150187, 'cap': 300000}) == 900000
    assert caps == [900000] and gate.limit('s1') == 900000 and gate.limit('s2') == 300000
    assert gate.check({'slice': 's1', 'attempt': 1, 'tokens': 309167}) is None and len(asked) == 1
    assert gate.check({'slice': 's1', 'attempt': 1, 'tokens': 900001}) is not None and len(asked) == 2


def test_the_run_claude_cap_asks_at_the_pause_instead_of_a_budget_stop():
    # bug 20261202-064431: the cap equals the pause (300000), so the cap ended the run as budget_stop first
    ask = {'claude_pause_info': {'slice': 's1', 'attempt': 2, 'phase': 'in the worker call'}}

    def spent(gate):
        eng, fake = engine(claude_cap=10 ** 6, pause_gate=gate)
        eng.run_slice(sl('edit'), 'scoped', test_cmd='t')         # 150 tokens of Claude in the ledger
        eng.claude_cap = 200                                       # the next 150-token call would pass it
        return eng
    gate, asked, notes = _gate(10 ** 6, [{'decision': 'approve'}])
    eng = spent(gate)
    assert eng._claude_budget('worker', {'model': 'opus'}, ask) == 10 ** 6 and len(gate.asked) == 1, gate.asked
    info = gate.asked[0]
    assert info['cap_stop'] and info['slice'] == 's1' and info['attempt'] == 2 and info['threshold'] == 200
    assert info['tokens'] == 150 and 'shared Claude cap' in info['phase'] and eng.claude_cap == 150 + 10 ** 6
    gate, asked, notes = _gate(10 ** 6, [{'decision': 'decline', 'why': 'no'}])
    eng = spent(gate)
    try:
        eng._claude_budget('worker', {'model': 'opus'}, ask)
        raise AssertionError('no BudgetStop')
    except route.BudgetStop as stop:
        assert stop.info['cap'] == 200 and len(gate.asked) == 1 and eng.claude_cap == 200
    eng = spent(None)
    try:                                                            # no pause: the cap stops as before
        eng._claude_budget('worker', {'model': 'opus'}, ask)
        raise AssertionError('no BudgetStop')
    except route.BudgetStop:
        pass


def test_an_approved_cap_raises_the_shared_cap_for_a_parallel_run():
    # bug 20261204-043458 (owner: keep the cap shared): an approve of one run's cap pause writes the new
    # shared cap; a parallel run adopts it at its next check instead of pausing again on the same total
    import tempfile
    d = tempfile.mkdtemp()
    shared = os.path.join(d, 'claude_runs.json')
    gate, asked, notes = _gate(10 ** 6, [{'decision': 'approve', 'threshold': 5000}])
    eng, fake = engine(claude_cap=10 ** 6, pause_gate=gate, claude_shared=shared)
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    eng.claude_cap = 200
    ask = {'claude_pause_info': {'slice': 's1', 'attempt': 2}}
    assert eng._claude_budget('worker', {'model': 'opus'}, ask) is not None and eng.claude_cap == 5000
    assert route.claude_cap_raised(shared) == 5000
    other, _ = engine(claude_cap=200, claude_shared=shared)
    other.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert other.claude_cap == 5000 and not other.pause_gate     # adopted with no ask and no BudgetStop


def test_token_pause_on_the_neon_retry_carries_the_previous_attempt():
    class Costly(Fake):        # the Neon attempt is the expensive one
        def __call__(self, provider, model, effort, payload):
            out = Fake.__call__(self, provider, model, effort, payload)
            return dict(out, tokens_in=300) if payload['agent'] == 'worker' and model == route.MODELS['neon'][1] else out
    gate, asked, notes = _gate(160, [{'decision': 'approve'}])
    seq = iter([(1, 'FAILED x'), (0, 'ok')])
    eng, fake = engine(fake=Costly(), pause_gate=gate)
    eng.shell = lambda cmd: next(seq)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    models = [c[1] for c in fake.of('worker')]
    assert res['status'] == 'done' and models == [route.MODELS['opus'][1], route.MODELS['neon'][1]], (res, models)
    assert len(gate.asked) == 1, gate.asked
    info = gate.asked[0]
    assert info['attempt'] == 2 and info['model'] == 'neon' and info['tokens'] == 350
    assert info['previous']['defects'] == ['tests: fail'] and info['previous']['test_frame'].startswith('exit 1'), info['previous']


def test_self_check_full_diff_and_names():
    big = 'x' * 20000
    eng, fake = engine(self_check=True, diff_files=lambda s: {'files': list(s['files_owned']), 'text': big})
    fake.replies['self_check'] = json.dumps({'ok': True, 'unmet': []})
    item = dict(sl('edit'), acceptance=['the test `test_missing_name` passes'])
    eng.run_slice(item, 'scoped', test_cmd='t')
    sc = [p for p in fake.payloads if p['agent'] == 'self_check'][0]
    assert sc['cut'] is False and len(sc['diff']) == 20000, (sc['cut'], len(sc['diff']))
    assert 'test_missing_name' in sc['names_not_in_diff'], sc['names_not_in_diff']
    contest = {'goal': 'win the contest with `some_helper_name`', 'acceptance': ['a contest `other_helper_name`']}
    assert route.names_not_in_diff(contest, '') == [], route.names_not_in_diff(contest, '')
    assert route.names_not_in_diff({'goal': 'a test of `some_helper_name`'}, '') == ['some_helper_name']


def test_self_check_drops_a_syntax_claim_the_passing_test_disproves():
    # bug 20261207-000632: flash_lite called a diff 'syntax and logic errors' after its build passed
    eng, fake = engine(self_check=True)
    fake.replies['self_check'] = json.dumps({'ok': False, 'unmet': [
        'control flow has an inner else branch before the else-if chain, resulting in syntax and logic errors']})
    out = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    sc = [p for p in fake.payloads if p['agent'] == 'self_check'][0]
    assert sc.get('test_passed') == 't', sc.get('test_passed')
    assert any(p['agent'] == 'judge' for p in fake.payloads), [p['agent'] for p in fake.payloads]
    assert 'self-check' not in ' '.join(out.get('defects') or []), out.get('defects')
    assert route.BUILD_CLAIM_RE.search('the code does not compile') and \
        not route.BUILD_CLAIM_RE.search('the timeout is 30 s, the contract says 60 s')


def test_self_check_passes_a_removal_already_true_in_the_result_tree():
    # bug 20261202-035140: 'remove every e2e=True argument' on a file that never had one was refused
    assert route.contract_gate.removal_targets(
        {'goal': 'Every project is E2E; remove every e2e=True argument (tests/test_ledger.py). No `LEGACY_X` '
                 'remains. Keep foo.'}) == ['e2e=True', 'LEGACY_X']
    greps = []

    def shell(cmd):
        if cmd.startswith('git grep -q -F'):
            greps.append(cmd)
            return (1, '') if 'e2e=True' in cmd else (0, '')
        return 0, 'log'
    item = dict(sl('edit'), goal='Port the envelope; remove every e2e=True argument and every OLD_FLAG use')
    unmet = ['Goal: remove every e2e=True argument (tests/test_ledger.py)', 'Goal: OLD_FLAG still used in x.py']
    for reply, left in ((unmet[:1], 0), (unmet, 1), (['Goal: remove every e2e=True and OLD_FLAG use'], 1)):
        eng, fake = engine(self_check=True)
        eng.shell = shell
        fake.replies['self_check'] = json.dumps({'ok': False, 'unmet': reply})
        eng.run_slice(item, 'scoped', test_cmd='t')
        sc = [p for p in fake.payloads if p['agent'] == 'self_check'][0]
        assert sc['absent_after_change'] == ['e2e=True'], sc['absent_after_change']
        refused = [r for r in eng.refusals if r['by'] == 'self_check']
        assert bool(refused) == bool(left), (reply, eng.refusals)
        assert bool(fake.of('judge')) == (not left), (reply, fake.calls)
    assert greps and all("-- " in g for g in greps), greps
    # bug 20261202-040726: passive, 'nothing references' and negative-grep phrasings (run 20261202-040546)
    real = dict(sl('edit'), goal='In tests/test_ledger.py: (1) every project is created as an E2E project, and every '
                '`e2e=True` argument is removed; (4) nothing references e2e.is_enabled, policy.SERVER_READABLE_LABEL, '
                'the state `enabled` field or the word `legacy`. Keep every test.',
                acceptance=["! grep -nE 'legacy|e2e=|is_enabled|SERVER_READABLE_LABEL' tests/test_ledger.py"])
    targets = route.contract_gate.removal_targets(real)
    for t in ('e2e=True', 'e2e.is_enabled', 'policy.SERVER_READABLE_LABEL', 'legacy', 'e2e=', 'is_enabled'):
        assert t in targets, (t, targets)
    assert 'E2E' not in targets and 'e2e' not in targets, targets
    eng, fake = engine(self_check=True)
    eng.shell = lambda cmd: (1, '') if cmd.startswith('git grep -q -F') else (0, 'log')
    fake.replies['self_check'] = json.dumps({'ok': False, 'unmet': [
        'Port tests/test_ledger.py: only one test function was modified, leaving other test functions unported with '
        'old patterns, Legacy references, and e2e=True arguments.']})
    eng.run_slice(real, 'scoped', test_cmd='t')
    assert not [r for r in eng.refusals if r['by'] == 'self_check'] and fake.of('judge'), (eng.refusals, fake.calls)


def test_self_check_passes_every_clause_about_things_the_slice_files_never_had():
    # bug 20261202-042645 (run 20261202-042301-86299 s4-s2): the /artifacts/file requests and the
    # path-traversal test live in the sibling sub-slice's file; this file never had them
    goal = ('Port tests/test_e2e_rooms.py. Replace every plaintext message, artifact and promotion post, including any '
            'rooms.post_message call, with an envelope post: build it with make_envelope. Keep every access-control, '
            'isolation, path-traversal and promote test, with its function name unchanged where possible. Every '
            'request to a path starting with /artifacts/file must assert status 404.')
    item = dict(sl('edit'), goal=goal, files_owned=['tests/test_e2e_rooms.py'])
    q = route.contract_gate.quantified_targets(item)
    for t in ('rooms.post_message', 'access-control', 'path-traversal', '/artifacts/file'):
        assert t in q, (t, q)
    assert route.contract_gate.loose_pattern('path-traversal') == 'path[-_ ]?traversal'
    unmet = ['Every request to a path starting with /artifacts/file must assert status 404 and the path-traversal '
             'test must be kept and adapted | where: tests/test_e2e_rooms.py']
    greps = []

    def shell(cmd, quiet=False):
        if cmd.startswith('git grep -q'):
            greps.append((cmd, quiet))
            return 1, ''
        return 0, 'log'
    for removed, left in (('', 0), ('-def test_path_traversal():\n', 1)):
        diff = lambda s, r=removed: {'files': ['tests/test_e2e_rooms.py'],       # noqa: E731
                                     'text': 'diff --git a/x b/x\n--- a/x\n+++ b/x\n' + r + '+y\n'}
        eng, fake = engine(self_check=True, diff_files=diff)
        eng.shell = shell
        fake.replies['self_check'] = json.dumps({'ok': False, 'unmet': unmet})
        eng.run_slice(item, 'scoped', test_cmd='t')
        sc = [p for p in fake.payloads if p['agent'] == 'self_check'][0]
        refused = [r for r in eng.refusals if r['by'] == 'self_check']
        assert bool(refused) == bool(left), (removed, eng.refusals, sc.get('not_in_slice_files'))
        if not left:
            assert '/artifacts/file' in sc['not_in_slice_files'], sc
    assert any("-i -E --untracked -e 'path[-_ ]?traversal'" in c for c, _ in greps), greps
    assert all(quiet for c, quiet in greps), greps        # probes write no test-N.log


def test_self_check_fail_notifies_and_records():
    seen = []
    eng, fake = engine(self_check=True, on_attempt=seen.append)
    fake.replies['self_check'] = json.dumps({'ok': False, 'unmet': ['x']})
    eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert any(r['by'] == 'self_check' for r in eng.refusals), eng.refusals
    assert seen and seen[0]['self_check'] == 'fail', seen
    assert not fake.of('judge'), fake.calls


def test_no_edit_stop_is_no_change():
    fake, seen, workers, judges = Fake(), [], [], []

    def client(provider, model, effort, payload):
        if payload['agent'] == 'worker':
            workers.append(payload)
            if len(workers) == 1:
                raise route.ProviderError('no_edit', 'no edit after 12 turns', info={'turns': 12, 'limit': 12})
        if payload['agent'] == 'judge':
            judges.append(payload)
        return fake(provider, model, effort, payload)

    def on_attempt(rec):
        seen.append(dict(rec, worker_calls=len(workers), judge_calls=len(judges)))
    eng, _ = engine(client, on_attempt=on_attempt)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    first = seen[0]
    assert first['attempt'] == 1 and first['defects'] == '; '.join([route.NO_CHANGE]), first
    assert first['worker_calls'] == 1 and first['judge_calls'] == 0, first     # no retry, no judge
    assert workers[1]['previous']['defects'] == [route.NO_CHANGE], workers[1].get('previous')
    assert any('no edit' in n for n in res.get('notes', [])), res


def test_first_no_edit_stop_of_opus_is_one_retry_on_opus_not_opus_once():
    # bug 20261202-042645: Opus read the API a 636-line port needs for 15 turns, was stopped by the
    # no-edit limit and charged opus_once; the first stop retries Opus once with no no-edit limit
    for stops in (1, 2):
        fake, workers = Fake(), []

        def client(provider, model, effort, payload, stops=stops):
            if payload['agent'] == 'worker':
                workers.append((model, payload))
                if len(workers) <= stops and 'opus' in model:
                    raise route.ProviderError('no_edit', 'no edit after 15 turns', info={'turns': 15, 'limit': 15})
            return fake(provider, model, effort, payload)
        eng, _ = engine(client)
        res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
        if 'opus' not in workers[0][0]:
            raise AssertionError('the edit row starts on %s, not Opus' % workers[0][0])
        assert 'opus' in workers[1][0] and workers[1][1].get('no_edit_off'), [w[0] for w in workers]
        assert workers[1][1]['previous']['no_edit_retry']['note'] == route.NO_EDIT_RETRY
        assert not workers[0][1].get('no_edit_off')
        if stops == 1:
            assert res['status'] != 'needs_fallback_approval', res
        else:     # a second stop is a failure: Opus never writes again
            assert all('opus' not in m for m, _ in workers[2:]), [w[0] for w in workers]
            assert res['status'] == 'needs_fallback_approval' or len(workers) > 2, res


def test_a_forgiven_no_edit_stop_is_not_charged_to_the_slice_share():
    # bug 20261202-070751: s4-s1's no-edit stop took 79k of its 149k share and the same-model retry got a
    # budget_stop. The stopped attempt is charged to the run cap only; the retry runs.
    fake, workers = Fake(), []

    def client(provider, model, effort, payload):
        if payload['agent'] == 'worker':
            workers.append((model, payload))
            if len(workers) == 1:
                err = route.ProviderError('no_edit', 'no edit after 15 turns', info={'turns': 15, 'limit': 15})
                err.tokens_in = 80000
                raise err
        return fake(provider, model, effort, payload)
    eng, _ = engine(client, claude_cap=300000)
    eng.slices_left = 2
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert len(workers) >= 2 and workers[1][1].get('no_edit_off'), (res, [w[0] for w in workers])
    assert res['status'] != 'budget_stop', res
    assert eng._slice_forgiven == 80000, eng._slice_forgiven


def test_nonblocking_negative_test_defect():
    # bug 20261202-070751: rejection tests post a bad envelope on purpose
    nb = route.nonblocking_defect
    text = ('The message rejection test posts a hard-coded string as its envelope, and the promotion rejection test '
            'still posts without an envelope. The contract requires both requests to use an envelope built by '
            'make_envelope.')
    assert nb({'defect': text, 'where': 'tests/test_e2e_rooms.py:35'}) == 'negative test'
    for real in ('The rejection test does not assert the 400 status',
                 'The rejection test is missing its 400 assertion on the response body',
                 'test_login posts without a token; the contract requires a signed token',
                 'The negative test is missing'):
        assert nb({'defect': real, 'where': 'x.py:1'}) is None, real


def test_first_turn_cap_stop_with_a_diff_is_one_retry_on_opus_not_judged():
    # bug 20261202-063816: Opus hit the 25-turn cap mid-port; the half diff was judged, failed and
    # charged to opus_once. The first turn-cap stop with a diff retries the same model; no test or judge on it.
    d = tempfile.mkdtemp()
    path = os.path.join(d, 'tried.jsonl')
    fake, workers = Fake(), []

    def client(provider, model, effort, payload):
        if payload['agent'] == 'worker':
            workers.append((model, payload))
            if len(workers) == 1:
                return {'text': route.TURN_CAP_TEXT + ' partial', 'tokens_in': 100, 'tokens_out': 50}
        return fake(provider, model, effort, payload)
    eng, _ = engine(client, tried_state=path, sonnet_state=os.path.join(d, 's.json'))
    eng.run_id = 'run-1'
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    if 'opus' not in workers[0][0]:
        raise AssertionError('the edit row starts on %s, not Opus' % workers[0][0])
    assert 'opus' in workers[1][0] and workers[1][1].get('no_edit_off'), [w[0] for w in workers]
    assert workers[1][1]['previous']['no_edit_retry']['note'] == route.TURN_CAP_RETRY
    assert len(fake.of('judge')) == 1, fake.of('judge')     # only the finished attempt is judged
    assert res['status'] == 'done', res
    rows = route.tried_load(path, sl('edit'))
    assert any(r.get('cap_stop') for r in rows), rows


def test_turn_cap_retry_names_owned_files_never_written_and_a_missing_test_file_is_the_models_fault():
    # bug 20261205-034943-HausSight: Opus hit the turn cap with photos.py done and the new test file unwritten; the
    # continuation never wrote it, the test exited 4 (file not found) and the fault model said brief_defect
    d = tempfile.mkdtemp()
    item = sl('edit', files=('photos.py', 'tests/test_photos.py'))
    fake, workers = Fake(), []

    def client(provider, model, effort, payload):
        if payload['agent'] == 'worker':
            workers.append((model, payload))
            if len(workers) == 1:
                return {'text': route.TURN_CAP_TEXT + ' partial', 'tokens_in': 100, 'tokens_out': 50}
        return fake(provider, model, effort, payload)
    eng, _ = engine(client, tried_state=os.path.join(d, 't.jsonl'), sonnet_state=os.path.join(d, 's.json'),
                    diff_files=lambda s: {'files': ['photos.py'], 'text': 'diff'})
    eng.run_id = 'run-1'
    eng.shell = lambda cmd, **kw: ((1, '') if cmd.startswith('test -e') else
                                   (4, 'ERROR: file or directory not found: tests/test_photos.py'))
    fake.replies['triage'] = json.dumps({'status': 'fail', 'frame': 'file or directory not found: tests/test_photos.py'})
    fake.replies['fault'] = json.dumps({'fault': 'brief', 'why': 'test file missing',
                                        'evidence': 'file or directory not found: tests/test_photos.py'})
    res = eng.run_slice(item, 'scoped', test_cmd='pytest tests/test_photos.py')
    note = workers[1][1]['previous']['no_edit_retry']['note']
    assert note == route.TURN_CAP_RETRY + route.TURN_CAP_UNWRITTEN % 'tests/test_photos.py', note
    assert res['status'] != 'brief_defect', res
    assert 'brief_defect' not in [r['kind'] for r in eng.refusals], eng.refusals
    assert not fake.of('fault'), 'an unwritten owned file needs no fault model call'
    kind, why = eng.fault(item, ['tests: fail'], {'files': ['photos.py'], 'text': 'diff'}, 'tests/test_photos.py')
    assert kind == 'model' and 'tests/test_photos.py' in why, (kind, why)
    eng.shell = lambda cmd, **kw: (0, '')       # the file exists (written before this slice): not the gap
    assert eng.unwritten_owned(item, {'files': ['photos.py']}, 'test_photos.py') == []


def test_a_forgiven_cap_stop_row_does_not_count_toward_opus_once():
    d = tempfile.mkdtemp()
    path = os.path.join(d, 'tried.jsonl')
    item = sl('edit')
    route.tried_record(path, item, {'run': 'run-1', 'attempt': 1, 'writer': 'opus', 'reason': 'turn cap stop',
                                    'cap_stop': True})
    eng, fake = engine(tried_state=path, sonnet_state=os.path.join(d, 's.json'), fallback_ok=lambda: False)
    eng.run_id = 'run-2'
    res = eng.run_slice(item, 'scoped', test_cmd='t')
    assert res['status'] != 'needs_fallback_approval', res
    assert [c[1] for c in fake.of('worker')][0] == 'claude-opus-5-5', fake.of('worker')


def test_an_env_test_failure_does_not_count_toward_opus_once():
    # bug 20261204-063853: a corrupt PCH (test_env) failed Opus; the rerun after the owner fixed the
    # environment was held 'opus_once' for a Fallback to Neon. An env failure is not the writer's failure.
    d = tempfile.mkdtemp()
    path, sonnet = os.path.join(d, 'tried.jsonl'), os.path.join(d, 's.json')
    item = sl('edit')
    frame_line = r'C:\hsbuild\src\tests\EngineTests.cu:239: CHECK failed: last.tier1StepsCommitted >= 2ULL'
    eng, fake = engine(tried_state=path, sonnet_state=sonnet, fallback_ok=lambda: False, shell_code=1)
    eng.run_id = 'run-1'
    eng.shell = lambda cmd, **kw: (1, frame_line)
    fake.replies['triage'] = json.dumps({'status': 'fail', 'frame': frame_line})
    fake.replies['fault'] = json.dumps({'fault': 'brief', 'why': 'breaks EngineTests', 'evidence': frame_line})
    res = eng.run_slice(item, 'scoped', test_cmd='t')
    assert 'test_env' in [r['kind'] for r in eng.refusals], eng.refusals
    assert [c[1] for c in fake.of('worker')] == ['claude-opus-5-5'], fake.of('worker')
    rows = [json.loads(l) for l in open(path) if l.strip()]
    assert rows and all(r.get('env_fail') for r in rows if r.get('writer') == 'opus'), rows
    eng, fake = engine(tried_state=path, sonnet_state=sonnet, fallback_ok=lambda: False)
    eng.run_id = 'run-2'
    res = eng.run_slice(item, 'scoped', test_cmd='t')
    assert res['status'] != 'needs_fallback_approval', res
    assert [c[1] for c in fake.of('worker')][0] == 'claude-opus-5-5', fake.of('worker')


def test_a_build_lock_error_in_the_log_is_env_even_when_the_fault_model_blames_the_model():
    # bug 20261204-204547: two runs shared C:/hsbuild/cond_s30; CMake generate failed with ninja
    # 'failed recompaction: Permission denied' (winbuild exit 92). The fault model said 'model', the env check ran
    # only on a 'brief' answer, so it was test_fail against Opus with opus_once set and the fallback held.
    d = tempfile.mkdtemp()
    path, sonnet = os.path.join(d, 'tried.jsonl'), os.path.join(d, 's.json')
    item = sl('edit')
    log = ('-- Generating done (0.4s)\nCMake Error:\n  Running\n   ninja.exe -C C:/hsbuild/cond_s30/build -t restat\n'
           '  failed with:\n   ninja: error: failed recompaction: Permission denied\nCMake Generate step failed.')
    eng, fake = engine(tried_state=path, sonnet_state=sonnet, fallback_ok=lambda: False, shell_code=1)
    eng.run_id = 'run-1'
    eng.shell = lambda cmd, **kw: (92, log)
    fake.replies['triage'] = json.dumps({'status': 'fail', 'frame': 'CMake Generate step failed.'})
    fake.replies['fault'] = json.dumps({'fault': 'model', 'why': 'the worker broke the build'})
    eng.run_slice(item, 'scoped', test_cmd='t')
    kinds = [r['kind'] for r in eng.refusals]
    assert 'test_env' in kinds, eng.refusals
    assert not fake.of('fault'), 'a host error needs no fault model call'
    assert [c[1] for c in fake.of('worker')] == ['claude-opus-5-5'], fake.of('worker')
    rows = [json.loads(l) for l in open(path) if l.strip()]
    assert rows and all(r.get('env_fail') for r in rows if r.get('writer') == 'opus'), rows
    for line in ('ninja: error: failed recompaction: Permission denied', 'ninja: error: opening build log: Access is denied',
                 'The process cannot access the file because it is being used by another process', 'Text file busy'):
        assert route._ENV_FAULT.search(line), line
    assert not route._ENV_FAULT.search('src/a.cpp:3: error: Permission denied is not a type'), 'plain text is not a lock'


def test_a_legacy_env_row_without_the_flag_is_read_from_the_runs_refusals():
    # bug 20261204-065158: the Opus row written before 1.0.324 has no env_fail flag; its run's
    # refusals.jsonl says test_env for that slice and attempt, so opus_once must still skip it
    d = tempfile.mkdtemp()
    path, sonnet = os.path.join(d, 'tried.jsonl'), os.path.join(d, 's.json')
    item = sl('edit')
    row = {'run': 'run-old', 'attempt': 1, 'slice': item['id'], 'writer': 'opus', 'judge': 'test',
           'reason': 'tests fail: exit 93'}
    route.tried_record(path, item, row)
    eng, fake = engine(tried_state=path, sonnet_state=sonnet, fallback_ok=lambda: False)
    eng.run_id = 'run-a'
    held = eng.run_slice(item, 'scoped', test_cmd='t')
    assert held['status'] == 'needs_fallback_approval', held      # no refusal record: a real Opus failure
    os.makedirs(os.path.join(d, 'runs', 'run-old'))
    with open(os.path.join(d, 'runs', 'run-old', 'refusals.jsonl'), 'w') as fh:
        fh.write(json.dumps({'kind': 'test_fail', 'slice': item['id'], 'attempt': 1}) + '\n')
        fh.write(json.dumps({'kind': 'test_env', 'slice': item['id'], 'attempt': 1}) + '\n')
    eng, fake = engine(tried_state=path, sonnet_state=sonnet, fallback_ok=lambda: False)
    eng.run_id = 'run-b'
    res = eng.run_slice(item, 'scoped', test_cmd='t')
    assert res['status'] != 'needs_fallback_approval', res
    assert [c[1] for c in fake.of('worker')][0] == 'claude-opus-5-5', fake.of('worker')


def test_a_stray_refusal_in_the_installed_harness_does_not_count_toward_opus_once():
    # 20261207-161023: 1.0.359 linked .claude/harness/__pycache__ and backup as symlinks, the stray
    # check refused Opus for them, and the rerun on 1.0.360 was held 'opus_once' for a Fallback to Neon
    assert route.harness_stray(['.claude/harness/__pycache__', ' .claude/harness/backup'])
    assert not route.harness_stray(['.claude/harness/backup', 'src/x.py']) and not route.harness_stray([])
    assert not route.harness_stray(['.claude/harnessX/a'])
    for reason, held in (('wrote outside files_owned: src/other.cpp', True),
                         ('wrote outside files_owned: .claude/harness/__pycache__, .claude/harness/backup', False)):
        d = tempfile.mkdtemp()
        path, sonnet = os.path.join(d, 'tried.jsonl'), os.path.join(d, 's.json')
        item = sl('edit')
        route.tried_record(path, item, {'run': 'run-old', 'attempt': 1, 'slice': item['id'], 'writer': 'opus',
                                        'judge': None, 'reason': reason})
        eng, fake = engine(tried_state=path, sonnet_state=sonnet, fallback_ok=lambda: False)
        eng.run_id = 'run-new'
        res = eng.run_slice(item, 'scoped', test_cmd='t')
        assert (res['status'] == 'needs_fallback_approval') == held, (reason, res)
        if not held:
            assert [c[1] for c in fake.of('worker')][0] == 'claude-opus-5-5', fake.of('worker')


def test_a_slice_with_siblings_left_gets_only_its_share_of_the_claude_cap():
    # bug 20261202-063816: s4-s1's two Opus attempts took 239k of 300k; s4-s2 got 0 attempts
    eng, _ = engine(claude_cap=300000)
    eng.ledger.calls[:] = [{'agent': 'worker', 'provider': 'anthropic', 'model': 'opus', 'tokens': 120000}]
    eng._slice_calls0 = 0
    eng.slices_left = 1     # alone: 120k + 120k fits the run cap
    assert eng._claude_budget('worker', {'model': 'opus'}) == 180000
    eng.slices_left = 2     # a sibling still to run: share 150k, so no second 120k attempt
    try:
        eng._claude_budget('worker', {'model': 'opus'})
        raise AssertionError('no share stop')
    except route.BudgetStop as stop:
        assert stop.info['share'] == 150000 and stop.info['slices_left'] == 2, stop.info
        assert 'share 150000' in str(stop)
    eng._slice_calls0 = 1   # the sibling's first call always runs
    assert eng._claude_budget('worker', {'model': 'opus'}) == 180000


def test_in_call_cap_stop_keeps_partial_diff():
    files = ['a.py', 'b.py']
    diff = lambda s: {'files': list(files), 'text': 'diff --git a/a.py b/a.py\n+x\n'}   # noqa: E731
    for in_call in (True, False):
        fake = Fake()

        def client(provider, model, effort, payload):
            if payload['agent'] == 'worker':
                info = {'agent': 'worker', 'model': model, 'used': 55000, 'next': 0, 'cap': 300000}
                if in_call:
                    info['in_call'] = True
                raise route.BudgetStop(info)
            return fake(provider, model, effort, payload)
        eng, _ = engine(client, diff_files=diff, claude_cap=300000)
        out = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
        assert out['status'] == 'budget_stop', out
        if in_call:
            assert out['budget']['partial_diff']['files'] == files, out['budget']
        else:
            assert 'partial_diff' not in out['budget'], out['budget']


def test_validate_plan_rejects_more_than_five_tests():
    six = dict(sl(sid='s1'),
               goal='Add test_one, test_two, test_three and test_four',
               acceptance=['test_five passes', 'test_six passes'])
    errs = route.validate_plan({'slices': [six]})
    want = 'slice s1: ' + route.contract_gate.too_many_tests(six)
    assert want in errs, errs
    five = dict(sl(sid='s1'),
                goal='Update tests/test_route.py with test_one, test_two, test_three',
                acceptance=['test_four passes', 'test_five passes'])
    assert route.validate_plan({'slices': [five]}) == []


def test_unittest_module_in_contract_is_met_by_an_existing_file():
    # bug 20261215-050056: 'python3 -m unittest -q test_cache' named a module; git grep 'def test_cache'
    # never matched, so every attempt was refused as missing_test
    item = dict(sl('edit', files=['cloth/cache.py', 'cloth/test_cache.py']), goal='Dedupe the cache',
                acceptance=['cd cloth && python3 -m unittest -q test_cache && cd -'])
    cmds = []
    eng, fake = engine(self_check=True,
                       diff_files=lambda s: {'files': ['cloth/cache.py'], 'text': '+++ b/cloth/cache.py\n+x = 1\n'})
    fake.replies['self_check'] = json.dumps({'ok': True, 'unmet': []})

    def shell(cmd):
        cmds.append(cmd)
        if 'git grep' in cmd:
            return (1, '')
        if 'git ls-files' in cmd:
            return (0, 'cloth/test_cache.py\n')
        return (0, 'ok')
    eng.shell = shell
    res = eng.run_slice(item, 'scoped', test_cmd='t')
    assert not [r for r in eng.refusals if r['kind'] == 'missing_test'], eng.refusals
    assert any("git ls-files -- 'test_cache.*' '*/test_cache.*'" in c for c in cmds), cmds
    assert fake.of('judge'), (res, fake.calls)


def test_missing_contract_test_refuses_before_self_check_and_judge():
    item = dict(sl('edit', files=['a.py', 'tests/test_a.py']),
                goal='Add widget and test_new_widget',
                acceptance=['test_new_widget passes as asked'])
    seen, cmds = [], []
    eng, fake = engine(self_check=True, on_attempt=seen.append,
                       diff_files=lambda s: {'files': ['a.py'], 'text': '+++ b/a.py\n+x = 1\n'})
    eng.shell = lambda cmd: (cmds.append(cmd), (1, '') if 'git grep' in cmd else (0, 'ok'))[1]
    res = eng.run_slice(item, 'scoped', test_cmd='t')
    assert res['status'] == 'failed' and res['attempts'] == 3, res
    assert fake.of('self_check') == [] and fake.of('judge') == [], fake.calls
    assert any('git grep -q -E' in c and 'test_new_widget' in c for c in cmds), cmds
    assert seen[0]['verdict'] == 'missing_test' and 'missing test: test_new_widget' in seen[0]['defects'], seen[0]
    ref = [r for r in eng.refusals if r['kind'] == 'missing_test'][0]
    assert ref['by'] == 'gate' and ref['defect'] == 'contract-named test test_new_widget is not in the diff', ref
    assert ref['where'] == 'tests/test_a.py: test_new_widget' and ref['to_pass'], ref
    assert 'define the test function test_new_widget' in ref['to_pass'], ref
    workers = [p for p in fake.payloads if p['agent'] == 'worker']
    assert workers[1]['previous']['defects'] == ['missing test: test_new_widget'], workers[1]
    assert [c[1] for c in fake.of('worker')][:2] == [OPUS, 'gemini-4-neon'], fake.of('worker')
    # Added diff line defining the test lets self_check and judge run
    eng2, fake2 = engine(self_check=True,
                         diff_files=lambda s: {'files': ['tests/test_a.py'],
                                               'text': '+++ b/tests/test_a.py\n+def test_new_widget():\n+    pass\n'})
    fake2.replies['self_check'] = json.dumps({'ok': True, 'unmet': []})
    eng2.shell = lambda cmd: (1, '') if 'git grep' in cmd else (0, 'ok')
    res2 = eng2.run_slice(item, 'scoped', test_cmd='t')
    assert res2['status'] == 'done' and len(fake2.of('self_check')) == 1 and len(fake2.of('judge')) == 1, (res2, fake2.calls)
    # Existing worktree definition via git grep also passes the gate
    eng3, fake3 = engine(diff_files=lambda s: {'files': ['a.py'], 'text': '+++ b/a.py\n+x = 2\n'})
    eng3.shell = lambda cmd: (0, '')
    res3 = eng3.run_slice(item, 'scoped', test_cmd='t')
    assert res3['status'] == 'done' and len(fake3.of('judge')) == 1, (res3, fake3.calls)


def test_judge_gets_the_plan_invariants_and_non_goals_and_a_defect_may_quote_them():
    item = dict(sl('edit'), goal='Add widget foo to a.py', acceptance=['widget foo returns 42'])
    eng, fake = engine()
    fake.replies['judge'] = json.dumps({'verdict': 'fail', 'defects': [
        {'defect': 'checks order broken', 'where': 'a.py:3', 'to_pass': 'check auth first',
         'quote': 'submit checks auth before quota'},
        {'defect': 'invented', 'where': 'a.py:1', 'to_pass': 'x', 'quote': 'nowhere in any input'},
    ]})
    verdict, defects, _ = eng.judge(A, item, 'scoped', 'diff', 'exit 0',
                                    invariants=['submit checks auth before quota'], non_goals=['no new endpoint'])
    sent = fake.payloads[-1]
    assert sent['invariants'] == ['submit checks auth before quota'], sent
    assert sent['non_goals'] == ['no new endpoint'], sent
    assert verdict == 'fail' and defects == ['a.py:3: checks order broken (to pass: check auth first)'], defects
    assert any('nowhere' not in n and 'invented' in n for n in eng.last_nits), eng.last_nits
    eng2, fake2 = engine()
    fake2.replies['judge'] = json.dumps({'verdict': 'pass', 'defects': []})
    eng2.judge(A, item, 'scoped', 'diff', 'exit 0')
    assert 'invariants' not in fake2.payloads[-1] and 'non_goals' not in fake2.payloads[-1], fake2.payloads[-1]


def test_judge_defect_without_contract_quote_is_judge_wrong():
    item = dict(sl('edit'), goal='Add widget foo to a.py', acceptance=['widget foo returns 42'])
    parsed = route.judge_defects({'defects': [{'defect': 'd', 'where': 'a.py:1', 'to_pass': 'fix'}]})
    assert parsed is not None and parsed[1][0]['quote'] == '', parsed
    eng, fake = engine()
    fake.replies['judge'] = json.dumps({'verdict': 'fail', 'defects': [
        {'defect': 'missing bar', 'where': 'a.py:1', 'to_pass': 'add bar',
         'quote': 'invented requirement not in contract'},
        {'defect': 'wrong return', 'where': 'a.py:2', 'to_pass': 'return 42',
         'quote': 'widget foo returns 42'},
    ]})
    verdict, defects, _ = eng.judge(A, item, 'scoped', 'diff', 'exit 0')
    assert verdict == 'fail', (verdict, defects)
    assert defects == ['a.py:2: wrong return (to pass: return 42)'], defects
    assert 'judge wrong (quote not in contract): a.py:1: missing bar (to pass: add bar)' in eng.last_nits, eng.last_nits
    assert len(eng.last_defect_recs) == 1 and eng.last_defect_recs[0]['quote'] == 'widget foo returns 42'


def test_all_defects_judge_wrong_is_unverified_not_fail():
    item = dict(sl('edit'), goal='Add widget foo to a.py', acceptance=['widget foo returns 42'])
    bad_reply = json.dumps({'verdict': 'fail', 'defects': [
        {'defect': 'missing bar', 'where': 'a.py:1', 'to_pass': 'add bar', 'quote': ''},
    ]})
    eng, fake = engine(fallback_ok=lambda: False)
    fake.replies['judge'] = bad_reply
    res = eng.run_slice(item, 'scoped', test_cmd='t')
    assert res['status'] == 'done' and res['review'] == 'unverified' and res['attempts'] == 1, res
    assert len(fake.of('judge')) == 1 and eng.refusals == [], (fake.calls, eng.refusals)
    assert res['defects'] == ['judge wrong: a.py:1: missing bar (to pass: add bar)'], res
    assert 'judge wrong (quote not in contract): a.py:1: missing bar (to pass: add bar)' in res['nits'], res
    # Without a test command: kept for the owner as needs_test_or_judge, never retried or failed
    eng2, fake2 = engine(fallback_ok=lambda: False)
    fake2.replies['judge'] = bad_reply
    res2 = eng2.run_slice(item, 'scoped')
    assert res2['status'] != 'done' and res2['action'] == 'needs_test_or_judge', res2
    assert res2['review'] == 'unverified' and res2['attempts'] == 1, res2
    assert res2['defects'] == ['judge wrong: a.py:1: missing bar (to pass: add bar)'], res2


def test_refactor_row_follows_week_balance_and_neon_pause():
    with patch.dict(route.WORKER_TABLE, dict(route.WORKER_TABLE), clear=True):
        # balance=None keeps every row's attempt models unchanged
        for row_name, expected in (
            ('edit', ['opus', 'neon', 'sol']),
            ('refactor', ['neon', 'sol', 'fable']),
            ('ui', ['neon', 'sol', 'opus']),
            ('debug', ['neon', 'sol', 'opus']),
            ('research', ['neon', 'sol', 'fable']),
        ):
            eng0, fake0 = engine()
            fake0.judge = 'fail'
            res0 = eng0.run_slice(sl(row_name), 'hard' if row_name == 'refactor' else 'scoped', test_cmd='t')
            assert res0['models'] == expected, (row_name, res0['models'])

        # Sol lower than Neon on refactor row: Sol first, called once per slice, base row kept
        calls = []
        def sol_first():
            calls.append(1)
            return {'first': 'sol', 'neon_paused': False}
        eng, fake = engine(balance=sol_first)
        fake.judge = 'fail'
        res = eng.run_slice(sl('refactor'), 'hard', test_cmd='t')
        assert len(calls) == 1, calls
        assert res['models'] == ['sol', 'neon', 'fable'] and res['routed_row'] == 'refactor', res
        subs = [s for s in eng.ledger.subs if s.get('reason') == 'week_balance']
        assert len(subs) == 1 and subs[0]['note'] == 'table choice, no Fallback prompt', eng.ledger.subs

        # Picks row check keeps the base row 'refactor'
        raw_pick = {'v': 1, 'at': 10, 'typed': '', 'row': 'refactor',
                    'steps': {'worker': {'1': {'model': 'neon', 'effort': 'medium'}}}}
        norm_pick, errs, _ = route.pick_check(raw_pick, now=20)
        assert errs == [] and norm_pick is not None, errs
        eng_p, _ = engine(balance=lambda: {'first': 'sol', 'neon_paused': False}, picks=norm_pick)
        eng_p.run_slice(sl('refactor'), 'hard', test_cmd='t')
        assert not any(d.get('reason') == 'row_mismatch' for d in eng_p.pick_log['dropped']), eng_p.pick_log

        # Non-refactor row ignores week_balance; OpenAI off or down keeps Neon first
        eng_ui, _ = engine(balance=lambda: {'first': 'sol', 'neon_paused': False})
        res_ui = eng_ui.run_slice(sl('ui'), 'scoped', test_cmd='t')
        assert res_ui['models'] == ['neon'] and not [s for s in eng_ui.ledger.subs if s.get('reason') == 'week_balance']
        eng_off, _ = engine(off=('openai',), balance=lambda: {'first': 'sol', 'neon_paused': False})
        res_off = eng_off.run_slice(sl('refactor'), 'hard', test_cmd='t')
        assert res_off['models'] == ['neon'] and not [s for s in eng_off.ledger.subs if s.get('reason') == 'week_balance']
        eng_down, _ = engine(balance=lambda: {'first': 'sol', 'neon_paused': False})
        exhaust(eng_down, O)
        res_down = eng_down.run_slice(sl('refactor'), 'hard', test_cmd='t')
        assert res_down['models'] == ['neon'] and not [s for s in eng_down.ledger.subs if s.get('reason') == 'week_balance']

        # neon_paused drops Neon on every row that has it, pads with Sol, logs gemini_week_pause
        eng_np, fake_np = engine(balance=lambda: {'first': 'neon', 'neon_paused': True})
        fake_np.judge = 'fail'
        res_np = eng_np.run_slice(sl('refactor'), 'hard', test_cmd='t')
        assert res_np['models'] == ['sol', 'fable', 'sol'] and res_np['routed_row'] == 'refactor', res_np
        np_subs = [s for s in eng_np.ledger.subs if s.get('reason') == 'gemini_week_pause']
        assert len(np_subs) == 1 and np_subs[0]['note'] == 'table choice, no Fallback prompt', eng_np.ledger.subs
        keys_after_one = set(route.WORKER_TABLE)
        eng_np2, _ = engine(fallback_ok=lambda: False, balance=lambda: {'first': 'neon', 'neon_paused': True})
        res_np2 = eng_np2.run_slice(sl('refactor'), 'hard', test_cmd='t')
        assert res_np2['status'] == 'done' and res_np2['models'] == ['sol'], res_np2
        assert set(route.WORKER_TABLE) == keys_after_one
        # Any row with neon_paused drops Neon (ui -> sol, opus, sol; edit -> opus, sol, sol)
        eng_ui_np, fake_ui_np = engine(balance=lambda: {'first': 'neon', 'neon_paused': True})
        fake_ui_np.judge = 'fail'
        res_ui_np = eng_ui_np.run_slice(sl('ui'), 'scoped', test_cmd='t')
        assert res_ui_np['models'] == ['sol', 'opus', 'sol'] and res_ui_np['routed_row'] == 'ui', res_ui_np
        eng_ed_np, fake_ed_np = engine(balance=lambda: {'first': 'neon', 'neon_paused': True})
        fake_ed_np.judge = 'fail'
        res_ed_np = eng_ed_np.run_slice(sl('edit'), 'scoped', test_cmd='t')
        assert res_ed_np['models'] == ['opus', 'sol', 'sol'] and res_ed_np['routed_row'] == 'edit', res_ed_np


# ---- PAID quota marks are probed again after PROBE_AFTER seconds ----

def _marked_openai():
    clock = [1_800_000_000.0]
    health = route.Health(now=lambda: clock[0])
    t0 = clock[0]
    health.mark('openai', until=t0 + 10 * 3600)
    return health, clock, t0


def test_paid_mark_not_probed_before_probe_after():
    health, clock, t0 = _marked_openai()
    clock[0] = t0 + 1799
    assert health.up('openai') is False
    assert 'openai' in health.exhausted, health.exhausted


def test_paid_mark_probed_at_probe_after():
    health, clock, t0 = _marked_openai()
    assert route.PROBE_AFTER == 1800
    clock[0] = t0 + 1800
    assert health.up('openai') is True
    assert 'openai' not in health.exhausted and 'openai' not in health.exhausted_at, health.to_dict()
    assert health.cleared['openai'] == t0 + 1800, health.cleared


def test_remark_after_probe_blocks_again():
    health, clock, t0 = _marked_openai()
    clock[0] = t0 + 1800
    assert health.up('openai') is True
    health.mark('openai', until=t0 + 10 * 3600)
    clock[0] = t0 + 1800 + 1799
    assert health.up('openai') is False
    clock[0] = t0 + 1800 + 1800
    assert health.up('openai') is True


def test_gemini_free_mark_not_probed_early():
    clock = [1_800_000_000.0]
    health = route.Health(now=lambda: clock[0])
    t0 = clock[0]
    health.mark('gemini_free', until=t0 + 10 * 3600)
    clock[0] = t0 + 1800
    assert health.up('gemini_free') is False
    clock[0] = t0 + 2 * 3600
    assert health.up('gemini_free') is False


def test_health_dict_roundtrip_exhausted_at_cleared():
    health, clock, t0 = _marked_openai()
    health.mark('anthropic', until=t0 + 3600)
    clock[0] = t0 + 3600
    assert health.up('anthropic') is True
    data = json.loads(json.dumps(health.to_dict()))
    again = route.Health.from_dict(data, now=health.now)
    assert again.exhausted_at == {'openai': t0}, again.exhausted_at
    assert again.cleared == {'anthropic': t0 + 3600}, again.cleared
    old = route.Health.from_dict({'exhausted': {'openai': t0 + 3600}})
    assert old.exhausted_at == {} and old.cleared == {}


def test_worker_table_pick_fable_is_not_capped_but_fallback_fable_is():
    # owner choice A, worker only: the worker's table pick of Fable runs over the Fable share cap;
    # a Fable reached as a fallback (the table pick is Opus or Sonnet) still gets fable_cap
    eng, fake = engine(fallback_ok=lambda: False)
    eng.health.add_tokens(A, 'fable', 1000)
    assert eng.health.fable_share('worker') > route.FABLE_CAP and not eng.health.fable_ok('worker')
    fable = route.E('fable', 'medium')
    assert eng._blocked(fable, 0, None, 'worker', table_pick=True) is None
    assert eng._blocked(fable, 0, None, 'worker') == 'fable_cap'
    assert eng._blocked(fable, 0, None, 'planner', table_pick=True) == 'fable_cap'
    res = eng.run_slice(sl('long_job'), 'frontier', test_cmd='t')
    assert res['status'] != 'needs_fallback_approval', res.get('fallback')
    assert fake.of('worker') and fake.of('worker')[0] == (A, 'claude-fable-5-2', 'medium'), fake.calls
    for pick in ('opus', 'sonnet'):
        eng, fake = engine(fallback_ok=lambda: False)
        eng.health.add_tokens(A, 'fable', 1000)
        eng.health.set_model(pick, False)
        try:
            eng.call('worker', [route.E(pick, 'high'), fable, route.E('sol', 'high')], {})
            raise AssertionError('expected FallbackHeld')
        except route.FallbackHeld as held:
            assert held.info['from'] == 'fable' and held.info['to'] == 'sol', held.info
            assert held.info['reason'] == 'fable_cap' and held.info['cap'] is True, held.info
        assert fake.of('worker') == [], fake.calls


def test_planner_fable_tokens_do_not_cap_the_worker():
    # bug 20261210-151901: the run's own Fable planner (18.5% of tokens) held a Fable worker on fable_cap
    # before any attempt
    paused = lambda: {'first': 'neon', 'neon_paused': True}   # noqa: E731
    eng, fake = engine(fallback_ok=lambda: False, off=('openai',), balance=paused)
    eng.health.add_tokens(A, 'fable', 5328, 'planner')
    eng.health.add_tokens(G, 'flash_lite', 23500, 'brief_check')
    assert not eng.health.fable_ok() and eng.health.fable_ok('worker') and eng.health.fable_ok('planner') is False
    res = eng.run_slice(sl('long_job'), 'frontier', test_cmd='t')
    assert res['status'] != 'needs_fallback_approval', res.get('fallback')
    assert fake.of('worker') and fake.of('worker')[0][1] == 'claude-fable-5-2', fake.calls
    # owner choice A, worker only: other Fable tokens still count, but the table-pick Fable worker now
    # runs on Fable over the cap; a Fable reached as a fallback (table pick Opus, not runnable) is still held
    eng, fake = engine(fallback_ok=lambda: False, off=('openai',), balance=paused)
    eng.health.add_tokens(A, 'fable', 5328, 'planner')
    eng.health.add_tokens(A, 'fable', 1000, 'worker')
    assert not eng.health.fable_ok('worker')
    res = eng.run_slice(sl('long_job'), 'frontier', test_cmd='t')
    assert res['status'] != 'needs_fallback_approval', res.get('fallback')
    assert fake.of('worker') and fake.of('worker')[0][1] == 'claude-fable-5-2', fake.calls
    eng2, fake2 = engine(fallback_ok=lambda: False, off=('openai',), balance=paused)
    eng2.health.add_tokens(A, 'fable', 5328, 'planner')
    eng2.health.add_tokens(A, 'fable', 1000, 'worker')
    eng2.health.set_model('opus', False)
    try:
        eng2.call('worker', [route.E('opus', 'high'), route.E('fable', 'medium'), route.E('neon', 'high')], {})
        raise AssertionError('expected FallbackHeld')
    except route.FallbackHeld as held:
        assert held.info['from'] == 'fable' and held.info['reason'] == 'fable_cap', held.info
    assert fake2.of('worker') == [], fake2.calls
    # the share survives a save and load
    h = route.Health.from_dict(eng.health.to_dict())
    assert h.planner_fable_tokens == 5328


def test_paused_neon_is_never_a_fallback_target():
    # bug 20261210-140132: Codex off, Neon writes paused (Gemini week), Fable capped: the Fallback offered Neon
    # owner choice A, worker only: the table-pick Fable worker is no longer held by fable_cap, so the
    # Fallback is now asked by another block on the table pick (Fable's model bucket empty: fable_unavailable);
    # the intent is kept: a paused Neon is never offered as the Fallback target and Neon never runs
    paused = lambda: {'first': 'neon', 'neon_paused': True}   # noqa: E731
    eng, fake = engine(fallback_ok=lambda: False, off=('openai',), balance=paused)
    eng.health.add_tokens(A, 'fable', 1000)
    eng.health.set_model('fable', False)
    res = eng.run_slice(sl('long_job'), 'frontier', test_cmd='t')
    assert res['status'] == 'needs_fallback_approval', res
    assert res['fallback']['from'] == 'fable' and res['fallback']['to'] == 'opus', res['fallback']
    assert res['fallback']['reason'] == 'fable_unavailable' and fake.of('worker') == [], (res['fallback'], fake.calls)
    # gate open: Opus writes, Neon never runs
    eng, fake = engine(fallback_ok=lambda: True, off=('openai',), balance=paused)
    eng.health.add_tokens(A, 'fable', 1000)
    eng.health.set_model('fable', False)
    res = eng.run_slice(sl('long_job'), 'frontier', test_cmd='t')
    assert 'neon' not in res['models'] and res['models'][0] == 'opus', res['models']
    # Neon not paused: the chain is unchanged (Fable blocked, Codex off -> Neon)
    eng, fake = engine(fallback_ok=lambda: False, off=('openai',), balance=lambda: {'first': 'neon', 'neon_paused': False})
    eng.health.add_tokens(A, 'fable', 1000)
    eng.health.set_model('fable', False)
    res = eng.run_slice(sl('long_job'), 'frontier', test_cmd='t')
    assert res['fallback']['to'] == 'neon', res['fallback']


def test_worker_input_carries_request_paths_and_commits():
    # bug 20261211-005206: the contract said the checkout "is given in the request"; the worker INPUT
    # had no path. Paths, commits and URLs of the request reach the worker verbatim unless the contract has them.
    req = ('Vendor from the checkout /tmp/s/scratchpad/rn at commit 6dc1667f580357e8a2154c28b7867bea7e8ad3a7. '
           'Edit a.py; spec https://example.org/spec.')
    eng, fake = engine()
    eng.request = req
    item = dict(sl(), goal='copy the files; the location is given in the request; see https://example.org/spec')
    eng.run_slice(item, 'scoped', test_cmd='t')
    worker = [p for p in fake.payloads if p['agent'] == 'worker']
    assert worker, fake.calls
    refs = worker[0].get('request_refs')
    assert refs == ['/tmp/s/scratchpad/rn', '6dc1667f580357e8a2154c28b7867bea7e8ad3a7'], refs
    assert worker[0].get('request_refs_rule') == route.REQUEST_REFS_RULE
    # nothing to add: no request_refs key
    eng, fake = engine()
    eng.request = 'Edit a.py so it works.'
    eng.run_slice(sl(), 'scoped', test_cmd='t')
    assert all('request_refs' not in p for p in fake.payloads if p['agent'] == 'worker')



# audit 2026-12-15 fix 1: the same brief text after BRIEF_RERUN_MAX brief_defect runs is refused before any worker
def test_brief_rerun_unchanged_after_two_brief_defect_runs_is_refused_without_a_worker():
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    item = sl('edit')
    for run in ('r1', 'r2'):
        route.tried_record(path, item, {'run': run, 'attempt': 1, 'writer': None, 'reason': 'brief_defect',
                                        'brief_defect': True, 'fault': 'line 3 refuted in %s' % run,
                                        'brief_sha': route.brief_key(item)})
    eng, fake = engine(tried_state=path)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'brief_defect' and fake.of('worker') == [], (res, fake.calls)
    assert 'r1: line 3 refuted in r1' in res['fault'] and 'r2' in res['fault'], res['fault']
    # one earlier stop, or a rewritten brief, runs the worker as before
    eng2, fake2 = engine(tried_state=path)
    changed = dict(sl('edit'), goal='g rewritten')
    assert eng2.run_slice(changed, 'scoped', test_cmd='t')['status'] == 'done' and fake2.of('worker')
    one = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    route.tried_record(one, item, {'run': 'r1', 'attempt': 1, 'writer': None, 'brief_defect': True})
    eng3, fake3 = engine(tried_state=one)
    assert eng3.run_slice(sl('edit'), 'scoped', test_cmd='t')['status'] == 'done'


# bug 20261216-194437-ForgeGame: a rewritten plan invariant (the line the worker refuted) is a changed brief
def test_brief_rerun_guard_counts_plan_invariant_edits_as_a_changed_brief():
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    item = sl('edit')
    for run, line in (('r1', 'plan line v1'), ('r2', 'plan line v2')):
        route.tried_record(path, item, {'run': run, 'attempt': 1, 'writer': None, 'brief_defect': True,
                                        'fault': 'plan line 8 refuted', 'brief_sha': route.brief_key(item, [line])})
    # each run had a different plan line, so neither brief stopped twice
    eng, fake = engine(tried_state=path)
    assert eng.run_slice(sl('edit'), 'scoped', invariants=['plan line v3'], test_cmd='t')['status'] == 'done'
    assert fake.of('worker')
    # the same plan line twice is refused before a worker
    route.tried_record(path, item, {'run': 'r3', 'attempt': 1, 'writer': None, 'brief_defect': True,
                                    'brief_sha': route.brief_key(item, ['plan line v2'])})
    eng2, fake2 = engine(tried_state=path)
    res = eng2.run_slice(sl('edit'), 'scoped', invariants=['plan line v2'], test_cmd='t')
    assert res['status'] == 'brief_defect' and fake2.of('worker') == [], res
    # an acceptance edit also counts; legacy rows without brief_sha never count
    assert route.brief_defect_runs(path, dict(item, acceptance=['new check']), plan_lines=['plan line v2']) == {}
    legacy = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    for run in ('a', 'b'):
        route.tried_record(legacy, item, {'run': run, 'attempt': 1, 'writer': None, 'brief_defect': True})
    assert route.brief_defect_runs(legacy, item) == {}


def test_brief_stop_rows_carry_the_plan_lines_key():
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    eng, fake = engine(tried_state=path, shell_code=127)
    res = eng.run_slice(sl('edit'), 'scoped', invariants=['inv A'], non_goals=['ng B'], test_cmd='cargo test')
    assert res['status'] == 'brief_defect', res
    assert len(route.brief_defect_runs(path, sl('edit'), plan_lines=['inv A', 'ng B'])) == 1
    assert route.brief_defect_runs(path, sl('edit'), plan_lines=['inv A edited', 'ng B']) == {}


def test_brief_stop_rows_carry_the_fault():
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    eng, fake = engine(tried_state=path, shell_code=127)
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='cargo test')
    assert res['status'] == 'brief_defect', res
    runs = route.brief_defect_runs(path, sl('edit'))
    assert len(runs) == 1 and 'not found' in list(runs.values())[0], runs


# Acme 20261215-041431: the test runs on the untouched tree first
def _base_engine(base, after, **kw):
    fake = Fake()
    health = route.Health(now=lambda: 1_800_000_000.0)
    eng = route.Engine(fake, health=health, shell=lambda cmd: after,
                       diff=lambda s: {'files': list(s['files_owned']), 'text': 'diff'}, sleep=lambda s: None, **kw)
    seen = []
    eng.test_baseline = lambda sid, cmd: seen.append((sid, cmd)) or base
    return eng, fake, seen


def test_a_test_failing_before_the_change_in_unowned_files_stops_after_one_attempt():
    fmt = 'Diff in /wt/x/crates/mob-wasm/src/attach.rs at line 4:\nDiff in /wt/x/crates/mob-wasm/src/views.rs at line 9:'
    eng, fake, seen = _base_engine((1, fmt), (1, fmt.replace('/wt/x', '/wt/y')))
    res = eng.run_slice(sl('edit', files=('crates/mob-wasm/src/lib.rs',)), 'scoped', test_cmd='cargo fmt --check')
    assert seen == [('s1', 'cargo fmt --check')], seen
    assert res['status'] == 'brief_defect' and len(fake.of('worker')) == 1, (res, fake.calls)
    assert 'attach.rs, views.rs' in res['fault'] and 'untouched tree' in res['fault'], res['fault']
    assert res['tests']['preexisting'] == ['attach.rs', 'views.rs'], res['tests']
    assert not fake.of('judge'), fake.calls
    assert res['test_baseline']['exit'] == 1 and 'attach.rs' in res['test_baseline']['tail'], res   # worker payload


def test_a_failure_naming_an_owned_file_or_a_new_file_is_still_the_writers():
    fmt = 'Diff in src/attach.rs at line 4:'
    eng, fake, _ = _base_engine((1, fmt), (1, fmt + '\nerror in src/lib.rs:3'))
    res = eng.run_slice(sl('edit', files=('src/lib.rs',)), 'scoped', test_cmd='t')
    assert res['status'] != 'brief_defect' or 'untouched tree' not in str(res.get('fault')), res
    assert len(fake.of('worker')) > 1, fake.calls
    eng2, fake2, _ = _base_engine((1, fmt), (1, 'error in src/other.rs:3'))
    res2 = eng2.run_slice(sl('edit', files=('src/lib.rs',)), 'scoped', test_cmd='t')
    assert 'untouched tree' not in str(res2.get('fault')) and len(fake2.of('worker')) > 1, res2


def test_a_traceback_frame_outside_the_repo_is_no_preexisting_failure():
    # T-0233: the stdlib's unittest/loader.py was blamed as a repo file outside files_owned
    head = 'Traceback (most recent call last):\n  File "/usr/lib/python3.14/unittest/loader.py", line 141, in load\n'
    before = head + "ModuleNotFoundError: No module named 'tests/test_new'\nFAILED (errors=1)"
    after = head + "ModuleNotFoundError: No module named 'tests'\nFAILED (errors=1)"
    eng, fake, seen = _base_engine((1, before), (1, after))
    eng.repo_path = lambda p: not p.startswith('/usr/')
    res = eng.run_slice(sl('edit', files=('tools/gen.py',)), 'scoped', test_cmd='python3 -I -m unittest')
    assert 'preexisting' not in res.get('tests', {}), res
    assert 'loader.py' not in str(res.get('fault')), res


def test_the_preexisting_refusal_names_the_error():
    log = 'File "tools/other.py", line 3\nImportError: cannot import name x'
    eng, fake, seen = _base_engine((1, log), (1, log))
    res = eng.run_slice(sl('edit', files=('tools/gen.py',)), 'scoped', test_cmd='python3 t.py')
    assert res['status'] == 'brief_defect' and 'ImportError: cannot import name x' in res['fault'], res


def test_a_test_that_cannot_run_or_finish_on_the_untouched_tree_stops_before_any_worker():
    for code in (124, 127):
        eng, fake, _ = _base_engine((code, 'cargo: command not found'), (0, 'ok'))
        res = eng.run_slice(sl('edit'), 'scoped', test_cmd='cargo test')
        assert res['status'] == 'brief_defect' and fake.of('worker') == [], (code, res)
        assert 'untouched tree' in res['fault'], res['fault']
    # a test script the slice is to write (named in files_owned) may be missing on the untouched tree
    eng, fake, _ = _base_engine((127, 'bash: tests/new_check.sh: No such file'), (0, 'ok'))
    res = eng.run_slice(sl('edit', files=('tests/new_check.sh',)), 'scoped', test_cmd='bash tests/new_check.sh')
    assert res['status'] == 'done' and fake.of('worker'), res
    # a passing baseline changes nothing; a GPU test is not run twice
    eng, fake, seen = _base_engine((0, 'ok'), (0, 'ok'))
    assert eng.run_slice(sl('edit'), 'scoped', test_cmd='./hx gpu run -- python t.py')['status'] == 'done'
    assert seen == [], seen


# 20261215-053421: red at baseline and red the same way after the attempt is not the writer's failure
def test_a_test_red_at_baseline_with_the_same_failure_after_the_attempt_charges_no_writer():
    base = ('Traceback (most recent call last):\n  File "/home/u/proj/tests/test_cloth.py", line 40, in test_tris\n'
            'AssertionError: per-mesh tris differ\nRan 23 tests\nFAILED (failures=1)')
    after = base.replace('/home/u/proj', '/wt/r1').replace('line 40', 'line 44').replace('23', '25')
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    eng, fake, seen = _base_engine((1, base), (1, after), tried_state=path)
    item = sl('edit', files=('tests/test_cloth.py', 'src/cache.py'))
    res = eng.run_slice(item, 'scoped', test_cmd='bash docs/bench/test_cloth_apply.sh')
    assert res['status'] == 'brief_defect' and len(fake.of('worker')) == 1, (res, fake.calls)
    assert res['tests']['same_as_baseline'] and 'per-mesh tris differ' in res['fault'], res
    assert not fake.of('judge'), fake.calls
    rows = [json.loads(l) for l in open(path)]
    assert any(r.get('env_fail') and r.get('writer') for r in rows), rows      # opus_once of a rerun skips it
    # the rerun (tree fixed) starts on the table's first writer, with no Fallback hold
    eng2, fake2, _ = _base_engine((0, 'ok'), (0, 'ok'), tried_state=path)
    res2 = eng2.run_slice(item, 'scoped', test_cmd='bash docs/bench/test_cloth_apply.sh')
    assert res2['status'] == 'done' and fake2.of('worker'), res2
    # a new failure the baseline did not show stays the writer's
    eng3, fake3, _ = _base_engine((1, base), (1, after + '\nTypeError: bad cache key'))
    eng3.run_slice(item, 'scoped', test_cmd='t')
    assert len(fake3.of('worker')) > 1, fake3.calls
    # a slice whose contract names the failure is meant to fix it: still the writer's
    eng4, fake4, _ = _base_engine((1, base), (1, after))
    eng4.run_slice(dict(item, goal='make the per-mesh tris differ check pass'), 'scoped', test_cmd='t')
    assert len(fake4.of('worker')) > 1, fake4.calls


# VoiceCloner 20261215-060610: a test red at baseline because its new owned test file is not written yet stays the
# writer's while that file is unwritten; a turn cap after a 'denied:' note is still a turn cap (one continuation)
def test_a_red_baseline_with_an_unwritten_new_owned_file_is_still_the_writers():
    log = 'error: no test target named `protocol_ui`\nTSUI-S4B FAIL: protocol_ui tests'
    fake = Fake()
    eng = route.Engine(fake, health=route.Health(now=lambda: 1_800_000_000.0),
                       shell=lambda cmd: (1, '') if cmd.startswith('test -e ') else (1, log),
                       diff=lambda s: {'files': ['src/protocol.rs'], 'text': 'diff'}, sleep=lambda s: None)
    eng.test_baseline = lambda sid, cmd: (1, log)
    res = eng.run_slice(sl('edit', files=('src/protocol.rs', 'tests/protocol_ui.rs')), 'scoped', test_cmd='t')
    assert 'untouched tree' not in str(res.get('fault')), res
    assert len(fake.of('worker')) > 1, fake.calls


def test_turn_capped_sees_the_cap_after_a_denied_note():
    assert route.turn_capped(route.TURN_CAP_TEXT + ' partial')
    assert route.turn_capped("denied: 1 tool call(s), none a file write (Bash cat x/notes.md 2>/dev/); the worker "
                             "went on. " + route.TURN_CAP_TEXT)
    assert not route.turn_capped('denied: 1 tool call(s), none a file write (Read a); the worker went on. done')
    assert not route.turn_capped('done; ' + route.TURN_CAP_TEXT)


def test_failure_lines_ignore_paths_line_numbers_and_counts():
    a = route.failure_lines('File "/a/b/t.py", line 3\nAssertionError: x\nRan 5 tests\nFAILED (failures=1)')
    b = route.failure_lines('File "/c/t.py", line 9\nAssertionError: x\nRan 7 tests\nFAILED (failures=1)')
    assert a == b == {'AssertionError: x', 'FAILED (failures=1)'}, (a, b)
    assert not route.same_failure_as_baseline('ok', 'AssertionError: x')


# audit 2026-12-15 fix 3: a failed attempt far over its size estimate is split, not retried whole
def test_a_failed_attempt_far_over_its_estimate_asks_for_a_split():
    big = '\n'.join('+x%d' % i for i in range(400))
    with patch.object(route, 'estimate_diff_lines', return_value={'lines': 40, 'confidence': 'medium', 'basis': []}):
        _split_case(big)


# bug 20261216-083157-ForgeGame: a low-confidence estimate never ends the run after one failed attempt
def test_a_low_confidence_estimate_never_asks_for_a_split():
    big = '\n'.join('+x%d' % i for i in range(1012))
    with patch.object(route, 'estimate_diff_lines', return_value={'lines': 41, 'confidence': 'low', 'basis': []}):
        eng, fake = engine(diff_files=lambda s: {'files': list(s['files_owned']), 'text': big})
        fake.judge = 'fail'
        res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] != 'needs_split' and res['attempts'] > 1, res


def test_new_owned_files_count_a_files_worth_of_lines():
    item = {'goal': 'Create BilletDeformSolver.h/.cpp and its tests.', 'files_owned': ['a.h', 'a.cpp', 't.cpp']}
    est = route.estimate_diff_lines(item, {'new_files': 3})
    assert est['lines'] >= 600 and est['confidence'] == 'low', est
    assert route.estimate_diff_lines(item)['lines'] < 100


def _split_case(big):
    eng, fake = engine(diff_files=lambda s: {'files': list(s['files_owned']), 'text': big})
    fake.judge = 'fail'
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    # bug 20261216-100500: one big failed attempt is retried with the failure; the second asks for a split
    assert res['status'] == 'needs_split' and res['attempts'] == 2, res
    assert 'attempts 1 and 2' in res['split_reason'] and '400+ lines' in res['split_reason'], res['split_reason']
    eng2, fake2 = engine(diff_files=lambda s: {'files': list(s['files_owned']), 'text': big})
    fake2.judge = 'fail'
    assert eng2.run_slice(sl('edit'), 'scoped', test_cmd='t', split_done=True)['attempts'] > 1


def _pin_file(directory, data):
    path = os.path.join(directory, 'harness-model-pins.json')
    with open(path, 'w') as fh:
        fh.write(data if isinstance(data, str) else json.dumps(data))
    return path


def _adopt(name, new_id, old_id):
    return {'adopted': {name: {'id': new_id, 'from': old_id, 'at': '2026-12-15 10:00'}}}


def test_pin_override_applied_same_family_higher_version():
    with tempfile.TemporaryDirectory() as directory:
        pins = _adopt('opus', 'claude-opus-5-6', 'claude-opus-5-5')
        pins['adopted']['astra'] = {'id': 'gpt-6.3-astra', 'from': 'gpt-6.2-astra', 'at': '2026-12-15 10:00'}
        path = _pin_file(directory, pins)
        with patch.object(route, 'PINS_FILE', path):
            read = route.read_pins()
            assert read == pins, read
            models = route.effective_models(route.BUILTIN_MODELS, read)
        assert models['opus'] == ('anthropic', 'claude-opus-5-6'), models['opus']
        assert models['astra'] == ('openai', 'gpt-6.3-astra'), models['astra']
        assert route.BUILTIN_MODELS['opus'] == ('anthropic', 'claude-opus-5-5'), route.BUILTIN_MODELS
        assert {k: v for k, v in models.items() if k not in ('opus', 'astra')} == \
            {k: v for k, v in route.BUILTIN_MODELS.items() if k not in ('opus', 'astra')}
    assert route.MODELS == route.BUILTIN_MODELS, route.MODELS


def test_pin_override_ignored_cases():
    cases = [('lower version', _adopt('opus', 'claude-opus-5-4', 'claude-opus-5-5')),
             ('equal version', _adopt('opus', 'claude-opus-5-5', 'claude-opus-5-5')),
             ('another family', _adopt('opus', 'claude-sonnet-5-6', 'claude-opus-5-5')),
             ('stale from', _adopt('opus', 'claude-opus-5-7', 'claude-opus-5-4'))]
    for label, pins in cases:  # subTest
        with tempfile.TemporaryDirectory() as directory, patch.object(route, 'PINS_FILE', _pin_file(directory, pins)):
            models = route.effective_models(route.BUILTIN_MODELS, route.read_pins())
            assert models['opus'] == ('anthropic', 'claude-opus-5-5'), (label, models['opus'])
            assert models == route.BUILTIN_MODELS, (label, models)
    for label, text in (('broken file', '{"adopted": {"opus": '), ('not a dict', '[1, 2]'), ('empty file', '')):
        with tempfile.TemporaryDirectory() as directory, patch.object(route, 'PINS_FILE', _pin_file(directory, text)):
            assert route.read_pins() == {}, label
            assert route.effective_models(route.BUILTIN_MODELS, route.read_pins()) == route.BUILTIN_MODELS, label
    with tempfile.TemporaryDirectory() as directory:
        with patch.object(route, 'PINS_FILE', os.path.join(directory, 'missing.json')):
            assert route.read_pins() == {}, 'missing file'


def test_write_pins_atomic_and_revert_pin_records():
    with tempfile.TemporaryDirectory() as directory:
        folder = os.path.join(directory, 'not-yet')
        path = os.path.join(folder, 'harness-model-pins.json')
        real_replace, replaced = os.replace, []

        def record(src, dst):
            replaced.append((src, dst))
            return real_replace(src, dst)

        with patch.object(route, 'PINS_FILE', path), patch.object(route.os, 'replace', side_effect=record):
            route.write_pins({'adopted': {}})
            assert os.path.isdir(folder) and route.read_pins() == {'adopted': {}}
            os.chmod(path, 0o600)
            pins = _adopt('opus', 'claude-opus-5-6', 'claude-opus-5-5')
            pins['noted'] = {'claude-opus-5-6': '2026-12-15 09:00'}
            route.write_pins(pins)
            assert os.stat(path).st_mode & 0o777 == 0o600, oct(os.stat(path).st_mode)
            assert route.read_pins() == pins
            assert os.listdir(folder) == ['harness-model-pins.json'], os.listdir(folder)
            assert len(replaced) == 2 and all(os.path.dirname(s) == folder and d == path for s, d in replaced), replaced
            assert route.revert_pin('opus', 'model gone', now=route.datetime(2026, 12, 16, 9, 30)) is True
            after = route.read_pins()
            assert after['adopted'] == {}, after
            assert after['reverted'] == {'opus': {'id': 'claude-opus-5-6', 'reason': 'model gone',
                                                  'at': '2026-12-16 09:30'}}, after
            assert after['noted'] == pins['noted'], after
            route.write_pins(_adopt('opus', 'claude-opus-5-6', 'claude-opus-5-5'))
            with patch.object(route, 'write_pins', side_effect=OSError('disk full')):
                assert route.revert_pin('opus', 'model gone') is False   # never raises
        with patch.object(route, 'PINS_FILE', os.path.join(directory, 'missing.json')):
            assert route.revert_pin('opus', 'model gone') is False


def _failing_client(err):
    def client(provider, model, effort, payload):
        client.models.append(model)
        raise err
    client.models = []
    return client


def test_revert_pin_on_model_not_found_error():
    text = 'API Error: The Model claude-opus-5-6 Does Not Exist or you do not have access to it. ' + 'x' * 300
    with tempfile.TemporaryDirectory() as directory:
        path = _pin_file(directory, _adopt('opus', 'claude-opus-5-6', 'claude-opus-5-5'))
        err = route.ProviderError('other', text)
        client = _failing_client(err)
        with patch.object(route, 'PINS_FILE', path), \
                patch.dict(route.MODELS, {'opus': ('anthropic', 'claude-opus-5-6')}):
            try:
                route.call_client(client, 'anthropic', 'opus', 'high', {'agent': 'worker'})
                assert False, 'ProviderError must still be raised'
            except route.ProviderError as raised:
                assert raised is err and raised.kind == 'other' and raised.text == text, raised
        assert client.models == ['claude-opus-5-6'], client.models
        with open(path) as fh:
            pins = json.load(fh)
        assert 'opus' not in pins['adopted'], pins
        assert pins['reverted']['opus']['id'] == 'claude-opus-5-6', pins
        assert pins['reverted']['opus']['reason'] == text[:200], pins
    assert route.is_model_not_found('model not found') and not route.is_model_not_found('file not found')


def test_no_revert_on_quota_or_rate_error():
    errors = [route.ProviderError('quota', 'usage limit reached for model claude-opus-5-6'),
              route.ProviderError('rate', '429 too many requests for model claude-opus-5-6'),
              route.ProviderError('model_quota', 'model claude-opus-5-6: limit for this model, invalid until reset')]
    for err in errors:  # subTest
        with tempfile.TemporaryDirectory() as directory:
            path = _pin_file(directory, _adopt('opus', 'claude-opus-5-6', 'claude-opus-5-5'))
            with patch.object(route, 'PINS_FILE', path), \
                    patch.dict(route.MODELS, {'opus': ('anthropic', 'claude-opus-5-6')}):
                try:
                    route.call_client(_failing_client(err), 'anthropic', 'opus', 'high', {'agent': 'worker'})
                    assert False, 'ProviderError must still be raised'
                except route.ProviderError as raised:
                    assert raised is err, raised
            with open(path) as fh:
                pins = json.load(fh)
            assert pins['adopted']['opus']['id'] == 'claude-opus-5-6', (err.kind, pins)
            assert 'reverted' not in pins, (err.kind, pins)


def test_tiebreak_anthropic_hard_gemini_ok_puts_neon_first():
    with tempfile.TemporaryDirectory() as directory:
        data = {
            'as_of': time.time(),
            'meters': {
                'claude5h': {'state': 'hard', 'pct': 95},
                'claudewk': {'state': 'hard', 'pct': 92},
                'geminipro5h': {'state': 'ok', 'pct': 10},
                'geminiprowk': {'state': 'ok', 'pct': 20},
            },
        }
        with open(os.path.join(directory, 'forecast.json'), 'w', encoding='utf-8') as fh:
            json.dump(data, fh)
        with patch.dict(os.environ, {'HARNESS_QUOTA_DIR': directory}):
            got = route.judge_candidates(O, off=(), tiebreak=True)
            default = route.judge_candidates(O, off=())
    assert [c['model'] for c in got] == ['neon', 'opus'], got
    assert [c['model'] for c in default] == ['opus', 'neon'], default


def test_tiebreak_no_forecast_file_keeps_table_order():
    with tempfile.TemporaryDirectory() as directory:
        with patch.dict(os.environ, {'HARNESS_QUOTA_DIR': directory}):
            assert route.provider_forecast_rank(A) is None
            got = route.judge_candidates(O, off=(), tiebreak=True)
    assert [c['model'] for c in got] == ['opus', 'neon'], got


def test_tiebreak_stale_as_of_keeps_table_order():
    with tempfile.TemporaryDirectory() as directory:
        data = {
            'as_of': time.time() - 901,
            'meters': {
                'claude5h': {'state': 'hard', 'pct': 95},
                'claudewk': {'state': 'hard', 'pct': 92},
                'geminipro5h': {'state': 'ok', 'pct': 10},
                'geminiprowk': {'state': 'ok', 'pct': 20},
            },
        }
        with open(os.path.join(directory, 'forecast.json'), 'w', encoding='utf-8') as fh:
            json.dump(data, fh)
        with patch.dict(os.environ, {'HARNESS_QUOTA_DIR': directory}):
            assert route.provider_forecast_rank(A) is None
            got = route.judge_candidates(O, off=(), tiebreak=True)
    assert [c['model'] for c in got] == ['opus', 'neon'], got


def test_tiebreak_equal_rank_keeps_table_order():
    with tempfile.TemporaryDirectory() as directory:
        data = {
            'as_of': time.time(),
            'meters': {
                'claude5h': {'state': 'watch', 'pct': 50},
                'claudewk': {'state': 'ok', 'pct': 20},
                'geminipro5h': {'state': 'watch', 'pct': 50},
                'geminiprowk': {'state': 'ok', 'pct': 20},
            },
        }
        with open(os.path.join(directory, 'forecast.json'), 'w', encoding='utf-8') as fh:
            json.dump(data, fh)
        with patch.dict(os.environ, {'HARNESS_QUOTA_DIR': directory}):
            assert route.provider_forecast_rank(A) == (1, 50)
            assert route.provider_forecast_rank(G) == (1, 50)
            got = route.judge_candidates(O, off=(), tiebreak=True)
    assert [c['model'] for c in got] == ['opus', 'neon'], got


def test_tiebreak_missing_provider_keeps_table_order():
    with tempfile.TemporaryDirectory() as directory:
        data = {
            'as_of': time.time(),
            'meters': {
                'geminipro5h': {'state': 'ok', 'pct': 10},
                'geminiprowk': {'state': 'ok', 'pct': 20},
            },
        }
        with open(os.path.join(directory, 'forecast.json'), 'w', encoding='utf-8') as fh:
            json.dump(data, fh)
        with patch.dict(os.environ, {'HARNESS_QUOTA_DIR': directory}):
            assert route.provider_forecast_rank(A) is None
            assert route.provider_forecast_rank(G) == (0, 20)
            got = route.judge_candidates(O, off=(), tiebreak=True)
    assert [c['model'] for c in got] == ['opus', 'neon'], got


if __name__ == '__main__':
    tests =[(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('route tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
