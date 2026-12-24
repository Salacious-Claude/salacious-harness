#!/usr/bin/env python3
"""Tests for route_diag.py (diagnostic normalization and before/after delta).
Run: python3 templates/harness/tests/test_route_diag.py"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import route_diag  # noqa: E402


def test_normalize_drops_line_col_and_tree_path():
    a = route_diag.normalize('/work/wt-a/src/app.py:12:5: error: unused name', '/work/wt-a')
    b = route_diag.normalize('  /tmp/checkout-b/src/app.py:88:14: error: unused name  ', '/tmp/checkout-b/')
    assert a == b, (a, b)
    assert '/work/wt-a' not in a and '/tmp/checkout-b' not in b, (a, b)
    assert '12' not in a and '5' not in a and '88' not in b and '14' not in b, (a, b)
    assert a == 'src/app.py: error: unused name', a

    # Preserve sibling paths sharing the tree_root prefix.
    sib = route_diag.normalize('/work/tree-backup/app.py:12:5: error: unused', '/work/tree')
    assert sib == '/work/tree-backup/app.py: error: unused', sib

    # Preserve numeric text inside diagnostic messages.
    r1 = route_diag.normalize('/work/tree/app.py:12: error: expected ratio 3:2', '/work/tree')
    r2 = route_diag.normalize('/work/tree/app.py:12: error: expected ratio 3:1', '/work/tree')
    assert r1 == 'app.py: error: expected ratio 3:2', r1
    assert r2 == 'app.py: error: expected ratio 3:1', r2
    assert r1 != r2

    # Parenthesized line,col format.
    p1 = route_diag.normalize('/work/wt-a/src/app.ts(12,5): error TS2322: bad', '/work/wt-a')
    p2 = route_diag.normalize('/work/wt-b/src/app.ts(44, 9): error TS2322: bad', '/work/wt-b')
    assert p1 == p2 == 'src/app.ts: error TS2322: bad', (p1, p2)


def test_delta_reports_only_new_and_fixed():
    root = '/work/tree'
    before = '/work/tree/a.py:10:1: error: kept\n/work/tree/b.py:20:3: error: gone\n'
    after = '/work/tree/a.py:10:1: error: kept\n/work/tree/c.py:30:2: error: added\n'
    assert route_diag.parse(before, root) == ['a.py: error: kept', 'b.py: error: gone']
    res = route_diag.delta(before, after, root)
    assert set(res.keys()) == {'new', 'fixed', 'new_count', 'fixed_count'}, res
    assert res['new'] == ['c.py: error: added'], res
    assert res['fixed'] == ['b.py: error: gone'], res
    assert res['new_count'] == 1 and res['fixed_count'] == 1, res
    assert 'a.py: error: kept' not in res['new'] and 'a.py: error: kept' not in res['fixed']

    ratio = route_diag.delta(
        '/work/tree/app.py:12: error: expected ratio 3:2\n',
        '/work/tree/app.py:12: error: expected ratio 3:1\n',
        root,
    )
    assert ratio['fixed'] == ['app.py: error: expected ratio 3:2'], ratio
    assert ratio['new'] == ['app.py: error: expected ratio 3:1'], ratio
    assert ratio['new_count'] == 1 and ratio['fixed_count'] == 1, ratio


def test_delta_is_multiset():
    root = '/work/tree'
    once = '/work/tree/a.py:1:1: error: dup\n'
    thrice = '\n'.join([
        '/work/tree/a.py:1:1: error: dup',
        '/work/tree/a.py:5:2: error: dup',
        '/work/tree/a.py:9:3: error: dup',
    ])
    assert route_diag.parse(thrice, root) == ['a.py: error: dup'] * 3
    res_new = route_diag.delta(once, thrice, root)
    assert res_new['new_count'] == 2 and res_new['fixed_count'] == 0, res_new
    assert res_new['new'] == ['a.py: error: dup', 'a.py: error: dup'] and res_new['fixed'] == [], res_new

    res_fixed = route_diag.delta(thrice, once, root)
    assert res_fixed['fixed_count'] == 2 and res_fixed['new_count'] == 0, res_fixed
    assert res_fixed['fixed'] == ['a.py: error: dup', 'a.py: error: dup'] and res_fixed['new'] == [], res_fixed


def test_shifted_lines_are_not_new():
    root = '/work/tree'
    before = (
        '/work/tree/a.py:10:2: error: one\n'
        '/work/tree/b.py:25: error: two\n'
        '/work/tree/c.ts(4,8): error: three\n'
    )
    after = (
        '/work/tree/a.py:42:9: error: one\n'
        '/work/tree/b.py:99: error: two\n'
        '/work/tree/c.ts(18,1): error: three\n'
    )
    res = route_diag.delta(before, after, root)
    assert res['new_count'] == 0 and res['fixed_count'] == 0, res
    assert res['new'] == [] and res['fixed'] == [], res


def test_lists_capped_at_20():
    root = '/work/tree'
    lines = '\n'.join('/work/tree/f%d.py:1:1: error: msg' % i for i in range(25))
    res_new = route_diag.delta('', lines, root)
    assert len(res_new['new']) == 20 and res_new['new_count'] == 25, res_new
    assert res_new['fixed'] == [] and res_new['fixed_count'] == 0, res_new

    res_fixed = route_diag.delta(lines, '', root)
    assert len(res_fixed['fixed']) == 20 and res_fixed['fixed_count'] == 25, res_fixed
    assert res_fixed['new'] == [] and res_fixed['new_count'] == 0, res_fixed


if __name__ == '__main__':
    tests = [
        ('test_normalize_drops_line_col_and_tree_path', test_normalize_drops_line_col_and_tree_path),
        ('test_delta_reports_only_new_and_fixed', test_delta_reports_only_new_and_fixed),
        ('test_delta_is_multiset', test_delta_is_multiset),
        ('test_shifted_lines_are_not_new', test_shifted_lines_are_not_new),
        ('test_lists_capped_at_20', test_lists_capped_at_20),
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('route_diag tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
