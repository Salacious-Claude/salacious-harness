#!/usr/bin/env python3
"""Tests for contract_gate.py. Run: python3 templates/harness/tests/test_contract_gate.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import contract_gate  # noqa: E402


def test_contract_tests_names_functions_not_files():
    item = {
        'goal': (
            'Add test_alpha and test_beta. Also update test_file_only.py, '
            'templates/harness/tests/test_path_ext.py, tests/test_path_noext, '
            'my_test_inner, bare test_, and repeat test_alpha.'
        ),
        'acceptance': [
            'Covers test_gamma.',
            'Runs `test_delta` and test_beta from sub/test_other.js or test_other.ts',
            'templates/harness/tests/test_contract_gate.py exits 0',
        ],
    }
    got = contract_gate.contract_tests(item)
    assert got == ['test_alpha', 'test_beta', 'test_gamma', 'test_delta'], got
    assert contract_gate.contract_tests({}) == []
    assert contract_gate.contract_tests(None) == []


def test_method_call_on_an_object_is_not_a_test_name():
    # bug 20261203-001226
    item = {'goal': 'Registers through POST /api/auth/keys/register on app.test_client(); add test_register_ok '
                    'and test_login(). Runs tests.test_api.test_dotted and self.client.test_get ( ).'}
    got = contract_gate.contract_tests(item)
    assert got == ['test_register_ok', 'test_login', 'test_dotted'], got


def test_glob_pattern_is_not_a_test_name():
    # bug 20261203-122711: "-p 'test_sfx*.py'" counted test_sfx as a sixth test, so every plan was rejected
    item = {'acceptance': ["python3 -m unittest discover -s pipeline/ai/tests -p 'test_sfx*.py'",
                           'pytest tests/test_[ab].py; does test_keep pass?']}
    got = contract_gate.contract_tests(item)
    assert got == ['test_keep'], got


def test_too_many_tests_over_five():
    assert contract_gate.TEST_MAX == 5
    five = {
        'goal': 'Add test_one, test_two, test_three, test_four, test_five in test_suite.py',
        'acceptance': ['test_one and test_five pass'],
    }
    assert contract_gate.too_many_tests(five) is None
    six = {
        'goal': 'Add test_one, test_two, test_three, test_four',
        'acceptance': ['Also test_five and test_six'],
    }
    assert contract_gate.too_many_tests(six) == 'names 6 tests (max 5): move the rest to a tests-only slice'
    seven = {
        'goal': 'test_1 test_2 test_3 test_4 test_5 test_6 test_7',
        'acceptance': [],
    }
    assert contract_gate.too_many_tests(seven) == 'names 7 tests (max 5): move the rest to a tests-only slice'


def test_missing_tests_accepts_a_js_registration_by_name():
    item = {'goal': 'Add test_a, test_b, test_c and test_d.'}
    diff = ("+++ b/web/x_test.mjs\n+await check('test_a',async()=>{\n+  test(\"test_b\", () => {\n"
            "+it(`test_c`,()=>{})\n+console.log('test_d')\n")
    assert contract_gate.missing_tests(item, diff) == ['test_d'], contract_gate.missing_tests(item, diff)


def test_missing_tests_added_def_or_existing():
    item = {
        'goal': (
            'Tests: test_py, test_js, test_rs, test_go, test_existing, '
            'test_removed, test_ctx, test_comment, test_absent.'
        ),
        'acceptance': [],
    }
    diff = '\n'.join([
        '+++ b/templates/harness/tests/test_absent.py',
        '+++ def test_absent():',
        '+def test_py():',
        '+    pass',
        '+export async function test_js() {',
        '+    return true;',
        '+}',
        '+    pub fn test_rs() {}',
        '+func test_go(t *testing.T) {}',
        '-def test_removed():',
        ' def test_ctx():',
        '+    # def test_comment():',
        '+    test_absent()',
        '+def test_absent_extra():',
    ])
    expected_none = ['test_existing', 'test_removed', 'test_ctx', 'test_comment', 'test_absent']
    assert contract_gate.missing_tests(item, diff) == expected_none
    seen_exists = []

    def exists(name):
        seen_exists.append(name)
        return name == 'test_existing'

    expected_with_exists = ['test_removed', 'test_ctx', 'test_comment', 'test_absent']
    assert contract_gate.missing_tests(item, diff, exists=exists) == expected_with_exists
    assert 'test_py' not in seen_exists and 'test_existing' in seen_exists
    assert contract_gate.missing_tests({'goal': 'no tests here'}, diff) == []


def test_quote_in_contract_normalizes_whitespace():
    item = {
        'goal': 'Add   contract_gate\n  pure\tmodule',
        'acceptance': ['exits 0   on  pass', 'imports\tonly   re'],
    }
    assert contract_gate.quote_in_contract('  contract_gate\tpure   module ', item) is True
    assert contract_gate.quote_in_contract('exits 0 on\npass', item) is True
    assert contract_gate.quote_in_contract('pure module exits 0', item) is True
    assert contract_gate.quote_in_contract('imports only re', item) is True
    assert contract_gate.quote_in_contract('exits 0', item) is False
    assert contract_gate.quote_in_contract('a      b', {'goal': 'a b', 'acceptance': []}) is False
    assert contract_gate.quote_in_contract('exits 0!', {'goal': 'exits 0! always', 'acceptance': []}) is True
    assert contract_gate.quote_in_contract('not in contract at all', item) is False
    assert contract_gate.quote_in_contract('', item) is False
    assert contract_gate.quote_in_contract(None, item) is False


def test_split_defects_marks_absent_quote_judge_wrong():
    item = {
        'goal': 'Keep pure logic in contract_gate',
        'acceptance': ['imports only re', 'exits 0 on passing tests'],
    }
    r_ok1 = {
        'defect': 'extra import',
        'where': 'contract_gate.py:1',
        'to_pass': 'import only re',
        'quote': 'imports   only\tre',
    }
    r_absent = {
        'defect': 'missing types',
        'where': 'contract_gate.py:5',
        'to_pass': 'add type hints',
        'quote': 'must include type annotations',
    }
    r_missing = {
        'defect': 'no quote',
        'where': 'contract_gate.py:9',
        'to_pass': 'fix it',
    }
    r_short = {
        'defect': 'short quote',
        'where': 'contract_gate.py:2',
        'to_pass': 'fix it',
        'quote': 'exits 0',
    }
    r_ok2 = {
        'defect': 'not pure',
        'where': 'contract_gate.py:10',
        'to_pass': 'remove io',
        'quote': 'Keep pure logic in contract_gate',
    }
    kept, judge_wrong = contract_gate.split_defects([r_ok1, r_absent, r_missing, r_short, r_ok2], item)
    assert kept == [r_ok1, r_ok2], kept
    assert judge_wrong == [r_absent, r_missing, r_short], judge_wrong
    assert contract_gate.split_defects([r_absent, r_missing], item) == ([], [r_absent, r_missing])
    assert contract_gate.split_defects([], item) == ([], [])


def test_rename_source_and_removed_tests_are_not_required():
    # bug 20261202-031912: the old name of a rename was refused as a missing test on every attempt
    item = {'goal': 'rename test_created_project_is_e2e_without_enable_call to test_created_project_is_e2e',
            'acceptance': ['Rename `test_a` -> `test_b`', 'delete the old test test_d', 'add test_c']}
    diff = '+def test_created_project_is_e2e():\n+def test_b():\n'
    assert contract_gate.missing_tests(item, diff) == ['test_c'], contract_gate.missing_tests(item, diff)
    assert contract_gate.rename_sources(item) == {'test_created_project_is_e2e_without_enable_call', 'test_a', 'test_d'}
    assert contract_gate.missing_tests({'goal': 'add test_x and test_y'}, '+def test_x():\n') == ['test_y']


def test_delete_target_phrasings_are_not_required():
    # bug 20261202-033542: delete targets in the run's real wording were refused as missing tests
    for goal in ('Delete the legacy-only test function test_old if it is in this file.',
                 'If test_old is in this file, delete it.', 'test_old must be removed.',
                 'Delete test_old (legacy-only).'):
        assert contract_gate.missing_tests({'goal': goal + ' Add test_new.'}, '') == ['test_new'], goal
    assert contract_gate.missing_tests({'goal': 'Delete the helper and add test_new.'}, '') == ['test_new']
    assert contract_gate.missing_tests({'goal': 'Remove dead code, then write test_new.'}, '') == ['test_new']


def test_unittest_module_name_is_met_by_its_file():
    # bug 20261215-050056: 'python3 -m unittest -q test_cache' named a module; git grep 'def test_cache'
    # could never pass
    item = {'goal': 'dedupe the cache', 'acceptance': ['cd cloth && python3 -m unittest -q test_cache test_hem_swing']}
    diff = ('diff --git a/pipeline/cloth/test_cache.py b/pipeline/cloth/test_cache.py\n'
            '--- a/pipeline/cloth/test_cache.py\n+++ b/pipeline/cloth/test_cache.py\n+    def test_dedupe(self):\n')
    assert contract_gate.missing_tests(item, diff) == ['test_hem_swing'], contract_gate.missing_tests(item, diff)
    assert contract_gate.missing_tests(item, diff, exists=lambda n: n == 'test_hem_swing') == []
    # a new test file counts; /dev/null and a name inside a longer file name do not
    new = '--- /dev/null\n+++ b/test_hem_swing.py\n'
    assert contract_gate.missing_tests(item, new) == ['test_cache']
    assert contract_gate.missing_tests(item, '+++ b/x/my_test_cache.py\n') == ['test_cache', 'test_hem_swing']


def test_c_style_test_functions_count_as_defined():
    # bug 20261218-122824-DeviceHostLab: '+static int test_x(void){' was refused as a missing test
    item = {'goal': 'add test_exact_bucket and test_b and test_c and test_d and test_e'}
    diff = ('+static int test_exact_bucket(void){\n+void test_b(void)\n+  public void test_c() {\n'
            '+    failed += test_d();\n+int test_e(void);\n')
    assert contract_gate.missing_tests(item, diff) == ['test_d', 'test_e'], contract_gate.missing_tests(item, diff)
    for call in ('+    return test_x();', '+    if (test_x(a)) {', '+    rc = test_x();', '+test_x();'):
        assert contract_gate.missing_tests({'goal': 'add test_x'}, call + '\n') == ['test_x'], call
    assert contract_gate.missing_tests({'goal': 'add test_x'}, '+static bool test_x (const char *s)\n') == []


def test_long_option_value_is_not_a_test():
    # bug 20261218-123919: '--name test_src_mat' is a CLI argument value, not a contract-named test
    item = {'goal': 'x', 'acceptance': ['blender -b --python p.py -- f.glb --name test_src_mat --res 256 exits 0',
                                        'tool --label=test_other runs']}
    assert contract_gate.contract_tests(item) == []
    assert contract_gate.missing_tests(item, '+def test_foo():', lambda n: False) == []
    keep = {'goal': 'x', 'acceptance': ['pytest -k test_foo passes', 'test_bar passes']}
    assert contract_gate.contract_tests(keep) == ['test_foo', 'test_bar']


def test_dotted_unittest_module_is_a_module():
    # bug 20261218-123029: python3 -m unittest pipeline.tests.test_textures_pbr was asked for a def
    item = {'goal': 'add tests', 'acceptance': ['python3 -m unittest pipeline.tests.test_textures_pbr exits 0']}
    assert contract_gate.unittest_modules(item) == {'test_textures_pbr'}
    diff = '+++ b/pipeline/tests/test_textures_pbr.py\n+import unittest\n'
    assert contract_gate.missing_tests(item, diff) == [], contract_gate.missing_tests(item, diff)
    item2 = {'goal': 'x', 'acceptance': ['python3 -m unittest pkg.test_mod.TestPbr.test_roughness']}
    assert contract_gate.unittest_modules(item2) == {'test_mod'}
    assert contract_gate.unittest_modules({'goal': 'python3 -m unittest test_cache'}) == {'test_cache'}


def test_for_loop_words_are_scripts_not_tests():
    # route run 20261218-132608-1272067: a --test shell loop's word list was asked for as defs in another slice
    cmd = ('for t in test_proposer_daemon_life test_proposer_daemon test_cli; do python3 tests/$t.py || exit 1; done; '
           'python3 tests/console/test_backend_proposer.py')
    item = {'goal': 'x', 'acceptance': ['test passes: ' + cmd, 'test_stop_on_eof passes']}
    assert contract_gate.contract_tests(item) == ['test_stop_on_eof'], contract_gate.contract_tests(item)
    nl = {'goal': 'x', 'acceptance': ['for f in test_a test_b\ndo run $f; done', 'test_c passes']}
    assert contract_gate.contract_tests(nl) == ['test_c'], contract_gate.contract_tests(nl)
    assert contract_gate.contract_tests({'goal': 'test_for passes in for loops', 'acceptance': []}) == ['test_for']


def test_a_dotted_module_path_is_not_a_test():
    # T-0234: 'bridge.tests.test_registry' counted as a sixth test
    item = {'acceptance': ['python3 -m unittest bridge.tests.test_registry -v passes with tests test_a, test_b']}
    assert contract_gate.contract_tests(item) == ['test_a', 'test_b']
    one = {'goal': 'make bridge.tests.test_registry.RegistryTest.test_add pass'}
    assert contract_gate.contract_tests(one) == ['test_add']


if __name__ == '__main__':
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('contract_gate tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
