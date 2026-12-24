"""codex_delegate.limit_blocks: a stale Codex limit (recorded LIMIT_PROBE_AFTER s ago or more) no longer blocks a launch.
Run from the repo root: python3 templates/harness/tests/test_codex_delegate_stale_limit.py"""
import os
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit

os.environ['HARNESS_CODEX_STATE'] = os.path.join(tempfile.mkdtemp(), 'codex')
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import codex_delegate  # noqa: E402


def test_fresh_limit_blocks():
    now = 1_800_000_000
    assert codex_delegate.limit_blocks({'until': now + 36000, 'at': now - 600}, now) is True


def test_stale_limit_does_not_block():
    now = 1_800_000_000
    assert codex_delegate.limit_blocks({'until': now + 36000, 'at': now - 1800}, now) is False
    assert codex_delegate.limit_blocks({'until': now + 36000}, now) is False


def test_expired_or_missing_limit_does_not_block():
    now = 1_800_000_000
    assert codex_delegate.limit_blocks(None, now) is False
    assert codex_delegate.limit_blocks({'until': now - 1, 'at': now - 60}, now) is False


def test_probe_after_constant():
    assert codex_delegate.LIMIT_PROBE_AFTER == 1800


if __name__ == '__main__':
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_') and callable(v)]
    for t in tests:
        t()
        print('ok', t.__name__)
    print(f'{len(tests)} passed')
