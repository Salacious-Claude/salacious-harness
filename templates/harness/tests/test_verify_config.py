#!/usr/bin/env python3
"""Tests for the verify config.json check (1.0.253): a source-tree run with no installed config
skips the check; an installed copy keeps checking it strictly."""
import os, sys, tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import harness  # noqa: E402

FAILS, PASSES = [], [0]


def check(name, cond):
    if cond:
        PASSES[0] += 1
    else:
        FAILS.append(name)


def touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, 'w').close()


with tempfile.TemporaryDirectory() as d:
    # test_source_tree_no_config_skips
    src = os.path.join(d, 'repo', 'templates', 'harness')
    os.makedirs(src)
    touch(os.path.join(d, 'repo', 'install.py'))
    check('source tree, no config: skipped', harness.source_tree_without_config(src) is True)
    # test_source_tree_with_config_strict
    touch(os.path.join(src, 'config.json'))
    check('source tree with a config.json: checked', harness.source_tree_without_config(src) is False)
    # test_installed_no_config_strict
    inst = os.path.join(d, 'proj', '.claude', 'harness')
    os.makedirs(inst)
    touch(os.path.join(d, 'proj', 'install.py'))
    check('installed copy, no config: checked (fails)', harness.source_tree_without_config(inst) is False)
    # test_templates_without_install_py_strict
    other = os.path.join(d, 'other', 'templates', 'harness')
    os.makedirs(other)
    check('templates/harness without install.py: checked', harness.source_tree_without_config(other) is False)

# test_real_source_tree: this file runs from templates/harness/tests in the harness repo
real = harness.HERE
expected = not os.path.exists(os.path.join(real, 'config.json')) and \
    os.path.isfile(os.path.join(os.path.dirname(os.path.dirname(real)), 'install.py'))
check('real tree matches its layout', harness.source_tree_without_config() is expected)

if FAILS:
    print('FAIL\n' + '\n'.join(FAILS))
    sys.exit(1)
print('verify_config: %d passed' % PASSES[0])
