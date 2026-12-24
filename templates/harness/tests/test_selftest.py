#!/usr/bin/env python3
"""Tests for templates/harness/selftest.py."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import selftest  # noqa: E402

PASS = "import sys\nsys.exit(0)\n"
FAIL = "import sys\nsys.exit(3)\n"
SLEEP = "import time\ntime.sleep(30)\n"


def _write(root, rel, text=""):
    path = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)


def _no_node(name):
    return None


class SelftestTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.lines = []

    def tearDown(self):
        self._tmp.cleanup()

    def test_discovers_by_glob(self):
        for rel in (
            "templates/harness/tests/test_b.py",
            "templates/harness/tests/test_a.py",
            "tests/console/test_c.py",
            "templates/console/web/x_test.mjs",
            # non-matching
            "templates/harness/tests/helper.py",
            "templates/harness/tests/sub/test_deep.py",
            "tests/console/check_c.py",
            "templates/console/web/x_test.js",
            "templates/console/web/x.mjs",
            "tests/test_top.py",
        ):
            _write(self.root, rel, PASS)
        self.assertEqual(
            selftest.discover(self.root),
            [
                "templates/console/web/x_test.mjs",
                "templates/harness/tests/test_a.py",
                "templates/harness/tests/test_b.py",
                "tests/console/test_c.py",
            ],
        )

    def test_prints_only_fail_and_summary(self):
        _write(self.root, "templates/harness/tests/test_ok.py", PASS)
        _write(self.root, "templates/harness/tests/test_bad.py", FAIL)
        _write(self.root, "tests/console/test_bad2.py", FAIL)
        _write(self.root, "tests/console/test_ok2.py", PASS)
        code = selftest.run(self.root, timeout=30, out=self.lines.append, which=_no_node)
        self.assertEqual(code, 1)
        self.assertEqual(
            self.lines,
            [
                "FAIL templates/harness/tests/test_bad.py (exit 3)",
                "FAIL tests/console/test_bad2.py (exit 3)",
                "selftest: 2 passed, 2 failed, 0 skipped",
            ],
        )

    def test_timeout_is_fail(self):
        _write(self.root, "tests/console/test_sleep.py", SLEEP)
        code = selftest.run(self.root, timeout=1, out=self.lines.append, which=_no_node)
        self.assertEqual(code, 1)
        self.assertIn("FAIL tests/console/test_sleep.py (timeout 1s)", self.lines)
        self.assertEqual(self.lines[-1], "selftest: 0 passed, 1 failed, 0 skipped")

    def test_node_absent_skips_and_strict_fails(self):
        _write(self.root, "templates/harness/tests/test_ok.py", PASS)
        _write(self.root, "templates/console/web/a_test.mjs", "process.exit(0);\n")
        _write(self.root, "templates/console/web/b_test.mjs", "process.exit(0);\n")
        code = selftest.run(self.root, timeout=30, out=self.lines.append, which=_no_node)
        self.assertEqual(code, 0)
        self.assertIn("SKIP 2 web tests: node not found", self.lines)
        self.assertEqual(self.lines[-1], "selftest: 1 passed, 0 failed, 2 skipped")

        strict_lines = []
        code = selftest.run(
            self.root, timeout=30, strict=True, out=strict_lines.append, which=_no_node
        )
        self.assertEqual(code, 1)
        self.assertEqual(strict_lines[-1], "selftest: 1 passed, 2 failed, 0 skipped")

    def test_no_tests_exit_2(self):
        code = selftest.run(self.root, out=self.lines.append, which=_no_node)
        self.assertEqual(code, 2)
        self.assertEqual(
            self.lines, ["selftest: no test files found under %s" % self.root]
        )


if __name__ == "__main__":
    unittest.main()
