import contextlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]

spec = importlib.util.spec_from_file_location('token_ledger', REPO / 'templates/console/token_ledger.py')
tl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tl)


@contextlib.contextmanager
def _temp_env():
    old_home = os.environ.get('HOME')
    old_tokens = os.environ.get('HARNESS_TOKENS_DIR')
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / 'home'
        tokens = Path(tmp) / 'tokens'
        home.mkdir()
        os.environ['HOME'] = str(home)
        os.environ['HARNESS_TOKENS_DIR'] = str(tokens)
        try:
            yield home, tokens
        finally:
            t = getattr(tl, '_SCAN_THREAD', None)
            if t is not None and t.is_alive():
                t.join(timeout=2.0)
            if old_home is None:
                os.environ.pop('HOME', None)
            else:
                os.environ['HOME'] = old_home
            if old_tokens is None:
                os.environ.pop('HARNESS_TOKENS_DIR', None)
            else:
                os.environ['HARNESS_TOKENS_DIR'] = old_tokens


def _assistant_line(msg_id, cwd, ts, usage):
    return json.dumps({
        'type': 'assistant',
        'cwd': cwd,
        'timestamp': ts,
        'message': {'id': msg_id, 'usage': usage},
    }) + '\n'


class TokenLedgerTests(unittest.TestCase):
    def test_dedupe_repeated_and_copied_message_ids(self):
        with _temp_env() as (home, _tokens):
            proj = str(home / 'proj')
            week_start = 1_700_000_000
            ts = '2023-11-15T00:00:00Z'  # > 1_700_000_000

            f1 = home / '.claude' / 'projects' / 'slug' / 's1.jsonl'
            f1.parent.mkdir(parents=True)
            f1.write_text(
                _assistant_line('msg_1', proj, ts, {
                    'input_tokens': 100,
                    'output_tokens': 10,
                    'cache_creation_input_tokens': 50,
                    'cache_read_input_tokens': 200,
                })
                + _assistant_line('msg_1', proj, ts, {
                    'input_tokens': 80,
                    'output_tokens': 40,
                    'cache_read_input_tokens': 300,
                })
                + json.dumps({'type': 'user', 'cwd': proj, 'timestamp': ts,
                              'message': {'id': 'msg_u', 'usage': {'input_tokens': 999}}}) + '\n'
                + '{malformed json line\n',
                encoding='utf-8',
            )

            f2 = home / '.claude-alt' / 'projects' / 'slug' / 'subagents' / 'a1.jsonl'
            f2.parent.mkdir(parents=True)
            f2.write_text(
                _assistant_line('msg_1', proj, ts, {
                    'input_tokens': 120,
                    'output_tokens': 25,
                    'cache_creation_input_tokens': 75,
                    'cache_read_input_tokens': 150,
                })
                + _assistant_line('msg_2', proj, ts, {
                    'input_tokens': 10,
                    'output_tokens': 5,
                }),
                encoding='utf-8',
            )

            tl.scan_once([proj])
            res = tl.query([proj], week_start)
            self.assertIsNotNone(res)
            self.assertTrue(res['complete'])
            # msg_1 max per field: 120 + 40 + 75 + 300 = 535 (new 235, cached 300)
            # msg_2: 10 + 5 + 0 + 0 = 15 (new 15, cached 0)
            self.assertEqual(res['projects'][proj], {
                'lifetime': 550,
                'week': 550,
                'week_new': 250,
                'week_cached': 300,
                'share_pct': 100.0,
            })

            # Rescanning does not double-count.
            tl.scan_once([proj])
            res2 = tl.query([proj], week_start)
            self.assertEqual(res2['projects'][proj], res['projects'][proj])

    def test_incremental_partial_line_and_deleted_transcript_keeps_counts(self):
        with _temp_env() as (home, _tokens):
            proj = str(home / 'proj')
            week_start = 1_700_000_000
            ts = week_start + 60

            tpath = home / '.claude' / 'projects' / 'slug' / 's1.jsonl'
            tpath.parent.mkdir(parents=True)

            line1 = _assistant_line('m_a', proj, ts, {'input_tokens': 100, 'output_tokens': 20})
            line2 = _assistant_line('m_b', proj, ts + 10, {
                'input_tokens': 50,
                'output_tokens': 30,
                'cache_read_input_tokens': 20,
            })
            cut = len(line2) // 2

            tpath.write_text(line1 + line2[:cut], encoding='utf-8')
            tl.scan_once([proj])
            res1 = tl.query([proj], week_start)
            self.assertEqual(res1['projects'][proj]['lifetime'], 120)
            self.assertEqual(res1['projects'][proj]['week'], 120)

            # Complete the partial line and rescan.
            with open(tpath, 'a', encoding='utf-8') as fh:
                fh.write(line2[cut:])
            tl.scan_once([proj])
            res2 = tl.query([proj], week_start)
            self.assertEqual(res2['projects'][proj], {
                'lifetime': 220,
                'week': 220,
                'week_new': 200,
                'week_cached': 20,
                'share_pct': 100.0,
            })

            # Delete transcript and rescan: stored counts must stay unchanged.
            tpath.unlink()
            tl.scan_once([proj])
            res3 = tl.query([proj], week_start)
            self.assertEqual(res3['projects'][proj], res2['projects'][proj])

    def test_longest_root_attribution_and_week_share(self):
        with _temp_env() as (home, _tokens):
            parent = str(home / 'work')
            child = str(home / 'work' / 'app')
            sibling = str(home / 'work2')
            late_root = str(home / 'late')
            unattr = str(home / 'other')
            week_start = 1_700_000_000

            tpath = home / '.claude' / 'projects' / 'slug' / 's1.jsonl'
            tpath.parent.mkdir(parents=True)
            tpath.write_text(
                _assistant_line('m_old', parent + '/lib', week_start - 100,
                                {'input_tokens': 100, 'output_tokens': 50})
                + _assistant_line('m_parent', parent, week_start, {
                    'input_tokens': 100,
                    'output_tokens': 50,
                    'cache_creation_input_tokens': 50,
                    'cache_read_input_tokens': 100,
                })
                + _assistant_line('m_child', child + '/src', week_start + 10, {
                    'input_tokens': 50,
                    'output_tokens': 50,
                    'cache_read_input_tokens': 100,
                })
                + _assistant_line('m_late', late_root, week_start + 20,
                                  {'input_tokens': 60, 'output_tokens': 40})
                + _assistant_line('m_unattr', unattr, week_start + 30,
                                  {'input_tokens': 100, 'output_tokens': 0})
                + _assistant_line('m_sibling', sibling, week_start + 40,
                                  {'input_tokens': 50, 'output_tokens': 0}),
                encoding='utf-8',
            )

            # late_root is NOT registered during scan_once, only at query time.
            tl.scan_once([parent, child])
            res = tl.query([parent, child, late_root], week_start)
            self.assertTrue(res['complete'])
            # Global week total = 300 + 200 + 100 + 100 + 50 = 750.
            self.assertEqual(res['projects'][parent], {
                'lifetime': 450,
                'week': 300,
                'week_new': 200,
                'week_cached': 100,
                'share_pct': 40.0,
            })
            self.assertEqual(res['projects'][child], {
                'lifetime': 200,
                'week': 200,
                'week_new': 100,
                'week_cached': 100,
                'share_pct': 26.7,
            })
            self.assertEqual(res['projects'][late_root], {
                'lifetime': 100,
                'week': 100,
                'week_new': 100,
                'week_cached': 0,
                'share_pct': 13.3,
            })

            # When global week total is 0, share_pct is None while lifetime persists.
            res_zero = tl.query([parent, child, late_root], week_start + 10_000)
            self.assertEqual(res_zero['projects'][parent], {
                'lifetime': 450, 'week': 0, 'week_new': 0, 'week_cached': 0, 'share_pct': None,
            })
            self.assertEqual(res_zero['projects'][child], {
                'lifetime': 200, 'week': 0, 'week_new': 0, 'week_cached': 0, 'share_pct': None,
            })
            self.assertEqual(res_zero['projects'][late_root], {
                'lifetime': 100, 'week': 0, 'week_new': 0, 'week_cached': 0, 'share_pct': None,
            })

    def test_route_log_records_counted_once(self):
        with _temp_env() as (home, _tokens):
            proj = str(home / 'myproj')
            week_start = 1_700_000_000
            rlog = Path(proj) / '.claude' / 'harness' / 'state' / 'route' / 'route_log.jsonl'
            rlog.parent.mkdir(parents=True)

            records = [
                {'event': 'attempt', 'run': 'r1', 'slice': 's1', 'attempt': 1,
                 'writer_model': 'opus', 'tokens': {'fresh': 100, 'cached': 500, 'out': 50},
                 'ts': week_start + 10},
                # Duplicate (project, run, slice, attempt) must be counted once.
                {'event': 'attempt', 'run': 'r1', 'slice': 's1', 'attempt': 1,
                 'writer_model': 'opus', 'tokens': {'fresh': 100, 'cached': 500, 'out': 50},
                 'ts': week_start + 10},
                {'event': 'attempt', 'run': 'r1', 'slice': 's2', 'attempt': 1,
                 'writer_model': 'claude-sonnet-4-6', 'tokens': {'fresh': 200, 'cached': 100, 'out': 40},
                 'ts': week_start + 20},
                {'event': 'attempt', 'run': 'r2', 'slice': 's1', 'attempt': 1,
                 'writer_model': 'haiku', 'tokens': {'fresh': 10, 'cached': 0, 'out': 5},
                 'ts': week_start + 30},
                {'event': 'attempt', 'run': 'r2', 'slice': 's1', 'attempt': 2,
                 'writer_model': 'sonnet', 'tokens': {'fresh': 20, 'cached': 30, 'out': 10},
                 'ts': week_start + 40},
                {'event': 'attempt', 'run': 'r2', 'slice': 's2', 'attempt': 1,
                 'writer_model': 'fable', 'tokens': {'fresh': 5, 'cached': 10, 'out': 5},
                 'ts': week_start + 50},
                # Non-Claude models must be ignored.
                {'event': 'attempt', 'run': 'r3', 'slice': 's1', 'attempt': 1,
                 'writer_model': 'neon', 'tokens': {'fresh': 9000, 'cached': 9000, 'out': 9000},
                 'ts': week_start + 60},
                {'event': 'attempt', 'run': 'r3', 'slice': 's2', 'attempt': 1,
                 'writer_model': 'sol', 'tokens': {'fresh': 8000, 'cached': 8000, 'out': 8000},
                 'ts': week_start + 70},
                # Non-attempt events must be ignored.
                {'event': 'run_end', 'run': 'r1', 'slice': 's1', 'attempt': 1,
                 'writer_model': 'opus', 'tokens': {'fresh': 7000, 'cached': 7000, 'out': 7000},
                 'ts': week_start + 80},
            ]
            rlog.write_text(''.join(json.dumps(r) + '\n' for r in records), encoding='utf-8')

            expected = {
                'lifetime': 1085,
                'week': 1085,
                'week_new': 445,
                'week_cached': 640,
                'share_pct': 100.0,
            }
            tl.scan_once([proj])
            res1 = tl.query([proj], week_start)
            self.assertEqual(res1['projects'][proj], expected)

            # Repeated scan must keep exact same counts.
            tl.scan_once([proj])
            res2 = tl.query([proj], week_start)
            self.assertEqual(res2['projects'][proj], expected)

    def test_install_scout_files_lists_token_ledger(self):
        with _temp_env():
            inst_spec = importlib.util.spec_from_file_location('install_mod', REPO / 'install.py')
            inst = importlib.util.module_from_spec(inst_spec)
            inst_spec.loader.exec_module(inst)
            self.assertIn('token_ledger.py', inst.SCOUT_FILES)


if __name__ == '__main__':
    unittest.main()
