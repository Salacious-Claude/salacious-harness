#!/usr/bin/env python3
"""Tests for route.py (multi-model routing core). No network: a fake client stands in for every provider.
Run: python3 .claude/harness/tests/test_route.py   Spec: .claude/harness/ROUTING.md ("Done when")."""
import json
import os
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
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
            text = json.dumps({'verdict': self.judge, 'defects': [] if self.judge == 'pass' else [{'defect': 'defect', 'where': 'a.py:1', 'to_pass': 'fix it'}]})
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
    return {'id': sid, 'goal': 'g', 'tag': tag, 'files_owned': list(files), 'acceptance': ['works'],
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
                                                     'defects': [{'defect': 'x', 'where': 'a.py:1', 'to_pass': 'fix it'}] if k == 1 else []})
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
    assert fake3.of('worker')[0] == (O, 'gpt-6.2-sol', 'high')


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
    fake.errors[A] = ['rate', 'rate']
    eng.call_agent('conductor', {})
    assert fake.of('conductor') == [(O, 'gpt-6.2-sol', 'medium')] and not eng.health.up(A)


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
    fake.errors[A] = ['rate', 'rate']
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


def test_provider_turned_off_by_hand_walks_with_no_fallback_ask():
    # 1.0.206: ./hx provider off gemini is the owner's approval; the slice goes to the next model at once.
    eng, fake = engine(fallback_ok=lambda: False, off={'gemini'})
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] != 'needs_fallback_approval', res
    assert fake.of('worker') and all(m != 'neon' for m in fake.of('worker')), fake.calls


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


def test_write_outside_files_owned_twice_is_brief_defect():
    eng, fake = engine(fallback_ok=lambda: False,
                       diff_files=lambda s: {'files': ['a.py', 'stray1.py', 'stray2.py'], 'text': 'diff'})
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'brief_defect' and res['attempts'] == 2, res
    assert res['models'] == ['neon', 'neon'] and len(fake.of('worker')) == 2, (res, fake.calls)
    assert res['fault'] == (
        'wrote outside files_owned twice: stray1.py, stray2.py; add them to files_owned or narrow the brief'
    ), res


def test_other_token_caps_are_held_with_cap_true_and_carbon_seat_applies():
    # model_quota (<model>_unavailable)
    eng, fake = engine(fallback_ok=lambda: False)
    fake.errors[G] = ['model_quota']
    res = eng.run_slice(sl('ui'), 'hard', test_cmd='t')
    assert res['status'] == 'needs_fallback_approval' and res['fallback']['cap'] is True, res
    assert res['fallback']['reason'] == 'neon_unavailable' and fake.of('worker') == [], (res, fake.calls)
    # fable_cap
    eng, fake = engine(fallback_ok=lambda: False)
    eng.health.add_tokens(A, 'fable', 1000)
    res = eng.run_slice(sl('long_job'), 'frontier', test_cmd='t')
    assert res['status'] == 'needs_fallback_approval' and res['fallback']['cap'] is True, res
    assert res['fallback']['from'] == 'fable' and res['fallback']['reason'] == 'fable_cap', res['fallback']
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


def test_brief_check_skips_with_a_note_and_never_falls_back_to_a_paid_lab():
    eng, fake = engine()
    exhaust(eng, F)
    problems, note = eng.check_brief(sl(), [], [], [])
    assert problems == [] and 'skipped' in note and fake.calls == [], (note, fake.calls)
    eng, fake = engine()
    problems, note = eng.check_brief(sl(), [], [], [{'path': 'a.py', 'text': 'API_KEY = "sk-live-abcdefghijklmnop1234"'}])
    assert problems == [] and 'skipped' in note and fake.calls == [], (note, fake.calls)
    eng, fake = engine()
    fake.replies['brief_check'] = 'garbage'
    problems, note = eng.check_brief(sl(), [], [], [])
    assert problems == [] and 'skipped' in note, note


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
    fake.replies['judge'] = json.dumps({'verdict': 'fail', 'defects': [{'defect': 'goal a missing', 'where': 'a.py:1', 'to_pass': 'fix it'}], 'nits': ['n']})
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
        [{'defect': 'off by one', 'where': 'test_a', 'to_pass': 'use <='}] if 'instruction' in p else ['vague'])})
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
    eng.fault = lambda *a: ('model', 'w')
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
            assert '(other runs 200000)' in str(stop)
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
                                                     'defects': [{'defect': 'd', 'where': 'a.py:1', 'to_pass': 'fix it'}] if n == 1 else []})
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
                                                     'defects': [{'defect': 'd', 'where': 'a.py:1', 'to_pass': 'fix it'}] if n == 1 else []})
    eng.run_slice(item, 'scoped', test_cmd='t')
    rows = json.load(open(path))
    assert len(rows) == 1 and rows[0]['slice_id'] == 's1' and rows[0]['run'] == eng.run_id, rows
    for goal in ('Fix the parser\nbody one', 'fix  the parser\nan edited body'):
        eng2, fake2 = engine(sonnet_state=path)
        eng2.run_slice(dict(item, goal=goal), 'scoped', test_cmd='t')
        assert fake2.of('worker')[0] == (A, 'claude-opus-5-5', 'high'), (goal, fake2.calls)
        assert len(_subs(eng2)) == 1, eng2.ledger.subs
    eng3, fake3 = engine(sonnet_state=path)
    eng3.run_slice(dict(item, goal='Another slice\nbody'), 'scoped', test_cmd='t')
    assert fake3.of('worker')[0] == (A, 'claude-sonnet-5-5', 'high'), fake3.calls


# ---- owner 2026-11-29 (cross-run memory): tried.jsonl, one line per failed attempt, carried into new runs ----

@sonnet_first
def test_tried_records_failed_attempts_and_feeds_the_next_run():
    path = os.path.join(tempfile.mkdtemp(), 'tried.jsonl')
    item = dict(sl('edit'), goal='Add the hook\nbody one')
    eng, fake = engine(tried_state=path, sonnet_state=_state())
    fake.replies['judge'] = lambda p, n: json.dumps({'verdict': 'fail' if n == 1 else 'pass',
                                                     'defects': [{'defect': 'emit before writer set', 'where': 'a.py:9',
                                                                  'to_pass': 'set writer first'}] if n == 1 else []})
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
    eng3.run_slice(dict(item, goal='Another slice\nbody'), 'scoped', test_cmd='t')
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
                                                     'defects': [{'defect': 'd', 'where': 'a.py:1', 'to_pass': 'fix it'}] if n == 1 else []})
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
         'defects': [{'defect': 'd' * 400, 'where': 'a.py:1', 'to_pass': 'fix it'}] if n == 1 else []})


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
        {'verdict': 'fail', 'defects': [{'defect': 'first attempt bug', 'where': 'a.py:1', 'to_pass': 'fix it'}]})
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
        {'verdict': 'fail', 'defects': [{'defect': 'sonnet bug', 'where': 'a.py:2', 'to_pass': 'fix it'}]})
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
         'defects': [] if n >= 3 else [{'defect': 'd', 'where': 'a.py:1', 'to_pass': 'fix'}]})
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

    # fable_cap blocks fable pick -> falls through to table model with no Fallback ask
    raw_f = {'v': 1, 'at': 10, 'typed': 'fallback', 'row': 'refactor',
             'steps': {'worker': {'1': {'model': 'fable', 'effort': 'high'}}}}
    norm_f, errs_f, _ = route.pick_check(raw_f, now=20)
    assert errs_f == []
    eng_f, fake_f = engine(fallback_ok=lambda: False, picks=norm_f)
    eng_f.health.add_tokens(A, 'fable', 1000)
    res_f = eng_f.run_slice(sl('refactor'), 'hard', test_cmd='t')
    assert res_f['status'] == 'done' and res_f['author'] == 'neon', res_f
    assert any(r['reason'] == 'fable_cap' and r['model'] == 'fable' for r in eng_f.pick_log['dropped']), eng_f.pick_log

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
                                                 'to_pass': 'return the exact value'}] if n <= n_fail else []})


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
        {'defect': 'goal (b) not met', 'where': 'a.py:3', 'to_pass': 'return the exact value'}])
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
    fake.replies['judge'] = _judge_reply([], brief=['goal (c) asks for a.py and b.py to be the same file'])
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'brief_defect' and res['attempts'] == 1 and len(fake.of('worker')) == 1, res
    assert 'goal (c)' in res['fault'], res
    assert any(r['kind'] == 'brief_defect' for r in eng.refusals), eng.refusals
    assert 'judge_handoffs' not in res


def test_a_pass_with_a_brief_line_passes_and_keeps_it_as_a_nit():
    eng, fake = engine()
    fake.replies['judge'] = lambda p, n: json.dumps({'verdict': 'pass', 'defects': [], 'nits': [],
                                                     'brief': ['goal (d) names a missing file']})
    res = eng.run_slice(sl('edit'), 'scoped', test_cmd='t')
    assert res['status'] == 'done' and any('goal (d)' in n for n in res.get('nits') or []), res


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
