#!/usr/bin/env python3
"""session_wait: wait detection from pane text. All screens are synthetic."""
from pathlib import Path
import sys
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'templates' / 'console'))

import session_wait as sw

RULE = '─' * 40
TALK = '❯ say hello\n\n● Hello there.\n\n'


def box(content='', footer='  ? for shortcuts'):
    return '%s\n❯\u00a0%s\n%s\n%s\n' % (RULE, content, RULE, footer)


IDLE = TALK + box()
BUSY = '❯ say hello\n\n✻ Pondering… (3s · ↓ 12 tokens)\n\n' + box()
BUSY_FOOTER = '❯ say hello\n\n' + box(footer='  ⏵⏵ auto mode on · esc to interrupt')
PERMISSION = (TALK + RULE + '\n Bash command\n\n   touch example.txt\n\n Do you want to proceed?\n'
              ' ❯ 1. Yes\n   2. No\n\n Esc to cancel · Tab to amend\n')
QUESTION = (TALK + RULE + '\n ☐ Colour\n\n Do you want to use red or blue?\n\n ❯ 1. Red\n   2. Blue\n'
            '   3. Type something.\n' + RULE + '\n   4. Chat about this\n\n'
            ' Enter to select · ↑/↓ to navigate · Esc to cancel\n')
MENU = (TALK + RULE + '\n Select model\n\n   1. Model A\n ❯ 2. Model B\n\n Enter to confirm · Esc to exit\n')
SLASH_MENU = TALK + box('/mo', '  /model    Pick a model\n  /mode     Pick a mode')
TRUST = (RULE + '\n Quick safety check\n\n ❯ 1. Yes, I trust this folder\n   2. No, exit\n\n'
         ' Enter to confirm · Esc to cancel\n')
LOGIN = ' Select login method:\n\n ❯ 1. Account A\n   2. Account B\n'
PROMPTS = dict(permission=PERMISSION, question=QUESTION, menu=MENU, trust=TRUST, login=LOGIN)


def same(actual, expected, label):
    assert actual == expected, '%s: %r, expected %r' % (label, actual, expected)


def test_classify_input_only_on_idle_box():
    for label, screen in dict(
            idle=IDLE, hint=TALK + box('Try "fix the example"'),
            sides='╭──────────╮\n│ >        │\n╰──────────╯\n',
            coloured=TALK + box().replace('❯', '\x1b[38;5;246m❯\x1b[39m'),
            reply_asks='● Done.\n\n  Do you want to see more?\n  1. This\n  2. That\n\n' + box()).items():
        same(sw.classify(screen), 'input', label)
    for label, screen in dict(spinner=BUSY, footer=BUSY_FOOTER, no_box='Thinking... (esc to interrupt)\n',
                              sent_list='❯ 1. do this\n  2. do that\n\n✻ Pondering… (3s)\n\n' + box()).items():
        same(sw.classify(screen), 'busy', label)
    for label, screen in dict(
            text='make: nothing to do\n', shell='user@host:~$ ', bare_pointer='some output\n❯ \n',
            draft=TALK + box('half typed'), numbered_draft=TALK + box('1. half typed'),
            exited=IDLE + 'user@host:~$ \n').items():
        same(sw.classify(screen), 'unknown', label)
    for kind, screen in PROMPTS.items():
        same(sw.classify(screen + box()), kind, kind + ' over box')


def test_classify_permission_question_menu_and_unknown_on_empty():
    for kind, screen in PROMPTS.items():
        same(sw.classify(screen), kind, kind)
    same(sw.classify(SLASH_MENU), 'menu', 'slash menu')
    same(sw.classify('Do you want to proceed?\n❯\n'), 'permission', 'permission without options')
    for empty in ('', None, ' \n\t\n'):
        same(sw.classify(empty), 'unknown', repr(empty))
    nothing = dict(permission_mode=None, bg_shells=None)
    for screen in ('', None, IDLE, TALK + '  2 shells and plan mode on\n' + box()):
        same(sw.screen_facts(screen), nothing, 'facts of %r' % (screen,))
    same(sw.screen_facts(TALK + box(footer='  ⏵⏵ auto mode on (shift+tab to cycle) · 2 shells · ↓ to manage')),
         dict(permission_mode='auto', bg_shells=2), 'full footer')
    same(sw.screen_facts(TALK + box(footer='  ⏵⏵ bypass permissions on')),
         dict(permission_mode='bypassPermissions', bg_shells=None), 'mode only')
    same(sw.screen_facts(TALK + box(footer='  1 shell')), dict(permission_mode=None, bg_shells=1), 'shells only')


def main():
    failed = 0
    for test in (test_classify_input_only_on_idle_box,
                 test_classify_permission_question_menu_and_unknown_on_empty):
        try:
            test()
            print('PASS', test.__name__)
        except Exception:
            failed += 1
            print('FAIL', test.__name__)
            traceback.print_exc()
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
